//! Bridge between the unchanged strategy exit decision and confirmed fills.
//! In particular, the remaining margin and funding survive a partial close.

use super::HftExecutionEngine;
use crate::hl_perp::{
    estimate_hl_liquidation, HlExitDecision, HL_TAKER_FEE_BPS, HL_TAKER_FEE_RATE,
};
use crate::schema::HftPosition;
use crate::util::round2;

pub(super) struct Settlement {
    pub decision: HlExitDecision,
    pub cost_sold: f64,
    pub remaining_size: Option<f64>,
    pub native: bool,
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
        })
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
    pub(super) fn evaluate_perp_exit(&self, pos: &mut HftPosition, now: f64) -> Option<Settlement> {
        if !self.hl_live.is_live_active() {
            let decision = self.hl_perp.evaluate_open_position(pos, now)?;
            return decision.should_exit.then_some(Settlement {
                decision,
                cost_sold: pos.remaining_cost_usd,
                remaining_size: None,
                native: false,
            });
        }

        let size = pos.size_coins?;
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
                return Settlement::confirmed(pos, decision, size, exit.price, exit.fee, true);
            }
            Err(_) => return None, // flat without complete evidence
            Ok(None) => {}
        }
        let previous_stop = pos.stop_loss_px_usd;
        let decision = self.hl_perp.evaluate_open_position(pos, now)?;
        if !decision.should_exit {
            if (decision.new_stop_px_usd - previous_stop).abs() > 1e-12
                && pos.hl_sl_oid.is_some()
                && !self.hl_live.kill_switch_active()
            {
                match self.hl_live.ratchet_live_stop(
                    &pos.symbol,
                    pos.is_short(),
                    size,
                    previous_stop,
                    decision.new_stop_px_usd,
                    pos.hl_sl_oid,
                ) {
                    Ok(Some(oid)) => pos.hl_sl_oid = Some(oid),
                    _ => self
                        .hl_live
                        .hold_entries("Stop change unconfirmed. Verify exchange protection."),
                }
            }
            return None;
        }

        match self.hl_live.execute_live_exit(
            &pos.symbol,
            pos.is_short(),
            size,
            decision.mark_mid_px,
            pos.hl_sl_oid,
            pos.hl_tp_oid,
            now,
        ) {
            Ok(execution) => {
                let price = execution.avg_px?;
                let fee = round2(execution.filled_sz * price * HL_TAKER_FEE_RATE);
                let settlement =
                    Settlement::confirmed(pos, decision, execution.filled_sz, price, fee, false);
                if settlement.is_none() {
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
