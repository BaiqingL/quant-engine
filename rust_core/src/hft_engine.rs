//! Paper Solana DEX entry/exit rules and a Hyperliquid SOL risk sensor.
//! Pool momentum, reserve-flow proxies and SOL book imbalance are local signals;
//! their thresholds have not been calibrated into a predictive return model.
//! This module models execution costs but sends no signed swaps or Jito bundles.
//! Decision timing excludes network latency and is not a fill-time guarantee.

use crate::config::{
    DEX_LP_FEE_BPS, HARD_STOP_LOSS_PCT, HFT_COPY_WAVE_SLIPPAGE_BPS, JITO_FRANKFURT_TIP_USD,
    MAX_10S_IMPULSE_PCT, MAX_CABAL_SLOTS_DELTA, MAX_HOLD_SECONDS, MIN_10S_IMPULSE_PCT,
    MIN_1M_BUY_SELL_RATIO, MIN_POOL_LIQUIDITY_USD, RATCHET_LOCK_GAIN_PCT, RATCHET_TRIGGER_GAIN_PCT,
    RUNNER_TRAIL_PCT, WAVE_TP_GAIN_PCT, WAVE_TP_SELL_FRACTION,
};
use crate::config::{
    HFT_DRAIN_PENALTY_SLIPPAGE_BPS, HFT_RUNNER_EXIT_SLIPPAGE_BPS, HFT_STRESS_EXIT_SLIPPAGE_BPS,
    SOLANA_BASE_AND_CU_FEE_USD,
};
use crate::util::{round1, round2};

/// Constant-product average fill haircut relative to spot, with quote reserve L/2.
pub fn cpmm_average_price_impact(notional_usd: f64, pool_liquidity_usd: f64) -> f64 {
    (2.0 * notional_usd) / (pool_liquidity_usd + 2.0 * notional_usd)
}

/// Average buy-price premium relative to spot for quote input q and quote reserve L/2.
/// With x*y=k, tokens bought=x*q/(y+q), so q/tokens=spot*(1+q/y).
/// Callers validate finite nonnegative notional and positive liquidity, as for the sell haircut.
pub fn cpmm_average_buy_price_premium(notional_usd: f64, pool_liquidity_usd: f64) -> f64 {
    2.0 * notional_usd / pool_liquidity_usd
}

/// Compatibility estimate for historical positions modeled at 30 bps.
/// Production quotes must supply their verified rate to the explicit-fee helper.
pub fn estimate_net_liquidation_value_usd(
    remaining_cost_usd: f64,
    entry_px_usd: f64,
    current_px_usd: f64,
    pool_liquidity_usd: f64,
) -> (f64, f64) {
    estimate_net_liquidation_value_usd_with_fee(
        remaining_cost_usd,
        entry_px_usd,
        current_px_usd,
        pool_liquidity_usd,
        DEX_LP_FEE_BPS,
    )
}

/// Estimated cash proceeds and unrealized P&L after a normal full liquidation.
/// Entry fees are already realized. This retains the paper model's first-order
/// proportional fee plus impact approximation; it is not an exact swap quote.
pub fn estimate_net_liquidation_value_usd_with_fee(
    remaining_cost_usd: f64,
    entry_px_usd: f64,
    current_px_usd: f64,
    pool_liquidity_usd: f64,
    trade_fee_bps: f64,
) -> (f64, f64) {
    if remaining_cost_usd <= 0.0 {
        return (0.0, 0.0);
    }
    let gross = remaining_cost_usd * current_px_usd / entry_px_usd;
    let fees = round2(
        gross
            * (trade_fee_bps / 10_000.0
                + cpmm_average_price_impact(gross, pool_liquidity_usd)
                + HFT_COPY_WAVE_SLIPPAGE_BPS / 10_000.0)
            + JITO_FRANKFURT_TIP_USD
            + SOLANA_BASE_AND_CU_FEE_USD,
    );
    let nlv = round2((gross - fees).max(0.0));
    (nlv, round2(nlv - remaining_cost_usd))
}

#[derive(Clone, Copy, Debug, Default)]
pub struct HftSignalDecision {
    pub action_code: i32, // 0 = NO_SIGNAL, 1 = FIRE_JITO_SLOT0_BUY, 2 = CROSS_CHAIN_DUMP_VETO
    pub bullet_usd: f64,
    pub target_scalp_tp_px: f64,
    pub hard_scalp_sl_px: f64,
    pub max_hold_seconds: f64,
    pub impulse_score: f64,
}

#[derive(Clone, Copy, Debug, Default)]
pub struct HftTickExit {
    pub action_code: i32, // 0 = HOLD, 1 = HFT_WAVE_TP_60PCT, 2 = HFT_RUNNER_TRAIL_EXIT, 3 = HFT_CROSS_CHAIN_DUMP_EJECT, 4 = HFT_TIME_OR_SL_SCRATCH
    pub fraction_to_sell: f64,
    pub cost_sold_usd: f64,
    pub new_stop_loss_px: f64,
    pub net_realized_pnl_usd: f64,
    pub fee_and_jito_usd: f64,
    pub reason: &'static str,
}

