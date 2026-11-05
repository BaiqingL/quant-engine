//! Orderbook & AMM Microstructure Verification:
//!   - `walk_l2_book`: Walks 5–10 levels of Hyperliquid `l2Book`, computes 10bps depth,
//!     VWAP fill price, 4.8 bps Tokyo transit drift, and OBI micro-price
//!   - `verify_amm_fill`: Constant-product (`x * y = k`) AMM reserve impact + block latency drift

use crate::types::{AmmFillResult, L2WalkResult};

pub fn evaluate_l2_microstructure(
    bid_depth_10bps: f64,
    ask_depth_10bps: f64,
    best_bid: f64,
    best_ask: f64,
    best_bid_sz: f64,
    best_ask_sz: f64,
    side_sign: i32,
) -> f64 {
    let total_depth = (bid_depth_10bps + ask_depth_10bps).max(1e-9);
    let obi = ((bid_depth_10bps - ask_depth_10bps) / total_depth).clamp(-1.0, 1.0);

    let top_sz_sum = (best_bid_sz + best_ask_sz).max(1e-9);
    let micro_px = (best_bid * best_ask_sz + best_ask * best_bid_sz) / top_sz_sum;
    let mid_px = (0.5 * (best_bid + best_ask)).max(1e-9);

    let dir = if side_sign >= 0 { 1.0 } else { -1.0 };
    let aligned_obi = obi * dir;
    let micro_skew_bps = ((micro_px - mid_px) / mid_px) * 10000.0 * dir;
    let micro_adj = (micro_skew_bps * 0.05).clamp(-0.15, 0.15);

    if aligned_obi < -0.60 {
        return (aligned_obi * 1000.0).round() / 1000.0;
    }
    if aligned_obi > 0.20 {
        let boosted = (1.0 + 0.50 * aligned_obi + micro_adj.max(0.0)).clamp(1.15, 1.65);
        return (boosted * 1000.0).round() / 1000.0;
    }
    let neutral_score = (1.0 + 0.50 * aligned_obi + micro_adj).clamp(0.55, 1.10);
    (neutral_score * 1000.0).round() / 1000.0
}

/// Named inputs for `walk_l2_book`.
#[derive(Clone, Copy, Debug)]
pub struct L2BookInput<'a> {
    pub is_buy: i32,
    pub notional_usd: f64,
    pub b_px: &'a [f64],
    pub b_sz: &'a [f64],
    pub a_px: &'a [f64],
    pub a_sz: &'a [f64],
    pub max_slippage_bps: f64,
    pub min_10bps_depth_usd: f64,
    pub latency_drift_bps: f64,
}

pub fn walk_l2_book(input: L2BookInput<'_>) -> L2WalkResult {
    let L2BookInput {
        is_buy,
        notional_usd,
        b_px,
        b_sz,
        a_px,
        a_sz,
        max_slippage_bps,
        min_10bps_depth_usd,
        latency_drift_bps,
    } = input;
    let bids_len = b_px.len();
    let asks_len = a_px.len();
    let empty = L2WalkResult {
        fillable: 0,
        mid_px: 0.0,
        spread_bps: 0.0,
        bid_depth_10bps_usd: 0.0,
        ask_depth_10bps_usd: 0.0,
        opposing_depth_10bps_usd: 0.0,
        raw_vwap_px: 0.0,
        fee_and_latency_adjusted_px: 0.0,
        slippage_bps: 0.0,
        obi: 0.0,
        aligned_obi: 0.0,
        micro_px: 0.0,
        execution_score: 0.0,
        levels_consumed: 0,
    };
    if bids_len == 0
        || asks_len == 0
        || bids_len > 10000
        || asks_len > 10000
        || bids_len != b_sz.len()
        || asks_len != a_sz.len()
        || !notional_usd.is_finite()
        || notional_usd <= 0.0
        || ![max_slippage_bps, min_10bps_depth_usd, latency_drift_bps]
            .iter()
            .all(|v| v.is_finite() && *v >= 0.0)
        || latency_drift_bps >= 10000.0
    {
        return empty;
    }

    if !b_px.iter().chain(a_px).all(|v| v.is_finite() && *v > 0.0)
        || !b_sz.iter().chain(a_sz).all(|v| v.is_finite() && *v >= 0.0)
        || b_px.windows(2).any(|w| w[0] < w[1])
        || a_px.windows(2).any(|w| w[0] > w[1])
        || b_px[0] >= a_px[0]
    {
        return empty;
    }
    let best_bid = b_px[0];
    let best_ask = a_px[0];
    let best_bid_sz = b_sz[0];
    let best_ask_sz = a_sz[0];
    let mid = ((best_bid + best_ask) * 0.5).max(1e-9);
    let spread_bps = ((best_ask - best_bid) / mid) * 10000.0;

    let mut bid_depth_10 = 0.0;
    for i in 0..bids_len {
        if ((mid - b_px[i]) / mid) * 10000.0 <= 10.0 {
            bid_depth_10 += b_px[i] * b_sz[i];
        }
    }
    let mut ask_depth_10 = 0.0;
    for i in 0..asks_len {
        if ((a_px[i] - mid) / mid) * 10000.0 <= 10.0 {
            ask_depth_10 += a_px[i] * a_sz[i];
        }
    }

    let (side_px, side_sz, side_len, opp_depth) = if is_buy != 0 {
        (a_px, a_sz, asks_len, ask_depth_10)
    } else {
        (b_px, b_sz, bids_len, bid_depth_10)
    };

    let mut rem = notional_usd;
    let mut cost = 0.0;
    let mut coins = 0.0;
    let mut levels = 0;
    for i in 0..side_len {
        let px = side_px[i];
        let lvl_usd = px * side_sz[i];
        let take = rem.min(lvl_usd);
        cost += take;
        coins += take / px.max(1e-9);
        rem -= take;
        levels += 1;
        if rem <= 1e-4 {
            break;
        }
    }

    if rem > notional_usd * 1e-12 || coins <= 0.0 {
        return empty;
    }

    let raw_vwap = cost / coins;
    let slip_bps = ((raw_vwap - mid).abs() / mid) * 10000.0;
    // Apply only network latency drift to fill price; explicit exchange fee_bps is accounted in fees_paid_usd
    let mult = if is_buy != 0 {
        1.0 + latency_drift_bps / 10000.0
    } else {
        1.0 - latency_drift_bps / 10000.0
    };
    let adj_px = raw_vwap * mult;

    let side_sign = if is_buy != 0 { 1 } else { -1 };
    let exec_score = evaluate_l2_microstructure(
        bid_depth_10,
        ask_depth_10,
        best_bid,
        best_ask,
        best_bid_sz,
        best_ask_sz,
        side_sign,
    );
    let tot_d = (bid_depth_10 + ask_depth_10).max(1e-9);
    let obi = (bid_depth_10 - ask_depth_10) / tot_d;
    let aligned_obi = obi * (if side_sign >= 0 { 1.0 } else { -1.0 });
    let micro_px =
        (best_bid * best_ask_sz + best_ask * best_bid_sz) / (best_bid_sz + best_ask_sz).max(1e-9);

    let fillable = if opp_depth >= min_10bps_depth_usd
        && slip_bps <= max_slippage_bps
        && aligned_obi >= -0.60
        && exec_score > 0.0
    {
        1
    } else {
        0
    };

    L2WalkResult {
        fillable,
        mid_px: mid,
        spread_bps,
        bid_depth_10bps_usd: bid_depth_10,
        ask_depth_10bps_usd: ask_depth_10,
        opposing_depth_10bps_usd: opp_depth,
        raw_vwap_px: raw_vwap,
        fee_and_latency_adjusted_px: adj_px,
        slippage_bps: slip_bps,
        obi,
        aligned_obi,
        micro_px,
        execution_score: exec_score,
        levels_consumed: levels,
    }
}

