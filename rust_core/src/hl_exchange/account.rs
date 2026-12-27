//! Hyperliquid Unified accounts keep collateral in spotClearinghouseState.
//! The perp response still supplies the positions on the validator DEX.
//! A named agent signs for the parent. Balances must be queried on the parent.

use super::{
    credentials, mask_eth_address, parse_eth_address, response, HlAgentSigner,
    HlClearinghouseSnapshot, HlLiveExecutor, HL_MAINNET_API_BASE, HL_TESTNET_API_BASE,
};
use crate::util::{format_utc_iso, now_epoch_seconds, round2};
use serde::Serialize;
use serde_json::{json, Value};
use std::path::Path;

struct Delegation {
    valid_until_ms: u64,
    others: usize,
}

#[derive(Debug, Serialize)]
pub struct AccountCheck {
    read_only: bool,
    mainnet: bool,
    account_mode: &'static str,
    account: String,
    agent: String,
    agent_valid_until: String,
    other_active_named_agents: usize,
    total_usdc: f64,
    available_usdc: f64,
    open_perp_positions: usize,
    open_perp_orders: usize,
    fresh_ledger_base_usd: Option<f64>,
    daily_loss_limit_pct: f64,
    trigger_if_first_observation_usd: Option<f64>,
    observed_utc: String,
}

fn parent(role: &Value) -> Result<String, String> {
    if role["role"] != "agent" {
        return Err("The signer must be a delegated agent on the selected network.".into());
    }
    let user = role["data"]["user"]
        .as_str()
        .ok_or("Missing agent parent.")?;
    let bytes = parse_eth_address(user).map_err(|_| "Invalid agent parent.")?;
    Ok(format!("0x{}", hex::encode(bytes)))
}

fn approval(rows: &Value, agent: &str, now: f64) -> Result<Delegation, String> {
    let mut expires = None;
    let mut others = 0;
    for row in rows.as_array().ok_or("Missing API wallet list.")? {
        let address = row["address"].as_str().ok_or("Missing agent address.")?;
        let until = row["validUntil"].as_u64().ok_or("Missing agent expiry.")?;
        if address.eq_ignore_ascii_case(agent) {
            if expires.replace(until).is_some() {
                return Err("Ambiguous agent approval.".into());
            }
        } else if until as f64 > now * 1_000.0 {
            others += 1;
        }
    }
    let valid_until_ms = expires
        .filter(|&t| t as f64 > now * 1_000.0)
        .ok_or("The named API wallet is unapproved or expired.")?;
    Ok(Delegation {
        valid_until_ms,
        others,
    })
}

impl HlClearinghouseSnapshot {
    fn apply_unified_usdc(&mut self, spot: &Value) -> Result<(), String> {
        let balances = spot["balances"]
            .as_array()
            .ok_or("Missing Unified balances.")?;
        let mut candidates = balances
            .iter()
            .filter(|b| b["token"].as_u64() == Some(0) || b["coin"] == "USDC");
        let row = candidates.next().ok_or("Missing Unified USDC balance.")?;
        if row["coin"] != "USDC" || row["token"].as_u64() != Some(0) || candidates.next().is_some()
        {
            return Err("Ambiguous Unified USDC balance.".into());
        }
        let total = response::number(row, "total")?;
        let hold = response::number(row, "hold")?;
        let amounts = spot["tokenToAvailableAfterMaintenance"]
            .as_array()
            .ok_or("Missing Unified collateral availability.")?;
        let mut available = None;
        for pair in amounts {
            let Some([token, value]) = pair.as_array().map(Vec::as_slice) else {
                return Err("Malformed Unified availability.".into());
            };
            let index = token.as_u64().ok_or("Invalid Unified token index.")?;
            if index == 0 {
                let amount = response::amount(value).ok_or("Invalid USDC availability.")?;
                if available.replace(amount).is_some() {
                    return Err("Ambiguous USDC availability.".into());
                }
            }
        }
        let free = available.ok_or("Missing USDC availability.")?;
        if total < 0.0 || hold < 0.0 || hold > total || free < 0.0 {
            return Err("Inconsistent Unified USDC balance.".into());
        }
        // Holds reduce buying power, never the UTC loss reference. The two
        // availability limits can overlap, so apply each once as a ceiling.
        self.account_value_usd = total;
        self.withdrawable_usd = free.min(total - hold);
        Ok(())
    }

