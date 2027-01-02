//! Hyperliquid L1 execution, protection orders and account reconciliation.
//!
//! Only the delegated agent signs exchange requests. The executor has no withdrawal path.
//! Named MsgPack field order is part of the EIP-712 signing contract.
//! Manual and daily-loss halts share a latch persisted by the daemon. Both attempt to cancel
//! orders and flatten the configured account, including positions opened elsewhere.

use k256::ecdsa::SigningKey;
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use sha3::{Digest, Keccak256};
use std::collections::HashMap;
use std::io::Read;
use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};
use std::sync::{Mutex, RwLock};
use std::time::{Duration, SystemTime, UNIX_EPOCH};

use crate::schema::HlLiveExecutionTelemetry;
use zeroize::Zeroizing;

mod account;
mod credentials;
mod emergency;
mod entry;
mod exit;
pub(crate) use exit::CloseRequest;
mod readiness;
pub(crate) use readiness::EntryBudget;
mod response;
mod risk;
#[cfg(test)]
pub(crate) mod simulation;
pub use account::AccountCheck;
use response::{order_status, resting_order, OrderStatus};

pub const HL_MAINNET_API_BASE: &str = "https://api.hyperliquid.xyz";
pub const HL_TESTNET_API_BASE: &str = "https://api.hyperliquid-testnet.xyz";
pub const HL_DEFAULT_MAX_DAILY_LOSS_PCT: f64 = 2.0;

#[inline]
pub fn keccak256(data: &[u8]) -> [u8; 32] {
    let mut hasher = Keccak256::new();
    hasher.update(data);
    let out = hasher.finalize();
    let mut arr = [0_u8; 32];
    arr.copy_from_slice(&out);
    arr
}

/// Parse a `0x`-prefixed or raw 40-char hex Ethereum address into 20 bytes.
pub fn parse_eth_address(addr: &str) -> Result<[u8; 20], String> {
    let s = addr.trim();
    let hex_part = s
        .strip_prefix("0x")
        .or_else(|| s.strip_prefix("0X"))
        .unwrap_or(s);
    if hex_part.len() != 40 {
        return Err(format!(
            "invalid Ethereum address length: expected 40 hex chars, got {}",
            hex_part.len()
        ));
    }
    let bytes = hex::decode(hex_part).map_err(|e| format!("invalid Ethereum address hex: {e}"))?;
    let mut out = [0_u8; 20];
    out.copy_from_slice(&bytes);
    Ok(out)
}

/// Mask an Ethereum address (`0x1234...abcd`) for safe dashboard telemetry.
pub fn mask_eth_address(addr: &str) -> String {
    let s = addr.trim();
    let hex_part = s
        .strip_prefix("0x")
        .or_else(|| s.strip_prefix("0X"))
        .unwrap_or(s);
    if hex_part.len() == 40 {
        format!(
            "0x{}...{}",
            hex_part[..4].to_lowercase(),
            hex_part[36..].to_lowercase()
        )
    } else {
        "unconfigured".to_string()
    }
}

/// Convert a floating-point price or size into Hyperliquid's canonical wire string (`<= 8` decimals,
/// normalized without trailing zeros, `"-0" -> "0"`), matching `hyperliquid-python-sdk` `float_to_wire`.
pub fn float_to_wire(x: f64) -> Result<String, String> {
    if !x.is_finite() {
        return Err("non-finite float in float_to_wire".into());
    }
    let rounded_str = format!("{x:.8}");
    let parsed: f64 = rounded_str
        .parse()
        .map_err(|e| format!("float_to_wire parse error: {e}"))?;
    if (parsed - x).abs() >= 1e-12 {
        return Err(format!("float_to_wire rounding exceeds tolerance for {x}"));
    }
    let mut s = rounded_str;
    if s.contains('.') {
        while s.ends_with('0') {
            s.pop();
        }
        if s.ends_with('.') {
            s.pop();
        }
    }
    if s == "-0" || s.is_empty() {
        s = "0".to_string();
    }
    Ok(s)
}

/// Round to `decimals` decimal places.
#[inline]
pub fn round_to_decimals(value: f64, decimals: u32) -> f64 {
    let factor = 10_f64.powi(decimals as i32);
    (value * factor).round() / factor
}

/// Hyperliquid perpetual price tick quantization: at most `5` significant figures AND at most
/// `6 - sz_decimals` decimal places (integer prices are always allowed regardless of >5 sig figs,
/// e.g. `BTC = $105,432`).
pub fn quantize_hl_perp_px(value: f64, sz_decimals: u32) -> f64 {
    if !value.is_finite() || value <= 0.0 {
        return 0.0;
    }
    let max_decimals = 6_u32.saturating_sub(sz_decimals);
    if value >= 100_000.0 {
        return value.round();
    }
    let abs_val = value.abs();
    let magnitude = abs_val.log10().floor() as i32;
    let scale = 10_f64.powi(5 - magnitude - 1);
    let sig_rounded = (abs_val * scale).round() / scale;
    round_to_decimals(sig_rounded.copysign(value), max_decimals)
}

/// Quantize a perp order size down/nearest to `sz_decimals` lot precision.
pub fn quantize_hl_perp_sz(sz: f64, sz_decimals: u32) -> f64 {
    if !sz.is_finite() || sz <= 0.0 {
        return 0.0;
    }
    let factor = 10_f64.powi(sz_decimals as i32);
    ((sz + 1e-12) * factor).floor() / factor
}