/// Named inputs for `evaluate_hft_slot0_entry`.
#[derive(Clone, Copy, Debug)]
pub struct HftEntryInput {
    pub spot_px_usd: f64,
    pub pool_liquidity_usd: f64,
    pub cabal_slots_delta: i32,
    pub buy_sell_ratio_1m: f64,
    pub price_impulse_10s_pct: f64,
    pub sol_perp_3s_impulse_pct: f64,
    pub sol_perp_l2_obi: f64,
    pub is_pre_cached_safe: i32,
    pub base_hft_bullet_usd: f64,
}

pub fn evaluate_hft_slot0_entry(input: HftEntryInput) -> HftSignalDecision {
    let HftEntryInput {
        spot_px_usd,
        pool_liquidity_usd,
        cabal_slots_delta,
        buy_sell_ratio_1m,
        price_impulse_10s_pct,
        sol_perp_3s_impulse_pct,
        sol_perp_l2_obi,
        is_pre_cached_safe,
        base_hft_bullet_usd,
    } = input;
    let zero = HftSignalDecision::default();

    if ![
        spot_px_usd,
        pool_liquidity_usd,
        buy_sell_ratio_1m,
        price_impulse_10s_pct,
        sol_perp_3s_impulse_pct,
        sol_perp_l2_obi,
        base_hft_bullet_usd,
    ]
    .iter()
    .all(|v| v.is_finite())
        || cabal_slots_delta < 0
        || base_hft_bullet_usd <= 0.0
        || is_pre_cached_safe == 0
        || spot_px_usd <= 0.0
        || pool_liquidity_usd < MIN_POOL_LIQUIDITY_USD
        || sol_perp_l2_obi.abs() > 1.0
    {
        return zero;
    }

    // Local risk veto on the measured SOL return and book imbalance.
    // Cross-venue lead/lag and these thresholds are hypotheses, not measured alpha.
    if sol_perp_3s_impulse_pct <= -0.60 || sol_perp_l2_obi < -0.45 {
        return HftSignalDecision {
            action_code: 2,
            ..zero
        };
    }

    // Require macro SOL orderflow alignment before opening a new long scalp.
    if sol_perp_3s_impulse_pct <= -0.35 || sol_perp_l2_obi < -0.10 {
        return zero;
    }

    // These gates use a slot-age proxy, a blended buy/sell count/flow proxy and
    // observed momentum. They are not the event-level limit-order-book OFI in
    // Cont/Kukanov/Stoikov (2014), nor evidence of wallet attribution or lead/lag.
    if cabal_slots_delta > MAX_CABAL_SLOTS_DELTA
        || buy_sell_ratio_1m < MIN_1M_BUY_SELL_RATIO
        || !(MIN_10S_IMPULSE_PCT..=MAX_10S_IMPULSE_PCT).contains(&price_impulse_10s_pct)
    {
        return zero;
    }

    // Boost size when Cross-Chain SOL Perp OBI is simultaneously bullish (> +0.25)
    let cross_chain_boost = if sol_perp_3s_impulse_pct >= 0.35 && sol_perp_l2_obi >= 0.25 {
        1.25
    } else {
        1.00
    };
    // Local sizing policy, motivated by CFMM impact and execution-cost control.
    // Symmetric constant-product reserves: y=L/2; marginal impact=(1+q/y)^2-1.
    // Uncapped by any static dollar ceiling; bounded dynamically by pool AMM impact_cap (20-28 bps fill impact).
    let depth_scale = (pool_liquidity_usd / 180_000.0).sqrt().clamp(0.75, 1.50);
    let impulse_scale = (price_impulse_10s_pct / 1.5).sqrt().clamp(0.85, 1.40);
    let impact_budget = (price_impulse_10s_pct / 100.0 * 0.25).clamp(0.0040, 0.0056);
    let impact_cap = pool_liquidity_usd * 0.5 * ((1.0 + impact_budget).sqrt() - 1.0);
    let desired = base_hft_bullet_usd * cross_chain_boost * depth_scale * impulse_scale;
    let bullet = round2(desired.min(impact_cap)).min((impact_cap * 100.0).floor() / 100.0);
    if bullet <= 0.0 {
        return zero;
    }
    let score =
        ((buy_sell_ratio_1m * 25.0) + (price_impulse_10s_pct * 6.0) + (sol_perp_l2_obi * 20.0))
            .clamp(50.0, 99.9);

    if score < 60.0 {
        return zero;
    }

    // Local depth/flow-dependent barrier policy. The gross thresholds do not
    // guarantee a net reward/risk ratio: fees, impact, partial sales, trailing
    // exits and quote gaps all affect the realized payoff distribution.
    if (1_200_000.0..=2_500_000.0).contains(&pool_liquidity_usd)
        && (price_impulse_10s_pct < 1.15 || buy_sell_ratio_1m < 2.05)
    {
        return zero;
    }

    let liq_factor = (180_000.0 / pool_liquidity_usd.clamp(110_000.0, 600_000.0)).sqrt();
    let impulse_factor = (buy_sell_ratio_1m / 2.0).clamp(0.85, 1.25);
    let dyn_wave_tp_pct = (WAVE_TP_GAIN_PCT * liq_factor * impulse_factor).clamp(0.060, 0.125);
    let dyn_sl_pct = (-HARD_STOP_LOSS_PCT * liq_factor).clamp(0.026, 0.045);

    HftSignalDecision {
        action_code: 1,
        bullet_usd: bullet,
        target_scalp_tp_px: spot_px_usd * (1.0 + dyn_wave_tp_pct),
        hard_scalp_sl_px: spot_px_usd * (1.0 - dyn_sl_pct),
        max_hold_seconds: MAX_HOLD_SECONDS, // Age threshold for a profitable-position ratchet, not a forced timeout.
        impulse_score: round1(score),
    }
}

