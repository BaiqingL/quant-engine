//! Native Rust Core (`libweb3_quant_core.so`) for the Web3 Quant Dual-Engine Trading System.
//! Executes all hot-path trading logic in compiled native machine code:
//!   1. `rust_evaluate_perp_entry` — Perp whale consensus, contrarian loser boost, dynamic leader check & ATR sizing
//!   2. `rust_evaluate_perp_tick` — Mark-to-market, Step-1 (+1.3x ATR) ratchet, TP1 (+2.2x ATR) 50% lock,
//!      Super-Runner (+3.8x -> 0.85x ATR) tight trail, 10h stale scratch, SL/TP2 & Tokyo latency fee math
//!   3. `rust_evaluate_perp_limit` — 75m TTL expiry, +2.0% Runaway Cancel Gate, 1.5% Gap-Knife guard & Maker fill
//!   4. `rust_evaluate_spot_entry` — Cabal cluster sizing, <=85% blow-off top gate, -12% exhaustion limit & AMM verification
//!   5. `rust_evaluate_spot_tick` — 25% LP-Drain Front-Runner, +18% Winner Floor, +22% TP0 (35% trim), +55% TP1,
//!      +140% TP2, -18% Hard SL, 2.5h/5.0h time-stops & AMM/latency/Jito exit fee math
//!   6. `rust_walk_l2_book` & `rust_verify_amm_fill` — 5-level L2 orderbook VWAP walker + OBI & AMM reserve verifier
//!   7. `rust_compute_duality_sweep` — Cross-Pod Upswing/Downswing mode switch & Kamino/JitoSOL/HL Carry cash sweep
//!   8. `rust_io_uring_write_state` — Persistent thread-local Linux `io_uring` ring + atomic POSIX `/dev/shm` rename

#[repr(C)]
#[derive(Clone, Copy, Debug)]
pub struct PerpEntryDecisionC {
    pub action_code: i32, // 0 = REJECT, 1 = IMMEDIATE_FILL, 2 = QUEUE_RESTING_LIMIT
    pub leverage: f64,
    pub size_boost_mult: f64,
    pub margin_usd: f64,
    pub notional_usd: f64,
    pub recommended_entry_px: f64,
    pub stop_loss_px: f64,
    pub tp1_px: f64,
    pub breakeven_ratchet_px: f64,
    pub tp2_px: f64,
}

#[repr(C)]
#[derive(Clone, Copy, Debug)]
pub struct PerpTickResultC {
    pub action_code: i32, // 0 = HOLD, 1 = STEP1_RATCHET, 2 = TP1_TRIM_50PCT, 3 = CLOSE_SL, 4 = CLOSE_TP2, 5 = CLOSE_STALE_10H
    pub unrealized_pnl_usd: f64,
    pub margin_roi_pct: f64,
    pub peak_favor_px: f64,
    pub peak_favor_atr_mult: f64,
    pub current_atr_mult: f64,
    pub new_stop_loss_px: f64,
    pub new_margin_usd: f64,
    pub new_notional_usd: f64,
    pub new_size_coins: f64,
    pub gross_realized_pnl_usd: f64,
    pub fee_paid_usd: f64,
    pub net_realized_pnl_usd: f64,
    pub cash_returned_usd: f64,
}

#[repr(C)]
#[derive(Clone, Copy, Debug)]
pub struct LimitTickResultC {
    pub action_code: i32, // 0 = WAIT, 1 = FILL_LIMIT, -1 = CANCEL_RUNAWAY, -2 = CANCEL_TTL, -3 = CANCEL_GAP_KNIFE
    pub best_favorable_px: f64,
    pub runaway_pct: f64,
    pub expires_in_minutes: f64,
    pub maker_fee_usd: f64,
    pub size_coins: f64,
}

#[repr(C)]
#[derive(Clone, Copy, Debug)]
pub struct SpotTickResultC {
    pub action_code: i32, // 0 = HOLD, 1 = TRIM_TP0_35PCT, 2 = TRIM_TP1_50PCT, 3 = TRIM_TP2_50PCT, 4 = CLOSE_SL_OR_FLOOR, 5 = CLOSE_TIME_STOP, 6 = CLOSE_LP_DRAIN
    pub fraction_to_sell: f64,
    pub gain_pct: f64,
    pub peak_gain_pct: f64,
    pub peak_px_usd: f64,
    pub current_value_usd: f64,
    pub unrealized_pnl_usd: f64,
    pub new_stop_loss_px_usd: f64,
    pub stage1_5_locked: i32,
    pub stage2_locked: i32,
    pub cost_sold_usd: f64,
    pub gross_proceeds_usd: f64,
    pub sell_fee_usd: f64,
    pub net_proceeds_usd: f64,
    pub gross_realized_pnl_usd: f64,
    pub net_realized_pnl_usd: f64,
}

