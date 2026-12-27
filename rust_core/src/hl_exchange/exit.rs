//! Keep protection working through rejected and partial IOC exits. An absent
//! position is not evidence of a given execution price or fee.

use super::{
    float_to_wire, order_status, quantize_hl_perp_px, quantize_hl_perp_sz, response, HlAssetMeta,
    HlBulkCancel, HlBulkOrder, HlCancelWire, HlL1Action, HlLimitWire, HlLiveExecutor,
    HlLiveExitExecution, HlOrderTypeWire, HlOrderWire, OrderStatus,
};
use crate::schema::HftPosition;
use crate::util::round2;
use serde_json::{json, Value};
use std::collections::HashSet;

#[derive(Debug)]
pub(crate) struct NativeExit {
    pub price: f64,
    pub fee: f64,
    pub time: f64,
    pub reason: &'static str,
}

fn confirmed_native_exit(rows: &Value, pos: &HftPosition, now: f64) -> Result<NativeExit, String> {
    let size = pos.size_coins.ok_or("missing ledger size")?;
    let mut seen = HashSet::new();
    let (mut qty, mut notional, mut fee, mut time) = (0.0, 0.0, 0.0, 0.0_f64);
    let mut last_oid = None;
    for row in rows.as_array().ok_or("missing fill history")? {
        let Some(oid) = row["oid"].as_u64() else {
            continue;
        };
        if row["coin"] != pos.symbol || (Some(oid) != pos.hl_sl_oid && Some(oid) != pos.hl_tp_oid) {
            continue;
        }
        let timestamp = row["time"].as_u64().ok_or("missing fill time")? as f64 / 1000.0;
        let id = row["tid"].as_u64().ok_or("missing trade ID")?;
        if timestamp < pos.opened_at_epoch
            || timestamp > now
            || row["side"] != (if pos.is_short() { "B" } else { "A" })
            || row["dir"]
                != (if pos.is_short() {
                    "Close Short"
                } else {
                    "Close Long"
                })
            || row["feeToken"] != "USDC"
            || !seen.insert(id)
        {
            return Err("ambiguous native close evidence".into());
        }
        let sz = response::number(row, "sz")?;
        let price = response::number(row, "px")?;
        if sz <= 0.0 || price <= 0.0 {
            return Err("invalid native close amount".into());
        }
        qty += sz;
        notional += sz * price;
        fee += response::number(row, "fee")?;
        if timestamp >= time {
            last_oid = Some(oid);
            time = timestamp;
        }
    }
    if qty <= 0.0 || (qty - size).abs() > 1e-12 || !notional.is_finite() || !fee.is_finite() {
        return Err("no complete native close evidence".into());
    }
    Ok(NativeExit {
        price: notional / qty,
        fee: round2(fee),
        time,
        reason: if last_oid == pos.hl_sl_oid {
            "Exchange trigger stop"
        } else {
            "Exchange maker take-profit"
        },
    })
}

impl HlLiveExecutor {
    /// Only look for protection fills once per account observation. An unknown
    /// disappearance blocks new entries through the ledger comparison.
    pub(crate) fn reconcile_native_exit(
        &self,
        pos: &HftPosition,
        now: f64,
    ) -> Result<Option<NativeExit>, String> {
        let observed = {
            let guard = self
                .last_snapshot
                .read()
                .map_err(|_| "account lock poisoned")?;
            let Some(snap) = guard.as_ref() else {
                return Ok(None);
            };
            if !(0.0..=60.0).contains(&(now - snap.observed_at_epoch))
                || snap.observed_at_epoch <= pos.opened_at_epoch
                || snap.positions.contains_key(&pos.symbol)
            {
                return Ok(None);
            }
            snap.observed_at_epoch
        };
        if self
            .fill_checks
            .lock()
            .map_err(|_| "fill check lock poisoned")?
            .insert(pos.symbol.clone(), observed)
            == Some(observed)
        {
            return Err("waiting for fresh account evidence".into());
        }
        let user = self
            .vault_address_hex
            .as_ref()
            .or(self.account_address.as_ref())
            .ok_or("no trading account configured")?;
        let rows = self.post_info(&json!({
            "type":"userFillsByTime", "user":user,
            "startTime":(pos.opened_at_epoch*1000.0).floor() as u64,
            "aggregateByTime":false,
        }))?;
        let exit = confirmed_native_exit(&rows, pos, now)?;
        if let Ok(meta) = self.get_asset_meta(&pos.symbol) {
            self.cancel_protection(&meta, pos.hl_sl_oid, pos.hl_tp_oid);
        } else {
            self.hold_entries("Close confirmed. Check for remaining protection orders.");
        }
        Ok(Some(exit))
    }

    fn cancel_protection(&self, meta: &HlAssetMeta, stop: Option<u64>, target: Option<u64>) {
        let cancels: Vec<_> = [stop, target]
            .into_iter()
            .flatten()
            .map(|oid| HlCancelWire {
                asset: meta.asset_index,
                oid,
            })
            .collect();
        let count = cancels.len();
        if count == 0
            || self
                .post_exchange(&HlL1Action::Cancel(HlBulkCancel { cancels }))
                .is_ok_and(|reply| response::confirmed_cancels(&reply, count) == count)
        {
            return;
        }
        // A native fill or automatic reduce-only cleanup may have consumed the
        // order already. Verify its absence before allowing the next entry.
        let user = self
            .vault_address_hex
            .as_ref()
            .or(self.account_address.as_ref());
        if let Ok(Value::Array(orders)) = self.post_info(&json!({"type":"openOrders", "user":user}))
        {
            if orders.iter().all(|order| {
                order["oid"]
                    .as_u64()
                    .is_some_and(|oid| Some(oid) != stop && Some(oid) != target)
            }) {
                return;
            }
        }
        self.hold_entries("Close confirmed. Check for remaining protection orders.");
    }

