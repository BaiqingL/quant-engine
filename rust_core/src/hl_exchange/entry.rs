//! Open only against a recent account observation. Recalculate protection
//! and margin from the confirmed fill, including on partial IOC execution.

use super::{
    float_to_wire, order_status, quantize_hl_perp_px, quantize_hl_perp_sz, HlBulkOrder, HlL1Action,
    HlLimitWire, HlLiveEntryExecution, HlLiveExecutor, HlOrderTypeWire, HlOrderWire,
    HlUpdateIsolatedMargin, HlUpdateLeverage, OrderStatus,
};
use crate::hl_perp::{
    HlCandidateSignal, HlEntryFill, PerpSide, HL_CANARY_MIN_MARGIN_USD, HL_ISO_MARGIN_DIVISOR,
    HL_MAKER_FEE_RATE, HL_MAX_BOOK_STALENESS_SECONDS, HL_SLEEVE_A_ADAPTIVE_L2_CAP_BPS,
    HL_SLEEVE_B_ADAPTIVE_L2_CAP_BPS, HL_TAKER_FEE_RATE, STRATEGY_SLEEVE_A,
};
use crate::schema::{HlIocReport, IocOutcome, IocSkipReason};
use crate::util::{now_epoch_seconds, round2};
use serde_json::json;

struct Entry<'a> {
    coin: &'a str,
    buy: bool,
    size: f64,
    mid: f64,
    max_slip_bps: f64,
    target_margin: f64,
    cash_limit: f64,
    stop: f64,
    target: f64,
    signal: Option<&'a HlCandidateSignal>,
    quote_epoch: Option<f64>,
    recheck: Option<&'a HlEntryFill>,
    check_isolation: bool,
}

struct ConfirmedEntry {
    execution: HlLiveEntryExecution,
    margin: f64,
    stop: f64,
    target: f64,
}

impl Entry<'_> {
    fn check_quote(&self, now: f64, report: &mut HlIocReport) -> Result<(), &'static str> {
        // A newer book can constrain a queued signal, never extend its life.
        if self
            .quote_epoch
            .into_iter()
            .chain(self.recheck.map(|p| p.quote_observed_at_epoch))
            .any(|t| !(-1.0..=HL_MAX_BOOK_STALENESS_SECONDS).contains(&(now - t)))
        {
            report.skip_reason = Some(IocSkipReason::Expired);
            return Err("entry quote expired before submission");
        }
        Ok(())
    }

    fn protection(&self, price: f64) -> (f64, f64) {
        match self.signal {
            None => (self.stop, self.target),
            Some(sig) => {
                let direction = if self.buy { 1.0 } else { -1.0 };
                (
                    price * (1.0 - direction * sig.sl_dist_pct),
                    price * (1.0 + direction * sig.tp_dist_pct),
                )
            }
        }
    }
}

fn max_slip_bps(sig: &HlCandidateSignal, fill: &HlEntryFill) -> f64 {
    let cap = if sig.strategy_id == STRATEGY_SLEEVE_A {
        HL_SLEEVE_A_ADAPTIVE_L2_CAP_BPS
    } else {
        HL_SLEEVE_B_ADAPTIVE_L2_CAP_BPS
    };
    (cap + fill.spread_bps * 0.5).max(5.0)
}

fn filled_margin(notional: f64, max_leverage: u32) -> f64 {
    let leverage = HL_ISO_MARGIN_DIVISOR.min(max_leverage.max(2) as f64 * 0.5);
    // A small partial fill may be worth less than the minimum planned margin.
    round2(
        (notional / leverage)
            .max(HL_CANARY_MIN_MARGIN_USD)
            .min(notional),
    )
}