/// Named inputs for `evaluate_hft_scalp_tick`.
#[derive(Clone, Copy, Debug)]
pub struct HftExitInput {
    pub entry_px: f64,
    pub target_tp_px: f64,
    pub cur_px: f64,
    pub peak_px: f64,
    pub cur_sl_px: f64,
    pub remaining_cost_usd: f64,
    pub pool_liquidity_usd: f64,
    pub trade_fee_bps: f64,
    pub hold_seconds: f64,
    pub max_hold_seconds: f64,
    pub wave_tp_triggered: i32,
    pub sol_perp_3s_impulse_pct: f64,
    pub sol_perp_l2_obi: f64,
}

pub fn evaluate_hft_scalp_tick(input: HftExitInput) -> HftTickExit {
    evaluate_hft_scalp_tick_with_security(input, false)
}

/// Security ejections share the normal full-exit accounting and override profit taking.
pub(crate) fn evaluate_hft_scalp_tick_with_security(
    input: HftExitInput,
    security_failed: bool,
) -> HftTickExit {
    evaluate_hft_scalp_tick_with_risk_exit(input, security_failed, false)
}

/// A triggered risk exit remains pending until a fresh executable quote arrives.
/// Keep its trigger separate from current sensor inputs used to model slippage.
pub(crate) fn evaluate_hft_scalp_tick_with_risk_exit(
    input: HftExitInput,
    security_failed: bool,
    cross_chain_exit_pending: bool,
) -> HftTickExit {
    let HftExitInput {
        entry_px,
        target_tp_px,
        cur_px,
        peak_px,
        cur_sl_px,
        remaining_cost_usd,
        pool_liquidity_usd,
        trade_fee_bps,
        hold_seconds,
        max_hold_seconds,
        wave_tp_triggered,
        sol_perp_3s_impulse_pct,
        sol_perp_l2_obi,
    } = input;
    // -9 rejects malformed observations; callers must preserve position state.
    if [
        entry_px,
        target_tp_px,
        cur_px,
        peak_px,
        cur_sl_px,
        remaining_cost_usd,
        pool_liquidity_usd,
        trade_fee_bps,
        hold_seconds,
        max_hold_seconds,
        sol_perp_3s_impulse_pct,
        sol_perp_l2_obi,
    ]
    .iter()
    .any(|v| !v.is_finite())
        || [
            entry_px,
            cur_px,
            peak_px,
            remaining_cost_usd,
            pool_liquidity_usd,
            max_hold_seconds,
        ]
        .iter()
        .any(|v| *v <= 0.0)
        || hold_seconds < 0.0
        || !(0.0..10_000.0).contains(&trade_fee_bps)
        || target_tp_px < 0.0
        || cur_sl_px < 0.0
        || sol_perp_l2_obi.abs() > 1.0
    {
        return HftTickExit {
            action_code: -9,
            ..Default::default()
        };
    }

    // Positive prices were validated above. A dollar-denominated epsilon would
    // change returns and stop decisions for valid low-price tokens.
    let safe_entry = entry_px;
    let new_peak = peak_px.max(cur_px);
    let gain = (cur_px - safe_entry) / safe_entry;
    let peak_gain = (new_peak - safe_entry) / safe_entry;

    // Local gross-price ratchet: lock +2.0% after a +3.5% observed peak.
    // This is not a solved Davis-Norman/Shreve-Soner no-trade boundary.
    let mut new_sl = if cur_sl_px > 0.0 {
        cur_sl_px
    } else {
        safe_entry * (1.0 + HARD_STOP_LOSS_PCT)
    };
    if new_peak >= safe_entry * (1.0 + RATCHET_TRIGGER_GAIN_PCT) {
        new_sl = new_sl.max(safe_entry * (1.0 + RATCHET_LOCK_GAIN_PCT));
    }
    // After the configured age threshold, profitable positions get a +1.7%
    // gross-price stop. Costs and gaps mean this is not a guaranteed net floor.
    if hold_seconds >= max_hold_seconds && gain >= RATCHET_LOCK_GAIN_PCT {
        new_sl = new_sl.max(safe_entry * 1.017);
    }

    // Local convex ratchet / runner policy, motivated by transaction-cost control
    // (Davis-Norman; Shreve-Soner; Cartea-Jaimungal-Penalva, Ch. 8).
    // These thresholds are strategy parameters, not calibrated paper results.
    let dyn_runner_trail_pct = if new_peak >= safe_entry * 1.140 {
        0.022
    } else {
        RUNNER_TRAIL_PCT
    };
    if new_peak >= safe_entry * 1.065 {
        new_sl = new_sl.max(safe_entry * (1.0 + (peak_gain - 0.016).max(0.049)));
    } else if new_peak >= safe_entry * 1.048 {
        new_sl = new_sl.max(safe_entry * (1.0 + (peak_gain - 0.018).max(0.030)));
    }
    if wave_tp_triggered != 0 {
        new_sl = new_sl.max((safe_entry * 1.035).max(new_peak * (1.0 - dyn_runner_trail_pct)));
    }
    let eff_tp_px = if target_tp_px > safe_entry {
        target_tp_px
    } else {
        safe_entry * (1.0 + WAVE_TP_GAIN_PCT)
    };
    let mut action_code = 0;
    let mut frac = 0.0;

    // A security failure or the local SOL crash condition requests a paper exit.
    // The caller must supply a fresh pool quote; no on-chain fill is submitted.
    if security_failed {
        action_code = 4;
        frac = 1.0;
    } else if cross_chain_exit_pending
        || (sol_perp_3s_impulse_pct <= -0.80 && sol_perp_l2_obi <= -0.55)
    {
        action_code = 3;
        frac = 1.0;
    } else if wave_tp_triggered == 0
        && cur_px >= eff_tp_px
        && cur_px > new_sl
        && pool_liquidity_usd >= 65_000.0
    {
        // 2. Sell 60% at the entry-specific target (+8.5% fallback).
        action_code = 1;
        frac = WAVE_TP_SELL_FRACTION;
        new_sl = new_sl.max(safe_entry * 1.025);
    } else if wave_tp_triggered != 0 && ((new_peak - cur_px) / new_peak) >= dyn_runner_trail_pct {
        // 3. Trail the runner by 3.5%, tightening to 2.2% at a +14% peak.
        action_code = 2;
        frac = 1.0;
    } else if pool_liquidity_usd < 65_000.0 || cur_px <= new_sl || gain <= HARD_STOP_LOSS_PCT {
        // 4. Emergency liquidity drain below $65k or Hard/Ratcheted Stop-Loss (no time-limit scratch)
        action_code = 4;
        frac = 1.0;
    }

    let mut cost_sold = 0.0;
    let mut net_rpnl = 0.0;
    let mut fee_usd = 0.0;
    if action_code != 0 && frac > 0.0 {
        cost_sold = round2(remaining_cost_usd * frac).min(remaining_cost_usd);
        // Price the actual booked quantity, including any dust promoted to a full close.
        if round2(remaining_cost_usd - cost_sold) <= 1.0 {
            cost_sold = remaining_cost_usd;
            frac = 1.0;
        }
        let gross_proc = cost_sold * (1.0 + gain);
        let amm_impact = cpmm_average_price_impact(gross_proc, pool_liquidity_usd);
        let exit_slippage_bps = if action_code == 1 {
            HFT_COPY_WAVE_SLIPPAGE_BPS
        } else if (action_code == 2 || (action_code == 4 && cur_px > safe_entry))
            && !security_failed
            && pool_liquidity_usd >= 65_000.0
        {
            HFT_RUNNER_EXIT_SLIPPAGE_BPS
        } else {
            HFT_STRESS_EXIT_SLIPPAGE_BPS
                + (10.0 * (-sol_perp_3s_impulse_pct).max(0.0)).min(18.0)
                + if security_failed || pool_liquidity_usd < 65_000.0 {
                    HFT_DRAIN_PENALTY_SLIPPAGE_BPS
                } else {
                    0.0
                }
        };
        fee_usd = round2(
            gross_proc * (trade_fee_bps / 10_000.0 + amm_impact + exit_slippage_bps / 10_000.0)
                + JITO_FRANKFURT_TIP_USD
                + SOLANA_BASE_AND_CU_FEE_USD,
        );
        let net_proc = (gross_proc - fee_usd).max(0.0);
        net_rpnl = round2(net_proc - cost_sold);
    }

    HftTickExit {
        action_code,
        fraction_to_sell: frac,
        cost_sold_usd: cost_sold,
        new_stop_loss_px: new_sl,
        net_realized_pnl_usd: net_rpnl,
        fee_and_jito_usd: fee_usd,
        reason: match action_code {
            1 if frac == 1.0 => "Wave take-profit (full close)",
            1 => "Wave take-profit",
            2 => "Runner trailing stop",
            3 => "Cross-chain SOL crash",
            4 if security_failed => "Security verification failed",
            4 if pool_liquidity_usd < 65_000.0 => "Pool liquidity below exit threshold",
            4 if new_sl > safe_entry && cur_px <= new_sl => "Profit-ratchet stop",
            4 => "Hard stop-loss",
            _ => "",
        },
    }
}