    pub(super) fn reduce_ioc(
        &self,
        meta: &HlAssetMeta,
        buy: bool,
        size: f64,
        ref_px: f64,
        band: f64,
    ) -> Result<HlLiveExitExecution, String> {
        let sz = quantize_hl_perp_sz(size, meta.sz_decimals);
        let limit = quantize_hl_perp_px(
            ref_px * if buy { 1.0 + band } else { 1.0 - band },
            meta.sz_decimals,
        );
        if sz <= 0.0 || (sz - size).abs() > 1e-12 || limit <= 0.0 {
            return Err("invalid reduce-only size or price".into());
        }
        let order = HlOrderWire {
            asset: meta.asset_index,
            is_buy: buy,
            limit_px: float_to_wire(limit)?,
            sz: float_to_wire(sz)?,
            reduce_only: true,
            order_type: HlOrderTypeWire::Limit(HlLimitWire { tif: "Ioc".into() }),
            cloid: None,
        };
        let response = self.post_exchange(&HlL1Action::Order(HlBulkOrder {
            orders: vec![order],
            grouping: "na".into(),
            builder: None,
        }));
        self.invalidate_account();
        let OrderStatus::Filled {
            size: filled,
            price,
            ..
        } = order_status(&response?)?
        else {
            return Err("reduce-only IOC has no fill".into());
        };
        if filled > sz + 1e-12
            || (quantize_hl_perp_sz(filled, meta.sz_decimals) - filled).abs() > 1e-12
        {
            return Err("unexpected reduce-only fill size".into());
        }
        Ok(HlLiveExitExecution {
            filled_sz: filled,
            avg_px: Some(price),
            already_flat_on_exchange: false,
        })
    }

    /// Close a matching live position. Resting protection survives partial or
    /// failed exits. The caller must book only the acknowledged quantity.
    #[expect(clippy::too_many_arguments, reason = "retain the public live exit API")]
    pub fn execute_live_exit(
        &self,
        coin: &str,
        is_short_pos: bool,
        sz: f64,
        ref_mid_px: f64,
        sl_oid: Option<u64>,
        tp_oid: Option<u64>,
        now_epoch: f64,
    ) -> Result<HlLiveExitExecution, String> {
        if !self.is_live_active() {
            return Err("Live execution disabled".into());
        }
        let already_halted = self.kill_switch_active();
        let snap = self.sync_clearinghouse_state(now_epoch)?;
        let Some(remote) = snap.positions.get(coin) else {
            return Ok(HlLiveExitExecution {
                filled_sz: 0.0,
                avg_px: None,
                already_flat_on_exchange: true,
            });
        };
        if !remote.matches(is_short_pos, sz) {
            return Err("exchange side or quantity differs from the ledger".into());
        }
        let _orders = self
            .opening_order
            .lock()
            .map_err(|_| "order lock poisoned")?;
        if !already_halted && self.kill_switch_active() {
            return Err("account changed during emergency close, awaiting a fresh sync".into());
        }
        let meta = self.get_asset_meta(coin)?;
        let exit = self.reduce_ioc(&meta, is_short_pos, sz, ref_mid_px, 0.025)?;
        if (sz - exit.filled_sz).abs() <= 1e-12 {
            self.cancel_protection(&meta, sl_oid, tp_oid);
        }
        Ok(exit)
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn native_close_requires_complete_unique_matching_usdc_fills() {
        let pos = HftPosition {
            symbol: "SOL".into(),
            side: Some("SHORT".into()),
            hl_sl_oid: Some(45),
            hl_tp_oid: Some(46),
            size_coins: Some(2.0),
            opened_at_epoch: 10.0,
            ..Default::default()
        };
        let first = json!({"coin":"SOL","oid":46,"tid":1,"sz":"1.5","px":"100","fee":"0.03",
            "feeToken":"USDC","time":11000,"side":"B","dir":"Close Short"});
        let mut second = first.clone();
        second["tid"] = json!(2);
        second["sz"] = json!("0.5");
        second["px"] = json!("102");
        let result = confirmed_native_exit(&json!([first, second]), &pos, 12.0).unwrap();
        assert_eq!(result.price, 100.5);
        assert_eq!(result.fee, 0.06);
        assert_eq!(result.reason, "Exchange maker take-profit");
        assert!(confirmed_native_exit(&json!([first]), &pos, 12.0).is_err());
        for (key, value) in [
            ("tid", json!(1)),
            ("time", json!(1)),
            ("feeToken", json!("OTHER")),
            ("oid", json!(100)),
            ("side", json!("A")),
            ("dir", json!("Open Long")),
            ("sz", json!("NaN")),
        ] {
            let mut bad = second.clone();
            bad[key] = value;
            assert!(
                confirmed_native_exit(&json!([first, bad]), &pos, 12.0).is_err(),
                "{key}"
            );
        }
    }
}
