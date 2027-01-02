//! The dashboard and the engine use the same entry checks. A signer by itself
//! says nothing about the balances or positions available to trade.

use super::{HlClearinghouseSnapshot, HlLiveExecutor, HlRemotePosition};
use crate::hl_perp::HL_CANARY_MIN_CAPITAL_USD;
use crate::schema::{HlLiveExecutionTelemetry, PortfolioState};
use crate::util::round2;

const MAX_SYNC_AGE_SECONDS: f64 = 60.0;

#[derive(Debug, Clone, Copy, PartialEq)]
pub(crate) struct EntryBudget {
    pub equity: f64,
    pub cash: f64,
}

impl HlRemotePosition {
    pub(super) fn matches(&self, short: bool, size: f64) -> bool {
        size > 0.0 && (self.szi < 0.0) == short && (self.szi.abs() - size).abs() <= 1e-12
    }
}

impl HlClearinghouseSnapshot {
    pub(super) fn validate_age(&self, now: f64) -> Result<(), &'static str> {
        if !(0.0..=MAX_SYNC_AGE_SECONDS).contains(&(now - self.observed_at_epoch))
            || (now / 86_400.0).floor() != (self.observed_at_epoch / 86_400.0).floor()
        {
            return Err("Waiting for a fresh UTC-day account sync.");
        }
        Ok(())
    }

    fn constrain(
        &self,
        state: &PortfolioState,
        base: f64,
        budget: EntryBudget,
        now: f64,
    ) -> Result<EntryBudget, &'static str> {
        self.validate_age(now)?;
        let equity = budget.equity.min(self.account_value_usd);
        let cash = budget.cash.min(self.withdrawable_usd);
        if equity < HL_CANARY_MIN_CAPITAL_USD || cash <= 0.0 {
            return Err("Insufficient exchange equity or withdrawable cash.");
        }
        // A fresh account must actually cover its configured base. On a used
        // ledger never apply the normal half-unit floor to a canary balance.
        if (state.trade_log.is_empty() && self.account_value_usd < base)
            || (base >= 5_000.0 && equity < 5_000.0)
        {
            return Err("Account value does not cover the ledger sizing tier. Check capital.");
        }
        if state.hft_positions.len() != self.positions.len()
            || state.hft_positions.values().any(|p| {
                p.chain != "hyperliquid"
                    || p.execution_mode != "LIVE"
                    || self.positions.get(&p.symbol).is_none_or(|remote| {
                        !p.size_coins
                            .is_some_and(|sz| remote.matches(p.is_short(), sz))
                    })
            })
        {
            return Err("Exchange and ledger positions differ. Reconcile before opening trades.");
        }
        if state
            .hft_positions
            .values()
            .any(|p| p.hl_sl_oid.is_none() || p.hl_tp_oid.is_none())
        {
            return Err("Missing protective order ID. Check stops and targets on Hyperliquid.");
        }
        Ok(EntryBudget { equity, cash })
    }
}

impl HlLiveExecutor {
    pub(crate) fn depth_limit(&self, equity: f64) -> Option<crate::hl_perp::DepthLimit> {
        self.depth_reference_usd
            .filter(|_| self.is_live_active())
            .map(|reference| crate::hl_perp::DepthLimit::new(equity, reference))
    }
    /// The exchange curve must never inherit paper accruals or a stale balance.
    pub(crate) fn exchange_mark(&self, now: f64) -> Option<crate::schema::ExchangeMark> {
        if !self.is_live_active() {
            return None;
        }
        let guard = self.last_snapshot.read().ok()?;
        let snap = guard.as_ref()?;
        snap.validate_age(now).ok()?;
        Some(crate::schema::ExchangeMark {
            epoch: snap.observed_at_epoch,
            value_usd: snap.account_value_usd,
        })
    }

    pub(crate) fn permits_paper_entries(&self) -> bool {
        self.requested_mode == "PAPER" && !self.kill_switch_active()
    }