    fn starting_capital(&self, orders: usize) -> Result<f64, String> {
        if orders != 0 || !self.positions.is_empty() {
            return Err(
                "A new live ledger requires a flat account and no outstanding orders.".into(),
            );
        }
        let free = self.withdrawable_usd.min(self.account_value_usd);
        let mut amount = round2(free);
        if amount > free {
            amount = round2(amount - 0.01);
        }
        if !amount.is_finite() || amount < crate::hl_perp::HL_CANARY_MIN_CAPITAL_USD {
            return Err("Insufficient available USDC for a new live ledger.".into());
        }
        Ok(amount)
    }
}

impl HlLiveExecutor {
    fn account_info(&self, kind: &str, user: &str) -> Result<Value, String> {
        self.post_info(&json!({"type":kind,"user":user}))
    }

    fn identify_agent(&self, agent: &str) -> Result<(String, Delegation), String> {
        let owner = parent(&self.account_info("userRole", agent)?)?;
        if owner.eq_ignore_ascii_case(agent) {
            return Err("The trading account cannot be its own agent.".into());
        }
        let listed = self.account_info("extraAgents", &owner)?;
        Ok((owner, approval(&listed, agent, now_epoch_seconds())?))
    }

    fn require_unified(&self, user: &str) -> Result<(), String> {
        if self.account_info("userAbstraction", user)? != "unifiedAccount" {
            return Err("Expected Hyperliquid Unified account mode.".into());
        }
        Ok(())
    }

    pub(super) fn read_perps(
        &self,
        user: &str,
        now: f64,
    ) -> Result<HlClearinghouseSnapshot, String> {
        let perp = self.account_info("clearinghouseState", user)?;
        HlClearinghouseSnapshot::parse(&perp, now)
    }

    pub(super) fn read_unified(
        &self,
        user: &str,
        now: f64,
    ) -> Result<HlClearinghouseSnapshot, String> {
        self.require_unified(user)?;
        let mut snap = self.read_perps(user, now)?;
        let spot = self.account_info("spotClearinghouseState", user)?;
        snap.apply_unified_usdc(&spot)?;
        Ok(snap)
    }

    /// Stops and closes need the venue position even when the spot service
    /// is unavailable. Never publish the perps-only value to a Unified guard.
    pub(super) fn protection_snapshot(&self, now: f64) -> Result<HlClearinghouseSnapshot, String> {
        if !self.unified {
            return self.sync_clearinghouse_state(now);
        }
        let user = self.account_address.as_deref().ok_or("Missing account.")?;
        self.read_perps(user, now)
            .inspect_err(|_| self.invalidate_account())
    }

    fn open_order_count(&self, user: &str) -> Result<usize, String> {
        self.account_info("openOrders", user)?
            .as_array()
            .map(Vec::len)
            .ok_or_else(|| "Missing account orders.".into())
    }

    fn validate_network(&self) -> Result<(), String> {
        let network = crate::hl_network::configured();
        if !matches!(
            self.api_base_url.as_str(),
            HL_MAINNET_API_BASE | HL_TESTNET_API_BASE
        ) || !crate::hl_network::is_perp_socket(&network.socket)
            || network.socket_mismatch()
        {
            return Err("Use matching official Hyperliquid endpoints for an agent file.".into());
        }
        Ok(())
    }

    /// An explicit credential path is a separate opt-in from the environment
    /// signer. A PAPER rehearsal never opens or installs the file signer.
    pub(super) fn load_named_agent(&mut self, path: &Path) -> Result<(), String> {
        if self.requested_mode != "LIVE" || !self.unified || self.vault_address.is_some() {
            return Err("HL_AGENT_FILE requires LIVE and a direct Unified account.".into());
        }
        self.validate_network()?;
        self.bind_named_agent(credentials::read_agent(path)?)
    }