#[repr(C)]
#[derive(Clone, Copy, Debug)]
pub struct L2WalkResultC {
    pub fillable: i32,
    pub mid_px: f64,
    pub spread_bps: f64,
    pub bid_depth_10bps_usd: f64,
    pub ask_depth_10bps_usd: f64,
    pub opposing_depth_10bps_usd: f64,
    pub raw_vwap_px: f64,
    pub fee_and_latency_adjusted_px: f64,
    pub slippage_bps: f64,
    pub obi: f64,
    pub aligned_obi: f64,
    pub micro_px: f64,
    pub execution_score: f64,
    pub levels_consumed: i32,
}

#[repr(C)]
#[derive(Clone, Copy, Debug)]
pub struct AmmFillResultC {
    pub fillable: i32,
    pub quote_reserve_usd: f64,
    pub effective_fill_px_usd: f64,
    pub one_way_friction_bps: f64,
    pub amm_impact_bps: f64,
    pub buy_fee_usd: f64,
}

#[repr(C)]
#[derive(Clone, Copy, Debug)]
pub struct DualitySweepResultC {
    pub downswing_mode: i32,
    pub perp_short_ratio: f64,
    pub eff_min_liquidity_usd: f64,
    pub eff_min_buy_sell_ratio: f64,
    pub max_spot_slots: i32,
    pub kamino_usdc_swept_usd: f64,
    pub jitosol_swept_usd: f64,
    pub hl_carry_swept_usd: f64,
    pub total_idle_swept_usd: f64,
    pub annual_sweep_yield_usd: f64,
    pub accrued_tick_yield_usd: f64,
}