/// Format a 32-byte big-endian scalar as `"0x..."` minimal hex (matching `alloy::primitives::U256`
/// and Python `eth_utils.to_hex(int)` JSON representation).
fn scalar_32_to_hex_quantity(bytes: &[u8; 32]) -> String {
    let first_nz = bytes.iter().position(|&b| b != 0).unwrap_or(31);
    let hex_full = hex::encode(&bytes[first_nz..]);
    let trimmed = hex_full.trim_start_matches('0');
    if trimmed.is_empty() {
        "0x0".to_string()
    } else {
        format!("0x{trimmed}")
    }
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
pub struct HlSignatureWire {
    pub r: String,
    pub s: String,
    pub v: u64,
}

impl HlSignatureWire {
    /// Full 65-byte `0x` + 64-char `r` + 64-char `s` + 2-char `v` hex representation
    /// (matches `alloy::primitives::Signature::to_string()` in `hyperliquid-rust-sdk` tests).
    pub fn to_65byte_hex(&self, r_raw: &[u8; 32], s_raw: &[u8; 32]) -> String {
        format!(
            "0x{}{}{:02x}",
            hex::encode(r_raw),
            hex::encode(s_raw),
            self.v
        )
    }
}

#[derive(Clone, Debug, Serialize, Deserialize)]
pub struct HlLimitWire {
    pub tif: String,
}

#[derive(Clone, Debug, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct HlTriggerWire {
    pub is_market: bool,
    pub trigger_px: String,
    pub tpsl: String,
}

#[derive(Clone, Debug, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub enum HlOrderTypeWire {
    Limit(HlLimitWire),
    Trigger(HlTriggerWire),
}

#[derive(Clone, Debug, Serialize, Deserialize)]
pub struct HlOrderWire {
    #[serde(rename = "a")]
    pub asset: u32,
    #[serde(rename = "b")]
    pub is_buy: bool,
    #[serde(rename = "p")]
    pub limit_px: String,
    #[serde(rename = "s")]
    pub sz: String,
    #[serde(rename = "r")]
    pub reduce_only: bool,
    #[serde(rename = "t")]
    pub order_type: HlOrderTypeWire,
    #[serde(rename = "c", skip_serializing_if = "Option::is_none")]
    pub cloid: Option<String>,
}

#[derive(Clone, Debug, Serialize, Deserialize)]
pub struct HlBuilderInfo {
    #[serde(rename = "b")]
    pub builder: String,
    #[serde(rename = "f")]
    pub fee: u64,
}

#[derive(Clone, Debug, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct HlBulkOrder {
    pub orders: Vec<HlOrderWire>,
    pub grouping: String,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub builder: Option<HlBuilderInfo>,
}

#[derive(Clone, Debug, Serialize, Deserialize)]
pub struct HlCancelWire {
    #[serde(rename = "a")]
    pub asset: u32,
    #[serde(rename = "o")]
    pub oid: u64,
}

#[derive(Clone, Debug, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct HlBulkCancel {
    pub cancels: Vec<HlCancelWire>,
}

#[derive(Clone, Debug, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct HlCancelCloidWire {
    pub asset: u32,
    pub cloid: String,
}

#[derive(Clone, Debug, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct HlBulkCancelCloid {
    pub cancels: Vec<HlCancelCloidWire>,
}

#[derive(Clone, Debug, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct HlModifyWire {
    pub oid: u64,
    pub order: HlOrderWire,
}

#[derive(Clone, Debug, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct HlBulkModify {
    pub modifies: Vec<HlModifyWire>,
}

#[derive(Clone, Debug, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct HlUpdateLeverage {
    pub asset: u32,
    pub is_cross: bool,
    pub leverage: u32,
}

#[derive(Clone, Debug, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct HlUpdateIsolatedMargin {
    pub asset: u32,
    pub is_buy: bool,
    pub ntli: i64,
}

#[derive(Clone, Debug, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct HlScheduleCancel {
    #[serde(skip_serializing_if = "Option::is_none")]
    pub time: Option<u64>,
}

#[derive(Clone, Debug, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct HlClaimRewards {}

#[derive(Clone, Debug, Serialize, Deserialize)]
#[serde(tag = "type", rename_all = "camelCase")]
pub enum HlL1Action {
    Order(HlBulkOrder),
    Cancel(HlBulkCancel),
    CancelByCloid(HlBulkCancelCloid),
    BatchModify(HlBulkModify),
    UpdateLeverage(HlUpdateLeverage),
    UpdateIsolatedMargin(HlUpdateIsolatedMargin),
    ScheduleCancel(HlScheduleCancel),
    ClaimRewards(HlClaimRewards),
}

impl HlL1Action {
    /// Compute Hyperliquid L1 `connectionId` (`keccak256(msgpack(action) || nonce_be8 || vault_tag)`).
    pub fn action_hash(
        &self,
        nonce_ms: u64,
        vault_address: Option<[u8; 20]>,
        expires_after_ms: Option<u64>,
    ) -> Result<[u8; 32], String> {
        let mut bytes =
            rmp_serde::to_vec_named(self).map_err(|e| format!("msgpack encode error: {e}"))?;
        bytes.extend_from_slice(&nonce_ms.to_be_bytes());
        match vault_address {
            None => bytes.push(0x00),
            Some(addr) => {
                bytes.push(0x01);
                bytes.extend_from_slice(&addr);
            }
        }
        if let Some(exp) = expires_after_ms {
            bytes.push(0x00);
            bytes.extend_from_slice(&exp.to_be_bytes());
        }
        Ok(keccak256(&bytes))
    }
}