pub fn verify_amm_fill(
    spot_px_usd: f64,
    total_liquidity_usd: f64,
    bullet_usd: f64,
    is_buy: i32,
    is_solana: i32,
    lp_fee_bps: f64,
) -> AmmFillResult {
    if ![spot_px_usd, total_liquidity_usd, bullet_usd]
        .iter()
        .all(|v| v.is_finite() && *v > 0.0)
        || !lp_fee_bps.is_finite()
        || lp_fee_bps < 0.0
    {
        return AmmFillResult {
            fillable: 0,
            quote_reserve_usd: 0.0,
            effective_fill_px_usd: 0.0,
            one_way_friction_bps: 0.0,
            amm_impact_bps: 0.0,
            buy_fee_usd: 0.0,
        };
    }
    let quote_res = (total_liquidity_usd * 0.50).max(1.0);
    let amm_impact_bps = (2.0 * (bullet_usd / quote_res)) * 10000.0;
    let latency_bps = if is_solana != 0 { 65.0 } else { 45.0 };
    let gas_usd = if is_solana != 0 { 0.12 } else { 0.04 };
    let gas_bps = (gas_usd / bullet_usd.max(1.0)) * 10000.0;

    let total_bps = lp_fee_bps + amm_impact_bps + latency_bps + gas_bps;
    let fillable = if total_liquidity_usd >= 110_000.0 && total_bps <= 220.0 {
        1
    } else {
        0
    };
    // Apply AMM price impact + block latency drift to execution price; explicit LP fee + gas is accounted in fees_paid_usd
    let price_select_bps = amm_impact_bps + latency_bps;
    let eff_px = if is_buy != 0 {
        spot_px_usd * (1.0 + price_select_bps / 10000.0)
    } else {
        spot_px_usd * (1.0 - price_select_bps / 10000.0)
    };
    let buy_fee_usd = ((bullet_usd * (lp_fee_bps / 10000.0) + gas_usd) * 100.0).round() / 100.0;

    AmmFillResult {
        fillable,
        quote_reserve_usd: quote_res,
        effective_fill_px_usd: eff_px,
        one_way_friction_bps: total_bps,
        amm_impact_bps,
        buy_fee_usd,
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn native_book_slices_reject_mismatches_and_preserve_fills() {
        let bids = [99.95, 99.90];
        let asks = [100.05, 100.10];
        let sizes = [10.0, 10.0];
        let fill = walk_l2_book(crate::orderbook::L2BookInput {
            is_buy: 1,
            notional_usd: 100.0,
            b_px: &bids,
            b_sz: &sizes,
            a_px: &asks,
            a_sz: &sizes,
            max_slippage_bps: 20.0,
            min_10bps_depth_usd: 100.0,
            latency_drift_bps: 1.0,
        });
        assert_eq!(fill.fillable, 1);
        assert!((fill.raw_vwap_px - asks[0]).abs() < 1e-10);
        assert!(fill.fee_and_latency_adjusted_px > fill.raw_vwap_px);
        for (prices, amounts) in [(&bids[..], &sizes[..1]), (&[][..], &[][..])] {
            assert_eq!(
                walk_l2_book(crate::orderbook::L2BookInput {
                    is_buy: 1,
                    notional_usd: 100.0,
                    b_px: prices,
                    b_sz: amounts,
                    a_px: &asks,
                    a_sz: &sizes,
                    max_slippage_bps: 20.0,
                    min_10bps_depth_usd: 100.0,
                    latency_drift_bps: 1.0,
                })
                .fillable,
                0
            );
        }
    }
}