// Five-level notional imbalance and top-of-book midpoint.
// This preserves the existing strategy; it is not a calibrated Stoikov estimator
// or the event-based OFI regression from Cont/Kukanov/Stoikov.
pub fn evaluate_sol_l2_sensor(
    bp: &[f64],
    bs: &[f64],
    ap: &[f64],
    az: &[f64],
) -> crate::types::SolL2Sensor {
    let mut r = crate::types::SolL2Sensor::default();
    if bp.is_empty() || ap.is_empty() || bp.len() != bs.len() || ap.len() != az.len() {
        return r;
    }
    if bp
        .iter()
        .chain(bs)
        .chain(ap)
        .chain(az)
        .any(|x| !x.is_finite() || *x <= 0.0)
        || ap[0] <= bp[0]
        || bp.windows(2).any(|x| x[1] > x[0])
        || ap.windows(2).any(|x| x[1] < x[0])
    {
        return r;
    }
    r.mid = (bp[0] + ap[0]) * 0.5;
    let b: f64 = bp.iter().zip(bs).take(5).map(|(p, s)| p * s).sum();
    let a: f64 = ap.iter().zip(az).take(5).map(|(p, s)| p * s).sum();
    r.depth_usd = b + a;
    if !r.depth_usd.is_finite() || r.depth_usd <= 1000.0 {
        return crate::types::SolL2Sensor::default();
    }
    r.obi_5 = (b - a) / (b + a);
    r
}