/// Compute the EIP-712 `Exchange` (`Agent { string source, bytes32 connectionId }`, `chainId = 1337`,
/// `verifyingContract = 0x0`) signing digest.
pub fn compute_hl_l1_eip712_digest(connection_id: &[u8; 32], is_mainnet: bool) -> [u8; 32] {
    let domain_typehash = keccak256(
        b"EIP712Domain(string name,string version,uint256 chainId,address verifyingContract)",
    );
    let name_hash = keccak256(b"Exchange");
    let version_hash = keccak256(b"1");
    let mut chain_id_u256 = [0_u8; 32];
    chain_id_u256[24..32].copy_from_slice(&1337_u64.to_be_bytes());
    let verifying_contract = [0_u8; 32];

    let mut dom_buf = Vec::with_capacity(160);
    dom_buf.extend_from_slice(&domain_typehash);
    dom_buf.extend_from_slice(&name_hash);
    dom_buf.extend_from_slice(&version_hash);
    dom_buf.extend_from_slice(&chain_id_u256);
    dom_buf.extend_from_slice(&verifying_contract);
    let domain_separator = keccak256(&dom_buf);

    let agent_typehash = keccak256(b"Agent(string source,bytes32 connectionId)");
    let source_hash = keccak256(if is_mainnet { b"a" } else { b"b" });
    let mut struct_buf = Vec::with_capacity(96);
    struct_buf.extend_from_slice(&agent_typehash);
    struct_buf.extend_from_slice(&source_hash);
    struct_buf.extend_from_slice(connection_id);
    let struct_hash = keccak256(&struct_buf);

    let mut msg = Vec::with_capacity(66);
    msg.push(0x19);
    msg.push(0x01);
    msg.extend_from_slice(&domain_separator);
    msg.extend_from_slice(&struct_hash);
    keccak256(&msg)
}

#[derive(Clone)]
pub struct HlAgentSigner {
    signing_key: SigningKey,
    agent_address_hex: String,
}

impl HlAgentSigner {
    pub fn from_hex_key(priv_hex: &str) -> Result<Self, String> {
        let s = priv_hex.trim();
        let hex_part = s
            .strip_prefix("0x")
            .or_else(|| s.strip_prefix("0X"))
            .unwrap_or(s);
        if hex_part.len() != 64 {
            return Err(format!(
                "invalid Agent private key length: expected 64 hex chars, got {}",
                hex_part.len()
            ));
        }
        let mut raw = Zeroizing::new([0u8; 32]);
        hex::decode_to_slice(hex_part, &mut *raw)
            .map_err(|_| "invalid Agent private key hex".to_string())?;
        let signing_key = SigningKey::from_slice(&*raw)
            .map_err(|e| format!("invalid secp256k1 private key: {e}"))?;
        let verify_key = signing_key.verifying_key();
        let encoded_pt = verify_key.to_encoded_point(false);
        let pub_bytes = encoded_pt.as_bytes();
        let hash = keccak256(&pub_bytes[1..]);
        let agent_address_hex = format!("0x{}", hex::encode(&hash[12..32]));
        Ok(Self {
            signing_key,
            agent_address_hex,
        })
    }

    pub fn agent_address(&self) -> &str {
        &self.agent_address_hex
    }

    pub fn sign_l1_connection_id(
        &self,
        connection_id: &[u8; 32],
        is_mainnet: bool,
    ) -> Result<(HlSignatureWire, [u8; 32], [u8; 32]), String> {
        let digest = compute_hl_l1_eip712_digest(connection_id, is_mainnet);
        let (sig, recid) = self
            .signing_key
            .sign_prehash_recoverable(&digest)
            .map_err(|e| format!("secp256k1 sign error: {e}"))?;
        let bytes = sig.to_bytes();
        let mut r = [0_u8; 32];
        let mut s = [0_u8; 32];
        r.copy_from_slice(&bytes[0..32]);
        s.copy_from_slice(&bytes[32..64]);
        let v = 27 + (recid.to_byte() as u64);
        Ok((
            HlSignatureWire {
                r: scalar_32_to_hex_quantity(&r),
                s: scalar_32_to_hex_quantity(&s),
                v,
            },
            r,
            s,
        ))
    }

    pub fn sign_l1_action(
        &self,
        action: &HlL1Action,
        nonce_ms: u64,
        vault_address: Option<[u8; 20]>,
        expires_after_ms: Option<u64>,
        is_mainnet: bool,
    ) -> Result<(HlSignatureWire, [u8; 32], [u8; 32]), String> {
        let cid = action.action_hash(nonce_ms, vault_address, expires_after_ms)?;
        self.sign_l1_connection_id(&cid, is_mainnet)
    }
}

#[derive(Clone, Debug)]
pub struct HlAssetMeta {
    pub asset_index: u32,
    pub sz_decimals: u32,
    pub max_leverage: u32,
}

#[derive(Clone, Debug)]
pub struct HlRemotePosition {
    pub coin: String,
    pub szi: f64,
    pub entry_px: f64,
    pub position_value_usd: f64,
    pub unrealized_pnl_usd: f64,
    pub margin_used_usd: f64,
}

#[derive(Clone, Debug)]
pub struct HlClearinghouseSnapshot {
    pub observed_at_epoch: f64,
    pub account_value_usd: f64,
    pub total_margin_used_usd: f64,
    pub withdrawable_usd: f64,
    pub positions: HashMap<String, HlRemotePosition>,
}

#[derive(Clone, Debug)]
pub struct HlLiveEntryExecution {
    pub filled_sz: f64,
    pub avg_px: f64,
    pub entry_oid: Option<u64>,
    pub sl_oid: Option<u64>,
    pub tp_oid: Option<u64>,
}

#[derive(Clone, Debug)]
pub struct HlLiveExitExecution {
    pub filled_sz: f64,
    pub avg_px: Option<f64>,
    pub already_flat_on_exchange: bool,
    pub ioc: Option<crate::schema::HlIocReport>,
}

pub struct HlLiveExecutor {
    requested_mode: String,
    api_base_url: String,
    is_mainnet: bool,
    account_address: Option<String>,
    vault_address: Option<[u8; 20]>,
    vault_address_hex: Option<String>,
    signer: Option<HlAgentSigner>,
    /// Named file signers are checked against the funded parent at startup.
    agent_valid_until_ms: Option<u64>,
    unified: bool,
    depth_reference_usd: Option<f64>,
    max_daily_loss_pct: f64,
    config_blocker: Option<String>,
    kill_switch_active: AtomicBool,
    kill_switch_reason: RwLock<Option<String>>,
    guard_path: Option<std::path::PathBuf>,
    guard_account: Option<String>,
    guard_io: Mutex<()>,
    entry_hold: RwLock<Option<String>>,
    opening_order: Mutex<()>,
    last_nonce_ms: AtomicU64,
    asset_map: RwLock<HashMap<String, HlAssetMeta>>,
    snapshot_generation: AtomicU64,
    last_snapshot: RwLock<Option<HlClearinghouseSnapshot>>,
    day_anchor: Mutex<Option<(i64, f64)>>,
    fill_checks: Mutex<HashMap<String, f64>>,
    http: ureq::Agent,
}

