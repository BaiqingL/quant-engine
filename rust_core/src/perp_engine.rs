//! Perpetuals Engine (`Perps Engine`):
//!   - Whale consensus & Toxic Loser contrarian entry evaluation
//!   - Mark-to-market tick evaluation, Step-1 (+1.3x ATR) ratchet, TP1 (+2.2x ATR) 50% lock,
//!     Super-Runner (+3.8x -> 0.85x ATR) tight trail, 10h stale scratch, and fee/latency math
//!   - Resting pullback limit order TTL expiry (75m) & Runaway Cancel Gate (+2.0%)

use crate::types::{LimitTickResultC, PerpEntryDecisionC, PerpTickResultC};

pub fn evaluate_perp_entry(
    side_sign: i32,
    is_tier1_major: i32,
    mark_px: f64,
    whale_vwap_px: f64,
    pf_consensus_ratio: f64,
    aligned_elites_count: i32,
    shadow_vaults_aligned: i32,
    same_side_losers: i32,
    opp_side_loser_usd: f64,
    funding_annual_pct: f64,
    atr_14h_pct: f64,
    open_interest_usd: f64,
    volume_24h_usd: f64,
    base_margin_usd: f64,
) -> PerpEntryDecisionC {
    // -9 rejects malformed observations; callers must preserve position state.
    if [mark_px, whale_vwap_px, pf_consensus_ratio, opp_side_loser_usd, funding_annual_pct, atr_14h_pct, open_interest_usd, volume_24h_usd, base_margin_usd].iter().any(|v| !v.is_finite())
        || [mark_px, whale_vwap_px, atr_14h_pct, open_interest_usd, volume_24h_usd, base_margin_usd].iter().any(|v| *v <= 0.0)
        || ![-1, 1].contains(&side_sign) || !(0.0..=1.0).contains(&pf_consensus_ratio) || opp_side_loser_usd < 0.0 {
        return PerpEntryDecisionC { action_code: -9, ..Default::default() };
    }

    let zero = PerpEntryDecisionC {
        action_code: 0,
        leverage: 0.0,
        size_boost_mult: 0.0,
        margin_usd: 0.0,
        notional_usd: 0.0,
        recommended_entry_px: 0.0,
        stop_loss_px: 0.0,
        tp1_px: 0.0,
        breakeven_ratchet_px: 0.0,
        tp2_px: f64:: default(),
    };

    if mark_px <= 0.0 || open_interest_usd < 10_000_000.0 || volume_24h_usd < 3_000_000.0 {
        return zero;
    }
    if aligned_elites_count < 2 && shadow_vaults_aligned < 1 {
        return zero;
    }
    if pf_consensus_ratio < 0.80 {
        return zero;
    }
    if same_side_losers >= 2 && shadow_vaults_aligned == 0 {
        return zero;
    }

    // Duality Rule: Weak Altcoins are Short-Only; Longs allowed only on Tier-1 Majors or >=85% consensus (3+ elites)
    if side_sign > 0 && is_tier1_major == 0 && pf_consensus_ratio < 0.85 && aligned_elites_count < 3 {
        return zero;
    }

    let dir = if side_sign >= 0 { 1.0 } else { -1.0 };
    let dist_pct = ((mark_px - whale_vwap_px) / whale_vwap_px.max(1e-9)) * dir;

    let (action_code, rec_px) = if (-0.025..=0.0025).contains(&dist_pct) {
        (1, mark_px)
    } else if dist_pct > 0.0025 && dist_pct <= 0.020 {
        (2, whale_vwap_px * (1.0 - 0.0015 * dir))
    } else {
        return zero;
    };

    let earns_funding = (side_sign < 0 && funding_annual_pct >= 8.0) || (side_sign > 0 && funding_annual_pct <= 5.0);
    let losers_trapped = opp_side_loser_usd >= 25_000.0;
    let boost = if earns_funding && losers_trapped {
        1.35
    } else if earns_funding || losers_trapped {
        1.25
    } else {
        1.00
    };

    let eff_atr = atr_14h_pct.max(0.0045);
    let lev = ((0.048 / eff_atr).clamp(3.0, 6.0) * 10.0).round() / 10.0;
    let margin = (base_margin_usd * boost * 100.0).round() / 100.0;
    let notional = (margin * lev * 100.0).round() / 100.0;

    let sl_pct = (2.8 * eff_atr).clamp(0.024, 0.068);
    let tp1_pct = (2.2 * eff_atr).max(0.018);
    let be_pct = 0.30 * eff_atr;
    let tp2_pct = (5.5 * eff_atr).clamp(0.055, 0.220);

    PerpEntryDecisionC {
        action_code,
        leverage: lev,
        size_boost_mult: boost,
        margin_usd: margin,
        notional_usd: notional,
        recommended_entry_px: rec_px,
        stop_loss_px: rec_px * (1.0 - sl_pct * dir),
        tp1_px: rec_px * (1.0 + tp1_pct * dir),
        breakeven_ratchet_px: rec_px * (1.0 + be_pct * dir),
        tp2_px: rec_px * (1.0 + tp2_pct * dir),
    }
}

