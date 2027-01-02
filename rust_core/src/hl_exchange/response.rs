//! Validate exchange acknowledgements before using them for accounting.
//! Missing size, price or positions are unknown observations, never zero.

use super::{HlAssetMeta, HlClearinghouseSnapshot, HlRemotePosition};
use serde_json::Value;
use std::collections::HashMap;

pub(super) fn amount(value: &Value) -> Option<f64> {
    value
        .as_f64()
        .or_else(|| value.as_str()?.parse().ok())
        .filter(|v| v.is_finite())
}

pub(super) fn number(row: &Value, key: &str) -> Result<f64, String> {
    amount(&row[key]).ok_or_else(|| format!("missing or invalid exchange field {key}"))
}

fn positive(row: &Value, key: &str) -> Result<f64, String> {
    let n = number(row, key)?;
    if n <= 0.0 {
        return Err(format!("nonpositive exchange field {key}"));
    }
    Ok(n)
}

pub(super) fn asset_map(meta: &Value) -> Result<HashMap<String, HlAssetMeta>, String> {
    let rows = meta["universe"].as_array().ok_or("missing perp universe")?;
    let mut map = HashMap::with_capacity(rows.len());
    for (idx, item) in rows.iter().enumerate() {
        if item["isDelisted"] == true {
            continue;
        }
        let name = item["name"]
            .as_str()
            .filter(|s| !s.is_empty())
            .ok_or("missing asset name")?;
        let sz_decimals = item["szDecimals"]
            .as_u64()
            .filter(|n| *n <= 6)
            .ok_or_else(|| format!("invalid size precision for {name}"))?;
        let max_leverage = item["maxLeverage"]
            .as_u64()
            .and_then(|n| u32::try_from(n).ok())
            .filter(|n| *n > 0)
            .ok_or_else(|| format!("invalid leverage limit for {name}"))?;
        let asset = HlAssetMeta {
            asset_index: idx as u32,
            sz_decimals: sz_decimals as u32,
            max_leverage,
        };
        if map.insert(name.to_owned(), asset).is_some() {
            return Err("duplicate asset in perp universe".into());
        }
    }
    if map.is_empty() {
        return Err("empty perp universe".into());
    }
    Ok(map)
}

impl HlClearinghouseSnapshot {
    pub(super) fn parse(val: &Value, observed_at_epoch: f64) -> Result<Self, String> {
        if !observed_at_epoch.is_finite() || observed_at_epoch <= 0.0 {
            return Err("invalid account observation time".into());
        }
        let summary = &val["marginSummary"];
        let account_value_usd = number(summary, "accountValue")?;
        let total_margin_used_usd = number(summary, "totalMarginUsed")?;
        let withdrawable_usd = number(val, "withdrawable")?;
        if total_margin_used_usd < 0.0 || withdrawable_usd < 0.0 {
            return Err("invalid margin or withdrawable value".into());
        }
        let mut positions = HashMap::new();
        for row in val["assetPositions"]
            .as_array()
            .ok_or("missing assetPositions")?
        {
            let p = &row["position"];
            let coin = p["coin"]
                .as_str()
                .filter(|s| !s.trim().is_empty())
                .ok_or("missing position coin")?;
            let szi = number(p, "szi")?;
            if szi == 0.0 {
                continue;
            }
            let remote = HlRemotePosition {
                coin: coin.to_owned(),
                szi,
                entry_px: positive(p, "entryPx")?,
                position_value_usd: number(p, "positionValue")?,
                unrealized_pnl_usd: number(p, "unrealizedPnl")?,
                margin_used_usd: number(p, "marginUsed")?,
            };
            if positions.insert(coin.to_owned(), remote).is_some() {
                return Err(format!("duplicate position for {coin}"));
            }
        }
        Ok(Self {
            observed_at_epoch,
            account_value_usd,
            total_margin_used_usd,
            withdrawable_usd,
            positions,
        })
    }
}

#[derive(Debug, PartialEq)]
pub(super) enum OrderStatus {
    Filled { oid: u64, size: f64, price: f64 },
    Resting(u64),
}

/// An error next to a fill or an unexpected second row is ambiguous.
pub(super) fn single_rejection(reply: &Value) -> Option<&str> {
    let [row] = reply["response"]["data"]["statuses"].as_array()?.as_slice() else {
        return None;
    };
    if row.get("filled").is_some() || row.get("resting").is_some() {
        return None;
    }
    row["error"].as_str()
}

pub(super) fn order_status(reply: &Value) -> Result<OrderStatus, String> {
    let rows = reply["response"]["data"]["statuses"]
        .as_array()
        .ok_or("missing order statuses")?;
    let [status] = rows.as_slice() else {
        return Err("expected one order acknowledgement".into());
    };
    order_row(status)
}