impl HlLiveExecutor {
    #[cfg(test)]
    pub(crate) fn paper_for_test() -> Self {
        Self::from_settings(|_| None)
    }

    pub fn from_env() -> Self {
        Self::from_settings(|name| std::env::var(name).ok())
    }

    fn from_settings(get: impl Fn(&str) -> Option<String>) -> Self {
        let requested_mode = get("EXECUTION_MODE")
            .unwrap_or_else(|| "PAPER".to_string())
            .trim()
            .to_uppercase();
        let network = crate::hl_network::configured();
        let api_base_url = network.base.clone();
        let is_mainnet = network.mainnet;
        let max_daily_loss_pct = get("HL_MAX_DAILY_LOSS_PCT")
            .and_then(|s| s.parse::<f64>().ok())
            .filter(|v| v.is_finite() && *v >= 0.25 && *v <= 20.0)
            .unwrap_or(HL_DEFAULT_MAX_DAILY_LOSS_PCT);

        let nonempty = |name: &str| {
            get(name)
                .map(|s| s.trim().to_string())
                .filter(|s| !s.is_empty())
        };
        let raw_acct = nonempty("HL_ACCOUNT_ADDRESS");
        let raw_key = get("HL_AGENT_PRIVATE_KEY")
            .map(Zeroizing::new)
            .filter(|s| !s.trim().is_empty());
        let agent_file = nonempty("HL_AGENT_FILE");
        let raw_vault = nonempty("HL_VAULT_ADDRESS");

        let mut blocker = (!matches!(requested_mode.as_str(), "PAPER" | "LIVE"))
            .then(|| "EXECUTION_MODE must be PAPER or LIVE".to_string());
        let depth_reference_usd = get("HL_LIVE_DEPTH_REFERENCE_USD")
            .filter(|_| requested_mode == "LIVE")
            .and_then(|s| {
                let value =
                    s.trim().parse::<f64>().ok().filter(|n| {
                        n.is_finite() && *n >= crate::hl_perp::HL_CANARY_MIN_CAPITAL_USD
                    });
                if value.is_none() {
                    blocker = Some("Invalid HL_LIVE_DEPTH_REFERENCE_USD.".into());
                }
                value
            });
        let unified = match nonempty("HL_ACCOUNT_MODE")
            .map(|s| s.to_ascii_uppercase())
            .as_deref()
        {
            None | Some("STANDARD") => false,
            Some("UNIFIED") if raw_vault.is_none() => true,
            Some("UNIFIED") => {
                blocker = Some("Unified account support requires a direct account.".into());
                false
            }
            Some(_) => {
                blocker = Some("HL_ACCOUNT_MODE must be STANDARD or UNIFIED.".into());
                false
            }
        };
        if network.socket_mismatch() {
            blocker = Some("HL_WS_URL and HL_API_BASE_URL select different networks".into());
        }
        let account_address = match raw_acct {
            Some(a) => match parse_eth_address(&a) {
                Ok(bytes) => Some(format!("0x{}", hex::encode(bytes))),
                Err(e) => {
                    blocker = Some(format!("Invalid HL_ACCOUNT_ADDRESS: {e}"));
                    None
                }
            },
            None => None,
        };
        let (vault_address, vault_address_hex) = match raw_vault {
            Some(v) => match parse_eth_address(&v) {
                Ok(bytes) => (Some(bytes), Some(format!("0x{}", hex::encode(bytes)))),
                Err(e) => {
                    if blocker.is_none() {
                        blocker = Some(format!("Invalid HL_VAULT_ADDRESS: {e}"));
                    }
                    (None, None)
                }
            },
            None => (None, None),
        };
        let signer = match raw_key {
            Some(_) if agent_file.is_some() => {
                blocker = Some("Configure either HL_AGENT_FILE or HL_AGENT_PRIVATE_KEY.".into());
                None
            }
            Some(k) => match HlAgentSigner::from_hex_key(&k) {
                Ok(sg) => Some(sg),
                Err(e) => {
                    if blocker.is_none() {
                        blocker = Some(format!("Invalid HL_AGENT_PRIVATE_KEY: {e}"));
                    }
                    None
                }
            },
            None => None,
        };

        if blocker.is_none()
            && (account_address.is_none() || (signer.is_none() && agent_file.is_none()))
        {
            blocker = Some(
                "Awaiting funded Hyperliquid HL_ACCOUNT_ADDRESS and a delegated agent.".into(),
            );
        }

        if signer
            .as_ref()
            .zip(account_address.as_deref())
            .is_some_and(|(agent, account)| agent.agent_address().eq_ignore_ascii_case(account))
        {
            blocker = Some("Configure a separate delegated agent for the trading account".into());
        }

        let http = ureq::AgentBuilder::new()
            .timeout_connect(Duration::from_secs(4))
            .timeout_read(Duration::from_secs(8))
            .timeout_write(Duration::from_secs(4))
            .build();

        let mut executor = Self {
            requested_mode,
            api_base_url,
            is_mainnet,
            account_address,
            vault_address,
            vault_address_hex,
            signer,
            agent_valid_until_ms: None,
            unified,
            depth_reference_usd,
            max_daily_loss_pct,
            config_blocker: blocker,
            kill_switch_active: AtomicBool::new(false),
            kill_switch_reason: RwLock::new(None),
            guard_path: None,
            guard_account: None,
            guard_io: Mutex::new(()),
            entry_hold: RwLock::new(None),
            opening_order: Mutex::new(()),
            last_nonce_ms: AtomicU64::new(0),
            asset_map: RwLock::new(HashMap::new()),
            snapshot_generation: AtomicU64::new(0),
            last_snapshot: RwLock::new(None),
            day_anchor: Mutex::new(None),
            fill_checks: Mutex::new(HashMap::new()),
            http,
        };
        if let Some(path) = agent_file.filter(|_| executor.config_blocker.is_none()) {
            if let Err(reason) = executor.load_named_agent(path.as_ref()) {
                executor.config_blocker = Some(reason);
            }
        }
        executor
    }

