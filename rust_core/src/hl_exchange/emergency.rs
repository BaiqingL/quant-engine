//! Separate the entry latch from the exchange result. A successful POST can
//! acknowledge a halt while orders, positions or both still need attention.

use super::{response, HlBulkCancel, HlCancelWire, HlL1Action, HlLiveExecutor};
use crate::util::now_epoch_seconds;
use serde_json::{json, Value};

impl HlLiveExecutor {
    /// Latch immediately. Wait for any in-flight entry to finish arming
    /// protection before reading the account for an emergency flatten.
    pub fn activate_kill_switch(&self, reason: &str) -> Result<Value, String> {
        let durable = self.latch_halt(reason);
        let mut report = json!({
            "kill_switch_active": true, "reason": reason, "halt_persisted": durable,
            "wallet_configured": self.wallet_configured(),
            "attempted_cancellations": 0, "canceled_orders": 0,
            "attempted_closes": 0, "flattened_positions": 0,
        });
        if !self.wallet_configured() {
            return Ok(report);
        }
        let _orders = self
            .opening_order
            .lock()
            .unwrap_or_else(|err| err.into_inner());
        let user = self
            .vault_address_hex
            .as_ref()
            .or(self.account_address.as_ref())
            .ok_or("missing trading account")?;
        let orders_query = json!({ "type":"openOrders", "user":user });
        let mut cancels = Vec::new();
        if let Ok(Value::Array(orders)) = self.post_info(&orders_query) {
            for order in orders {
                if let (Some(coin), Some(oid)) = (order["coin"].as_str(), order["oid"].as_u64()) {
                    if let Ok(meta) = self.get_asset_meta(coin) {
                        cancels.push(HlCancelWire {
                            asset: meta.asset_index,
                            oid,
                        });
                    }
                }
            }
        }
        if !cancels.is_empty() {
            let count = cancels.len();
            report["attempted_cancellations"] = json!(count);
            if let Ok(reply) = self.post_exchange(&HlL1Action::Cancel(HlBulkCancel { cancels })) {
                report["canceled_orders"] = json!(response::confirmed_cancels(&reply, count));
            }
        }

        let mut attempts = 0;
        let mut fills = Vec::new();
        if let Ok(snapshot) = self.sync_clearinghouse_state(now_epoch_seconds()) {
            let mids = if snapshot.positions.is_empty() {
                Value::Null
            } else {
                self.post_info(&json!({"type":"allMids"}))
                    .unwrap_or(Value::Null)
            };
            for (coin, pos) in snapshot.positions {
                let Ok(meta) = self.get_asset_meta(&coin) else {
                    continue;
                };
                let mid = response::number(&mids, &coin)
                    .ok()
                    .filter(|p| *p > 0.0)
                    .unwrap_or_else(|| pos.position_value_usd.abs() / pos.szi.abs());
                if !mid.is_finite() || mid <= 0.0 {
                    continue;
                }
                attempts += 1;
                if let Ok(execution) =
                    self.reduce_ioc(&meta, pos.szi < 0.0, pos.szi.abs(), mid, 0.04)
                {
                    if (execution.filled_sz - pos.szi.abs()).abs() <= 1e-12 {
                        fills.push(coin);
                    }
                }
            }
        }
        report["attempted_closes"] = json!(attempts);

        // Verify both dimensions independently. Unknown is never reported as zero.
        let remaining_orders = self
            .post_info(&orders_query)
            .ok()
            .and_then(|orders| orders.as_array().map(Vec::len));
        let after = self.sync_clearinghouse_state(now_epoch_seconds()).ok();
        let remaining_positions = after.as_ref().map(|s| s.positions.len());
        report["remaining_orders"] = json!(remaining_orders);
        report["remaining_positions"] = json!(remaining_positions);
        report["exchange_clear"] =
            json!(remaining_orders == Some(0) && remaining_positions == Some(0));
        if let Some(snapshot) = after {
            report["flattened_positions"] = json!(fills
                .iter()
                .filter(|coin| !snapshot.positions.contains_key(*coin))
                .count());
        }
        Ok(report)
    }
}
