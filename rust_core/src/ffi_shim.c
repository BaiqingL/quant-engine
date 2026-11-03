#include <math.h>
#include <stdint.h>

typedef struct {
    int32_t regime_code;
    double weight_s1_vaults;
    double weight_s2_perps;
    double weight_s3_spot;
    double weight_s4_poly;
    double weight_s5_yield;
    double hl_cross_margin_mult;
    double hlp_ratchet_skim_rate;
} RegimeDecisionC;

typedef struct {
    int32_t action_code;
    double leverage;
    double size_boost_mult;
    double total_margin_usd;
    double tranche1_immediate_usd;
    double tranche2_limit_usd;
    double limit_entry_px;
    double stop_loss_px;
    double tp1_2_2_atr_px;
    double breakeven_ratchet_px;
    double tp2_trail_px;
} PerpSignalDecisionC;

typedef struct {
    int32_t action_code;
    double crowded_rt_cost_pct;
    double dynamic_bullet_usd;
    double recommended_entry_px;
    double tp1_80pct_px;
    double tp2_200pct_px;
    double hard_sl_35pct_px;
    double adaptive_jito_tip_sol;
} SpotSignalDecisionC;

static inline double clamp_f64(double v, double lo, double hi) {
    if (v < lo) return lo;
    if (v > hi) return hi;
    return v;
}

static inline double max_f64(double a, double b) {
    return a > b ? a : b;
}

RegimeDecisionC rust_classify_regime_r4(
    double btc_trend_20d,
    double alt_vs_btc_spread_7d,
    double sol_7d_ret,
    double sol_up_freq_7d,
    double realized_vol_14d
) {
    int32_t code = 0;
    double s1 = 0.25, s2 = 0.18, s3 = 0.35, s4 = 0.15, s5 = 0.07, skim = 0.42;

    if (btc_trend_20d <= -0.025 && sol_up_freq_7d <= 0.29) {
        code = 4; s1 = 0.12; s2 = 0.44; s3 = 0.05; s4 = 0.19; s5 = 0.20; skim = 0.28;
    } else if (alt_vs_btc_spread_7d >= 0.045 ||
               (alt_vs_btc_spread_7d >= 0.018 && btc_trend_20d < 0.035 && sol_up_freq_7d >= 0.35)) {
        code = 2; s1 = 0.06; s2 = 0.14; s3 = 0.50; s4 = 0.18; s5 = 0.12; skim = 0.45;
    } else if ((realized_vol_14d >= 0.030 && btc_trend_20d < 0.0 && sol_up_freq_7d >= 0.35) ||
               (alt_vs_btc_spread_7d >= 0.015 && sol_up_freq_7d <= 0.29)) {
        code = 3; s1 = 0.05; s2 = 0.08; s3 = 0.45; s4 = 0.28; s5 = 0.14; skim = 0.32;
    } else if (btc_trend_20d >= 0.004 && sol_up_freq_7d >= 0.35 &&
               (sol_7d_ret >= 0.025 || btc_trend_20d >= 0.040)) {
        code = 1; s1 = 0.32; s2 = 0.06; s3 = 0.45; s4 = 0.10; s5 = 0.07; skim = 0.45;
    }

    double hl_cross_margin_mult = round(((s1 + s2 + s5) / 0.72) * 1000.0) / 1000.0;
    RegimeDecisionC out = {code, s1, s2, s3, s4, s5, hl_cross_margin_mult, skim};
    return out;
}

PerpSignalDecisionC rust_evaluate_perp_p7(
    int32_t side_sign,
    double mark_px,
    double whale_vwap_px,
    double pf_consensus_ratio,
    int32_t same_side_loser_count,
    int32_t opp_side_loser_count,
    int32_t earns_funding_carry,
    double atr_1h_pct,
    double atr_15m_pct,
    double last_15m_adverse_move_pct,
    double whale_szi_trim_pct,
    double l2_min_10bps_depth_usd,
    double l2_spread_bps,
    double open_interest_usd,
    double base_margin_usd
) {
    PerpSignalDecisionC zero_out = {0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0};
    if (l2_min_10bps_depth_usd < 15000.0 || l2_spread_bps > 4.5 || open_interest_usd < 10000000.0) {
        return zero_out;
    }
    if (pf_consensus_ratio < 0.78 || same_side_loser_count >= 2) {
        return zero_out;
    }
    if (last_15m_adverse_move_pct > (1.35 * atr_15m_pct) || whale_szi_trim_pct > 0.15) {
        zero_out.action_code = 3;
        return zero_out;
    }

    double safe_atr = max_f64(atr_1h_pct, 0.004);
    double raw_lev = clamp_f64(0.048 / safe_atr, 3.0, 6.0);
    double leverage = round(raw_lev * 10.0) / 10.0;

    double boost = 1.00;
    if (opp_side_loser_count >= 1 && earns_funding_carry != 0) {
        boost = 1.35;
    } else if (opp_side_loser_count >= 1 || earns_funding_carry != 0) {
        boost = 1.25;
    }

    double total_margin = round(base_margin_usd * boost * 100.0) / 100.0;
    double dir = (double)side_sign;
    double dist_from_whale = ((mark_px - whale_vwap_px) / max_f64(whale_vwap_px, 1e-9)) * dir;
    double limit_offset = 0.25 * safe_atr;
    double limit_px = (side_sign > 0) ? (whale_vwap_px * (1.0 - limit_offset)) : (whale_vwap_px * (1.0 + limit_offset));

    int32_t action_code = 2;
    double t1_usd = 0.0;
    double t2_usd = total_margin;
    double ref_px = limit_px;

    if (dist_from_whale <= 0.0040 && pf_consensus_ratio >= 0.80 && same_side_loser_count == 0) {
        action_code = 1;
        t1_usd = round(total_margin * 0.40 * 100.0) / 100.0;
        t2_usd = round((total_margin - t1_usd) * 100.0) / 100.0;
        ref_px = 0.40 * mark_px + 0.60 * limit_px;
    }

    double sl_px = ref_px * (1.0 - dir * (2.8 * safe_atr));
    double tp1_px = ref_px * (1.0 + dir * (2.2 * safe_atr));
    double be_px = ref_px * (1.0 + dir * (0.30 * safe_atr));
    double tp2_px = ref_px * (1.0 + dir * (5.5 * safe_atr));

    PerpSignalDecisionC out = {
        action_code, leverage, boost, total_margin, t1_usd, t2_usd, limit_px, sl_px, tp1_px, be_px, tp2_px
    };
    return out;
}

