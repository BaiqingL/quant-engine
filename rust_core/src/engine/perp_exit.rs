//! Bridge between the unchanged strategy exit decision and confirmed fills.
//! In particular, the remaining margin and funding survive a partial close.

use super::HftExecutionEngine;
use crate::hl_exchange::{CloseRequest, HlLiveExitExecution};
use crate::hl_perp::{
    estimate_hl_liquidation, HlExitDecision, HL_TAKER_FEE_BPS, HL_TAKER_FEE_RATE,
};
use crate::schema::{HftPosition, HlIocReport};
use crate::util::round2;
use std::collections::BTreeMap;

pub(super) struct Settlement {
    pub decision: HlExitDecision,
    pub cost_sold: f64,
    pub remaining_size: Option<f64>,
    pub native: bool,
    pub ioc: Option<HlIocReport>,
}

impl Settlement {
    fn confirmed(
        pos: &HftPosition,
        mut decision: HlExitDecision,
        size: f64,
        price: f64,
        fee: f64,
        native: bool,
    ) -> Option<Self> {
        let original = pos.size_coins?;
        if !size.is_finite()
            || size <= 0.0
            || size > original + 1e-12
            || !price.is_finite()
            || price <= 0.0
            || !fee.is_finite()
        {
            return None;
        }
        let remaining_size = (original - size > 1e-12).then_some(original - size);
        let fraction = if remaining_size.is_some() {
            size / original
        } else {
            1.0
        };
        let cost_sold = round2(pos.remaining_cost_usd * fraction);
        if remaining_size.is_some() && cost_sold >= pos.remaining_cost_usd {
            // A remaining lot needs a positive cost basis. A sub-cent residual
            // cannot be represented by this ledger and requires reconciliation.
            return None;
        }
        let sign = if pos.is_short() { -1.0 } else { 1.0 };
        let funding = pos.cum_funding_pnl_usd.unwrap_or(0.0) * fraction;
        decision.exit_px_usd = price;
        decision.exit_fee_usd = fee;
        decision.fee_bps = if native {
            fee / (size * price) * 10_000.0
        } else {
            HL_TAKER_FEE_BPS
        };
        decision.net_pnl_usd =
            round2((sign * size * (price - pos.entry_px_usd) + funding - fee).max(-cost_sold));
        decision.proceeds_usd = round2((cost_sold + decision.net_pnl_usd).max(0.0));
        Some(Self {
            decision,
            cost_sold,
            remaining_size,
            native,
            ioc: None,
        })
    }

    pub(super) fn stop_overshoot(&self, pos: &HftPosition) -> Option<f64> {
        let d = &self.decision;
        if !matches!(
            d.reason,
            "Hard stop-loss" | "Price-ratchet stop" | "Exchange trigger stop"
        ) {
            return None;
        }
        let trigger = if pos.execution_mode == "LIVE" {
            pos.sz_decimals.map_or(d.new_stop_px_usd, |decimals| {
                crate::hl_exchange::quantize_hl_perp_px(d.new_stop_px_usd, decimals)
            })
        } else {
            d.new_stop_px_usd
        };
        if trigger <= 0. || !trigger.is_finite() {
            return None;
        }
        let sign = if pos.is_short() { -1. } else { 1. };
        Some(round2(
            (sign * (1. - d.exit_px_usd / trigger) * 10_000.).max(0.),
        ))
    }

    pub(super) fn residual(&self, position: &HftPosition) -> Option<HftPosition> {
        let size = self.remaining_size?;
        let mut remaining = position.clone();
        remaining.size_coins = Some(size);
        remaining.remaining_cost_usd = round2(position.remaining_cost_usd - self.cost_sold);
        remaining.cum_funding_pnl_usd = position
            .cum_funding_pnl_usd
            .map(|funding| funding * size / position.size_coins.expect("validated size"));
        (remaining.current_value_usd, remaining.unrealized_pnl_usd) =
            estimate_hl_liquidation(&remaining, remaining.current_px_usd);
        Some(remaining)
    }
}

impl HftExecutionEngine {
    pub(super) fn evaluate_paper_exit(
        &self,
        pos: &mut HftPosition,
        now: f64,
    ) -> Option<Settlement> {
        let decision = self.hl_perp.evaluate_open_position(pos, now)?;
        decision.should_exit.then_some(Settlement {
            decision,
            cost_sold: pos.remaining_cost_usd,
            remaining_size: None,
            native: false,
            ioc: None,
        })
    }