pub fn evaluate_perp_tick(
    side_sign: i32,
    entry_px: f64,
    mark_px: f64,
    prev_peak_favor_px: f64,
    cur_stop_loss_px: f64,
    tp1_px: f64,
    breakeven_px: f64,
    tp2_px: f64,
    margin_usd: f64,
    leverage: f64,
    hourly_atr_pct: f64,
    tp1_triggered: i32,
    step1_triggered: i32,
    hold_hours: f64,
    taker_fee_bps: f64,
    latency_drift_bps: f64,
) -> PerpTickResultC {
    // -9 rejects malformed observations; callers must preserve position state.
    if [entry_px, mark_px, prev_peak_favor_px, cur_stop_loss_px, tp1_px, breakeven_px, tp2_px, margin_usd, leverage, hourly_atr_pct, hold_hours, taker_fee_bps, latency_drift_bps].iter().any(|v| !v.is_finite())
        || [entry_px, mark_px, prev_peak_favor_px, margin_usd, leverage, hourly_atr_pct].iter().any(|v| *v <= 0.0)
        || ![-1, 1].contains(&side_sign) || [cur_stop_loss_px, tp1_px, breakeven_px, tp2_px, hold_hours, taker_fee_bps, latency_drift_bps].iter().any(|v| *v < 0.0) {
        return PerpTickResultC { action_code: -9, ..Default::default() };
    }

    let dir = if side_sign >= 0 { 1.0 } else { -1.0 };
    let safe_entry = entry_px.max(1e-9);
    let price_chg_pct = ((mark_px - safe_entry) / safe_entry) * dir;
    let margin_roi = price_chg_pct * leverage;
    let upnl = (margin_usd * margin_roi * 100.0).round() / 100.0;
    let margin_roi_pct = (margin_roi * 10000.0).round() / 100.0;

    let atr_abs = if tp1_px > 0.0 {
        ((tp1_px - safe_entry).abs() / 2.2).max(safe_entry * 0.002)
    } else {
        (safe_entry * (hourly_atr_pct / 100.0)).max(safe_entry * 0.002)
    };

    let peak_favor_px = if side_sign >= 0 {
        prev_peak_favor_px.max(mark_px)
    } else {
        prev_peak_favor_px.min(mark_px)
    };
    let peak_atr_mult = (((peak_favor_px - safe_entry) * dir) / atr_abs * 100.0).round() / 100.0;
    let current_atr_mult = (((mark_px - safe_entry) * dir) / atr_abs * 100.0).round() / 100.0;

    let mut new_sl = cur_stop_loss_px;
    let mut action_code = 0;
    let mut new_margin = margin_usd;
    let mut new_notional = (margin_usd * leverage * 100.0).round() / 100.0;
    let mut new_size = (new_notional / mark_px.max(1e-9) * 1e6).round() / 1e6;
    let mut out_upnl = upnl;
    let mut gross_rpnl = 0.0;
    let mut fee_usd = 0.0;
    let mut net_rpnl = 0.0;
    let mut cash_ret = 0.0;

    if peak_atr_mult >= 1.3 && tp1_triggered == 0 {
        let step1_sl = safe_entry - dir * (0.8 * atr_abs);
        let updated_sl = if side_sign >= 0 { new_sl.max(step1_sl) } else { new_sl.min(step1_sl) };
        if (updated_sl - new_sl).abs() > 1e-8 || step1_triggered == 0 {
            new_sl = updated_sl;
            action_code = 1;
        }
    }

    if tp1_px > 0.0 && tp1_triggered == 0 {
        let tp1_hit = if side_sign >= 0 { mark_px >= tp1_px } else { mark_px <= tp1_px };
        if tp1_hit {
            action_code = 2;
            new_sl = if breakeven_px > 0.0 { breakeven_px } else { safe_entry + dir * 0.3 * atr_abs };
            let trim_margin = (margin_usd * 0.50 * 100.0).round() / 100.0;
            let trim_notional = (new_notional * 0.50 * 100.0).round() / 100.0;
            fee_usd = (trim_notional * (taker_fee_bps / 10000.0) * 100.0).round() / 100.0;
            gross_rpnl = (upnl * 0.50 * 100.0).round() / 100.0;
            net_rpnl = ((gross_rpnl - fee_usd) * 100.0).round() / 100.0;
            cash_ret = ((trim_margin + net_rpnl).max(0.0) * 100.0).round() / 100.0;
            new_margin = ((margin_usd - trim_margin) * 100.0).round() / 100.0;
            new_notional = ((new_margin * leverage) * 100.0).round() / 100.0;
            new_size = (new_notional / mark_px.max(1e-9) * 1e6).round() / 1e6;
            out_upnl = ((upnl - gross_rpnl) * 100.0).round() / 100.0;
            return PerpTickResultC {
                action_code,
                unrealized_pnl_usd: out_upnl,
                margin_roi_pct,
                peak_favor_px,
                peak_favor_atr_mult: peak_atr_mult,
                current_atr_mult,
                new_stop_loss_px: new_sl,
                new_margin_usd: new_margin,
                new_notional_usd: new_notional,
                new_size_coins: new_size,
                gross_realized_pnl_usd: gross_rpnl,
                fee_paid_usd: fee_usd,
                net_realized_pnl_usd: net_rpnl,
                cash_returned_usd: cash_ret,
            };
        }
    }

    if tp1_triggered != 0 {
        let trail_mult = if peak_atr_mult >= 3.8 { 0.85 } else { 1.4 };
        let trail_sl = peak_favor_px - dir * (trail_mult * atr_abs);
        let be = if breakeven_px > 0.0 { breakeven_px } else { safe_entry + dir * 0.3 * atr_abs };
        new_sl = if side_sign >= 0 {
            new_sl.max(be).max(trail_sl)
        } else {
            new_sl.min(be).min(trail_sl)
        };
    }

    let sl_hit = if new_sl > 0.0 {
        if side_sign >= 0 { mark_px <= new_sl } else { mark_px >= new_sl }
    } else {
        false
    };
    let tp2_hit = if tp2_px > 0.0 {
        if side_sign >= 0 { mark_px >= tp2_px } else { mark_px <= tp2_px }
    } else {
        false
    };
    // Lopez de Prado (2018, Advances in Financial Machine Learning, Ch. 3 Triple-Barrier Method)
    // & Garleanu & Pedersen (2013, Journal of Finance 68(6), 2309-2340):
    // Vertical barrier calibrated to 36.0h macro whale signal half-life; never scratch at 10h inside normal ATR noise.
    let stale_hit = hold_hours >= 36.0 && peak_atr_mult < 0.6 && current_atr_mult <= -1.6;

    if stale_hit || sl_hit || margin_roi <= -0.30 || tp2_hit || margin_roi >= 1.00 {
        action_code = if stale_hit {
            5
        } else if tp2_hit || margin_roi >= 1.00 {
            4
        } else {
            3
        };
        let exit_bps = taker_fee_bps + latency_drift_bps;
        fee_usd = (new_notional * (exit_bps / 10000.0) * 100.0).round() / 100.0;
        gross_rpnl = upnl;
        net_rpnl = ((gross_rpnl - fee_usd) * 100.0).round() / 100.0;
        cash_ret = ((margin_usd + net_rpnl).max(0.0) * 100.0).round() / 100.0;
    }

    PerpTickResultC {
        action_code,
        unrealized_pnl_usd: out_upnl,
        margin_roi_pct,
        peak_favor_px,
        peak_favor_atr_mult: peak_atr_mult,
        current_atr_mult,
        new_stop_loss_px: new_sl,
        new_margin_usd: new_margin,
        new_notional_usd: new_notional,
        new_size_coins: new_size,
        gross_realized_pnl_usd: gross_rpnl,
        fee_paid_usd: fee_usd,
        net_realized_pnl_usd: net_rpnl,
        cash_returned_usd: cash_ret,
    }
}