    pub(crate) fn check_opening_enabled(&self, now: f64) -> Result<(), &'static str> {
        if self.kill_switch_active() {
            return Err("Kill switch active.");
        }
        if !self.is_live_active() {
            return Err("Live execution is disabled or the agent wallet is unavailable.");
        }
        if self
            .agent_valid_until_ms
            .is_some_and(|until| now * 1000.0 >= until as f64)
        {
            return Err("Named agent approval expired. Check orders and positions on Hyperliquid.");
        }
        if self
            .entry_hold
            .read()
            .map_err(|_| "Entry check unavailable.")?
            .is_some()
        {
            return Err("Entries paused pending reconciliation.");
        }
        Ok(())
    }

    // A sync publishes the balance before making any emergency requests. An
    // entry racing that sync must not use a new day or a breached account
    // during the interval before the anchor or halt is installed.
    fn check_breaker(&self, snapshot: &HlClearinghouseSnapshot) -> Result<(), &'static str> {
        match self.observed_daily_loss(snapshot) {
            Some(loss) if !loss.breached => Ok(()),
            Some(_) => Err("Daily loss limit reached."),
            None => Err("Waiting for a current, positive daily-loss reference."),
        }
    }

    /// Called again after the leverage request and immediately before an IOC.
    pub(super) fn check_order_budget(
        &self,
        coin: &str,
        cost: f64,
        now: f64,
    ) -> Result<(), &'static str> {
        self.check_opening_enabled(now)?;
        let guard = self
            .last_snapshot
            .read()
            .map_err(|_| "Account check unavailable.")?;
        let snap = guard
            .as_ref()
            .ok_or("Waiting for an exchange account sync.")?;
        snap.validate_age(now)?;
        self.check_breaker(snap)?;
        if snap.positions.contains_key(coin) {
            return Err("An exchange position already exists for this coin.");
        }
        if !cost.is_finite()
            || cost <= 0.0
            || cost > snap.withdrawable_usd
            || cost > snap.account_value_usd
            || snap.account_value_usd < HL_CANARY_MIN_CAPITAL_USD
        {
            return Err("Insufficient exchange margin for this order.");
        }
        Ok(())
    }

    pub(crate) fn entry_budget(
        &self,
        state: &PortfolioState,
        base: f64,
        now: f64,
    ) -> Result<EntryBudget, &'static str> {
        let open_pnl = round2(
            state
                .hft_positions
                .values()
                .map(|p| p.unrealized_pnl_usd)
                .sum(),
        );
        let b = &state.balances;
        let budget = EntryBudget {
            equity: round2(b.hft_cash_usd + b.hft_invested_usd + open_pnl + b.profit_reserve_usd),
            cash: b.hft_cash_usd,
        };
        if self.permits_paper_entries() {
            if state.mode != "PAPER"
                || state
                    .hft_positions
                    .values()
                    .any(|p| p.execution_mode == "LIVE")
            {
                return Err("Live ledger loaded in paper mode. Use separate state directories.");
            }
            return Ok(budget);
        }
        self.check_opening_enabled(now)?;
        if state.mode != "LIVE"
            && (state.mode != "PAPER"
                || !state.trade_log.is_empty()
                || !state.hft_positions.is_empty()
                || b.hft_cash_usd != base
                || b.realized_pnl_usd != 0.0
                || b.hft_invested_usd != 0.0
                || b.profit_reserve_usd != 0.0)
        {
            return Err("Paper ledger has activity. Use a dedicated live ledger.");
        }
        let guard = self
            .last_snapshot
            .read()
            .map_err(|_| "Account check unavailable.")?;
        let snap = guard
            .as_ref()
            .ok_or("Waiting for an exchange account sync.")?;
        let constrained = snap.constrain(state, base, budget, now)?;
        self.check_breaker(snap)?;
        Ok(constrained)
    }

    pub(crate) fn readiness_for(
        &self,
        state: &PortfolioState,
        base: f64,
        now: f64,
    ) -> HlLiveExecutionTelemetry {
        let mut view = self.build_telemetry();
        view.ledger_capital_usd = Some(base);
        if self.is_live_active() || state.mode == "LIVE" {
            view.recent_entry_attempts = state
                .hl_entry_attempts
                .iter()
                .rev()
                .take(5)
                .cloned()
                .collect();
        }
        if !view.kill_switch_active {
            match self.entry_budget(state, base, now) {
                Err(blocker) => {
                    view.entries_blocked = Some(true);
                    if self.is_live_active() || self.requested_mode == "PAPER" {
                        view.blocker_reason = self
                            .entry_hold
                            .read()
                            .ok()
                            .and_then(|hold| hold.clone())
                            .or_else(|| Some(blocker.into()));
                    }
                }
                Ok(budget) => {
                    view.entries_blocked = Some(false);
                    view.depth_share_pct = self
                        .depth_limit(budget.equity)
                        .map(|limit| limit.share_pct());
                }
            }
        }
        if state.execution_blocked_reason.is_some() || state.persistence_error.is_some() {
            view.entries_blocked = Some(true);
            view.depth_share_pct = None;
            if !view.kill_switch_active {
                view.blocker_reason = Some("Ledger validation or publication is pending.".into());
            }
        }
        view
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::schema::HftPosition;
    use std::collections::HashMap;

    #[test]
    fn depth_setting_is_live_only_and_invalid_values_block_startup() {
        let configured = |mode: &str, reference: &str| {
            HlLiveExecutor::from_settings(|key| match key {
                "EXECUTION_MODE" => Some(mode.into()),
                "HL_LIVE_DEPTH_REFERENCE_USD" => Some(reference.into()),
                _ => None,
            })
        };
        for invalid in ["", "0", "99.99", "NaN", "inf", "invalid"] {
            let exec = configured("LIVE", invalid);
            assert_eq!(
                exec.config_blocker.as_deref(),
                Some("Invalid HL_LIVE_DEPTH_REFERENCE_USD.")
            );
            assert!(exec.is_live_requested_but_blocked());
        }
        assert_eq!(
            configured("LIVE", "50000").depth_reference_usd,
            Some(50_000.)
        );
        let paper = configured("PAPER", "50000");
        assert!(paper.depth_reference_usd.is_none() && paper.depth_limit(500.).is_none());
    }

    #[test]
    fn displayed_depth_share_uses_the_constrained_budget_and_expires_with_it() {
        let (venue, exec) = super::super::simulation::Venue::unified_flat(vec![]);
        let now = crate::util::now_epoch_seconds();
        let mut state = PortfolioState {
            mode: "LIVE".into(),
            ..Default::default()
        };
        state.balances.hft_cash_usd = 550.;
        assert_eq!(
            exec.readiness_for(&state, 500., now).depth_share_pct,
            Some(1.)
        );
        state.balances.hft_cash_usd = 250.;
        assert_eq!(
            exec.readiness_for(&state, 500., now).depth_share_pct,
            Some(0.5)
        );
        assert_eq!(
            exec.readiness_for(&state, 500., now + 61.).depth_share_pct,
            None
        );
        state.persistence_error = Some("pending".into());
        assert_eq!(exec.readiness_for(&state, 500., now).depth_share_pct, None);
        assert_eq!(venue.requests().len(), 3);
    }

    fn account() -> HlClearinghouseSnapshot {
        HlClearinghouseSnapshot {
            observed_at_epoch: 100.0,
            account_value_usd: 500.0,
            total_margin_used_usd: 50.0,
            withdrawable_usd: 450.0,
            positions: HashMap::new(),
        }
    }

    #[test]
    fn entry_budget_cannot_exceed_actual_equity_or_available_cash() {
        let state = PortfolioState::default();
        let mut snap = account();
        let budget = || EntryBudget {
            equity: 510.0,
            cash: 510.0,
        };
        assert_eq!(
            snap.constrain(&state, 500.0, budget(), 160.0).unwrap(),
            EntryBudget {
                equity: 500.0,
                cash: 450.0
            }
        );
        assert!(snap.constrain(&state, 50_000.0, budget(), 100.0).is_err());
        assert!(snap.constrain(&state, 500.0, budget(), 160.01).is_err());
        assert!(snap.constrain(&state, 500.0, budget(), 99.99).is_err());
        snap.observed_at_epoch = 86_399.0;
        assert!(snap.constrain(&state, 500.0, budget(), 86_400.0).is_err());
        snap.withdrawable_usd = 0.0;
        assert!(snap.constrain(&state, 500.0, budget(), 86_399.0).is_err());
    }

    #[test]
    fn position_size_direction_mode_and_protection_must_match() {
        let mut state = PortfolioState::default();
        let mut snap = account();
        let test = |st: &PortfolioState, s: &HlClearinghouseSnapshot| {
            s.constrain(
                st,
                500.0,
                EntryBudget {
                    equity: 500.0,
                    cash: 400.0,
                },
                101.0,
            )
        };
        snap.positions.insert(
            "ETH".into(),
            HlRemotePosition {
                coin: "ETH".into(),
                szi: -0.1,
                entry_px: 1000.0,
                position_value_usd: 100.0,
                unrealized_pnl_usd: 0.0,
                margin_used_usd: 40.0,
            },
        );
        assert!(test(&state, &snap).is_err());
        state.hft_positions.insert(
            "HL:ETH".into(),
            HftPosition {
                chain: "hyperliquid".into(),
                symbol: "ETH".into(),
                side: Some("SHORT".into()),
                execution_mode: "LIVE".into(),
                size_coins: Some(0.1),
                hl_tp_oid: Some(2),
                ..Default::default()
            },
        );
        assert!(test(&state, &snap).is_err());
        state.hft_positions.get_mut("HL:ETH").unwrap().hl_sl_oid = Some(1);
        assert!(test(&state, &snap).is_ok());
        for size in [0.1, -0.05, -0.2] {
            snap.positions.get_mut("ETH").unwrap().szi = size;
            assert!(test(&state, &snap).is_err());
        }
        snap.positions.get_mut("ETH").unwrap().szi = -0.1;
        state
            .hft_positions
            .get_mut("HL:ETH")
            .unwrap()
            .execution_mode = "PAPER".into();
        assert!(test(&state, &snap).is_err());
    }

    #[test]
    fn a_live_ledger_cannot_resume_as_paper_or_book_simulated_exits() {
        let mut state = PortfolioState {
            mode: "LIVE".into(),
            ..Default::default()
        };
        let exec = HlLiveExecutor::paper_for_test();
        assert!(exec.entry_budget(&state, 10_000.0, 100.0).is_err());
        state.mode = "PAPER".into();
        assert!(exec.entry_budget(&state, 10_000.0, 100.0).is_ok());
        state.hft_positions.insert(
            "ETH".into(),
            HftPosition {
                execution_mode: "LIVE".into(),
                ..Default::default()
            },
        );
        assert!(exec.entry_budget(&state, 10_000.0, 100.0).is_err());
    }
}