#[cfg(test)]
mod tests {
    use super::*;

    fn exit_input() -> HftExitInput {
        HftExitInput {
            entry_px: 1.0,
            target_tp_px: 0.0,
            cur_px: 1.01,
            peak_px: 1.01,
            cur_sl_px: 0.962,
            remaining_cost_usd: 100.0,
            pool_liquidity_usd: 500_000.0,
            trade_fee_bps: DEX_LP_FEE_BPS,
            hold_seconds: 10.0,
            max_hold_seconds: 900.0,
            wave_tp_triggered: 0,
            sol_perp_3s_impulse_pct: 0.0,
            sol_perp_l2_obi: 0.0,
        }
    }

    #[test]
    fn verified_pool_fee_changes_both_liquidation_marks_and_exit_costs() {
        let legacy = estimate_net_liquidation_value_usd_with_fee(100.0, 1.0, 1.0, 500_000.0, 30.0);
        let higher = estimate_net_liquidation_value_usd_with_fee(100.0, 1.0, 1.0, 500_000.0, 150.0);
        assert_eq!(round2(legacy.0 - higher.0), 1.20);
        assert_eq!(round2(legacy.1 - higher.1), 1.20);
        let low_fee_exit = evaluate_hft_scalp_tick_with_security(
            HftExitInput {
                cur_px: 1.0,
                trade_fee_bps: 30.0,
                ..exit_input()
            },
            true,
        );
        let high_fee_exit = evaluate_hft_scalp_tick_with_security(
            HftExitInput {
                cur_px: 1.0,
                trade_fee_bps: 150.0,
                ..exit_input()
            },
            true,
        );
        assert_eq!(
            round2(high_fee_exit.fee_and_jito_usd - low_fee_exit.fee_and_jito_usd),
            1.20
        );
        assert_eq!(
            round2(low_fee_exit.net_realized_pnl_usd - high_fee_exit.net_realized_pnl_usd),
            1.20
        );
        for invalid in [-1.0, 10_000.0, f64::NAN, f64::INFINITY] {
            assert_eq!(
                evaluate_hft_scalp_tick_with_security(
                    HftExitInput {
                        trade_fee_bps: invalid,
                        ..exit_input()
                    },
                    true
                )
                .action_code,
                -9
            );
        }
    }

    #[test]
    fn exit_rules_are_invariant_to_token_price_units() {
        for input in [
            exit_input(),
            HftExitInput {
                cur_px: 0.94,
                peak_px: 1.0,
                ..exit_input()
            },
            HftExitInput {
                cur_px: 1.12,
                peak_px: 1.12,
                ..exit_input()
            },
            HftExitInput {
                cur_px: 1.12,
                peak_px: 1.15,
                wave_tp_triggered: 1,
                ..exit_input()
            },
        ] {
            let expected = evaluate_hft_scalp_tick(input);
            for scale in [1e-15, 1e-9, 1.0, 1e9] {
                let actual = evaluate_hft_scalp_tick(HftExitInput {
                    entry_px: input.entry_px * scale,
                    target_tp_px: input.target_tp_px * scale,
                    cur_px: input.cur_px * scale,
                    peak_px: input.peak_px * scale,
                    cur_sl_px: input.cur_sl_px * scale,
                    ..input
                });
                assert_eq!(actual.action_code, expected.action_code, "scale={scale}");
                assert_eq!(actual.fraction_to_sell, expected.fraction_to_sell);
                assert_eq!(actual.cost_sold_usd, expected.cost_sold_usd);
                assert_eq!(actual.fee_and_jito_usd, expected.fee_and_jito_usd);
                assert_eq!(actual.net_realized_pnl_usd, expected.net_realized_pnl_usd);
                assert!(
                    (actual.new_stop_loss_px / scale - expected.new_stop_loss_px).abs() < 1e-12
                );
            }
        }
    }