// =============================================================================
// 1. PERP ENTRY & SIGNAL EVALUATION IN RUST
// =============================================================================
#[no_mangle]
pub extern "C" fn rust_evaluate_perp_entry(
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
        tp2_px: 0.0,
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

// =============================================================================
// 2. PERP POSITION TICK & RATCHET LIFECYCLE IN RUST
// =============================================================================
#[no_mangle]
pub extern "C" fn rust_evaluate_perp_tick(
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

    // 1. Pre-TP1 Step-1 Ratchet (+1.3x ATR -> -0.8x ATR SL)
    if peak_atr_mult >= 1.3 && tp1_triggered == 0 {
        let step1_sl = safe_entry - dir * (0.8 * atr_abs);
        let updated_sl = if side_sign >= 0 { new_sl.max(step1_sl) } else { new_sl.min(step1_sl) };
        if (updated_sl - new_sl).abs() > 1e-8 || step1_triggered == 0 {
            new_sl = updated_sl;
            action_code = 1;
        }
    }

    // 2. TP1 at +2.2x ATR -> Trim 50%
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

    // 3. Post-TP1 Continuous Stepped Runner Trail (1.4x ATR, tightening to 0.85x ATR at >= 3.8x ATR)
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

    // 4. Check 10-Hour Stale Scratch, Stop-Loss, or TP2 Hit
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
    let stale_hit = hold_hours >= 10.0 && peak_atr_mult < 0.8 && current_atr_mult <= -1.0;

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

// =============================================================================
// 3. PERP RESTING LIMIT ORDER GUARD IN RUST
// =============================================================================
#[no_mangle]
pub extern "C" fn rust_evaluate_perp_limit(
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

// =============================================================================
// 4. SPOT POSITION TICK & MULTI-STAGE EXIT LIFECYCLE IN RUST
// =============================================================================
#[no_mangle]
pub extern "C" fn rust_evaluate_spot_tick(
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

    // 1. Live 25% AMM Pool Liquidity-Drain Front-Runner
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

// =============================================================================
// 5. L2 ORDERBOOK VWAP WALKER, OBI & AMM VERIFIER IN RUST
// =============================================================================
#[no_mangle]
pub extern "C" fn rust_walk_l2_book(
    is_buy: i32,
    notional_usd: f64,
    bid_prices: *const f64,
    bid_sizes: *const f64,
    bids_len: usize,
    ask_prices: *const f64,
    ask_sizes: *const f64,
    asks_len: usize,
    max_slippage_bps: f64,
    min_10bps_depth_usd: f64,
    fee_bps: f64,
    latency_drift_bps: f64,
) -> L2WalkResultC {
    let empty = L2WalkResultC {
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
    if bids_len == 0 || asks_len == 0 || bid_prices.is_null() || ask_prices.is_null() {
        return empty;
    }

    let b_px = unsafe { std::slice::from_raw_parts(bid_prices, bids_len) };
    let b_sz = unsafe { std::slice::from_raw_parts(bid_sizes, bids_len) };
    let a_px = unsafe { std::slice::from_raw_parts(ask_prices, asks_len) };
    let a_sz = unsafe { std::slice::from_raw_parts(ask_sizes, asks_len) };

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

    if rem > 1.0 || coins <= 0.0 {
        return empty;
    }

    let raw_vwap = cost / coins;
    let slip_bps = ((raw_vwap - mid).abs() / mid) * 10000.0;
    let total_friction_bps = fee_bps + latency_drift_bps;
    let mult = if is_buy != 0 {
        1.0 + total_friction_bps / 10000.0
    } else {
        1.0 - total_friction_bps / 10000.0
    };
    let adj_px = raw_vwap * mult;

    let side_sign = if is_buy != 0 { 1 } else { -1 };
    let exec_score = rust_evaluate_l2_microstructure(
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
    let micro_px = (best_bid * best_ask_sz + best_ask * best_bid_sz) / (best_bid_sz + best_ask_sz).max(1e-9);

    let fillable = if opp_depth >= min_10bps_depth_usd && slip_bps <= max_slippage_bps && aligned_obi >= -0.60 && exec_score > 0.0 {
        1
    } else {
        0
    };

    L2WalkResultC {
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

#[no_mangle]
pub extern "C" fn rust_verify_amm_fill(
    spot_px_usd: f64,
    total_liquidity_usd: f64,
    bullet_usd: f64,
    is_buy: i32,
    is_solana: i32,
    lp_fee_bps: f64,
) -> AmmFillResultC {
    let quote_res = (total_liquidity_usd * 0.50).max(1.0);
    let amm_impact_bps = (2.0 * (bullet_usd / quote_res)) * 10000.0;
    let latency_bps = if is_solana != 0 { 65.0 } else { 45.0 };
    let gas_usd = if is_solana != 0 { 0.12 } else { 0.04 };
    let gas_bps = (gas_usd / bullet_usd.max(1.0)) * 10000.0;

    let total_bps = lp_fee_bps + amm_impact_bps + latency_bps + gas_bps;
    let fillable = if total_liquidity_usd >= 110_000.0 && total_bps <= 220.0 { 1 } else { 0 };
    let eff_px = if is_buy != 0 {
        spot_px_usd * (1.0 + total_bps / 10000.0)
    } else {
        spot_px_usd * (1.0 - total_bps / 10000.0)
    };
    let buy_fee_usd = ((bullet_usd * (lp_fee_bps / 10000.0) + gas_usd) * 100.0).round() / 100.0;

    AmmFillResultC {
        fillable,
        quote_reserve_usd: quote_res,
        effective_fill_px_usd: eff_px,
        one_way_friction_bps: total_bps,
        amm_impact_bps,
        buy_fee_usd,
    }
}

// =============================================================================
// 6. CROSS-POD DUALITY MODE & IDLE CASH SWEEP IN RUST
// =============================================================================
#[no_mangle]
pub extern "C" fn rust_compute_duality_sweep(
    short_perps_count: i32,
    total_perps_count: i32,
    downswing_trigger_ratio: f64,
    idle_perp_usd: f64,
    idle_sol_spot_usd: f64,
    idle_base_spot_usd: f64,
    short_perp_notional_usd: f64,
    dt_hours: f64,
) -> DualitySweepResultC {
    let short_ratio = if total_perps_count > 0 {
        (short_perps_count as f64) / (total_perps_count as f64)
    } else {
        0.50
    };
    let downswing = if short_ratio >= downswing_trigger_ratio { 1 } else { 0 };
    let eff_liq = if downswing != 0 { 180_000.0 } else { 110_000.0 };
    let eff_bs = if downswing != 0 { 1.65 } else { 1.30 };
    let max_slots = if downswing != 0 { 3 } else { 12 };

    let kamino = ((idle_sol_spot_usd.max(0.0) * 0.70 + idle_base_spot_usd.max(0.0)) * 100.0).round() / 100.0;
    let jito = ((idle_sol_spot_usd.max(0.0) * 0.30) * 100.0).round() / 100.0;
    let hl_carry = (idle_perp_usd.max(0.0) * 100.0).round() / 100.0;
    let total_swept = ((kamino + jito + hl_carry) * 100.0).round() / 100.0;

    let annual_sweep = ((kamino * 0.0845 + jito * 0.0486 + hl_carry * 0.0730) * 100.0).round() / 100.0;
    let perp_funding_annual = short_perp_notional_usd.max(0.0) * 0.1095;
    let hourly_carry = (annual_sweep + perp_funding_annual) / (365.0 * 24.0);
    let accrued_tick = ((hourly_carry * dt_hours.clamp(0.0, 2.0)) * 10000.0).round() / 10000.0;

    DualitySweepResultC {
        downswing_mode: downswing,
        perp_short_ratio: short_ratio,
        eff_min_liquidity_usd: eff_liq,
        eff_min_buy_sell_ratio: eff_bs,
        max_spot_slots: max_slots,
        kamino_usdc_swept_usd: kamino,
        jitosol_swept_usd: jito,
        hl_carry_swept_usd: hl_carry,
        total_idle_swept_usd: total_swept,
        annual_sweep_yield_usd: annual_sweep,
        accrued_tick_yield_usd: accrued_tick,
    }
}

#[no_mangle]
pub extern "C" fn rust_evaluate_l2_microstructure(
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

// =============================================================================
// 7. LINUX IO_URING ASYNC STATE WRITER WITH ATOMIC RENAME
// =============================================================================
#[cfg(target_os = "linux")]
mod linux_uring {
    use std::cell::RefCell;
    use std::fs::OpenOptions;
    use std::os::unix::io::AsRawFd;
    use std::ptr;

    const SYS_IO_URING_SETUP: usize = 425;
    const SYS_IO_URING_ENTER: usize = 426;
    const IORING_OP_WRITE: u8 = 23;
    const IORING_ENTER_GETEVENTS: u32 = 1;

    #[repr(C)]
    #[derive(Default)]
    struct IoSqRingOffsets {
        head: u32, tail: u32, ring_mask: u32, ring_entries: u32,
        flags: u32, dropped: u32, array: u32, resv1: u32, user_addr: u64,
    }

    #[repr(C)]
    #[derive(Default)]
    struct IoCqRingOffsets {
        head: u32, tail: u32, ring_mask: u32, ring_entries: u32,
        overflow: u32, cqes: u32, flags: u32, resv1: u32, user_addr: u64,
    }

    #[repr(C)]
    #[derive(Default)]
    struct IoUringParams {
        sq_entries: u32, cq_entries: u32, flags: u32, sq_thread_cpu: u32,
        sq_thread_idle: u32, features: u32, wq_fd: u32, resv: [u32; 3],
        sq_off: IoSqRingOffsets, cq_off: IoCqRingOffsets,
    }

    #[repr(C)]
    struct IoUringSqe {
        opcode: u8, flags: u8, ioprio: u16, fd: i32, off: u64, addr: u64,
        len: u32, rw_flags: u32, user_data: u64, buf_index: u16,
        personality: u16, splice_fd_in: i32, pad2: [u64; 2],
    }

    extern "C" {
        fn syscall(num: usize, ...) -> isize;
        fn mmap(addr: *mut u8, length: usize, prot: i32, flags: i32, fd: i32, offset: i64) -> *mut u8;
    }

    const PROT_READ_WRITE: i32 = 0x1 | 0x2;
    const MAP_SHARED_POPULATE: i32 = 0x01 | 0x08000;

    struct PersistentRing {
        ring_fd: i32,
        sq_ptr: *mut u8,
        cq_ptr: *mut u8,
        sqes_ptr: *mut IoUringSqe,
        params: IoUringParams,
    }

    impl PersistentRing {
        unsafe fn new() -> Result<Self, i32> {
            let mut params = IoUringParams::default();
            let fd = syscall(SYS_IO_URING_SETUP, 8u32, &mut params as *mut IoUringParams) as i32;
            if fd < 0 {
                return Err(-10);
            }
            let sq_sz = (params.sq_off.array as usize) + (params.sq_entries as usize) * 4;
            let cq_sz = (params.cq_off.cqes as usize) + (params.cq_entries as usize) * 16;
            let sq_ptr = mmap(ptr::null_mut(), sq_sz, PROT_READ_WRITE, MAP_SHARED_POPULATE, fd, 0);
            let cq_ptr = mmap(ptr::null_mut(), cq_sz, PROT_READ_WRITE, MAP_SHARED_POPULATE, fd, 0x8000000);
            let sqes_ptr = mmap(
                ptr::null_mut(),
                (params.sq_entries as usize) * std::mem::size_of::<IoUringSqe>(),
                PROT_READ_WRITE,
                MAP_SHARED_POPULATE,
                fd,
                0x10000000,
            ) as *mut IoUringSqe;
            Ok(Self { ring_fd: fd, sq_ptr, cq_ptr, sqes_ptr, params })
        }

        unsafe fn submit_write(&self, fd: i32, data: &[u8]) -> Result<(), i32> {
            let sq_tail_ptr = self.sq_ptr.add(self.params.sq_off.tail as usize) as *mut u32;
            let sq_mask = *(self.sq_ptr.add(self.params.sq_off.ring_mask as usize) as *const u32);
            let sq_array = self.sq_ptr.add(self.params.sq_off.array as usize) as *mut u32;

            let tail = *sq_tail_ptr;
            let idx = tail & sq_mask;
            let sqe = &mut *self.sqes_ptr.add(idx as usize);
            *sqe = std::mem::zeroed();
            sqe.opcode = IORING_OP_WRITE;
            sqe.fd = fd;
            sqe.addr = data.as_ptr() as u64;
            sqe.len = data.len() as u32;
            sqe.user_data = 1;

            *sq_array.add(idx as usize) = idx;
            std::sync::atomic::fence(std::sync::atomic::Ordering::Release);
            *sq_tail_ptr = tail.wrapping_add(1);

            let ret = syscall(SYS_IO_URING_ENTER, self.ring_fd, 1u32, 1u32, IORING_ENTER_GETEVENTS, ptr::null::<u8>(), 0usize);
            if ret < 0 {
                return Err(-11);
            }
            let cq_head_ptr = self.cq_ptr.add(self.params.cq_off.head as usize) as *mut u32;
            *cq_head_ptr = (*cq_head_ptr).wrapping_add(1);
            Ok(())
        }
    }

    thread_local! {
        static THREAD_RING: RefCell<Option<PersistentRing>> = RefCell::new(None);
    }

    pub fn uring_write_file(path: &str, data: &[u8]) -> Result<u64, i32> {
        let t0 = std::time::Instant::now();
        let file = OpenOptions::new()
            .create(true)
            .write(true)
            .truncate(true)
            .open(path)
            .map_err(|_| -1)?;
        let fd = file.as_raw_fd();

        THREAD_RING.with(|cell| {
            let mut opt = cell.borrow_mut();
            if opt.is_none() {
                *opt = Some(unsafe { PersistentRing::new()? });
            }
            if let Some(ref ring) = *opt {
                unsafe { ring.submit_write(fd, data)? };
            }
            Ok(t0.elapsed().as_nanos() as u64)
        })
    }
}

#[no_mangle]
pub extern "C" fn rust_io_uring_write_state(
    path_ptr: *const u8,
    path_len: usize,
    data_ptr: *const u8,
    data_len: usize,
) -> i64 {
    if path_ptr.is_null() || data_ptr.is_null() || path_len == 0 {
        return -1;
    }
    let path_slice = unsafe { std::slice::from_raw_parts(path_ptr, path_len) };
    let data_slice = unsafe { std::slice::from_raw_parts(data_ptr, data_len) };
    let path_str = match std::str::from_utf8(path_slice) {
        Ok(s) => s,
        Err(_) => return -2,
    };

    #[cfg(target_os = "linux")]
    {
        let pid = std::process::id();
        let ns_id = std::time::SystemTime::now()
            .duration_since(std::time::UNIX_EPOCH)
            .map(|d| d.as_nanos())
            .unwrap_or(0);
        let shm_tmp = format!("/dev/shm/q5_portfolio_state.json.{}.{}.tmp", pid, ns_id);
        if linux_uring::uring_write_file(&shm_tmp, data_slice).is_ok() {
            let _ = std::fs::rename(&shm_tmp, "/dev/shm/q5_portfolio_state.json");
        }
        let tmp_path = format!("{}.{}.{}.uring.tmp", path_str, pid, ns_id);
        match linux_uring::uring_write_file(&tmp_path, data_slice) {
            Ok(ns) => {
                let _ = std::fs::rename(&tmp_path, path_str);
                ns as i64
            }
            Err(code) => code as i64,
        }
    }
    #[cfg(not(target_os = "linux"))]
    {
        -99
    }
}