// A nearest-tick round can otherwise exceed an IOC price ceiling by half a tick.
fn price_limit(bound: f64, decimals: u32, buy: bool) -> f64 {
    let nearest = quantize_hl_perp_px(bound, decimals);
    if (buy && nearest > bound) || (!buy && nearest < bound) {
        let precision = (bound.log10().floor() as i32 - 4).clamp(decimals as i32 - 6, 0);
        let tick = 10.0_f64.powi(precision);
        quantize_hl_perp_px(if buy { nearest - tick } else { nearest + tick }, decimals)
    } else {
        nearest
    }
}

impl HlLiveExecutor {
    /// Submit an IOC with explicit absolute protection prices.
    #[expect(
        clippy::too_many_arguments,
        reason = "retain the public live entry API"
    )]
    pub fn execute_live_entry(
        &self,
        coin: &str,
        is_buy: bool,
        desired_sz: f64,
        ref_mid_px: f64,
        max_slip_bps: f64,
        target_margin_usd: f64,
        sl_px: f64,
        tp_px: f64,
    ) -> Result<Option<HlLiveEntryExecution>, String> {
        self.open_isolated(
            &Entry {
                coin,
                buy: is_buy,
                size: desired_sz,
                mid: ref_mid_px,
                max_slip_bps,
                target_margin: target_margin_usd,
                cash_limit: f64::INFINITY,
                stop: sl_px,
                target: tp_px,
                signal: None,
                quote_epoch: None,
                recheck: None,
                check_isolation: false,
            },
            &mut HlIocReport::default(),
        )
        .map(|result| result.map(|confirmed| confirmed.execution))
    }

    pub(crate) fn execute_planned_entry(
        &self,
        sig: &HlCandidateSignal,
        fill: &mut HlEntryFill,
        recheck: Option<&HlEntryFill>,
        cash_limit: f64,
        check_isolation: bool,
        report: &mut HlIocReport,
    ) -> Result<Option<HlLiveEntryExecution>, String> {
        let request = Entry {
            coin: &sig.coin,
            buy: sig.side == PerpSide::Long,
            size: recheck.map_or(fill.size_coins, |p| fill.size_coins.min(p.size_coins)),
            mid: fill.mark_mid_px,
            max_slip_bps: max_slip_bps(sig, fill),
            target_margin: recheck.map_or(fill.margin_usd, |p| fill.margin_usd.min(p.margin_usd)),
            cash_limit,
            stop: fill.stop_px_usd,
            target: fill.tp_px_usd,
            signal: Some(sig),
            quote_epoch: Some(fill.quote_observed_at_epoch),
            recheck,
            check_isolation,
        };
        let Some(ConfirmedEntry {
            execution: exec,
            margin,
            stop,
            target,
        }) = self.open_isolated(&request, report)?
        else {
            return Ok(None);
        };
        fill.size_coins = exec.filled_sz;
        fill.fill_vwap_px = exec.avg_px;
        fill.notional_usd = round2(exec.filled_sz * exec.avg_px);
        fill.margin_usd = margin;
        fill.entry_fee_usd = round2(fill.notional_usd * HL_TAKER_FEE_RATE);
        fill.stop_px_usd = stop;
        fill.tp_px_usd = target;
        let sl_fee = round2(exec.filled_sz * stop * HL_TAKER_FEE_RATE);
        let tp_fee = round2(exec.filled_sz * target * HL_MAKER_FEE_RATE);
        fill.modeled_stop_loss_usd =
            round2(fill.entry_fee_usd + sl_fee + exec.filled_sz * (exec.avg_px - stop).abs());
        fill.modeled_target_pnl_usd =
            round2(exec.filled_sz * (target - exec.avg_px).abs() - fill.entry_fee_usd - tp_fee);
        Ok(Some(exec))
    }

    /// Only a fresh positive response for this exact market and funded account
    /// can replace a redundant updateLeverage. Never rely on a previous trade.
    fn isolated_at(&self, coin: &str, leverage: u32) -> bool {
        let Some(user) = self.account_address.as_deref().filter(|_| self.unified) else {
            return false;
        };
        self.post_info(&json!({"type":"activeAssetData", "user":user, "coin":coin}))
            .is_ok_and(|r| {
                r["coin"] == coin
                    && r["user"]
                        .as_str()
                        .is_some_and(|s| s.eq_ignore_ascii_case(user))
                    && r["leverage"]["type"] == "isolated"
                    && r["leverage"]["value"].as_u64() == Some(leverage.into())
            })
    }

    fn open_isolated(
        &self,
        plan: &Entry<'_>,
        report: &mut HlIocReport,
    ) -> Result<Option<ConfirmedEntry>, String> {
        let _entry = self
            .opening_order
            .lock()
            .map_err(|_| "entry lock poisoned")?;
        if [
            plan.size,
            plan.mid,
            plan.max_slip_bps,
            plan.target_margin,
            plan.stop,
            plan.target,
        ]
        .into_iter()
        .any(|v| !v.is_finite() || v <= 0.0)
        {
            return Err("invalid live entry parameters".into());
        }
        let now = now_epoch_seconds();
        plan.check_quote(now, report)?;
        self.check_order_budget(plan.coin, plan.target_margin, now)?;
        let meta = self.get_asset_meta(plan.coin)?;
        let sz = quantize_hl_perp_sz(plan.size, meta.sz_decimals);
        let slip = (plan.max_slip_bps / 10_000.0).clamp(0.0002, 0.01);
        let mut bound = plan.mid * if plan.buy { 1.0 + slip } else { 1.0 - slip };
        let mut worst_value = sz * plan.mid * (1.0 + slip);
        if let (Some(sig), Some(current)) = (plan.signal, plan.recheck) {
            // Apply the tighter directional bound before rounding, even if
            // the book moved while protecting the preceding fill.
            let slip = (max_slip_bps(sig, current) / 10_000.0).clamp(0.0002, 0.01);
            let high = current.mark_mid_px * (1.0 + slip);
            let low = current.mark_mid_px * (1.0 - slip);
            bound = if plan.buy {
                bound.min(high)
            } else {
                bound.max(low)
            };
            worst_value = worst_value.max(sz * current.mark_mid_px * (1.0 + slip));
        }
        let cap = price_limit(bound, meta.sz_decimals, plan.buy);
        if sz <= 0.0 || cap <= 0.0 || sz * cap < 10.2 {
            return Ok(None);
        }
        let worst_notional = round2(worst_value);
        let cost = round2(
            filled_margin(worst_notional, meta.max_leverage).max(plan.target_margin)
                + round2(worst_notional * HL_TAKER_FEE_RATE),
        );
        if cost > plan.cash_limit {
            return Ok(None);
        }
        self.check_order_budget(plan.coin, cost, now_epoch_seconds())?;
        let lev_int = 3_u32.min(meta.max_leverage);
        if !plan.check_isolation || !self.isolated_at(plan.coin, lev_int) {
            self.check_order_budget(plan.coin, cost, now_epoch_seconds())?;
            self.post_exchange(&HlL1Action::UpdateLeverage(HlUpdateLeverage {
                asset: meta.asset_index,
                is_cross: false,
                leverage: lev_int,
            }))?;
        }
        let entry_order = HlOrderWire {
            asset: meta.asset_index,
            is_buy: plan.buy,
            limit_px: float_to_wire(cap)?,
            sz: float_to_wire(sz)?,
            reduce_only: false,
            order_type: HlOrderTypeWire::Limit(HlLimitWire { tif: "Ioc".into() }),
            cloid: None,
        };
        let now = now_epoch_seconds();
        plan.check_quote(now, report)?;
        self.check_order_budget(plan.coin, cost, now)?;
        report.submitted_qty = sz;
        report.limit_px = Some(cap);
        report.outcome = IocOutcome::Unconfirmed;
        report.sent_epoch = Some(now_epoch_seconds());
        let reply = self.post_exchange(&HlL1Action::Order(HlBulkOrder {
            orders: vec![entry_order],
            grouping: "na".into(),
            builder: None,
        }));
        // The observation can no longer authorize another trade. Even a lost
        // response can correspond to a real fill.
        self.invalidate_account();
        let reply = reply.inspect_err(|_| {
            self.hold_entries("Entry acknowledgement unavailable. Reconcile orders and positions.");
        })?;
        report.ack_epoch = Some(now_epoch_seconds());
        if let Some(error) = super::response::single_rejection(&reply) {
            report.outcome = if error
                .to_ascii_lowercase()
                .contains("could not immediately match")
            {
                IocOutcome::NoFill
            } else {
                IocOutcome::Rejected
            };
            report.filled_qty = Some(0.);
            return Ok(None);
        }
        let Ok(OrderStatus::Filled { oid, size, price }) = order_status(&reply) else {
            self.hold_entries("Entry fill unconfirmed. Reconcile orders and positions.");
            return Err("unconfirmed IOC acknowledgement".into());
        };
        if size > sz + 1e-12
            || (quantize_hl_perp_sz(size, meta.sz_decimals) - size).abs() > 1e-12
            || !(price * size).is_finite()
        {
            self.hold_entries("Unexpected entry quantity or value. Check fills and protection.");
            return Err("invalid IOC fill for requested lot".into());
        }

        report.confirm(size, price);
        let (stop, target) = plan.protection(price);
        let sl_oid = self
            .place_trigger_sl(meta.asset_index, meta.sz_decimals, !plan.buy, size, stop)
            .ok()
            .flatten();
        let notional = round2(size * price);
        let margin = if plan.signal.is_some() {
            filled_margin(notional, meta.max_leverage)
        } else {
            round2(plan.target_margin * (size / sz))
        };
        let top_up = margin - (size * price) / lev_int as f64;
        let margin_ok = top_up < 0.50
            || self
                .post_exchange(&HlL1Action::UpdateIsolatedMargin(HlUpdateIsolatedMargin {
                    asset: meta.asset_index,
                    is_buy: true,
                    ntli: (top_up * 1_000_000.0).round() as i64,
                }))
                .is_ok();
        let tp_oid = self
            .place_alo_maker_tp(meta.asset_index, meta.sz_decimals, !plan.buy, size, target)
            .ok()
            .flatten();

        // Never discard a real fill just because a subsequent order failed.
        if sl_oid.is_none() || tp_oid.is_none() || !margin_ok {
            self.hold_entries(
                "Entry filled. Check the stop, target and isolated margin on Hyperliquid.",
            );
        }
        Ok(Some(ConfirmedEntry {
            execution: HlLiveEntryExecution {
                filled_sz: size,
                avg_px: price,
                entry_oid: Some(oid),
                sl_oid,
                tp_oid,
            },
            margin,
            stop,
            target,
        }))
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn directional_caps_never_widen_the_ioc_price_bound() {
        for (price, decimals) in [
            (105432.8, 5),
            (99999.99, 5),
            (3097.27, 4),
            (17.0576, 2),
            (0.0003256, 0),
        ] {
            let buy = price_limit(price, decimals, true);
            let sell = price_limit(price, decimals, false);
            assert!(
                buy > 0.0 && buy <= price && sell >= price,
                "{buy} {price} {sell}"
            );
            assert_eq!(quantize_hl_perp_px(buy, decimals), buy);
            assert_eq!(quantize_hl_perp_px(sell, decimals), sell);
        }
    }

    #[test]
    fn small_partial_fills_cannot_panic_or_use_the_full_planned_margin() {
        assert_eq!(filled_margin(1.25, 20), 1.25);
        assert_eq!(filled_margin(10.0, 20), 4.50);
        assert_eq!(filled_margin(100.0, 20), 40.0);
        assert_eq!(filled_margin(100.0, 4), 50.0);
    }
}