    #[inline]
    pub fn wallet_configured(&self) -> bool {
        self.account_address.is_some() && self.signer.is_some() && self.config_blocker.is_none()
    }

    #[inline]
    pub fn is_live_active(&self) -> bool {
        self.requested_mode == "LIVE" && self.wallet_configured()
    }

    #[inline]
    pub fn is_live_requested_but_blocked(&self) -> bool {
        self.requested_mode == "LIVE" && !self.wallet_configured()
    }

    #[inline]
    pub fn kill_switch_active(&self) -> bool {
        self.kill_switch_active.load(Ordering::Acquire)
    }

    pub fn next_nonce_ms(&self) -> u64 {
        let now_ms = SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .map(|d| d.as_millis() as u64)
            .unwrap_or(1_800_000_000_000);
        let mut cur = self.last_nonce_ms.load(Ordering::Acquire);
        loop {
            let next = now_ms.max(cur + 1);
            match self.last_nonce_ms.compare_exchange_weak(
                cur,
                next,
                Ordering::AcqRel,
                Ordering::Acquire,
            ) {
                Ok(_) => return next,
                Err(actual) => cur = actual,
            }
        }
    }

    pub fn build_telemetry(&self) -> HlLiveExecutionTelemetry {
        let snap = self.last_snapshot.read().ok().and_then(|g| g.clone());
        let loss = snap.as_ref().and_then(|s| self.observed_daily_loss(s));
        let ks_active = self.kill_switch_active();
        let ks_reason = self.kill_switch_reason.read().ok().and_then(|g| g.clone());
        let active_mode = if self.is_live_active() {
            "LIVE".to_string()
        } else {
            "PAPER".to_string()
        };
        let blocker = if ks_active {
            ks_reason.clone()
        } else {
            self.config_blocker.clone()
        };
        HlLiveExecutionTelemetry {
            depth_reference_usd: self.depth_reference_usd,
            depth_share_pct: None,
            recent_entry_attempts: Vec::new(),
            requested_mode: self.requested_mode.clone(),
            active_mode,
            ledger_capital_usd: None,
            entries_blocked: Some(ks_active || self.is_live_requested_but_blocked()),
            mainnet: self.is_mainnet,
            api_base_url: self.api_base_url.clone(),
            wallet_configured: self.wallet_configured(),
            account_address_masked: self.account_address.as_deref().map(mask_eth_address),
            account_mode: Some(if self.unified { "UNIFIED" } else { "STANDARD" }.into()),
            agent_address: self.signer.as_ref().map(|s| s.agent_address().to_string()),
            kill_switch_active: ks_active,
            kill_switch_reason: ks_reason,
            max_daily_loss_pct: self.max_daily_loss_pct,
            daily_loss_pct: loss.map(|d| d.percent),
            daily_loss_reference_usd: loss.map(|d| d.reference),
            daily_loss_trigger_usd: loss.map(|d| d.trigger),
            last_clearinghouse_sync_epoch: snap.as_ref().map(|s| s.observed_at_epoch),
            exchange_account_value_usd: snap.as_ref().map(|s| s.account_value_usd),
            exchange_withdrawable_usd: snap.as_ref().map(|s| s.withdrawable_usd),
            exchange_open_positions: snap.as_ref().map(|s| s.positions.len()),
            blocker_reason: blocker,
        }
    }

    fn post_info(&self, payload: &Value) -> Result<Value, String> {
        let url = format!("{}/info", self.api_base_url);
        let resp = self
            .http
            .post(&url)
            .set("Content-Type", "application/json")
            .send_string(&payload.to_string())
            .map_err(|e| format!("POST /info failed: {e}"))?;
        let mut buf = Vec::new();
        resp.into_reader()
            .take(4 * 1024 * 1024)
            .read_to_end(&mut buf)
            .map_err(|e| format!("read /info failed: {e}"))?;
        serde_json::from_slice(&buf).map_err(|e| format!("parse /info JSON failed: {e}"))
    }

    fn post_exchange(&self, action: &HlL1Action) -> Result<Value, String> {
        let signer = self
            .signer
            .as_ref()
            .ok_or_else(|| "Agent Wallet signer not configured".to_string())?;
        let nonce = self.next_nonce_ms();
        let (sig, _, _) =
            signer.sign_l1_action(action, nonce, self.vault_address, None, self.is_mainnet)?;
        let action_val =
            serde_json::to_value(action).map_err(|e| format!("action JSON error: {e}"))?;
        let body = json!({
            "action": action_val,
            "nonce": nonce,
            "signature": sig,
            "vaultAddress": self.vault_address_hex,
        });
        let url = format!("{}/exchange", self.api_base_url);
        let resp = self
            .http
            .post(&url)
            .set("Content-Type", "application/json")
            .send_string(&body.to_string())
            .map_err(|e| format!("POST /exchange failed: {e}"))?;
        let mut buf = Vec::new();
        resp.into_reader()
            .take(2 * 1024 * 1024)
            .read_to_end(&mut buf)
            .map_err(|e| format!("read /exchange failed: {e}"))?;
        let parsed: Value = serde_json::from_slice(&buf)
            .map_err(|e| format!("parse /exchange JSON failed: {e}"))?;
        if parsed.get("status").and_then(Value::as_str) != Some("ok") {
            return Err(format!("Hyperliquid /exchange rejected action: {parsed}"));
        }
        Ok(parsed)
    }