    #[test]
    fn partial_exits_price_the_booked_cents_and_full_dust_liquidation() {
        for (remaining, expected_cost, expected_fraction) in
            [(101.23, 60.74, 0.6), (2.49, 2.49, 1.0)]
        {
            let input = HftExitInput {
                remaining_cost_usd: remaining,
                cur_px: 1.2,
                peak_px: 1.2,
                ..exit_input()
            };
            let result = evaluate_hft_scalp_tick(input);
            assert_eq!(result.action_code, 1);
            assert_eq!(result.cost_sold_usd, expected_cost);
            assert_eq!(result.fraction_to_sell, expected_fraction);
            let gross = expected_cost * 1.2;
            let fee =
                round2(gross * (0.003 + 0.0018 + 2.0 * gross / (500_000.0 + 2.0 * gross)) + 0.20);
            assert_eq!(result.fee_and_jito_usd, fee);
            assert_eq!(
                result.net_realized_pnl_usd,
                round2(gross - fee - expected_cost)
            );
        }
    }

    #[test]
    fn exact_cpmm_impact_and_net_liquidation() {
        for (q, liq) in [(0.0, 120_000.0), (100.0, 120_000.0), (100.0, 200.0)] {
            assert_eq!(cpmm_average_price_impact(q, liq), 2.0 * q / (liq + 2.0 * q));
        }
        // $110 gross, $0.528 LP/slippage, $0.120867 impact, $0.20 fixed.
        assert_eq!(
            estimate_net_liquidation_value_usd(100.0, 1.0, 1.1, 200_000.0),
            (109.15, 9.15)
        );
        assert_eq!(
            estimate_net_liquidation_value_usd(0.0, 1.0, 1.0, 200_000.0),
            (0.0, 0.0)
        );
        assert_eq!(
            estimate_net_liquidation_value_usd(0.1, 1.0, 1.0, 200_000.0),
            (0.0, -0.1)
        );
        assert!(estimate_net_liquidation_value_usd(100.0, 1.0, 1.0, 200_000.0).1 < 0.0);
    }

    #[test]
    fn buy_premium_matches_reserve_output_and_round_trip_has_costs() {
        assert_eq!(cpmm_average_buy_price_premium(0.0, 120_000.0), 0.0);
        for (quote_input, liquidity) in [(25.0, 120_000.0), (500.0, 500_000.0), (100.0, 200.0)] {
            let quote_reserve = liquidity / 2.0;
            let token_reserve = quote_reserve / 2.0;
            let spot = quote_reserve / token_reserve;
            // Compute output independently from the constant-product reserves.
            let tokens_bought = token_reserve * quote_input / (quote_reserve + quote_input);
            let average_buy_price =
                spot * (1.0 + cpmm_average_buy_price_premium(quote_input, liquidity));
            assert!((average_buy_price - quote_input / tokens_bought).abs() < 1e-12);

            // The paper model quotes each leg against the observed market reserves.
            let gross_exit = tokens_bought * spot;
            let impact_only_proceeds =
                gross_exit * (1.0 - cpmm_average_price_impact(gross_exit, liquidity));
            let reserve_output = quote_reserve * tokens_bought / (token_reserve + tokens_bought);
            assert!((impact_only_proceeds - reserve_output).abs() < 1e-9);
            assert!(impact_only_proceeds < quote_input);
            let (net_proceeds, net_pnl) =
                estimate_net_liquidation_value_usd(quote_input, average_buy_price, spot, liquidity);
            assert!(net_proceeds < impact_only_proceeds);
            assert!(net_pnl < 0.0);
        }
    }

    #[test]
    fn exit_slippage_regimes_include_stress_and_drain() {
        let base = exit_input();
        let wave = HftExitInput {
            cur_px: 1.1,
            peak_px: 1.1,
            ..base
        };
        let runner = HftExitInput {
            cur_px: 1.1,
            peak_px: 1.15,
            wave_tp_triggered: 1,
            ..base
        };
        let scratch = HftExitInput {
            hold_seconds: 900.0,
            ..base
        };
        let stop = HftExitInput {
            cur_px: 0.96,
            ..base
        };
        let dump = HftExitInput {
            sol_perp_3s_impulse_pct: -0.8,
            sol_perp_l2_obi: -0.6,
            ..base
        };
        let severe_dump = HftExitInput {
            sol_perp_3s_impulse_pct: -3.0,
            ..dump
        };
        let drain = HftExitInput {
            pool_liquidity_usd: 20_000.0,
            ..base
        };
        for (input, security, action, bps) in [
            (wave, false, 1, 18.0),
            (runner, false, 2, 24.0),
            (stop, false, 4, 32.0),
            (dump, false, 3, 40.0),
            (severe_dump, false, 3, 50.0),
            (drain, false, 4, 47.0),
            (base, true, 4, 47.0),
            (severe_dump, true, 4, 65.0),
            (
                HftExitInput {
                    pool_liquidity_usd: 20_000.0,
                    ..runner
                },
                false,
                2,
                47.0,
            ),
        ] {
            let result = evaluate_hft_scalp_tick_with_security(input, security);
            assert_eq!(result.action_code, action);
            let gross =
                input.remaining_cost_usd * result.fraction_to_sell * input.cur_px / input.entry_px;
            let expected = round2(
                gross
                    * (0.003
                        + 2.0 * gross / (input.pool_liquidity_usd + 2.0 * gross)
                        + bps / 10_000.0)
                    + 0.20,
            );
            assert_eq!(result.fee_and_jito_usd, expected);
        }
        assert_eq!(evaluate_hft_scalp_tick(scratch).action_code, 0);
    }