    /// Evaluate all held markets before the first discretionary close. A
    /// second stopped position must not wait behind the first one's cleanup.
    pub(super) fn live_perp_exits(
        &self,
        positions: &mut BTreeMap<String, HftPosition>,
        now: f64,
    ) -> BTreeMap<String, (f64, Settlement)> {
        let mut settled = BTreeMap::new();
        let mut pending = Vec::new();
        let mut ratchets = Vec::new();
        for (key, pos) in positions.iter_mut() {
            if pos.chain != "hyperliquid" || pos.execution_mode != "LIVE" {
                continue;
            }
            let Some(size) = pos.size_coins else { continue };
            let previous = pos.stop_loss_px_usd;
            match self.hl_live.reconcile_native_exit(pos, now) {
                Ok(Some(exit)) => {
                    let decision = HlExitDecision {
                        should_exit: true,
                        mark_mid_px: exit.price,
                        exit_px_usd: exit.price,
                        exit_fee_usd: exit.fee,
                        fee_bps: 0.0,
                        net_pnl_usd: 0.0,
                        proceeds_usd: 0.0,
                        new_stop_px_usd: pos.stop_loss_px_usd,
                        reason: exit.reason,
                        quote_observed_at_epoch: exit.time,
                        depth_usd: pos.liquidity_usd,
                        spread_bps: 0.0,
                        funding_1h_bps: 0.0,
                        premium_bps: 0.0,
                    };
                    if let Some(s) =
                        Settlement::confirmed(pos, decision, size, exit.price, exit.fee, true)
                    {
                        settled.insert(key.clone(), (previous, s));
                    }
                    continue;
                }
                Err(_) => continue, // flat without complete evidence
                Ok(None) => {}
            }
            let Some(decision) = self.hl_perp.evaluate_open_position(pos, now) else {
                continue;
            };
            if decision.should_exit {
                pending.push((key.clone(), size, previous, decision));
            } else if (decision.new_stop_px_usd - previous).abs() > 1e-12
                && pos.hl_sl_oid.is_some()
                && !self.hl_live.kill_switch_active()
            {
                ratchets.push((key.clone(), size, previous, decision.new_stop_px_usd));
            }
        }
        if !pending.is_empty() {
            let requests: Vec<_> = pending
                .iter()
                .map(|(key, size, _, decision)| {
                    let pos = &positions[key];
                    CloseRequest {
                        coin: &pos.symbol,
                        short: pos.is_short(),
                        size: *size,
                        mid: decision.mark_mid_px,
                        stop: pos.hl_sl_oid,
                        target: pos.hl_tp_oid,
                    }
                })
                .collect();
            match self.hl_live.execute_live_exits(&requests, now) {
                Err(err) => eprintln!("[HlLiveExecutor] exits deferred: {err}"),
                Ok(results) => {
                    for ((key, _, previous, decision), result) in pending.into_iter().zip(results) {
                        let pos = &positions[&key];
                        if let Some(s) = self.settle_ioc(pos, decision, result) {
                            settled.insert(key, (previous, s));
                        }
                    }
                }
            }
        }
        for (key, size, previous, next) in ratchets {
            let Some(pos) = positions.get_mut(&key) else {
                continue;
            };
            match self.hl_live.ratchet_live_stop(
                &pos.symbol,
                pos.is_short(),
                size,
                previous,
                next,
                pos.hl_sl_oid,
            ) {
                Ok(Some(oid)) => pos.hl_sl_oid = Some(oid),
                _ => self
                    .hl_live
                    .hold_entries("Stop change unconfirmed. Verify exchange protection."),
            }
        }
        settled
    }

    fn settle_ioc(
        &self,
        pos: &HftPosition,
        decision: HlExitDecision,
        result: Result<HlLiveExitExecution, String>,
    ) -> Option<Settlement> {
        match result {
            Ok(execution) => {
                let price = execution.avg_px?;
                let fee = round2(execution.filled_sz * price * HL_TAKER_FEE_RATE);
                let mut settlement =
                    Settlement::confirmed(pos, decision, execution.filled_sz, price, fee, false);
                if let Some(s) = &mut settlement {
                    s.ioc = execution.ioc;
                } else {
                    self.hl_live
                        .hold_entries("Exit quantity requires manual ledger reconciliation.");
                }
                settlement
            }
            Err(error) => {
                eprintln!("[HlLiveExecutor] exit deferred on {}: {error}", pos.symbol);
                None
            }
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn partial_exit_releases_only_filled_margin_and_proportional_funding() {
        let pos = HftPosition {
            symbol: "SOL".into(),
            chain: "hyperliquid".into(),
            side: Some("SHORT".into()),
            size_coins: Some(2.0),
            entry_px_usd: 100.0,
            current_px_usd: 90.0,
            remaining_cost_usd: 80.0,
            cum_funding_pnl_usd: Some(2.0),
            hl_sl_oid: Some(43),
            ..Default::default()
        };
        let decision = HlExitDecision {
            should_exit: true,
            mark_mid_px: 90.0,
            exit_px_usd: 90.0,
            exit_fee_usd: 0.0,
            fee_bps: 1.5,
            net_pnl_usd: 999.0,
            proceeds_usd: 999.0,
            new_stop_px_usd: 99.0,
            reason: "exit",
            quote_observed_at_epoch: 10.0,
            depth_usd: 100.0,
            spread_bps: 1.0,
            funding_1h_bps: 0.0,
            premium_bps: 0.0,
        };
        for invalid in [0.0, f64::NAN, 3.0] {
            assert!(
                Settlement::confirmed(&pos, decision.clone(), invalid, 90.0, 0.01, false).is_none()
            );
        }
        let part = Settlement::confirmed(&pos, decision.clone(), 0.5, 90.0, 0.02, false).unwrap();
        assert_eq!(part.cost_sold, 20.0);
        assert_eq!(part.decision.net_pnl_usd, 5.48);
        assert_eq!(part.decision.proceeds_usd, 25.48);
        assert_eq!(part.decision.fee_bps, 4.5);
        let remaining = part.residual(&pos).unwrap();
        assert_eq!(remaining.size_coins, Some(1.5));
        assert_eq!(remaining.remaining_cost_usd, 60.0);
        assert_eq!(remaining.cum_funding_pnl_usd, Some(1.5));
        assert_eq!(remaining.hl_sl_oid, Some(43));
        let final_exit =
            Settlement::confirmed(&remaining, decision, 1.5, 90.0, 0.06, false).unwrap();
        assert_eq!(
            round2(part.decision.net_pnl_usd + final_exit.decision.net_pnl_usd),
            21.92
        );
        assert!(final_exit.residual(&remaining).is_none());
    }
}
