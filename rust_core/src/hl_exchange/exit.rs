//! Keep protection working through rejected and partial IOC exits. An absent
//! position is not evidence of a given execution price or fee.

use super::{
    float_to_wire, order_status, quantize_hl_perp_px, quantize_hl_perp_sz, response, HlAssetMeta,
    HlBulkCancel, HlBulkOrder, HlCancelWire, HlL1Action, HlLimitWire, HlLiveExecutor,
    HlLiveExitExecution, HlOrderTypeWire, HlOrderWire, OrderStatus,
};
use crate::schema::{HftPosition, HlIocReport};
use crate::util::{now_epoch_seconds, round2};
use serde_json::{json, Value};
use std::collections::HashSet;

pub(crate) struct CloseRequest<'a> {
    pub coin: &'a str,
    pub short: bool,
    pub size: f64,
    pub mid: f64,
    pub stop: Option<u64>,
    pub target: Option<u64>,
}

type CloseResult = Result<HlLiveExitExecution, String>;

fn protective_orders(
    asset: u32,
    stop: Option<u64>,
    target: Option<u64>,
) -> impl Iterator<Item = HlCancelWire> {
    [stop, target]
        .into_iter()
        .flatten()
        .map(move |oid| HlCancelWire { asset, oid })
}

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
            self.cancel_protection(
                protective_orders(meta.asset_index, pos.hl_sl_oid, pos.hl_tp_oid).collect(),
            );
        } else {
            self.hold_entries("Close confirmed. Check for remaining protection orders.");
        }
        Ok(Some(exit))
    }

    fn open_order_ids(&self) -> Option<HashSet<u64>> {
        let user = self
            .vault_address_hex
            .as_ref()
            .or(self.account_address.as_ref());
        let query = if self.unified {
            "frontendOpenOrders"
        } else {
            "openOrders"
        };
        let response = self.post_info(&json!({"type":query, "user":user})).ok()?;
        response
            .as_array()?
            .iter()
            .map(|order| order["oid"].as_u64())
            .collect()
    }

    /// Only fully closed positions contribute IDs. One query covers the entire
    /// batch, including trigger orders removed automatically when flat.
    fn cancel_protection(&self, mut cancels: Vec<HlCancelWire>) {
        if self.unified && !cancels.is_empty() {
            if let Some(open) = self.open_order_ids() {
                cancels.retain(|c| open.contains(&c.oid));
            }
        }
        let count = cancels.len();
        let ids: Vec<_> = cancels.iter().map(|c| c.oid).collect();
        if count == 0
            || self
                .post_exchange(&HlL1Action::Cancel(HlBulkCancel { cancels }))
                .is_ok_and(|reply| response::confirmed_cancels(&reply, count) == count)
        {
            return;
        }
        // A native fill or automatic reduce-only cleanup may have consumed the
        // order already. Verify its absence before allowing the next entry.
        if self
            .open_order_ids()
            .is_some_and(|open| ids.iter().all(|id| !open.contains(id)))
        {
            return;
        }
        self.hold_entries("Close confirmed. Check for remaining protection orders.");
    }

    fn reduction(
        meta: &HlAssetMeta,
        buy: bool,
        size: f64,
        ref_px: f64,
        band: f64,
    ) -> Result<HlOrderWire, String> {
        let sz = quantize_hl_perp_sz(size, meta.sz_decimals);
        let limit = quantize_hl_perp_px(
            ref_px * if buy { 1.0 + band } else { 1.0 - band },
            meta.sz_decimals,
        );
        if sz <= 0.0 || (sz - size).abs() > 1e-12 || limit <= 0.0 {
            return Err("invalid reduce-only size or price".into());
        }
        Ok(HlOrderWire {
            asset: meta.asset_index,
            is_buy: buy,
            limit_px: float_to_wire(limit)?,
            sz: float_to_wire(sz)?,
            reduce_only: true,
            order_type: HlOrderTypeWire::Limit(HlLimitWire { tif: "Ioc".into() }),
            cloid: None,
        })
    }

    fn confirmed_reduction(status: OrderStatus, meta: &HlAssetMeta, sz: f64) -> CloseResult {
        let OrderStatus::Filled {
            size: filled,
            price,
            ..
        } = status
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
            ioc: None,
        })
    }

    pub(super) fn reduce_ioc(
        &self,
        meta: &HlAssetMeta,
        buy: bool,
        size: f64,
        ref_px: f64,
        band: f64,
    ) -> CloseResult {
        let order = Self::reduction(meta, buy, size, ref_px, band)?;
        let response = self.post_exchange(&HlL1Action::Order(HlBulkOrder {
            orders: vec![order],
            grouping: "na".into(),
            builder: None,
        }));
        self.invalidate_account();
        Self::confirmed_reduction(order_status(&response?)?, meta, size)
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
        let request = CloseRequest {
            coin,
            short: is_short_pos,
            size: sz,
            mid: ref_mid_px,
            stop: sl_oid,
            target: tp_oid,
        };
        self.execute_live_exits(&[request], now_epoch)?
            .pop()
            .ok_or("missing close result")?
    }

    /// One account read and one reduce-only IOC batch per decision. Results
    /// retain request order even if a position disappeared before submission.
    pub(crate) fn execute_live_exits(
        &self,
        requests: &[CloseRequest<'_>],
        now_epoch: f64,
    ) -> Result<Vec<CloseResult>, String> {
        if !self.is_live_active() {
            return Err("Live execution disabled".into());
        }
        let mut seen = HashSet::new();
        if requests.is_empty() || requests.iter().any(|req| !seen.insert(req.coin)) {
            return Err("empty or duplicate close request".into());
        }
        let already_halted = self.kill_switch_active();
        let snap = self.protection_snapshot(now_epoch)?;
        let mut results = Vec::with_capacity(requests.len());
        let mut submitted = Vec::new();
        let mut orders = Vec::new();
        for (idx, req) in requests.iter().enumerate() {
            let Some(remote) = snap.positions.get(req.coin) else {
                results.push(Ok(HlLiveExitExecution {
                    filled_sz: 0.0,
                    avg_px: None,
                    already_flat_on_exchange: true,
                    ioc: None,
                }));
                continue;
            };
            if !remote.matches(req.short, req.size) {
                results.push(Err(
                    "exchange side or quantity differs from the ledger".into()
                ));
                continue;
            }
            let prepared = self.get_asset_meta(req.coin).and_then(|meta| {
                let order = Self::reduction(&meta, req.short, req.size, req.mid, 0.025)?;
                Ok((meta, order))
            });
            match prepared {
                Ok((meta, order)) => {
                    let limit = order
                        .limit_px
                        .parse::<f64>()
                        .map_err(|_| "invalid close limit")?;
                    submitted.push((idx, meta, limit));
                    orders.push(order);
                    results.push(Err("missing close acknowledgement".into()));
                }
                Err(error) => results.push(Err(error)),
            }
        }
        if orders.is_empty() {
            return Ok(results);
        }
        let _orders = self
            .opening_order
            .lock()
            .map_err(|_| "order lock poisoned")?;
        if !already_halted && self.kill_switch_active() {
            return Err("account changed during emergency close, awaiting a fresh sync".into());
        }
        let sent = now_epoch_seconds();
        let response = self.post_exchange(&HlL1Action::Order(HlBulkOrder {
            orders,
            grouping: "na".into(),
            builder: None,
        }));
        let ack = now_epoch_seconds();
        self.invalidate_account();
        let reply = response?;
        let rows = reply["response"]["data"]["statuses"]
            .as_array()
            .filter(|rows| rows.len() == submitted.len())
            .ok_or("close acknowledgement count mismatch")?;
        let mut fills = HashSet::new();
        if rows
            .iter()
            .filter_map(|r| r["filled"]["oid"].as_u64())
            .any(|id| !fills.insert(id))
        {
            return Err("duplicate close acknowledgement".into());
        }
        let mut cleanup = Vec::new();
        for ((idx, meta, limit), row) in submitted.into_iter().zip(rows) {
            let req = &requests[idx];
            let result = response::order_row(row)
                .and_then(|status| Self::confirmed_reduction(status, &meta, req.size));
            results[idx] = result.and_then(|mut exit| {
                let mut report = HlIocReport {
                    coin: req.coin.into(),
                    side: if req.short { "SHORT" } else { "LONG" }.into(),
                    planned_qty: req.size,
                    submitted_qty: req.size,
                    decision_epoch: now_epoch,
                    decision_mid_px: Some(req.mid),
                    limit_px: Some(limit),
                    sent_epoch: Some(sent),
                    ack_epoch: Some(ack),
                    ..Default::default()
                };
                report.confirm(exit.filled_sz, exit.avg_px.ok_or("missing IOC price")?);
                exit.ioc = Some(report);
                if (req.size - exit.filled_sz).abs() <= 1e-12 {
                    cleanup.extend(protective_orders(meta.asset_index, req.stop, req.target));
                }
                Ok(exit)
            });
        }
        self.cancel_protection(cleanup);
        Ok(results)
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