    #[test]
    fn security_exit_does_not_charge_a_token_account_creation_deposit() {
        // A security verdict does not create an ATA. Its rent-exempt balance is a
        // refundable deposit, not an exit fee (Solana create/close-account docs).
        // Account creation/closure is not part of this paper execution model.
        let result = evaluate_hft_scalp_tick_with_security(
            HftExitInput {
                cur_px: 1.0,
                ..exit_input()
            },
            true,
        );
        // $100 proceeds: $0.30 LP + ~$0.04 impact + $0.47 stressed slippage + $0.20 fixed.
        assert_eq!(result.action_code, 4);
        assert_eq!(result.fee_and_jito_usd, 1.01);
        assert_eq!(result.net_realized_pnl_usd, -1.01);
    }

    #[test]
    fn liquidity_drain_ejects_entire_position_even_at_profit_target() {
        for price in [1.01, 1.10] {
            let mut input = exit_input();
            input.cur_px = price;
            input.peak_px = price;
            input.pool_liquidity_usd = 65_000.0;
            assert_ne!(evaluate_hft_scalp_tick(input).action_code, 4);
            input.pool_liquidity_usd = 64_999.0;
            let result = evaluate_hft_scalp_tick(input);
            assert_eq!(result.action_code, 4);
            assert_eq!(result.fraction_to_sell, 1.0);
            assert!(result.fee_and_jito_usd > 0.0);
        }
    }

    #[test]
    fn security_eject_overrides_hold_and_partial_profit_with_full_accounting() {
        for price in [1.01, 1.10] {
            let mut input = exit_input();
            input.cur_px = price;
            input.peak_px = price;
            let result = evaluate_hft_scalp_tick_with_security(input, true);
            assert_eq!(result.action_code, 4);
            assert_eq!(result.fraction_to_sell, 1.0);
            assert_eq!(
                result.net_realized_pnl_usd,
                round2(100.0 * (price - 1.0) - result.fee_and_jito_usd)
            );
        }
    }

    #[test]
    fn dynamic_wave_target_and_invalid_targets() {
        let mut input = exit_input();
        input.target_tp_px = 1.062;
        input.cur_px = 1.0619;
        assert_eq!(evaluate_hft_scalp_tick(input).action_code, 0);
        input.cur_px = 1.062;
        let result = evaluate_hft_scalp_tick(input);
        assert_eq!(result.action_code, 1);
        assert_eq!(result.fraction_to_sell, 0.60);
        for target in [0.0, 0.9, 1.0] {
            input.target_tp_px = target;
            assert_eq!(evaluate_hft_scalp_tick(input).action_code, 0);
            input.cur_px = 1.085;
            assert_eq!(evaluate_hft_scalp_tick(input).action_code, 1);
            input.cur_px = 1.062;
        }
        for target in [-1.0, f64::NAN, f64::INFINITY, f64::NEG_INFINITY] {
            input.target_tp_px = target;
            assert_eq!(evaluate_hft_scalp_tick(input).action_code, -9);
        }
    }

    #[test]
    fn convex_ratchet_and_runner_floor_are_monotonic() {
        let mut input = exit_input();
        for (peak, floor) in [
            (1.035, 1.020),
            (1.048, 1.030),
            (1.060, 1.042),
            (1.065, 1.049),
            (1.080, 1.064),
        ] {
            input.cur_px = peak;
            input.peak_px = peak;
            let result = evaluate_hft_scalp_tick(input);
            assert!((result.new_stop_loss_px - floor).abs() < 1e-12);
            input.cur_sl_px = result.new_stop_loss_px;
        }
        input.wave_tp_triggered = 1;
        input.cur_px = 1.14;
        input.peak_px = 1.14;
        let result = evaluate_hft_scalp_tick(input);
        // Convex tier 3 is tighter than the 2.2% trail; never loosen that stop.
        assert!(result.new_stop_loss_px >= 1.14 * 0.978);
        input.cur_px = 1.14 * 0.977;
        assert_eq!(evaluate_hft_scalp_tick(input).action_code, 2);
        input.peak_px = 1.139;
        input.cur_px = 1.139 * 0.977;
        assert_eq!(evaluate_hft_scalp_tick(input).action_code, 4);
        input = exit_input();
        input.wave_tp_triggered = 1;
        input.cur_px = 1.04;
        input.peak_px = 1.04;
        assert!((evaluate_hft_scalp_tick(input).new_stop_loss_px - 1.035).abs() < 1e-12);
    }

    #[test]
    fn entry_requires_minimum_score() {
        for (ratio, expected) in [(1.85, 0), (2.0, 1)] {
            let decision = evaluate_hft_slot0_entry(HftEntryInput {
                spot_px_usd: 1.0,
                pool_liquidity_usd: 5_000_000.0,
                cabal_slots_delta: 2,
                buy_sell_ratio_1m: ratio,
                price_impulse_10s_pct: 1.0,
                sol_perp_3s_impulse_pct: 0.4,
                sol_perp_l2_obi: 0.25,
                is_pre_cached_safe: 1,
                base_hft_bullet_usd: 650.0,
            });
            assert_eq!(decision.action_code, expected);
            if expected == 1 {
                assert!(decision.bullet_usd > 650.0);
            }
        }
    }