    pub fn refresh_asset_universe(&self) -> Result<usize, String> {
        let meta = self.post_info(&json!({ "type": "meta" }))?;
        let map = response::asset_map(&meta)?;
        let cnt = map.len();
        *self
            .asset_map
            .write()
            .map_err(|_| "asset_map lock poisoned")? = map;
        Ok(cnt)
    }

    fn get_asset_meta(&self, coin: &str) -> Result<HlAssetMeta, String> {
        if let Ok(guard) = self.asset_map.read() {
            if let Some(m) = guard.get(coin) {
                return Ok(m.clone());
            }
        }
        let _ = self.refresh_asset_universe()?;
        self.asset_map
            .read()
            .map_err(|_| "asset_map lock poisoned".to_string())?
            .get(coin)
            .cloned()
            .ok_or_else(|| format!("coin {coin} not found in Hyperliquid perp universe"))
    }

    /// Query real-time Hyperliquid `clearinghouseState` and check the daily-loss circuit breaker.
    pub fn sync_clearinghouse_state(
        &self,
        now_epoch: f64,
    ) -> Result<HlClearinghouseSnapshot, String> {
        let user = self
            .vault_address_hex
            .as_deref()
            .or(self.account_address.as_deref())
            .ok_or_else(|| "HL_ACCOUNT_ADDRESS not configured".to_string())?;
        let generation = self.snapshot_generation.load(Ordering::Acquire);
        let result = if self.unified {
            self.read_unified(user, now_epoch)
        } else {
            self.read_perps(user, now_epoch)
        };
        let snap = self.publish_account(generation, now_epoch, result)?;
        self.check_daily_loss(now_epoch, snap.account_value_usd);
        Ok(snap)
    }

    /// A multi-request balance read can straddle an IOC. Even if its response
    /// arrived last, it must never restore a pre-order budget or flat position.
    fn publish_account(
        &self,
        generation: u64,
        now: f64,
        result: Result<HlClearinghouseSnapshot, String>,
    ) -> Result<HlClearinghouseSnapshot, String> {
        let mut current = self
            .last_snapshot
            .write()
            .map_err(|_| "account lock poisoned")?;
        if generation != self.snapshot_generation.load(Ordering::Acquire)
            || current.as_ref().is_some_and(|s| s.observed_at_epoch > now)
        {
            return Err("superseded clearinghouse response".into());
        }
        *current = result.as_ref().ok().cloned();
        if result.is_err() {
            self.snapshot_generation.fetch_add(1, Ordering::Release);
        }
        result
    }

    fn invalidate_account(&self) {
        if let Ok(mut current) = self.last_snapshot.write() {
            self.snapshot_generation.fetch_add(1, Ordering::Release);
            *current = None;
        }
    }

    fn place_trigger_sl(
        &self,
        asset_index: u32,
        sz_decimals: u32,
        close_is_buy: bool,
        sz: f64,
        sl_px: f64,
    ) -> Result<Option<u64>, String> {
        let q_sl = quantize_hl_perp_px(sl_px, sz_decimals);
        let q_lim = quantize_hl_perp_px(
            if close_is_buy {
                q_sl * 1.03
            } else {
                q_sl * 0.97
            },
            sz_decimals,
        );
        let q_sz = quantize_hl_perp_sz(sz, sz_decimals);
        if q_sl <= 0.0 || q_sz <= 0.0 {
            return Ok(None);
        }
        let sl_wire = HlOrderWire {
            asset: asset_index,
            is_buy: close_is_buy,
            limit_px: float_to_wire(q_lim)?,
            sz: float_to_wire(q_sz)?,
            reduce_only: true,
            order_type: HlOrderTypeWire::Trigger(HlTriggerWire {
                is_market: true,
                trigger_px: float_to_wire(q_sl)?,
                tpsl: "sl".to_string(),
            }),
            cloid: None,
        };
        let resp = self.post_exchange(&HlL1Action::Order(HlBulkOrder {
            orders: vec![sl_wire],
            grouping: "na".to_string(),
            builder: None,
        }))?;
        resting_order(&resp).map(Some)
    }

    fn place_alo_maker_tp(
        &self,
        asset_index: u32,
        sz_decimals: u32,
        close_is_buy: bool,
        sz: f64,
        tp_px: f64,
    ) -> Result<Option<u64>, String> {
        let q_tp = quantize_hl_perp_px(tp_px, sz_decimals);
        let q_sz = quantize_hl_perp_sz(sz, sz_decimals);
        if q_tp <= 0.0 || q_sz <= 0.0 {
            return Ok(None);
        }
        let tp_wire = HlOrderWire {
            asset: asset_index,
            is_buy: close_is_buy,
            limit_px: float_to_wire(q_tp)?,
            sz: float_to_wire(q_sz)?,
            reduce_only: true,
            order_type: HlOrderTypeWire::Limit(HlLimitWire {
                tif: "Alo".to_string(),
            }),
            cloid: None,
        };
        let resp = self.post_exchange(&HlL1Action::Order(HlBulkOrder {
            orders: vec![tp_wire],
            grouping: "na".to_string(),
            builder: None,
        }))?;
        resting_order(&resp).map(Some)
    }