pub(super) fn order_row(status: &Value) -> Result<OrderStatus, String> {
    if let Some(error) = status["error"].as_str() {
        return Err(format!("Hyperliquid order rejected: {error}"));
    }
    match (status.get("filled"), status.get("resting")) {
        (Some(fill), None) => Ok(OrderStatus::Filled {
            oid: fill["oid"].as_u64().ok_or("missing fill order ID")?,
            size: positive(fill, "totalSz")?,
            price: positive(fill, "avgPx")?,
        }),
        (None, Some(resting)) => Ok(OrderStatus::Resting(
            resting["oid"].as_u64().ok_or("missing resting order ID")?,
        )),
        _ => Err("unconfirmed order status".into()),
    }
}

pub(super) fn resting_order(reply: &Value) -> Result<u64, String> {
    match order_status(reply)? {
        OrderStatus::Resting(oid) => Ok(oid),
        OrderStatus::Filled { .. } => Err("protection already filled; reconcile position".into()),
    }
}

pub(super) fn confirmed_cancels(reply: &Value, expected: usize) -> usize {
    reply["response"]["data"]["statuses"]
        .as_array()
        .filter(|rows| rows.len() == expected)
        .map_or(0, |rows| {
            rows.iter()
                .filter(|row| row.as_str() == Some("success"))
                .count()
        })
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    #[test]
    fn account_requires_complete_finite_balances_and_position_sizes() {
        let position = json!({"position": {"coin":"SOL", "szi":"-1.5", "entryPx":"100",
            "positionValue":150, "marginUsed":"60", "unrealizedPnl":"-2"}});
        let account = json!({"marginSummary":{"accountValue":"500.00","totalMarginUsed":60},
            "withdrawable":"440", "assetPositions":[position]});
        let parsed = HlClearinghouseSnapshot::parse(&account, 10.0).unwrap();
        assert_eq!(parsed.account_value_usd, 500.0);
        assert_eq!(parsed.positions["SOL"].szi, -1.5);
        for key in [
            "/marginSummary/accountValue",
            "/marginSummary/totalMarginUsed",
            "/withdrawable",
            "/assetPositions",
            "/assetPositions/0/position/szi",
            "/assetPositions/0/position/entryPx",
        ] {
            for bad in [Value::Null, json!("NaN"), json!("inf"), json!(false)] {
                let mut broken = account.clone();
                *broken.pointer_mut(key).unwrap() = bad;
                assert!(
                    HlClearinghouseSnapshot::parse(&broken, 10.0).is_err(),
                    "{key}"
                );
            }
        }
        let mut duplicate = account;
        duplicate["assetPositions"]
            .as_array_mut()
            .unwrap()
            .push(position);
        assert!(HlClearinghouseSnapshot::parse(&duplicate, 10.0).is_err());
    }

    #[test]
    fn no_implied_size_price_or_success_on_incomplete_exchange_statuses() {
        let wrap = |rows: Value| json!({"response":{"data":{"statuses":rows}}});
        for bad in [
            json!([]),
            json!([{}]),
            json!([{"error":"rejected"}]),
            json!([{"resting":{}}]),
            json!([{"filled":{"oid":1,"avgPx":"10"}}]),
            json!([{"filled":{"oid":1,"avgPx":"inf","totalSz":1}}]),
            json!([{"filled":{"oid":1,"avgPx":1,"totalSz":"0"}}]),
            json!([{"resting":{"oid":1}},{"resting":{"oid":2}}]),
        ] {
            assert!(order_status(&wrap(bad)).is_err());
        }
        let fill = wrap(json!([{"filled":{"oid":42,"totalSz":"1.5","avgPx":"111"}}]));
        assert_eq!(
            order_status(&fill).unwrap(),
            OrderStatus::Filled {
                oid: 42,
                size: 1.5,
                price: 111.0
            }
        );
        assert!(resting_order(&fill).is_err());
        let cancels = wrap(json!(["success", {"error":"rejected"}]));
        assert_eq!(confirmed_cancels(&cancels, 2), 1);
        assert_eq!(confirmed_cancels(&cancels, 1), 0);
    }

    #[test]
    fn no_guessed_lots_and_delisted_rows_keep_asset_indices() {
        let good = json!({"name":"ETH","szDecimals":4,"maxLeverage":25});
        let map = asset_map(&json!({"universe":[{"isDelisted":true},good]})).unwrap();
        assert_eq!(map["ETH"].asset_index, 1);
        for rows in [
            json!([]),
            json!([good, good]),
            json!([{"name":"ETH"}]),
            json!([{"name":"ETH","szDecimals":7,"maxLeverage":25}]),
        ] {
            assert!(asset_map(&json!({"universe":rows})).is_err());
        }
    }
}