    #[test]
    fn macro_alignment_boundaries_preserve_crash_veto() {
        for (impulse, obi, expected) in [
            (-0.60, 0.3, 2),
            (0.4, -0.451, 2),
            (0.4, -0.45, 0),
            (-0.35, 0.3, 0),
            (-0.349, -0.10, 1),
            (0.4, -0.101, 0),
            (0.4, 0.0, 1),
        ] {
            let decision = evaluate_hft_slot0_entry(HftEntryInput {
                spot_px_usd: 1.0,
                pool_liquidity_usd: 220_000.0,
                cabal_slots_delta: 2,
                buy_sell_ratio_1m: 3.0,
                price_impulse_10s_pct: 2.4,
                sol_perp_3s_impulse_pct: impulse,
                sol_perp_l2_obi: obi,
                is_pre_cached_safe: 1,
                base_hft_bullet_usd: 140.0,
            });
            assert_eq!(
                decision.action_code, expected,
                "impulse={impulse}, obi={obi}"
            );
            if expected != 1 {
                assert_eq!(decision.bullet_usd, 0.0);
            }
        }
    }

    #[test]
    fn entry_guards_and_impact_budget() {
        for liquidity in [120_000.0, 220_000.0, 600_000.0] {
            let d = evaluate_hft_slot0_entry(crate::hft_engine::HftEntryInput {
                spot_px_usd: 1.0,
                pool_liquidity_usd: liquidity,
                cabal_slots_delta: 2,
                buy_sell_ratio_1m: 3.0,
                price_impulse_10s_pct: 2.4,
                sol_perp_3s_impulse_pct: 0.4,
                sol_perp_l2_obi: 0.3,
                is_pre_cached_safe: 1,
                base_hft_bullet_usd: 650.0,
            });
            assert_eq!(d.action_code, 1);
            assert!(d.bullet_usd > 0.0);
            let impact = (1.0 + d.bullet_usd / (liquidity / 2.0)).powi(2) - 1.0;
            assert!(impact <= 0.0056);
            assert!(d.hard_scalp_sl_px < 1.0 && d.target_scalp_tp_px > 1.0);
        }
        for (price, slots, safe, impulse, expected) in [
            (f64::NAN, 2, 1, 0.4, 0),
            (1.0, -1, 1, 0.4, 0),
            (1.0, 9, 1, 0.4, 0),
            (1.0, 2, 0, 0.4, 0),
            (1.0, 2, 1, -0.6, 2),
        ] {
            assert_eq!(
                evaluate_hft_slot0_entry(crate::hft_engine::HftEntryInput {
                    spot_px_usd: price,
                    pool_liquidity_usd: 220_000.0,
                    cabal_slots_delta: slots,
                    buy_sell_ratio_1m: 3.0,
                    price_impulse_10s_pct: 2.4,
                    sol_perp_3s_impulse_pct: impulse,
                    sol_perp_l2_obi: 0.3,
                    is_pre_cached_safe: safe,
                    base_hft_bullet_usd: 140.0,
                })
                .action_code,
                expected
            );
        }
    }

    #[test]
    fn exit_hold_partial_trail_dump_stop_time_and_invalid() {
        for (price, peak, wave, impulse, obi, age, expected, fraction) in [
            (1.01, 1.01, 0, 0.0, 0.0, 10.0, 0, 0.0),
            (1.10, 1.10, 0, 0.0, 0.0, 10.0, 1, 0.6),
            (1.05, 1.10, 1, 0.0, 0.0, 10.0, 2, 1.0),
            (1.01, 1.01, 0, -0.8, -0.6, 10.0, 3, 1.0),
            (0.95, 1.0, 0, 0.0, 0.0, 10.0, 4, 1.0),
            (1.0, 1.0, 0, 0.0, 0.0, 901.0, 0, 0.0),
            (f64::NAN, 1.0, 0, 0.0, 0.0, 10.0, -9, 0.0),
        ] {
            let d = evaluate_hft_scalp_tick(crate::hft_engine::HftExitInput {
                entry_px: 1.0,
                target_tp_px: 0.0,
                cur_px: price,
                peak_px: peak,
                cur_sl_px: 0.962,
                remaining_cost_usd: 100.0,
                pool_liquidity_usd: 220_000.0,
                trade_fee_bps: DEX_LP_FEE_BPS,
                hold_seconds: age,
                max_hold_seconds: 900.0,
                wave_tp_triggered: wave,
                sol_perp_3s_impulse_pct: impulse,
                sol_perp_l2_obi: obi,
            });
            assert_eq!(d.action_code, expected);
            assert_eq!(d.fraction_to_sell, fraction);
            if fraction > 0.0 {
                assert!(d.fee_and_jito_usd > 0.0);
            }
        }
    }
}
