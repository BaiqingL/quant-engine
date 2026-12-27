//! Open only against a recent account observation. Recalculate protection
//! and margin from the confirmed fill, including on partial IOC execution.

use super::{
    float_to_wire, order_status, quantize_hl_perp_px, quantize_hl_perp_sz, HlBulkOrder, HlL1Action,
    HlLimitWire, HlLiveEntryExecution, HlLiveExecutor, HlOrderTypeWire, HlOrderWire,
    HlUpdateIsolatedMargin, HlUpdateLeverage, OrderStatus,
};
use crate::hl_perp::{
    HlCandidateSignal, HlEntryFill, PerpSide, HL_CANARY_MIN_MARGIN_USD, HL_ISO_MARGIN_DIVISOR,
    HL_MAKER_FEE_RATE, HL_TAKER_FEE_RATE,
};
use crate::util::{now_epoch_seconds, round2};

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
}

struct ConfirmedEntry {
    execution: HlLiveEntryExecution,
    margin: f64,
    stop: f64,
    target: f64,
}

impl Entry<'_> {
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
        self.open_isolated(&Entry {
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
        })
        .map(|result| result.map(|confirmed| confirmed.execution))
    }

    pub(crate) fn execute_planned_entry(
        &self,
        sig: &HlCandidateSignal,
        fill: &mut HlEntryFill,
        max_slip_bps: f64,
        cash_limit: f64,
    ) -> Result<Option<HlLiveEntryExecution>, String> {
        let request = Entry {
            coin: &sig.coin,
            buy: sig.side == PerpSide::Long,
            size: fill.size_coins,
            mid: fill.mark_mid_px,
            max_slip_bps,
            target_margin: fill.margin_usd,
            cash_limit,
            stop: fill.stop_px_usd,
            target: fill.tp_px_usd,
            signal: Some(sig),
        };
        let Some(ConfirmedEntry {
            execution: exec,
            margin,
            stop,
            target,
        }) = self.open_isolated(&request)?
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

    fn open_isolated(&self, plan: &Entry<'_>) -> Result<Option<ConfirmedEntry>, String> {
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
        self.check_order_budget(plan.coin, plan.target_margin, now_epoch_seconds())?;
        let meta = self.get_asset_meta(plan.coin)?;
        let sz = quantize_hl_perp_sz(plan.size, meta.sz_decimals);
        let slip = (plan.max_slip_bps / 10_000.0).clamp(0.0002, 0.01);
        let bound = plan.mid * if plan.buy { 1.0 + slip } else { 1.0 - slip };
        let cap = price_limit(bound, meta.sz_decimals, plan.buy);
        if sz <= 0.0 || cap <= 0.0 || sz * cap < 10.2 {
            return Ok(None);
        }
        let worst_notional = round2(sz * plan.mid * (1.0 + slip));
        let cost = round2(
            filled_margin(worst_notional, meta.max_leverage).max(plan.target_margin)
                + round2(worst_notional * HL_TAKER_FEE_RATE),
        );
        if cost > plan.cash_limit {
            return Ok(None);
        }
        self.check_order_budget(plan.coin, cost, now_epoch_seconds())?;
        let lev_int = 3_u32.min(meta.max_leverage);
        self.post_exchange(&HlL1Action::UpdateLeverage(HlUpdateLeverage {
            asset: meta.asset_index,
            is_cross: false,
            leverage: lev_int,
        }))?;
        let entry_order = HlOrderWire {
            asset: meta.asset_index,
            is_buy: plan.buy,
            limit_px: float_to_wire(cap)?,
            sz: float_to_wire(sz)?,
            reduce_only: false,
            order_type: HlOrderTypeWire::Limit(HlLimitWire { tif: "Ioc".into() }),
            cloid: None,
        };
        self.check_order_budget(plan.coin, cost, now_epoch_seconds())?;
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
        if reply["response"]["data"]["statuses"][0]["error"].is_string() {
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