SpotSignalDecisionC rust_evaluate_spot_s7(
    int32_t is_solana,
    double current_px,
    double total_liquidity_usd,
    double fdv_usd,
    double lp_fee_bps_per_leg,
    double buy_sell_ratio_1h,
    double price_change_6h_pct,
    double cluster_score,
    double hold_hours,
    double peak_gain_pct,
    double current_gain_pct,
    double base_bullet_usd
) {
    if (hold_hours >= 1.5 && hold_hours < 3.5 && peak_gain_pct < 0.05 && current_gain_pct <= 0.01 && buy_sell_ratio_1h < 0.95) {
        SpotSignalDecisionC s1 = {3, 0.0, 0.0, current_px, 0.0, 0.0, 0.0, 0.0012};
        return s1;
    }
    if (hold_hours >= 3.5 && peak_gain_pct < 0.12 && current_gain_pct < 0.025) {
        SpotSignalDecisionC s2 = {4, 0.0, 0.0, current_px, 0.0, 0.0, 0.0, 0.0012};
        return s2;
    }

    double liq_fdv_ratio = total_liquidity_usd / max_f64(fdv_usd, 1.0);
    double liq_bonus = clamp_f64(liq_fdv_ratio * 220.0, 0.0, 25.0);
    double cluster_bonus = clamp_f64((cluster_score - 60.0) * 0.85, 0.0, 30.0);
    double bs_bonus = clamp_f64((buy_sell_ratio_1h - 1.0) * 25.0, 0.0, 15.0);
    double bullet_usd = round(clamp_f64(base_bullet_usd + liq_bonus + cluster_bonus + bs_bonus, 90.0, 175.0) * 100.0) / 100.0;

    double quote_reserve_usd = max_f64(total_liquidity_usd * 0.50, 1.0);
    double standalone_impact_bps = 2.0 * (bullet_usd / quote_reserve_usd) * 10000.0;
    double crowded_6x_drift_bps = 2.0 * ((bullet_usd * 6.0) / quote_reserve_usd) * 10000.0;
    double jito_rt_usd = (is_solana != 0) ? 0.228 : 0.080;
    double jito_rt_bps = (jito_rt_usd / bullet_usd) * 10000.0;
    double crowded_rt_cost_pct = round(((2.0 * lp_fee_bps_per_leg + crowded_6x_drift_bps + standalone_impact_bps + jito_rt_bps) / 100.0) * 100.0) / 100.0;

    if (total_liquidity_usd < 85000.0 || lp_fee_bps_per_leg > 50.0 || crowded_rt_cost_pct > 3.50) {
        SpotSignalDecisionC rej = {0, crowded_rt_cost_pct, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0};
        return rej;
    }

    int32_t action_code = (price_change_6h_pct > 35.0) ? 2 : 1;
    double entry_px = (price_change_6h_pct > 35.0) ? (current_px * 0.88) : current_px;
    double jito_tip = 0.0012;

    SpotSignalDecisionC out = {
        action_code, crowded_rt_cost_pct, bullet_usd, entry_px,
        entry_px * 1.80, entry_px * 3.00, entry_px * 0.65, jito_tip
    };
    return out;
}

double rust_evaluate_l2_microstructure(
    double bid_depth_10bps,
    double ask_depth_10bps,
    double best_bid,
    double best_ask,
    double best_bid_sz,
    double best_ask_sz,
    int32_t side_sign
) {
    double total_depth = max_f64(bid_depth_10bps + ask_depth_10bps, 1e-9);
    double obi = clamp_f64((bid_depth_10bps - ask_depth_10bps) / total_depth, -1.0, 1.0);

    double top_sz_sum = max_f64(best_bid_sz + best_ask_sz, 1e-9);
    double micro_px = (best_bid * best_ask_sz + best_ask * best_bid_sz) / top_sz_sum;
    double mid_px = max_f64(0.5 * (best_bid + best_ask), 1e-9);

    double dir = (side_sign >= 0) ? 1.0 : -1.0;
    double aligned_obi = obi * dir;
    double micro_skew_bps = ((micro_px - mid_px) / mid_px) * 10000.0 * dir;
    double micro_adj = clamp_f64(micro_skew_bps * 0.05, -0.15, 0.15);

    if (aligned_obi < -0.60) {
        return round(aligned_obi * 1000.0) / 1000.0;
    }

    if (aligned_obi > 0.20) {
        double boosted = clamp_f64(1.0 + 0.50 * aligned_obi + max_f64(micro_adj, 0.0), 1.15, 1.65);
        return round(boosted * 1000.0) / 1000.0;
    }

    double neutral_score = clamp_f64(1.0 + 0.50 * aligned_obi + micro_adj, 0.55, 1.10);
    return round(neutral_score * 1000.0) / 1000.0;
}