    /// Update exchange-native Trigger Stop-Loss whenever V10.15.0 shaves or ratchets `stop_loss_px_usd`
    /// by at least 1 Hyperliquid perp tick.
    pub fn ratchet_live_stop(
        &self,
        coin: &str,
        is_short_pos: bool,
        sz: f64,
        old_sl_px: f64,
        new_sl_px: f64,
        old_sl_oid: Option<u64>,
    ) -> Result<Option<u64>, String> {
        if !self.is_live_active() {
            return Err("Live execution disabled".into());
        }
        let oid = old_sl_oid.ok_or("cannot modify an unconfirmed stop")?;
        if self.kill_switch_active() {
            return Err("kill switch is active".into());
        }
        let meta = self.get_asset_meta(coin)?;
        let q_old = quantize_hl_perp_px(old_sl_px, meta.sz_decimals);
        let q_new = quantize_hl_perp_px(new_sl_px, meta.sz_decimals);
        if q_new <= 0.0 || quantize_hl_perp_sz(sz, meta.sz_decimals) <= 0.0 {
            return Err("invalid stop price or size".into());
        }
        if (q_new - q_old).abs() <= 1e-12 {
            return Ok(old_sl_oid);
        }
        let now = crate::util::now_epoch_seconds();
        let observed = self
            .last_snapshot
            .read()
            .map_err(|_| "account lock poisoned")?
            .as_ref()
            .filter(|snap| snap.validate_age(now).is_ok())
            .cloned();
        let snapshot = match observed {
            Some(current) => current,
            None => self.protection_snapshot(now)?,
        };
        if !snapshot
            .positions
            .get(coin)
            .is_some_and(|p| p.matches(is_short_pos, sz))
        {
            return Err("stop change requires a matching exchange position".into());
        }
        // Sync may trip the breaker and flatten the account. Serialize stop
        // changes with the halt, after any potentially recursive sync.
        let _orders = self
            .opening_order
            .lock()
            .map_err(|_| "order lock poisoned")?;
        if self.kill_switch_active() {
            return Err("kill switch is active".into());
        }
        let close_is_buy = is_short_pos;
        let q_lim = quantize_hl_perp_px(
            if close_is_buy {
                q_new * 1.03
            } else {
                q_new * 0.97
            },
            meta.sz_decimals,
        );
        let q_sz = quantize_hl_perp_sz(sz, meta.sz_decimals);
        let mod_wire = HlModifyWire {
            oid,
            order: HlOrderWire {
                asset: meta.asset_index,
                is_buy: close_is_buy,
                limit_px: float_to_wire(q_lim)?,
                sz: float_to_wire(q_sz)?,
                reduce_only: true,
                order_type: HlOrderTypeWire::Trigger(HlTriggerWire {
                    is_market: true,
                    trigger_px: float_to_wire(q_new)?,
                    tpsl: "sl".to_string(),
                }),
                cloid: None,
            },
        };
        // A rejected modification must not remove the last working stop.
        let resp = self.post_exchange(&HlL1Action::BatchModify(HlBulkModify {
            modifies: vec![mod_wire],
        }))?;
        resting_order(&resp).map(Some)
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn telemetry_only_reports_a_loss_from_matching_exchange_observations() {
        let executor = HlLiveExecutor::paper_for_test();
        let before = serde_json::to_value(executor.build_telemetry()).unwrap();
        assert!(before.get("daily_loss_pct").is_none());
        let previous: HlLiveExecutionTelemetry = serde_json::from_value(before).unwrap();
        assert_eq!(previous.daily_loss_pct, None);
        assert_eq!(previous.daily_loss_reference_usd, None);
        assert_eq!(previous.daily_loss_trigger_usd, None);

        let observed_loss = |epoch, value| {
            *executor.last_snapshot.write().unwrap() = Some(HlClearinghouseSnapshot {
                observed_at_epoch: epoch,
                account_value_usd: value,
                total_margin_used_usd: 0.0,
                withdrawable_usd: value,
                positions: HashMap::new(),
            });
            executor.build_telemetry().daily_loss_pct
        };
        assert_eq!(observed_loss(1.0, 80.0), None);
        executor.check_daily_loss(2.0, 50_000.0);
        assert_eq!(observed_loss(3.0, 50_200.0), Some(0.0));
        assert_eq!(observed_loss(4.0, 49_250.0), Some(1.5));
        let view = executor.build_telemetry();
        assert_eq!(view.daily_loss_reference_usd, Some(50_000.0));
        assert_eq!(view.daily_loss_trigger_usd, Some(49_000.0));
        assert_eq!(observed_loss(5.0, 0.0), None);
        assert_eq!(observed_loss(86_400.0, 47_000.0), None);
        assert_eq!(*executor.day_anchor.lock().unwrap(), Some((0, 50_000.0)));
        assert!(!executor.kill_switch_active());
    }

    #[test]
    fn daily_breaker_resets_anchor_at_midnight_and_latches_at_limit() {
        let executor = HlLiveExecutor::paper_for_test();
        executor.check_daily_loss(86_399.0, 110.0);
        executor.check_daily_loss(86_400.0, 100.0);
        executor.check_daily_loss(86_401.0, 98.01);
        assert!(!executor.kill_switch_active());
        executor.check_daily_loss(86_402.0, 98.0);
        assert!(executor.kill_switch_active());
        assert!(executor.day_anchor.try_lock().is_ok());
        executor.check_daily_loss(172_800.0, 120.0);
        assert!(executor.build_telemetry().kill_switch_active);
    }

    pub(super) const SDK_TEST_PRIV_KEY: &str =
        "e908f86dbb4d55ac876378565aafeabc187f6690f046459397b17d9b9a19688e";

    #[test]
    fn official_hyperliquid_rust_sdk_limit_order_eip712_msgpack_vectors_match_bit_exact() {
        let signer = HlAgentSigner::from_hex_key(SDK_TEST_PRIV_KEY).unwrap();
        let action = HlL1Action::Order(HlBulkOrder {
            orders: vec![HlOrderWire {
                asset: 1,
                is_buy: true,
                limit_px: "2000.0".to_string(),
                sz: "3.5".to_string(),
                reduce_only: false,
                order_type: HlOrderTypeWire::Limit(HlLimitWire {
                    tif: "Ioc".to_string(),
                }),
                cloid: None,
            }],
            grouping: "na".to_string(),
            builder: None,
        });

        let (sig_main, r_m, s_m) = signer
            .sign_l1_action(&action, 1_583_838, None, None, true)
            .unwrap();
        assert_eq!(
            sig_main.to_65byte_hex(&r_m, &s_m),
            "0x77957e58e70f43b6b68581f2dc42011fc384538a2e5b7bf42d5b936f19fbb67360721a8598727230f67080efee48c812a6a4442013fd3b0eed509171bef9f23f1c"
        );

        let (sig_test, r_t, s_t) = signer
            .sign_l1_action(&action, 1_583_838, None, None, false)
            .unwrap();
        assert_eq!(
            sig_test.to_65byte_hex(&r_t, &s_t),
            "0xcd0925372ff1ed499e54883e9a6205ecfadec748f80ec463fe2f84f1209648776377961965cb7b12414186b1ea291e95fd512722427efcbcfb3b0b2bcd4d79d01c"
        );
    }

    #[test]
    fn official_hyperliquid_rust_sdk_cloid_tpsl_cancel_and_rewards_vectors_match_bit_exact() {
        let signer = HlAgentSigner::from_hex_key(SDK_TEST_PRIV_KEY).unwrap();

        // 1. Limit order with cloid 1e60610f-0b3d-4205-97c8-8c1fed2ad5ee
        let action_cloid = HlL1Action::Order(HlBulkOrder {
            orders: vec![HlOrderWire {
                asset: 1,
                is_buy: true,
                limit_px: "2000.0".to_string(),
                sz: "3.5".to_string(),
                reduce_only: false,
                order_type: HlOrderTypeWire::Limit(HlLimitWire {
                    tif: "Ioc".to_string(),
                }),
                cloid: Some("0x1e60610f0b3d420597c88c1fed2ad5ee".to_string()),
            }],
            grouping: "na".to_string(),
            builder: None,
        });
        let (sig_c_m, rc_m, sc_m) = signer
            .sign_l1_action(&action_cloid, 1_583_838, None, None, true)
            .unwrap();
        assert_eq!(
            sig_c_m.to_65byte_hex(&rc_m, &sc_m),
            "0xd3e894092eb27098077145714630a77bbe3836120ee29df7d935d8510b03a08f456de5ec1be82aa65fc6ecda9ef928b0445e212517a98858cfaa251c4cd7552b1c"
        );

        // 2. Trigger TP & SL orders
        for (tpsl, want_main, want_test) in [
            (
                "tp",
                "0xb91e5011dff15e4b4a40753730bda44972132e7b75641f3cac58b66159534a170d422ee1ac3c7a7a2e11e298108a2d6b8da8612caceaeeb3e571de3b2dfda9e41b",
                "0x6df38b609904d0d4439884756b8f366f22b3a081801dbdd23f279094a2299fac6424cb0cdc48c3706aeaa368f81959e91059205403d3afd23a55983f710aee871b",
            ),
            (
                "sl",
                "0x8456d2ace666fce1bee1084b00e9620fb20e810368841e9d4dd80eb29014611a0843416e51b1529c22dd2fc28f7ff8f6443875635c72011f60b62cbb8ce90e2d1c",
                "0xeb5bdb52297c1d19da45458758bd569dcb24c07e5c7bd52cf76600fd92fdd8213e661e21899c985421ec018a9ee7f3790e7b7d723a9932b7b5adcd7def5354601c",
            ),
        ] {
            let act_trig = HlL1Action::Order(HlBulkOrder {
                orders: vec![HlOrderWire {
                    asset: 1,
                    is_buy: true,
                    limit_px: "2000.0".to_string(),
                    sz: "3.5".to_string(),
                    reduce_only: false,
                    order_type: HlOrderTypeWire::Trigger(HlTriggerWire {
                        is_market: true,
                        trigger_px: "2000.0".to_string(),
                        tpsl: tpsl.to_string(),
                    }),
                    cloid: None,
                }],
                grouping: "na".to_string(),
                builder: None,
            });
            let (sm, rm, ssm) = signer.sign_l1_action(&act_trig, 1_583_838, None, None, true).unwrap();
            assert_eq!(sm.to_65byte_hex(&rm, &ssm), want_main);
            let (st, rt, sst) = signer.sign_l1_action(&act_trig, 1_583_838, None, None, false).unwrap();
            assert_eq!(st.to_65byte_hex(&rt, &sst), want_test);
        }

        // 3. Cancel order
        let act_cancel = HlL1Action::Cancel(HlBulkCancel {
            cancels: vec![HlCancelWire {
                asset: 1,
                oid: 82_382,
            }],
        });
        let (sc_m2, rcm2, scm2) = signer
            .sign_l1_action(&act_cancel, 1_583_838, None, None, true)
            .unwrap();
        assert_eq!(
            sc_m2.to_65byte_hex(&rcm2, &scm2),
            "0x02f76cc5b16e0810152fa0e14e7b219f49c361e3325f771544c6f54e157bf9fa17ed0afc11a98596be85d5cd9f86600aad515337318f7ab346e5ccc1b03425d51b"
        );
    }

    #[test]
    fn float_to_wire_and_perp_tick_quantization_cover_cs18_price_scales() {
        assert_eq!(float_to_wire(2000.0).unwrap(), "2000");
        assert_eq!(float_to_wire(2.2568000).unwrap(), "2.2568");
        assert_eq!(float_to_wire(-0.0).unwrap(), "0");
        assert_eq!(float_to_wire(0.0038925).unwrap(), "0.0038925");

        // BTC (sz_decimals = 5 -> max_decimals = 1, 5 sig figs -> integer $49,202)
        assert_eq!(quantize_hl_perp_px(49_201.6, 5), 49_202.0);
        // ETH (sz_decimals = 4 -> max_decimals = 2, 5 sig figs -> $1,561.1)
        assert_eq!(quantize_hl_perp_px(1_561.08, 4), 1_561.1);
        // NEAR (sz_decimals = 1 -> max_decimals = 5, 5 sig figs -> $2.2443)
        assert_eq!(quantize_hl_perp_px(2.244282, 1), 2.2443);
        // kPEPE (sz_decimals = 0 -> max_decimals = 6, 5 sig figs -> $0.003893)
        assert_eq!(quantize_hl_perp_px(0.00389251, 0), 0.003893);
        // Lot step quantization
        assert_eq!(quantize_hl_perp_sz(13_685.09, 1), 13_685.0);
        assert_eq!(quantize_hl_perp_sz(9.60419, 4), 9.6041);
    }
}