    pub(super) fn bind_named_agent(&mut self, signer: HlAgentSigner) -> Result<(), String> {
        let (parent, delegation) = self.identify_agent(signer.agent_address())?;
        if self.account_address.as_deref() != Some(parent.as_str()) {
            return Err("The named agent is delegated to a different parent.".into());
        }
        self.require_unified(&parent)?;
        self.agent_valid_until_ms = Some(delegation.valid_until_ms);
        self.signer = Some(signer);
        Ok(())
    }

    /// Read-only inspection. Discard the signer before the first network
    /// request. Never start the engine, install a loss anchor or submit orders.
    pub fn inspect_agent_file(path: &Path) -> Result<AccountCheck, String> {
        let client = Self::from_settings(|key| match key {
            "HL_MAX_DAILY_LOSS_PCT" => std::env::var(key).ok(),
            _ => None,
        });
        client.validate_network()?;
        let agent = credentials::read_agent(path)?.agent_address().to_owned();
        client.inspect_agent(&agent)
    }

    pub(super) fn inspect_agent(&self, agent: &str) -> Result<AccountCheck, String> {
        let (owner, delegation) = self.identify_agent(agent)?;
        let now = now_epoch_seconds();
        let snap = self.read_unified(&owner, now)?;
        let orders = self.open_order_count(&owner)?;
        snap.validate_age(now_epoch_seconds())?;
        Ok(AccountCheck {
            read_only: true,
            mainnet: self.is_mainnet,
            account_mode: "unifiedAccount",
            account: mask_eth_address(&owner),
            agent: mask_eth_address(agent),
            agent_valid_until: format_utc_iso(delegation.valid_until_ms as f64 / 1_000.0),
            other_active_named_agents: delegation.others,
            total_usdc: snap.account_value_usd,
            available_usdc: snap.withdrawable_usd,
            open_perp_positions: snap.positions.len(),
            open_perp_orders: orders,
            fresh_ledger_base_usd: snap.starting_capital(orders).ok(),
            daily_loss_limit_pct: self.max_daily_loss_pct,
            trigger_if_first_observation_usd: (snap.account_value_usd > 0.0).then(|| {
                self.daily_loss(snap.account_value_usd, snap.account_value_usd)
                    .trigger
            }),
            observed_utc: format_utc_iso(now),
        })
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn account() -> HlClearinghouseSnapshot {
        HlClearinghouseSnapshot::parse(
            &json!({
                "marginSummary":{"accountValue":"0","totalMarginUsed":"0"},
                "withdrawable":"0","assetPositions":[]
            }),
            100.0,
        )
        .unwrap()
    }

    fn balances() -> Value {
        json!({
            "balances":[{"token":150,"coin":"HYPE","total":"99","hold":"2"},
                        {"token":0,"coin":"USDC","total":"1200.309","hold":"200.10"}],
            "tokenToAvailableAfterMaintenance":[[150,"97"],[0,"1100"]]
        })
    }

    #[test]
    fn unified_usdc_applies_both_ceilings_without_double_counting_holds() {
        let mut snap = account();
        let mut spot = balances();
        snap.apply_unified_usdc(&spot).unwrap();
        assert_eq!(snap.account_value_usd, 1200.309);
        assert!((snap.withdrawable_usd - 1000.209).abs() < 1e-9);
        assert_eq!(snap.starting_capital(0).unwrap(), 1000.20);
        assert!(snap.starting_capital(1).is_err());
        spot["tokenToAvailableAfterMaintenance"][1][1] = json!("800.991");
        snap.apply_unified_usdc(&spot).unwrap();
        assert_eq!(snap.withdrawable_usd, 800.991);
        assert_eq!(snap.starting_capital(0).unwrap(), 800.99);
        spot["tokenToAvailableAfterMaintenance"][1][1] = json!("0");
        snap.apply_unified_usdc(&spot).unwrap();
        assert_eq!(snap.withdrawable_usd, 0.0);
        assert!(snap.starting_capital(0).is_err());
        assert_eq!(snap.account_value_usd, 1200.309);
    }

    #[test]
    fn malformed_or_ambiguous_unified_balances_never_become_zero_equity() {
        for (pointer, value) in [
            ("/balances", json!([])),
            ("/balances/1/coin", json!("USDT")),
            ("/balances/1/token", json!(2)),
            ("/balances/0/token", json!(0)),
            ("/balances/1/total", json!("NaN")),
            ("/balances/1/total", json!(null)),
            ("/balances/1/hold", json!(-1)),
            ("/balances/1/hold", json!("1300")),
            ("/tokenToAvailableAfterMaintenance", json!([])),
            ("/tokenToAvailableAfterMaintenance", json!([[0, 0], [0, 0]])),
            ("/tokenToAvailableAfterMaintenance/1", json!([0])),
            ("/tokenToAvailableAfterMaintenance/1/1", json!("inf")),
            ("/tokenToAvailableAfterMaintenance/1/1", json!(-1)),
        ] {
            let mut spot = balances();
            *spot.pointer_mut(pointer).unwrap() = value;
            let mut snap = account();
            snap.account_value_usd = 987.0;
            assert!(snap.apply_unified_usdc(&spot).is_err(), "{pointer}");
            assert_eq!(snap.account_value_usd, 987.0);
        }
    }

    #[test]
    fn account_check_requires_matching_unexpired_agent_and_valid_parent() {
        let addr = format!("0x{}", "ab".repeat(20));
        let role = json!({"role":"agent","data":{"user":addr}});
        assert_eq!(parent(&role).unwrap(), addr);
        assert!(parent(&json!({"role":"user","data":{"user":addr}})).is_err());
        assert!(parent(&json!({"role":"agent","data":{"user":"invalid"}})).is_err());
        let valid = json!({"address":addr.to_uppercase(),"validUntil":100_001});
        let other = json!({"address":format!("0x{}", "cd".repeat(20)),"validUntil":200_000});
        assert_eq!(
            approval(&json!([other, valid]), &addr, 100.0)
                .unwrap()
                .others,
            1
        );
        assert!(approval(&json!([other]), &addr, 100.0).is_err());
        assert!(approval(&json!([valid, valid]), &addr, 100.0).is_err());
        assert!(approval(&json!([valid]), &addr, 100.001).is_err());
    }

    #[test]
    fn file_signers_cannot_implicitly_arm_paper_or_override_another_key() {
        for (mode, account_mode, raw_key) in [
            ("PAPER", "UNIFIED", None),
            ("LIVE", "STANDARD", None),
            (
                "LIVE",
                "UNIFIED",
                Some(super::super::tests::SDK_TEST_PRIV_KEY),
            ),
        ] {
            let exec = HlLiveExecutor::from_settings(|name| match name {
                "EXECUTION_MODE" => Some(mode.into()),
                "HL_ACCOUNT_MODE" => Some(account_mode.into()),
                "HL_ACCOUNT_ADDRESS" => Some(format!("0x{}", "ab".repeat(20))),
                "HL_AGENT_FILE" => Some("/unavailable/agent".into()),
                "HL_AGENT_PRIVATE_KEY" => raw_key.map(str::to_owned),
                _ => None,
            });
            assert!(!exec.wallet_configured());
            assert!(exec.signer.is_none());
            assert!(exec
                .config_blocker
                .as_deref()
                .unwrap()
                .contains("HL_AGENT_FILE"));
            assert_eq!(exec.permits_paper_entries(), mode == "PAPER");
        }
    }

    #[test]
    fn standard_and_unified_modes_do_not_share_account_guard_identity() {
        let mut exec = HlLiveExecutor::paper_for_test();
        exec.account_address = Some(format!("0x{}", "ab".repeat(20)));
        let standard = exec.account_tag();
        exec.unified = true;
        assert_ne!(exec.account_tag(), standard);
        for mode in ["PORTFOLIO", "UINIFIED"] {
            let invalid = HlLiveExecutor::from_settings(|key| match key {
                "EXECUTION_MODE" => Some("LIVE".into()),
                "HL_ACCOUNT_MODE" => Some(mode.into()),
                _ => None,
            });
            assert!(invalid.is_live_requested_but_blocked());
        }
    }
}