pub fn evaluate_perp_limit(
    side_sign: i32,
    limit_px: f64,
    mark_px: f64,
    prev_best_favorable_px: f64,
    tp1_px: f64,
    age_seconds: f64,
    ttl_seconds: f64,
    max_runaway_cancel_pct: f64,
    max_gap_overshoot_pct: f64,
    margin_usd: f64,
    leverage: f64,
    maker_fee_bps: f64,
) -> LimitTickResultC {
    // -9 rejects malformed observations; callers must preserve position state.
    if [limit_px, mark_px, prev_best_favorable_px, tp1_px, age_seconds, ttl_seconds, max_runaway_cancel_pct, max_gap_overshoot_pct, margin_usd, leverage, maker_fee_bps].iter().any(|v| !v.is_finite())
        || [limit_px, mark_px, prev_best_favorable_px, ttl_seconds, max_runaway_cancel_pct, max_gap_overshoot_pct, margin_usd, leverage].iter().any(|v| *v <= 0.0)
        || ![-1, 1].contains(&side_sign) || [tp1_px, age_seconds, maker_fee_bps].iter().any(|v| *v < 0.0) {
        return LimitTickResultC { action_code: -9, ..Default::default() };
    }

    let dir = if side_sign >= 0 { 1.0 } else { -1.0 };
    let best_fav = if side_sign >= 0 {
        prev_best_favorable_px.max(mark_px)
    } else {
        prev_best_favorable_px.min(mark_px)
    };
    let runaway_pct = ((best_fav - limit_px) / limit_px.max(1e-9)) * dir;
    let expires_in_min = ((ttl_seconds - age_seconds).max(0.0) / 60.0 * 10.0).round() / 10.0;

    let hit_tp1 = if tp1_px > 0.0 {
        if side_sign >= 0 { best_fav >= tp1_px } else { best_fav <= tp1_px }
    } else {
        false
    };

    if runaway_pct >= max_runaway_cancel_pct || hit_tp1 {
        return LimitTickResultC {
            action_code: -1,
            best_favorable_px: best_fav,
            runaway_pct,
            expires_in_minutes: expires_in_min,
            maker_fee_usd: 0.0,
            size_coins: 0.0,
        };
    }

    if age_seconds >= ttl_seconds {
        return LimitTickResultC {
            action_code: -2,
            best_favorable_px: best_fav,
            runaway_pct,
            expires_in_minutes: 0.0,
            maker_fee_usd: 0.0,
            size_coins: 0.0,
        };
    }

    let crossed = if side_sign >= 0 { mark_px <= limit_px } else { mark_px >= limit_px };
    if crossed {
        let overshoot_pct = ((limit_px - mark_px) / limit_px.max(1e-9)) * dir;
        if overshoot_pct > max_gap_overshoot_pct {
            return LimitTickResultC {
                action_code: -3,
                best_favorable_px: best_fav,
                runaway_pct,
                expires_in_minutes: expires_in_min,
                maker_fee_usd: 0.0,
                size_coins: 0.0,
            };
        }
        let notional = margin_usd * leverage;
        let fee = (notional * (maker_fee_bps / 10000.0) * 100.0).round() / 100.0;
        let sz = (notional / limit_px.max(1e-9) * 1e6).round() / 1e6;
        return LimitTickResultC {
            action_code: 1,
            best_favorable_px: best_fav,
            runaway_pct,
            expires_in_minutes: expires_in_min,
            maker_fee_usd: fee,
            size_coins: sz,
        };
    }

    LimitTickResultC {
        action_code: 0,
        best_favorable_px: best_fav,
        runaway_pct,
        expires_in_minutes: expires_in_min,
        maker_fee_usd: 0.0,
        size_coins: 0.0,
    }
}
