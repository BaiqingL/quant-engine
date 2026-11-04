//! Spot Engine (`Spot Engine`):
//!   - Mark-to-market tick evaluation for Solana & Base DEX positions
//!   - Live 25% AMM Pool Liquidity-Drain Front-Runner
//!   - Stage-1.5 Winner Profit Floor (+18% -> +3.5%) & Stage-2 Peak Trail (+35% -> 0.84x)
//!   - Multi-tranche exits: TP0 (+22% -> 35% trim), TP1 (+55% -> 50% trim), TP2 (+140% -> 50% trim)
//!   - -18% Hard Stop-Loss, 2.5h Stale Eviction, 5.0h Slow-Grinder Harvester & AMM/Jito fee math

use crate::types::SpotTickResultC;

pub fn evaluate_spot_tick(
    is_solana: i32,
    entry_px: f64,
    cur_px: f64,
    prev_peak_px: f64,
    prev_peak_gain_pct: f64,
    cur_sl_px: f64,
    remaining_cost_usd: f64,
    entry_liquidity_usd: f64,
    live_liquidity_usd: f64,
    hold_hours: f64,
    tp0_triggered: i32,
    tp1_triggered: i32,
    tp2_triggered: i32,
    stage1_5_locked: i32,
    stage2_locked: i32,
) -> SpotTickResultC {
    // -9 rejects malformed observations; callers must preserve position state.
    if [entry_px, cur_px, prev_peak_px, prev_peak_gain_pct, cur_sl_px, remaining_cost_usd, entry_liquidity_usd, live_liquidity_usd, hold_hours].iter().any(|v| !v.is_finite())
        || [entry_px, cur_px, prev_peak_px, remaining_cost_usd, entry_liquidity_usd, live_liquidity_usd].iter().any(|v| *v <= 0.0)
        || hold_hours < 0.0 || cur_sl_px < 0.0 {
        return SpotTickResultC { action_code: -9, ..Default::default() };
    }

    let safe_entry = entry_px.max(1e-12);
    let implied_prev_peak = safe_entry * (1.0 + prev_peak_gain_pct / 100.0);
    let peak_px = prev_peak_px.max(implied_prev_peak).max(cur_px);
    let gain = (cur_px - safe_entry) / safe_entry;
    let gain_pct = (gain * 10000.0).round() / 100.0;
    let peak_gain_pct = (prev_peak_gain_pct.max(((peak_px - safe_entry) / safe_entry) * 100.0) * 100.0).round() / 100.0;
    let cur_val = (remaining_cost_usd * (1.0 + gain) * 100.0).round() / 100.0;
    let upnl = ((cur_val - remaining_cost_usd) * 100.0).round() / 100.0;

    let mut new_sl = if cur_sl_px > 0.0 { cur_sl_px } else { safe_entry * 0.82 };
    let mut s15 = stage1_5_locked;
    let mut s2 = stage2_locked;

    if peak_gain_pct >= 18.0 {
        let floor_px = safe_entry * 1.035;
        if floor_px > new_sl {
            new_sl = floor_px;
        }
        s15 = 1;
    }
    if peak_gain_pct >= 35.0 {
        let trail_84 = peak_px * 0.84;
        if trail_84 > new_sl {
            new_sl = trail_84;
        }
        s2 = 1;
    }

    let mut action_code = 0;
    let mut frac = 0.0;

    if entry_liquidity_usd > 20_000.0 && live_liquidity_usd > 0.0 && live_liquidity_usd <= entry_liquidity_usd * 0.75 {
        action_code = 6;
        frac = 1.0;
    } else if (hold_hours >= 2.5 && peak_gain_pct < 12.0 && gain < 0.03) || (hold_hours >= 5.0 && gain < 0.35) {
        action_code = 5;
        frac = 1.0;
    } else if cur_px <= new_sl || gain <= -0.18 || (peak_gain_pct >= 22.0 && gain <= 0.04) {
        action_code = 4;
        frac = 1.0;
    } else if tp1_triggered != 0 && ((peak_px - cur_px) / peak_px.max(1e-12)) >= 0.16 {
        action_code = 4;
        frac = 1.0;
    } else if gain >= 1.40 && tp2_triggered == 0 {
        action_code = 3;
        frac = 0.50;
    } else if gain >= 0.55 && tp1_triggered == 0 {
        action_code = 2;
        frac = 0.50;
    } else if (gain >= 0.22 || peak_gain_pct >= 22.0) && gain >= 0.08 && tp0_triggered == 0 {
        action_code = 1;
        frac = 0.35;
    }

    let mut cost_sold = 0.0;
    let mut gross_proc = 0.0;
    let mut sell_fee = 0.0;
    let mut net_proc = 0.0;
    let mut gross_rpnl = 0.0;
    let mut net_rpnl = 0.0;

    if action_code != 0 && frac > 0.0 {
        cost_sold = (remaining_cost_usd * frac * 100.0).round() / 100.0;
        gross_proc = (cost_sold * (1.0 + gain) * 100.0).round() / 100.0;
        let liq = live_liquidity_usd.max(entry_liquidity_usd).max(25_000.0);
        let amm_impact = gross_proc / (2.0 * liq);
        let lat_drift = if is_solana != 0 { 0.0065 } else { 0.0045 };
        let gas = if is_solana != 0 { 0.12 } else { 0.03 };
        sell_fee = ((gross_proc * (0.0030 + amm_impact + lat_drift) + gas) * 100.0).round() / 100.0;
        net_proc = ((gross_proc - sell_fee).max(0.0) * 100.0).round() / 100.0;
        gross_rpnl = ((gross_proc - cost_sold) * 100.0).round() / 100.0;
        net_rpnl = ((net_proc - cost_sold) * 100.0).round() / 100.0;
    }

    SpotTickResultC {
        action_code,
        fraction_to_sell: frac,
        gain_pct,
        peak_gain_pct,
        peak_px_usd: peak_px,
        current_value_usd: cur_val,
        unrealized_pnl_usd: upnl,
        new_stop_loss_px_usd: new_sl,
        stage1_5_locked: s15,
        stage2_locked: s2,
        cost_sold_usd: cost_sold,
        gross_proceeds_usd: gross_proc,
        sell_fee_usd: sell_fee,
        net_proceeds_usd: net_proc,
        gross_realized_pnl_usd: gross_rpnl,
        net_realized_pnl_usd: net_rpnl,
    }
}
