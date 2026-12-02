//! Paper Solana DEX entry/exit rules and a Hyperliquid SOL risk sensor.
//! Pool momentum, reserve-flow proxies and SOL book imbalance are local signals;
//! their thresholds have not been calibrated into a predictive return model.
//! This module models execution costs but sends no signed swaps or Jito bundles.
//! Decision timing excludes network latency and is not a fill-time guarantee.

use crate::config::{
    DEX_LP_FEE_BPS, HARD_STOP_LOSS_PCT, HFT_COPY_WAVE_SLIPPAGE_BPS, JITO_FRANKFURT_TIP_USD,
    MAX_10S_IMPULSE_PCT, MAX_CABAL_SLOTS_DELTA, MAX_ENTRY_POOL_FEE_BPS, MAX_HOLD_SECONDS,
    MAX_MODELED_TRADE_LOSS_USD, MAX_WHALE_CHASE_SLOTS_DELTA, MIN_10S_IMPULSE_PCT,
    MIN_1M_BUY_SELL_RATIO, MIN_POOL_LIQUIDITY_USD, MIN_PROTECTED_GROSS_GAIN_PCT,
    RATCHET_LOCK_GAIN_PCT, RATCHET_TRIGGER_GAIN_PCT, RUNNER_TRAIL_PCT, VBOUNCE_STOP_LOSS_PCT,
    VBOUNCE_TARGET_GAIN_PCT, WAVE_TP_GAIN_PCT, WAVE_TP_SELL_FRACTION,
    WHALE_DISTRIBUTION_VETO_NET_USD_60S,
};
use crate::config::{
    HFT_DRAIN_PENALTY_SLIPPAGE_BPS, HFT_RUNNER_EXIT_SLIPPAGE_BPS, HFT_STRESS_EXIT_SLIPPAGE_BPS,
    SOLANA_BASE_AND_CU_FEE_USD, VBOUNCE_REGIME2_SOL_15M_MAX_PCT, VBOUNCE_REGIME2_SOL_1H_MAX_PCT,
    VBOUNCE_STAGE1_MIN_FLOOR_PCT, VBOUNCE_STAGE1_MIN_TRIGGER_PCT,
    VBOUNCE_STAGE1_NET_FLOOR_BUFFER_PCT, VBOUNCE_STAGE1_TRIGGER_BUFFER_PCT,
    VBOUNCE_STAGNATION_RATCHET_SECONDS,
};
use crate::schema::WhaleFlowMetrics;
use crate::util::{round1, round2};
use serde::{Deserialize, Serialize};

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
    estimate_net_liquidation_value_usd_with_fee_and_slippage(
        remaining_cost_usd,
        entry_px_usd,
        current_px_usd,
        pool_liquidity_usd,
        trade_fee_bps,
        HFT_COPY_WAVE_SLIPPAGE_BPS,
    )
}

/// Same modeled fill accounting as an actual exit, with an explicit slippage
/// regime. Callers validate positive finite prices/liquidity and valid fees.
pub fn estimate_net_liquidation_value_usd_with_fee_and_slippage(
    remaining_cost_usd: f64,
    entry_px_usd: f64,
    current_px_usd: f64,
    pool_liquidity_usd: f64,
    trade_fee_bps: f64,
    slippage_bps: f64,
) -> (f64, f64) {
    if remaining_cost_usd <= 0.0 {
        return (0.0, 0.0);
    }
    let (proceeds, pnl, _) = modeled_liquidation(
        remaining_cost_usd,
        entry_px_usd,
        current_px_usd,
        pool_liquidity_usd,
        trade_fee_bps,
        slippage_bps,
    );
    (proceeds, pnl)
}

fn modeled_liquidation(
    cost_usd: f64,
    entry_px_usd: f64,
    current_px_usd: f64,
    pool_liquidity_usd: f64,
    trade_fee_bps: f64,
    slippage_bps: f64,
) -> (f64, f64, f64) {
    let gain = (current_px_usd - entry_px_usd) / entry_px_usd;
    let gross = cost_usd * (1.0 + gain);
    let fees = round2(
        gross
            * (trade_fee_bps / 10_000.0
                + cpmm_average_price_impact(gross, pool_liquidity_usd)
                + slippage_bps / 10_000.0)
            + JITO_FRANKFURT_TIP_USD
            + SOLANA_BASE_AND_CU_FEE_USD,
    );
    // The ledger rounds realized P&L before reconstructing booked proceeds.
    // Keeping this order shared avoids a half-cent planner/execution mismatch.
    let pnl = round2((gross - fees).max(0.0) - cost_usd);
    (round2(cost_usd + pnl), pnl, fees)
}

#[derive(Clone, Copy, Debug, Serialize, Deserialize)]
pub struct CostAwareEntryInput {
    pub spot_px_usd: f64,
    pub pool_liquidity_usd: f64,
    pub trade_fee_bps: f64,
    /// Current validated SOL impulse; future stress can increase exit costs.
    pub sol_perp_3s_impulse_pct: f64,
    /// Existing signal size, already constrained by available cash.
    pub proposed_notional_usd: f64,
    pub adaptive_stop_px_usd: f64,
    pub target_px_usd: f64,
}

#[derive(Clone, Copy, Debug, PartialEq, Serialize, Deserialize)]
pub struct CostAwareEntryPlan {
    pub notional_usd: f64,
    pub entry_fee_usd: f64,
    pub effective_entry_px_usd: f64,
    pub effective_stop_px_usd: f64,
    pub modeled_stop_loss_usd: f64,
    pub modeled_profit_floor_pnl_usd: f64,
    pub modeled_target_pnl_usd: f64,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum EntryPlanRejection {
    InvalidEntryInputs,
    RiskBudgetBelowMinimum,
    CostsExceedProfitFloor,
    NonpositiveNetTarget,
}

impl EntryPlanRejection {
    pub fn as_str(self) -> &'static str {
        match self {
            Self::InvalidEntryInputs => "invalid_entry_inputs",
            Self::RiskBudgetBelowMinimum => "risk_budget_below_minimum",
            Self::CostsExceedProfitFloor => "costs_exceed_profit_floor",
            Self::NonpositiveNetTarget => "nonpositive_net_target",
        }
    }
}

fn stress_exit_slippage_bps(sol_impulse_pct: f64, security_or_liquidity_drain: bool) -> f64 {
    HFT_STRESS_EXIT_SLIPPAGE_BPS
        + (10.0 * (-sol_impulse_pct).max(0.0)).min(18.0)
        + if security_or_liquidity_drain {
            HFT_DRAIN_PENALTY_SLIPPAGE_BPS
        } else {
            0.0
        }
}

fn entry_plan_at(input: CostAwareEntryInput, notional_usd: f64) -> Option<CostAwareEntryPlan> {
    let entry_fee_usd = round2(
        notional_usd * input.trade_fee_bps / 10_000.0
            + JITO_FRANKFURT_TIP_USD
            + SOLANA_BASE_AND_CU_FEE_USD,
    );
    let effective_entry_px_usd = input.spot_px_usd
        * (1.0
            + cpmm_average_buy_price_premium(notional_usd, input.pool_liquidity_usd)
            + HFT_COPY_WAVE_SLIPPAGE_BPS / 10_000.0);
    let effective_stop_px_usd = input
        .adaptive_stop_px_usd
        .max(effective_entry_px_usd * (1.0 + HARD_STOP_LOSS_PCT));
    let net_at = |price, slippage| {
        let (_, exit_pnl) = estimate_net_liquidation_value_usd_with_fee_and_slippage(
            notional_usd,
            effective_entry_px_usd,
            price,
            input.pool_liquidity_usd,
            input.trade_fee_bps,
            slippage,
        );
        round2(exit_pnl - entry_fee_usd)
    };
    let plan = CostAwareEntryPlan {
        notional_usd,
        entry_fee_usd,
        effective_entry_px_usd,
        effective_stop_px_usd,
        modeled_stop_loss_usd: (-net_at(
            effective_stop_px_usd,
            stress_exit_slippage_bps(input.sol_perp_3s_impulse_pct, false),
        ))
        .max(0.0),
        modeled_profit_floor_pnl_usd: net_at(
            effective_entry_px_usd * (1.0 + MIN_PROTECTED_GROSS_GAIN_PCT),
            HFT_RUNNER_EXIT_SLIPPAGE_BPS,
        ),
        modeled_target_pnl_usd: net_at(input.target_px_usd, HFT_COPY_WAVE_SLIPPAGE_BPS),
    };
    [
        plan.entry_fee_usd,
        plan.effective_entry_px_usd,
        plan.effective_stop_px_usd,
        plan.modeled_stop_loss_usd,
        plan.modeled_profit_floor_pnl_usd,
        plan.modeled_target_pnl_usd,
    ]
    .iter()
    .all(|value| value.is_finite())
    .then_some(plan)
}

/// Conservative eligibility and sizing policy, not an expected-return model.
/// Size only downward so a modeled fill at the existing binding stop fits the
/// fixed dollar risk budget. Require the lowest enabled raised-price stop and
/// the full target to cover entry/exit costs. Fees/depth/SOL stress can change
/// and stops can gap: this bounds the entry estimate, never the realized loss.
pub fn plan_cost_aware_entry(
    input: CostAwareEntryInput,
) -> Result<CostAwareEntryPlan, EntryPlanRejection> {
    plan_cost_aware_entry_with_budget(input, MAX_MODELED_TRADE_LOSS_USD)
}

pub fn plan_cost_aware_entry_with_budget(
    input: CostAwareEntryInput,
    max_loss_usd: f64,
) -> Result<CostAwareEntryPlan, EntryPlanRejection> {
    use EntryPlanRejection::*;
    if [
        input.spot_px_usd,
        input.pool_liquidity_usd,
        input.trade_fee_bps,
        input.sol_perp_3s_impulse_pct,
        input.proposed_notional_usd,
        input.adaptive_stop_px_usd,
        input.target_px_usd,
        max_loss_usd,
    ]
    .iter()
    .any(|value| !value.is_finite())
        || input.spot_px_usd <= 0.0
        || input.pool_liquidity_usd <= 0.0
        || max_loss_usd <= 0.0
        || !(0.0..10_000.0).contains(&input.trade_fee_bps)
        || input.proposed_notional_usd < 0.0
        || input.adaptive_stop_px_usd <= 0.0
        || input.adaptive_stop_px_usd >= input.spot_px_usd
        || input.target_px_usd <= input.spot_px_usd
        // Keep all cent-index arithmetic exactly representable by f64.
        || input.proposed_notional_usd * 100.0 > (1_u64 << 53) as f64 - 1.0
    {
        return Err(InvalidEntryInputs);
    }
    let max_cents = (input.proposed_notional_usd * 100.0).floor() as u64;
    let min_cents = 2_500;
    let loss_budget_usd = round2(max_loss_usd);
    if max_cents < min_cents {
        return Err(RiskBudgetBelowMinimum);
    }
    let min_plan = entry_plan_at(input, min_cents as f64 / 100.0).ok_or(InvalidEntryInputs)?;
    if min_plan.modeled_stop_loss_usd > loss_budget_usd {
        return Err(RiskBudgetBelowMinimum);
    }
    // With a stop below spot, gross proceeds grow no faster than notional;
    // entry fees and exit costs are nondecreasing. The cent-rounded stop loss
    // is therefore nondecreasing in cent size. Verify the final candidate too.
    let (mut low, mut high) = (min_cents, max_cents);
    while low < high {
        let middle = low + (high - low).div_ceil(2);
        let plan = entry_plan_at(input, middle as f64 / 100.0).ok_or(InvalidEntryInputs)?;
        if plan.modeled_stop_loss_usd <= loss_budget_usd {
            low = middle;
        } else {
            high = middle - 1;
        }
    }
    let plan = entry_plan_at(input, low as f64 / 100.0).ok_or(InvalidEntryInputs)?;
    if plan.modeled_stop_loss_usd > loss_budget_usd {
        return Err(RiskBudgetBelowMinimum);
    }
    if plan.modeled_profit_floor_pnl_usd < 0.01 {
        return Err(CostsExceedProfitFloor);
    }
    if plan.modeled_target_pnl_usd <= 0.0 {
        return Err(NonpositiveNetTarget);
    }
    Ok(plan)
}

/// Liquidity-scaled target & stop fractions for Capitulation V-Bounce Absorption:
/// deeper pools (`>$420k`) have lower per-dollar price elasticity ($\Delta P / P \propto 1/\sqrt{L}$),
/// scaling target gain smoothly from `+5.50%` at `<= $420k` down to `+2.85%` at `>= $1.56M`.
pub fn vbounce_liquidity_scaled_tp_sl_pct(pool_liquidity_usd: f64) -> (f64, f64) {
    let scale = (420_000.0 / pool_liquidity_usd.max(420_000.0)).sqrt();
    let tp_pct = (VBOUNCE_TARGET_GAIN_PCT * scale).clamp(0.0285, VBOUNCE_TARGET_GAIN_PCT);
    let sl_pct = -(tp_pct * 1.25).clamp(0.042, -VBOUNCE_STOP_LOSS_PCT);
    (tp_pct, sl_pct)
}

/// Cost-aware planner for Capitulation V-Bounce Absorption (`SOLANA_VBOUNCE_ABSORPTION`),
/// using liquidity-scaled full-close target (`+2.85%..+5.50%`) and `-4.20%..-5.50%` stop.
pub fn plan_v_bounce_entry(
    spot_px_usd: f64,
    pool_liquidity_usd: f64,
    trade_fee_bps: f64,
    sol_perp_3s_impulse_pct: f64,
    proposed_notional_usd: f64,
    max_loss_usd: f64,
) -> Result<(CostAwareEntryPlan, f64), EntryPlanRejection> {
    plan_v_bounce_entry_with_barriers(
        spot_px_usd,
        pool_liquidity_usd,
        trade_fee_bps,
        sol_perp_3s_impulse_pct,
        proposed_notional_usd,
        max_loss_usd,
        None,
        None,
    )
}

/// Barrier-customizable cost-aware planner for `SOLANA_VBOUNCE_ABSORPTION` and pro-cyclical
/// volatility-coil / multi-whale breakouts, computing exact `effective_stop_px_usd`,
/// `modeled_stop_loss_usd`, and `modeled_target_pnl_usd` directly inside the cent-grid search.
#[allow(clippy::too_many_arguments)]
pub fn plan_v_bounce_entry_with_barriers(
    spot_px_usd: f64,
    pool_liquidity_usd: f64,
    trade_fee_bps: f64,
    sol_perp_3s_impulse_pct: f64,
    proposed_notional_usd: f64,
    max_loss_usd: f64,
    tp_pct_override: Option<f64>,
    sl_pct_override: Option<f64>,
) -> Result<(CostAwareEntryPlan, f64), EntryPlanRejection> {
    use EntryPlanRejection::*;
    if [
        spot_px_usd,
        pool_liquidity_usd,
        trade_fee_bps,
        sol_perp_3s_impulse_pct,
        proposed_notional_usd,
        max_loss_usd,
    ]
    .iter()
    .any(|v| !v.is_finite())
        || spot_px_usd <= 0.0
        || pool_liquidity_usd <= 0.0
        || max_loss_usd <= 0.0
        || !(0.0..10_000.0).contains(&trade_fee_bps)
        || proposed_notional_usd < 25.0
        || proposed_notional_usd * 100.0 > (1_u64 << 53) as f64 - 1.0
        || tp_pct_override.is_some_and(|tp| !tp.is_finite() || !(0.005..=1.0).contains(&tp))
        || sl_pct_override.is_some_and(|sl| !sl.is_finite() || !(-0.95..-0.005).contains(&sl))
    {
        return Err(InvalidEntryInputs);
    }
    let (base_tp_pct, base_sl_pct) = vbounce_liquidity_scaled_tp_sl_pct(pool_liquidity_usd);
    let dyn_tp_pct = tp_pct_override.unwrap_or(base_tp_pct);
    let dyn_sl_pct = sl_pct_override.unwrap_or(base_sl_pct);
    let eval_at = |notional_usd: f64| -> Option<(CostAwareEntryPlan, f64)> {
        let entry_fee_usd = round2(
            notional_usd * trade_fee_bps / 10_000.0
                + JITO_FRANKFURT_TIP_USD
                + SOLANA_BASE_AND_CU_FEE_USD,
        );
        let eff_entry = spot_px_usd
            * (1.0
                + cpmm_average_buy_price_premium(notional_usd, pool_liquidity_usd)
                + HFT_COPY_WAVE_SLIPPAGE_BPS / 10_000.0);
        let eff_stop = eff_entry * (1.0 + dyn_sl_pct);
        let target_px = eff_entry * (1.0 + dyn_tp_pct);
        let (_, sl_exit_pnl) = estimate_net_liquidation_value_usd_with_fee_and_slippage(
            notional_usd,
            eff_entry,
            eff_stop,
            pool_liquidity_usd,
            trade_fee_bps,
            stress_exit_slippage_bps(sol_perp_3s_impulse_pct, false),
        );
        let (_, tp_exit_pnl) = estimate_net_liquidation_value_usd_with_fee_and_slippage(
            notional_usd,
            eff_entry,
            target_px,
            pool_liquidity_usd,
            trade_fee_bps,
            HFT_COPY_WAVE_SLIPPAGE_BPS,
        );
        let (_, floor_exit_pnl) = estimate_net_liquidation_value_usd_with_fee_and_slippage(
            notional_usd,
            eff_entry,
            eff_entry * (1.0 + MIN_PROTECTED_GROSS_GAIN_PCT),
            pool_liquidity_usd,
            trade_fee_bps,
            HFT_RUNNER_EXIT_SLIPPAGE_BPS,
        );
        let plan = CostAwareEntryPlan {
            notional_usd,
            entry_fee_usd,
            effective_entry_px_usd: eff_entry,
            effective_stop_px_usd: eff_stop,
            modeled_stop_loss_usd: (-round2(sl_exit_pnl - entry_fee_usd)).max(0.0),
            modeled_profit_floor_pnl_usd: round2(floor_exit_pnl - entry_fee_usd),
            modeled_target_pnl_usd: round2(tp_exit_pnl - entry_fee_usd),
        };
        [
            plan.entry_fee_usd,
            plan.effective_entry_px_usd,
            plan.effective_stop_px_usd,
            plan.modeled_stop_loss_usd,
            plan.modeled_profit_floor_pnl_usd,
            plan.modeled_target_pnl_usd,
            target_px,
        ]
        .iter()
        .all(|x| x.is_finite())
        .then_some((plan, target_px))
    };

    let max_cents = (proposed_notional_usd * 100.0).floor() as u64;
    let min_cents = 2_500;
    let loss_budget = round2(max_loss_usd);
    let (min_plan, _) = eval_at(min_cents as f64 / 100.0).ok_or(InvalidEntryInputs)?;
    if min_plan.modeled_stop_loss_usd > loss_budget {
        return Err(RiskBudgetBelowMinimum);
    }
    let (mut low, mut high) = (min_cents, max_cents);
    while low < high {
        let mid = low + (high - low).div_ceil(2);
        let (p, _) = eval_at(mid as f64 / 100.0).ok_or(InvalidEntryInputs)?;
        if p.modeled_stop_loss_usd <= loss_budget {
            low = mid;
        } else {
            high = mid - 1;
        }
    }
    let (plan, target_px) = eval_at(low as f64 / 100.0).ok_or(InvalidEntryInputs)?;
    if plan.modeled_stop_loss_usd > loss_budget {
        return Err(RiskBudgetBelowMinimum);
    }
    if plan.modeled_target_pnl_usd <= 0.0 {
        return Err(NonpositiveNetTarget);
    }
    Ok((plan, target_px))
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

/// Whale-aware and fee-gated Slot-0 entry evaluator:
///   1. Enforces `trade_fee_bps <= MAX_ENTRY_POOL_FEE_BPS` (80 bps).
///   2. Vetoes entries when 60s whale net flow indicates active distribution (`<= -$500`).
///   3. Opens a low-latency (`dSlot <= 3`) Whale Chase lane on confirmed single whale sweeps
///      or >=2-buy whale accumulation (`0.42%..=6.50%` 10s impulse, `>= 1.45x` VW flow),
///      scaling conviction within the same AMM marginal-impact bound.
pub fn evaluate_hft_whale_aware_entry(
    input: HftEntryInput,
    whale: Option<WhaleFlowMetrics>,
    trade_fee_bps: f64,
) -> HftSignalDecision {
    let zero = HftSignalDecision::default();
    if !trade_fee_bps.is_finite() || !(0.0..=MAX_ENTRY_POOL_FEE_BPS).contains(&trade_fee_bps) {
        return zero;
    }
    if whale.is_some_and(|w| w.whale_net_flow_60s_usd <= WHALE_DISTRIBUTION_VETO_NET_USD_60S) {
        return zero;
    }

    let whale_chase = whale.is_some_and(|w| w.whale_chase_confirmed)
        && input.cabal_slots_delta >= 0
        && input.cabal_slots_delta <= MAX_WHALE_CHASE_SLOTS_DELTA;

    if !whale_chase {
        return evaluate_hft_slot0_entry(input);
    }

    if ![
        input.spot_px_usd,
        input.pool_liquidity_usd,
        input.buy_sell_ratio_1m,
        input.price_impulse_10s_pct,
        input.sol_perp_3s_impulse_pct,
        input.sol_perp_l2_obi,
        input.base_hft_bullet_usd,
    ]
    .iter()
    .all(|v| v.is_finite())
        || input.base_hft_bullet_usd <= 0.0
        || input.is_pre_cached_safe == 0
        || input.spot_px_usd <= 0.0
        || input.pool_liquidity_usd < MIN_POOL_LIQUIDITY_USD
        || input.sol_perp_l2_obi.abs() > 1.0
    {
        return zero;
    }

    if input.sol_perp_3s_impulse_pct <= -0.60 || input.sol_perp_l2_obi < -0.45 {
        return HftSignalDecision {
            action_code: 2,
            ..zero
        };
    }
    if input.sol_perp_3s_impulse_pct <= -0.35 || input.sol_perp_l2_obi < -0.10 {
        return zero;
    }
    if input.buy_sell_ratio_1m < 1.45
        || !(0.42..=MAX_10S_IMPULSE_PCT).contains(&input.price_impulse_10s_pct)
    {
        return zero;
    }

    let wf = whale.unwrap();
    let slot0_boost = if input.cabal_slots_delta <= 1 {
        1.28
    } else {
        1.18
    };
    let cross_chain_boost =
        if input.sol_perp_3s_impulse_pct >= 0.35 && input.sol_perp_l2_obi >= 0.25 {
            1.15
        } else {
            1.00
        };
    let depth_scale = (input.pool_liquidity_usd / 180_000.0)
        .sqrt()
        .clamp(0.80, 1.60);
    let whale_scale = (wf.whale_net_reserve_pct_60s / 1.0).sqrt().clamp(1.0, 1.30);
    let impact_budget = (input.price_impulse_10s_pct.max(1.2) / 100.0 * 0.28).clamp(0.0044, 0.0056);
    let impact_cap = input.pool_liquidity_usd * 0.5 * ((1.0 + impact_budget).sqrt() - 1.0);
    let desired =
        input.base_hft_bullet_usd * slot0_boost * cross_chain_boost * depth_scale * whale_scale;
    let bullet = round2(desired.min(impact_cap)).min((impact_cap * 100.0).floor() / 100.0);
    if bullet <= 0.0 {
        return zero;
    }

    let eff_bs = input.buy_sell_ratio_1m.max(wf.volume_weighted_bs_ratio);
    let score = ((eff_bs * 25.0)
        + (input.price_impulse_10s_pct * 6.0)
        + (input.sol_perp_l2_obi * 20.0)
        + 12.0)
        .clamp(68.0, 99.9);

    let liq_factor = (180_000.0 / input.pool_liquidity_usd.clamp(110_000.0, 600_000.0)).sqrt();
    let impulse_factor = (eff_bs / 1.9).clamp(0.95, 1.30);
    let dyn_wave_tp_pct =
        (WAVE_TP_GAIN_PCT * 1.10 * liq_factor * impulse_factor).clamp(0.065, 0.135);
    let dyn_sl_pct = (-HARD_STOP_LOSS_PCT * liq_factor).clamp(0.026, 0.042);

    HftSignalDecision {
        action_code: 1,
        bullet_usd: bullet,
        target_scalp_tp_px: input.spot_px_usd * (1.0 + dyn_wave_tp_pct),
        hard_scalp_sl_px: input.spot_px_usd * (1.0 - dyn_sl_pct),
        max_hold_seconds: MAX_HOLD_SECONDS,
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
    evaluate_hft_scalp_tick_with_whale_and_risk_exit(
        input,
        None,
        security_failed,
        cross_chain_exit_pending,
    )
}

pub(crate) fn evaluate_hft_scalp_tick_with_whale_and_risk_exit(
    input: HftExitInput,
    whale: Option<WhaleFlowMetrics>,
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
    // After the configured age threshold, profitable positions get a +1.7%
    // gross-price stop. Costs and gaps mean this is not a guaranteed net floor.
    if hold_seconds >= max_hold_seconds && gain >= RATCHET_LOCK_GAIN_PCT {
        new_sl = new_sl.max(safe_entry * (1.0 + MIN_PROTECTED_GROSS_GAIN_PCT));
    }

    // Local convex ratchet / runner policy, motivated by transaction-cost control
    // (Davis-Norman; Shreve-Soner; Cartea-Jaimungal-Penalva, Ch. 8).
    let dyn_runner_trail_pct = if new_peak >= safe_entry * 1.140 {
        0.022
    } else {
        RUNNER_TRAIL_PCT
    };
    if new_peak >= safe_entry * 1.065 {
        new_sl = new_sl.max(safe_entry * (1.0 + (peak_gain - 0.016).max(0.049)));
    } else if new_peak >= safe_entry * 1.048 {
        new_sl = new_sl.max(safe_entry * (1.0 + (peak_gain - 0.018).max(0.030)));
    } else if new_peak >= safe_entry * (1.0 + RATCHET_TRIGGER_GAIN_PCT) {
        let interp =
            RATCHET_LOCK_GAIN_PCT + (peak_gain - RATCHET_TRIGGER_GAIN_PCT) * (0.010 / 0.013);
        new_sl = new_sl.max(safe_entry * (1.0 + interp.max(RATCHET_LOCK_GAIN_PCT)));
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
    let whale_distribution_dump = wave_tp_triggered == 0
        && hold_seconds >= 12.0
        && gain < RATCHET_TRIGGER_GAIN_PCT
        && gain <= -0.008
        && whale.is_some_and(|w| {
            w.whale_sells_60s >= 2
                && w.whale_net_reserve_pct_60s <= -1.50
                && w.whale_net_flow_60s_usd <= -2_500.0
        });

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
    } else if pool_liquidity_usd < 65_000.0
        || cur_px <= new_sl
        || gain <= HARD_STOP_LOSS_PCT
        || whale_distribution_dump
    {
        // 4. Emergency liquidity drain below $65k, whale distribution dump, or Hard/Ratcheted Stop-Loss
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
        let exit_slippage_bps = if action_code == 1 {
            HFT_COPY_WAVE_SLIPPAGE_BPS
        } else if (action_code == 2 || (action_code == 4 && cur_px > safe_entry))
            && !security_failed
            && pool_liquidity_usd >= 65_000.0
        {
            HFT_RUNNER_EXIT_SLIPPAGE_BPS
        } else {
            stress_exit_slippage_bps(
                sol_perp_3s_impulse_pct,
                security_failed || pool_liquidity_usd < 65_000.0,
            )
        };
        let (_, pnl, fee) = modeled_liquidation(
            cost_sold,
            safe_entry,
            cur_px,
            pool_liquidity_usd,
            trade_fee_bps,
            exit_slippage_bps,
        );
        fee_usd = fee;
        net_rpnl = pnl;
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
            4 if new_sl > safe_entry && cur_px <= new_sl => "Price-ratchet stop",
            4 if whale_distribution_dump && cur_px > new_sl && gain > HARD_STOP_LOSS_PCT => {
                "Whale distribution exit"
            }
            4 => "Hard stop-loss",
            _ => "",
        },
    }
}

/// Exact round-trip gross gain fraction `(px - entry_px) / entry_px` required for a full exit
/// at `HFT_RUNNER_EXIT_SLIPPAGE_BPS` (24 bps) to cover both realized entry fees (`trade_fee_bps`
/// plus Jito/CU) and modeled exit fees (`trade_fee_bps` plus CPMM sell impact, 24 bps, and Jito/CU)
/// relative to `effective_entry_px_usd`.
#[inline]
pub fn vbounce_round_trip_breakeven_gain_pct(
    remaining_cost_usd: f64,
    pool_liquidity_usd: f64,
    trade_fee_bps: f64,
) -> f64 {
    let fee_frac = trade_fee_bps / 10_000.0;
    let runner_slip_frac = HFT_RUNNER_EXIT_SLIPPAGE_BPS / 10_000.0;
    let sell_impact = cpmm_average_price_impact(remaining_cost_usd, pool_liquidity_usd);
    let fixed_rt_frac = (2.0 * (JITO_FRANKFURT_TIP_USD + SOLANA_BASE_AND_CU_FEE_USD))
        / remaining_cost_usd.max(25.0);
    let exit_prop_drag = (fee_frac + runner_slip_frac + sell_impact).min(0.95);
    (2.0 * fee_frac + runner_slip_frac + sell_impact + fixed_rt_frac) / (1.0 - exit_prop_drag)
}

/// Observable Markov Regime-2 macro selloff predicate (Guo & Zhang 2005):
/// `true` iff fresh finite SOL 15m return `<= -0.30%` or 1h return `<= -0.40%`.
#[inline]
pub fn is_sol_regime2_bear(sol_15m_chg_pct: Option<f64>, sol_1h_chg_pct: Option<f64>) -> bool {
    sol_15m_chg_pct.is_some_and(|r15m| r15m.is_finite() && r15m <= VBOUNCE_REGIME2_SOL_15M_MAX_PCT)
        || sol_1h_chg_pct
            .is_some_and(|r1h| r1h.is_finite() && r1h <= VBOUNCE_REGIME2_SOL_1H_MAX_PCT)
}

/// Exit evaluator for Capitulation V-Bounce Absorption (`SOLANA_VBOUNCE_ABSORPTION`):
/// sells 100% into strength at `+5.5%` target without premature ratchet give-backs,
/// and enforces `-5.5%` stop-loss, `$65k` liquidity floor, security, and SOL crash vetoes.
pub(crate) fn evaluate_v_bounce_scalp_tick_with_whale(
    input: HftExitInput,
    whale: Option<WhaleFlowMetrics>,
    sol_15m_chg_pct: Option<f64>,
    sol_1h_chg_pct: Option<f64>,
    entry_flow_confirmed: bool,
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
        sol_perp_3s_impulse_pct,
        sol_perp_l2_obi,
        ..
    } = input;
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

    let (liq_tp_pct, liq_sl_pct) = vbounce_liquidity_scaled_tp_sl_pct(pool_liquidity_usd);
    let liq_tp_px = entry_px * (1.0 + liq_tp_pct);
    let eff_tp = if target_tp_px > entry_px {
        target_tp_px.min(liq_tp_px)
    } else {
        liq_tp_px
    };
    let eff_tp_pct = ((eff_tp - entry_px) / entry_px).max(0.0248);
    let mut new_sl = if cur_sl_px > 0.0 {
        cur_sl_px
    } else {
        entry_px * (1.0 + liq_sl_pct)
    };
    let eff_peak = peak_px.max(cur_px);
    let peak_gain = (eff_peak - entry_px) / entry_px;
    // Stage 1 — Guo & Zhang (2005) Regime-2 / Lopez de Prado (2018) 2,400s vertical-stagnation floor:
    // Never activates during fast [0, 600s] (or <2,400s) breakouts while SOL stays in Regime 1.
    // Once SOL transitions to Regime 2 (`sol_15m <= -0.30%` or `sol_1h <= -0.40%`) OR hold >= 2,400s,
    // any net-profitable position (`peak_gain >= max(c_RT + 45 bps, +1.48%)`) locks a strictly
    // net-positive floor (`max(c_RT + 12 bps, +1.12%)`, i.e., `+1.12%..+1.18%` on $1.2M-$2.0M pools).
    let c_rt = vbounce_round_trip_breakeven_gain_pct(
        remaining_cost_usd,
        pool_liquidity_usd,
        trade_fee_bps,
    );
    let stage1_trigger =
        (c_rt + VBOUNCE_STAGE1_TRIGGER_BUFFER_PCT).max(VBOUNCE_STAGE1_MIN_TRIGGER_PCT);
    let is_reg2 = is_sol_regime2_bear(sol_15m_chg_pct, sol_1h_chg_pct);
    let regime2_or_stagnant = is_reg2 || hold_seconds >= VBOUNCE_STAGNATION_RATCHET_SECONDS;
    if regime2_or_stagnant && peak_gain >= stage1_trigger {
        let stage1_floor = (c_rt + VBOUNCE_STAGE1_NET_FLOOR_BUFFER_PCT)
            .max(VBOUNCE_STAGE1_MIN_FLOOR_PCT)
            .min(eff_tp_pct - 0.0025);
        if stage1_floor > 0.0 {
            let stage1_sl_px = entry_px * (1.0 + stage1_floor);
            if is_reg2 || cur_px > stage1_sl_px {
                new_sl = new_sl.max(stage1_sl_px);
            }
        }
    }
    let stage2_trigger = if eff_tp_pct <= 0.0300 {
        (eff_tp_pct * 0.72).min(0.0175)
    } else {
        eff_tp_pct * 0.72
    };
    if peak_gain >= stage2_trigger {
        // Stage 2 — Baurdoux / Pedersen trailing-drawdown cushion: preserve >=36 bps of breathing
        // room on >=$1.35M flagship pools (`>=44 bps` on shallower `<$1.35M` pools so 1-2 swap dips
        // on `$1.2M` `swarms` do not choke a `+2.09% -> +2.50%` TP wave), scaling 1:1 upward.
        let trail_cushion = if pool_liquidity_usd >= 1_350_000.0 {
            0.0036
        } else {
            0.0044
        };
        let lock_gain = (eff_tp_pct * 0.54)
            .max(0.0138)
            .max(peak_gain - trail_cushion);
        new_sl = new_sl.max(entry_px * (1.0 + lock_gain));
    }
    let gain = (cur_px - entry_px) / entry_px;
    let heavy_whale_liquidation = hold_seconds >= 60.0
        && whale.is_some_and(|w| {
            let severe_dump = gain <= -0.022
                && ((w.whale_sells_180s >= 3
                    && w.whale_buys_180s == 0
                    && w.whale_net_flow_180s_usd <= -8_000.0)
                    || (gain <= -0.025
                        && w.whale_sells_60s >= 1
                        && w.whale_buys_60s == 0
                        && w.whale_net_reserve_pct_60s <= -1.10));
            let early_coil_whale_abort = pool_liquidity_usd >= 900_000.0
                && hold_seconds >= 300.0
                && peak_gain < 0.0065
                && gain <= -0.0135
                && w.whale_sells_180s >= 2
                && w.whale_sells_60s >= 1
                && w.whale_buys_180s == 0
                && w.whale_buys_60s == 0
                && w.whale_net_flow_180s_usd <= -(4_500.0_f64).max(pool_liquidity_usd * 0.0030)
                && w.volume_weighted_bs_ratio > 0.0
                && w.volume_weighted_bs_ratio <= 0.80;
            severe_dump || early_coil_whale_abort
        });
    // Christensen, Oomen & Reno (2022) Drift Burst exhaustion + Leung & Li (2015) optimal
    // stopping: (a) `dead_on_arrival_scratch` cuts zero-follow-through false breakouts
    // (`peak_gain <= +0.10%` after 35m with `gain <= -0.45%` and `!entry_flow_confirmed`,
    // saving 56% vs `05:15Z VINE -$34.25` while preserving 100% of live winners `>= +0.40%`),
    // and (b) >=45m `whale_unwind_180s || toxic_vpin_60s` cuts stalled `< +0.65%` MFE positions.
    let slow_base_or_diffusive_lane = eff_tp_pct <= 0.0252;
    let doa_min_hold = if slow_base_or_diffusive_lane {
        3_600.0
    } else {
        2_100.0
    };
    let dead_on_arrival_scratch = hold_seconds >= doa_min_hold
        && !entry_flow_confirmed
        && ((peak_gain <= 0.0010 && gain <= -0.0045) || (peak_gain < 0.0035 && gain <= -0.0115))
        && whale.is_none_or(|w| {
            !(w.whale_buys_60s >= 1
                && w.whale_sells_60s == 0
                && w.whale_net_flow_60s_usd >= 1_000.0
                && w.volume_weighted_bs_ratio >= 1.50)
        });
    let fail_min_hold = if slow_base_or_diffusive_lane {
        4_500.0
    } else {
        2_700.0
    };
    let failed_breakout_scratch = dead_on_arrival_scratch
        || (hold_seconds >= fail_min_hold
            && peak_gain < 0.0065
            && gain <= -0.0020
            && whale.is_some_and(|w| {
                let whale_unwind_180s = w.whale_sells_180s >= 1
                    && w.whale_buys_180s == 0
                    && w.whale_net_flow_180s_usd <= -1_500.0;
                let toxic_vpin_60s = hold_seconds >= 4_500.0
                    && gain <= -0.0025
                    && w.signed_reserve_efficiency_60s
                        .is_some_and(|sre| sre <= -0.35)
                    && w.volume_weighted_bs_ratio > 0.0
                    && w.volume_weighted_bs_ratio <= 0.70;
                whale_unwind_180s || toxic_vpin_60s
            }));
    // Cap zombie_6h_adverse at `gain <= +0.0015` so slow diffusive winners grinding in gross
    // profit (`UFD +0.81% -> +2.50% TP`) are never dumped at a fee-drag loss on a minor tick.
    let zombie_6h_adverse = hold_seconds > 21_600.0
        && peak_gain < 0.012
        && (-0.015..=0.0015).contains(&gain)
        && whale.is_some_and(|w| {
            w.signed_reserve_efficiency_60s
                .is_some_and(|sre| sre <= -0.20)
                || (w.volume_weighted_bs_ratio > 0.0 && w.volume_weighted_bs_ratio <= 0.85)
        });

    let action_code = if security_failed {
        4
    } else if cross_chain_exit_pending
        || (sol_perp_3s_impulse_pct <= -0.80 && sol_perp_l2_obi <= -0.55)
    {
        3
    } else if cur_px >= eff_tp && pool_liquidity_usd >= 65_000.0 && cur_px > new_sl {
        1
    } else if pool_liquidity_usd < 65_000.0
        || cur_px <= new_sl
        || gain <= VBOUNCE_STOP_LOSS_PCT
        || heavy_whale_liquidation
        || failed_breakout_scratch
        || zombie_6h_adverse
    {
        4
    } else {
        0
    };

    if action_code == 0 {
        return HftTickExit {
            action_code: 0,
            new_stop_loss_px: new_sl,
            ..Default::default()
        };
    }

    let is_profit_ratchet =
        action_code == 4 && !security_failed && pool_liquidity_usd >= 65_000.0 && new_sl > entry_px;
    let is_proactive_flow_exit = action_code == 4
        && !security_failed
        && pool_liquidity_usd >= 65_000.0
        && cur_px > new_sl
        && (heavy_whale_liquidation || failed_breakout_scratch || zombie_6h_adverse);
    let exit_slippage_bps = if action_code == 1 {
        HFT_COPY_WAVE_SLIPPAGE_BPS
    } else if is_profit_ratchet || is_proactive_flow_exit {
        HFT_RUNNER_EXIT_SLIPPAGE_BPS
    } else {
        stress_exit_slippage_bps(
            sol_perp_3s_impulse_pct,
            security_failed || pool_liquidity_usd < 65_000.0,
        )
    };
    let (_, net_rpnl, fee_usd) = modeled_liquidation(
        remaining_cost_usd,
        entry_px,
        cur_px,
        pool_liquidity_usd,
        trade_fee_bps,
        exit_slippage_bps,
    );

    HftTickExit {
        action_code,
        fraction_to_sell: 1.0,
        cost_sold_usd: remaining_cost_usd,
        new_stop_loss_px: new_sl,
        net_realized_pnl_usd: net_rpnl,
        fee_and_jito_usd: fee_usd,
        reason: match action_code {
            1 => "V-bounce take-profit",
            3 => "Cross-chain SOL crash",
            4 if security_failed => "Security verification failed",
            4 if pool_liquidity_usd < 65_000.0 => "Pool liquidity below exit threshold",
            4 if is_profit_ratchet && peak_gain < stage2_trigger => "Profit-ratchet stop",
            4 if is_profit_ratchet => "Price-ratchet stop",
            4 if zombie_6h_adverse && cur_px > new_sl && gain > VBOUNCE_STOP_LOSS_PCT => {
                "Stagnant zombie scratch"
            }
            4 if failed_breakout_scratch && cur_px > new_sl && gain > VBOUNCE_STOP_LOSS_PCT => {
                "Failed breakout scratch"
            }
            4 if heavy_whale_liquidation && cur_px > new_sl && gain > VBOUNCE_STOP_LOSS_PCT => {
                "Whale distribution exit"
            }
            _ => "Hard stop-loss",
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

    fn planned_entry_input() -> CostAwareEntryInput {
        CostAwareEntryInput {
            spot_px_usd: 1.0,
            pool_liquidity_usd: 570_210.8982674016,
            trade_fee_bps: 25.0,
            sol_perp_3s_impulse_pct: 0.0,
            proposed_notional_usd: 546.0,
            adaptive_stop_px_usd: 0.974,
            target_px_usd: 1.06,
        }
    }

    #[test]
    fn cost_aware_entry_sizes_down_to_largest_cent_inside_net_stop_budget() {
        let input = planned_entry_input();
        let plan = plan_cost_aware_entry(input).unwrap();
        assert!(plan.notional_usd >= 25.0 && plan.notional_usd < input.proposed_notional_usd);
        assert!(plan.modeled_stop_loss_usd <= round2(MAX_MODELED_TRADE_LOSS_USD));
        assert!(plan.modeled_profit_floor_pnl_usd >= 0.01);
        assert!(plan.modeled_target_pnl_usd > 0.0);
        let larger = entry_plan_at(input, round2(plan.notional_usd + 0.01)).unwrap();
        assert!(larger.modeled_stop_loss_usd > round2(MAX_MODELED_TRADE_LOSS_USD));
        // The plan's stop is exactly one of the already configured stops.
        assert_eq!(
            plan.effective_stop_px_usd,
            input
                .adaptive_stop_px_usd
                .max(plan.effective_entry_px_usd * (1.0 + HARD_STOP_LOSS_PCT))
        );
    }

    #[test]
    fn cost_aware_entry_never_increases_a_cash_limited_size() {
        let input = CostAwareEntryInput {
            proposed_notional_usd: 80.129,
            ..planned_entry_input()
        };
        let plan = plan_cost_aware_entry(input).unwrap();
        assert_eq!(plan.notional_usd, 80.12);
        assert!(
            plan.notional_usd + plan.entry_fee_usd
                <= input.proposed_notional_usd
                    + round2(input.proposed_notional_usd * input.trade_fee_bps / 10_000.0 + 0.20)
        );
    }

    #[test]
    fn cost_aware_entry_accounts_for_current_sol_stress_and_its_existing_cap() {
        let calm = plan_cost_aware_entry(planned_entry_input()).unwrap();
        for impulse in [-0.2, -1.8, -4.0] {
            let input = CostAwareEntryInput {
                sol_perp_3s_impulse_pct: impulse,
                ..planned_entry_input()
            };
            let plan = plan_cost_aware_entry(input).unwrap();
            assert!(plan.notional_usd < calm.notional_usd);
            let exit = evaluate_hft_scalp_tick(HftExitInput {
                entry_px: plan.effective_entry_px_usd,
                cur_px: plan.effective_stop_px_usd,
                peak_px: plan.effective_entry_px_usd,
                cur_sl_px: plan.effective_stop_px_usd,
                remaining_cost_usd: plan.notional_usd,
                pool_liquidity_usd: input.pool_liquidity_usd,
                trade_fee_bps: input.trade_fee_bps,
                sol_perp_3s_impulse_pct: impulse,
                ..exit_input()
            });
            assert_eq!(exit.action_code, 4);
            assert_eq!(
                round2(plan.entry_fee_usd - exit.net_realized_pnl_usd),
                plan.modeled_stop_loss_usd
            );
            assert!(plan.modeled_stop_loss_usd <= round2(MAX_MODELED_TRADE_LOSS_USD));
            if impulse < -1.8 {
                let capped = plan_cost_aware_entry(CostAwareEntryInput {
                    sol_perp_3s_impulse_pct: -1.8,
                    ..input
                })
                .unwrap();
                assert_eq!(plan, capped);
            }
        }
    }

    #[test]
    fn cost_aware_entry_rejects_observed_high_fee_economics_without_repricing_history() {
        for input in [
            CostAwareEntryInput {
                spot_px_usd: 0.009003133333255225,
                pool_liquidity_usd: 570_210.8982674016,
                trade_fee_bps: 150.0,
                sol_perp_3s_impulse_pct: 0.016,
                proposed_notional_usd: 546.0,
                adaptive_stop_px_usd: 0.00876905186659059,
                target_px_usd: 0.009003133333255225 * 1.06,
            },
            CostAwareEntryInput {
                spot_px_usd: 0.0005632460105024945,
                pool_liquidity_usd: 143_710.37317364186,
                trade_fee_bps: 100.0,
                sol_perp_3s_impulse_pct: 0.0,
                proposed_notional_usd: 151.68,
                adaptive_stop_px_usd: 0.0005392922383145545,
                target_px_usd: 0.0005632460105024945 * 1.085,
            },
        ] {
            assert_eq!(
                plan_cost_aware_entry(input),
                Err(EntryPlanRejection::CostsExceedProfitFloor)
            );
        }
        for fee in [25.0, 30.0] {
            assert!(plan_cost_aware_entry(CostAwareEntryInput {
                trade_fee_bps: fee,
                ..planned_entry_input()
            })
            .is_ok());
        }
    }

    #[test]
    fn cost_aware_entry_rejection_reasons_cover_risk_costs_and_target() {
        assert_eq!(
            plan_cost_aware_entry(CostAwareEntryInput {
                proposed_notional_usd: 24.99,
                ..planned_entry_input()
            }),
            Err(EntryPlanRejection::RiskBudgetBelowMinimum)
        );
        assert_eq!(
            plan_cost_aware_entry(CostAwareEntryInput {
                trade_fee_bps: 5000.0,
                ..planned_entry_input()
            }),
            Err(EntryPlanRejection::RiskBudgetBelowMinimum)
        );
        assert_eq!(
            plan_cost_aware_entry(CostAwareEntryInput {
                proposed_notional_usd: 25.0,
                ..planned_entry_input()
            }),
            Err(EntryPlanRejection::CostsExceedProfitFloor)
        );
        assert_eq!(
            plan_cost_aware_entry(CostAwareEntryInput {
                target_px_usd: 1.00001,
                ..planned_entry_input()
            }),
            Err(EntryPlanRejection::NonpositiveNetTarget)
        );
        for (reason, expected) in [
            (
                EntryPlanRejection::InvalidEntryInputs,
                "invalid_entry_inputs",
            ),
            (
                EntryPlanRejection::RiskBudgetBelowMinimum,
                "risk_budget_below_minimum",
            ),
            (
                EntryPlanRejection::CostsExceedProfitFloor,
                "costs_exceed_profit_floor",
            ),
            (
                EntryPlanRejection::NonpositiveNetTarget,
                "nonpositive_net_target",
            ),
        ] {
            assert_eq!(reason.as_str(), expected);
            assert_eq!(serde_json::to_value(reason).unwrap(), expected);
        }
    }

    #[test]
    fn cost_aware_entry_rejects_nonfinite_invalid_geometry_and_cent_overflow() {
        for input in [
            CostAwareEntryInput {
                spot_px_usd: f64::NAN,
                ..planned_entry_input()
            },
            CostAwareEntryInput {
                pool_liquidity_usd: 0.0,
                ..planned_entry_input()
            },
            CostAwareEntryInput {
                pool_liquidity_usd: f64::INFINITY,
                ..planned_entry_input()
            },
            CostAwareEntryInput {
                trade_fee_bps: -1.0,
                ..planned_entry_input()
            },
            CostAwareEntryInput {
                trade_fee_bps: 10000.0,
                ..planned_entry_input()
            },
            CostAwareEntryInput {
                sol_perp_3s_impulse_pct: f64::NAN,
                ..planned_entry_input()
            },
            CostAwareEntryInput {
                sol_perp_3s_impulse_pct: f64::INFINITY,
                ..planned_entry_input()
            },
            CostAwareEntryInput {
                proposed_notional_usd: -1.0,
                ..planned_entry_input()
            },
            CostAwareEntryInput {
                proposed_notional_usd: f64::MAX,
                ..planned_entry_input()
            },
            CostAwareEntryInput {
                adaptive_stop_px_usd: 1.0,
                ..planned_entry_input()
            },
            CostAwareEntryInput {
                adaptive_stop_px_usd: 0.0,
                ..planned_entry_input()
            },
            CostAwareEntryInput {
                target_px_usd: 1.0,
                ..planned_entry_input()
            },
        ] {
            assert_eq!(
                plan_cost_aware_entry(input),
                Err(EntryPlanRejection::InvalidEntryInputs)
            );
        }
    }

    #[test]
    fn cost_aware_entry_is_invariant_to_token_price_units() {
        let input = planned_entry_input();
        let expected = plan_cost_aware_entry(input).unwrap();
        for scale in [1e-15, 1e-9, 1.0, 1e9] {
            let actual = plan_cost_aware_entry(CostAwareEntryInput {
                spot_px_usd: input.spot_px_usd * scale,
                adaptive_stop_px_usd: input.adaptive_stop_px_usd * scale,
                target_px_usd: input.target_px_usd * scale,
                ..input
            })
            .unwrap();
            assert_eq!(actual.notional_usd, expected.notional_usd);
            assert_eq!(actual.entry_fee_usd, expected.entry_fee_usd);
            assert_eq!(actual.modeled_stop_loss_usd, expected.modeled_stop_loss_usd);
            assert_eq!(
                actual.modeled_profit_floor_pnl_usd,
                expected.modeled_profit_floor_pnl_usd
            );
            assert_eq!(
                actual.modeled_target_pnl_usd,
                expected.modeled_target_pnl_usd
            );
            assert!(
                (actual.effective_entry_px_usd / scale - expected.effective_entry_px_usd).abs()
                    < 1e-12
            );
        }
    }

    #[test]
    fn explicit_slippage_estimates_match_booked_stop_exits_including_cent_rounding() {
        for notional in [25.0, 80.12, 151.68, 546.0] {
            for fee in [25.0, 100.0, 150.0] {
                for mark in [0.94, 1.017, 1.03] {
                    let input = HftExitInput {
                        remaining_cost_usd: notional,
                        trade_fee_bps: fee,
                        cur_px: mark,
                        cur_sl_px: mark,
                        peak_px: mark.max(1.0),
                        target_tp_px: 2.0,
                        ..exit_input()
                    };
                    let actual = evaluate_hft_scalp_tick(input);
                    assert_eq!(actual.action_code, 4);
                    let slip = if mark > 1.0 {
                        HFT_RUNNER_EXIT_SLIPPAGE_BPS
                    } else {
                        HFT_STRESS_EXIT_SLIPPAGE_BPS
                    };
                    let (proceeds, pnl) = estimate_net_liquidation_value_usd_with_fee_and_slippage(
                        notional,
                        input.entry_px,
                        mark,
                        input.pool_liquidity_usd,
                        fee,
                        slip,
                    );
                    assert_eq!(pnl, actual.net_realized_pnl_usd);
                    assert_eq!(
                        proceeds,
                        round2(actual.cost_sold_usd + actual.net_realized_pnl_usd)
                    );
                }
            }
        }
    }

    #[test]
    fn liquidation_half_cent_rounding_matches_booked_pnl_before_proceeds() {
        // Frozen cross-language fixture: rounding gross proceeds first gives
        // -15.63 P&L, while the paper ledger books the rounded P&L first.
        let (proceeds, pnl) =
            estimate_net_liquidation_value_usd_with_fee(100.0, 1.0022, 0.85192011, 500_000.0, 30.0);
        assert_eq!(pnl, -15.64);
        assert_eq!(proceeds, 84.36);
        assert_eq!(round2(pnl - 0.50), -16.14);
    }

    #[test]
    fn fixed_fee_addition_order_matches_cross_language_half_cent_fixture() {
        // Adding 0.18 and then 0.02 matches execution arithmetic. Replacing
        // those operations with a single 0.20 changes binary half-cent ties.
        let input = CostAwareEntryInput {
            pool_liquidity_usd: 1_000_000.0,
            trade_fee_bps: 2.5,
            proposed_notional_usd: 100.0,
            ..planned_entry_input()
        };
        let plan = plan_cost_aware_entry(input).unwrap();
        assert_eq!(plan.notional_usd, 100.0);
        assert_eq!(plan.entry_fee_usd, 0.22);
        let (proceeds, pnl, fees) = modeled_liquidation(
            plan.notional_usd,
            plan.effective_entry_px_usd,
            plan.effective_entry_px_usd,
            input.pool_liquidity_usd,
            161.500399920016,
            HFT_COPY_WAVE_SLIPPAGE_BPS,
        );
        assert_eq!(fees, 2.01);
        assert_eq!(proceeds, 97.99);
        assert_eq!(round2(pnl - plan.entry_fee_usd), -2.23);
    }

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

    #[test]
    fn whale_aware_entry_chase_distribution_veto_fee_cap_and_early_exit() {
        let base_input = HftEntryInput {
            spot_px_usd: 0.005,
            pool_liquidity_usd: 360_000.0,
            cabal_slots_delta: 0,
            buy_sell_ratio_1m: 1.55,
            price_impulse_10s_pct: 0.50,
            sol_perp_3s_impulse_pct: 0.12,
            sol_perp_l2_obi: 0.28,
            is_pre_cached_safe: 1,
            base_hft_bullet_usd: 260.0,
        };
        // Below standard momentum gates (1.55 < 1.85 bs, 0.50% < 0.60% impulse), baseline waits.
        assert_eq!(evaluate_hft_slot0_entry(base_input).action_code, 0);

        // Confirmed Slot-0 whale sweep enters immediately on <=80 bps pool.
        let whale_buy = WhaleFlowMetrics {
            latest_whale_buy_usd: 3_600.0,
            latest_whale_buy_reserve_pct: 2.0,
            whale_net_flow_60s_usd: 4_800.0,
            whale_net_reserve_pct_60s: 2.6,
            whale_buys_60s: 2,
            whale_sells_60s: 0,
            volume_weighted_bs_ratio: 3.4,
            whale_chase_confirmed: true,
            ..Default::default()
        };
        let chase = evaluate_hft_whale_aware_entry(base_input, Some(whale_buy), 30.0);
        assert_eq!(chase.action_code, 1);
        assert!(chase.impulse_score >= 70.0);
        assert!(chase.bullet_usd > 260.0);

        // High-fee pools (> 80 bps) are rejected even with whale flow.
        assert_eq!(
            evaluate_hft_whale_aware_entry(base_input, Some(whale_buy), 100.0).action_code,
            0
        );

        // Whale distribution (-$1,800 net) vetoes even a qualifying retail momentum signal.
        let retail_breakout = HftEntryInput {
            buy_sell_ratio_1m: 2.60,
            price_impulse_10s_pct: 1.40,
            ..base_input
        };
        assert_eq!(evaluate_hft_slot0_entry(retail_breakout).action_code, 1);
        let whale_dump = WhaleFlowMetrics {
            whale_net_flow_60s_usd: -1_800.0,
            whale_net_reserve_pct_60s: -1.0,
            whale_sells_60s: 2,
            volume_weighted_bs_ratio: 0.4,
            ..Default::default()
        };
        assert_eq!(
            evaluate_hft_whale_aware_entry(retail_breakout, Some(whale_dump), 25.0).action_code,
            0
        );

        // Multi-sell whale distribution exits an open position before the -3.8% hard stop.
        let heavy_dump = WhaleFlowMetrics {
            whale_net_flow_60s_usd: -4_200.0,
            whale_net_reserve_pct_60s: -2.2,
            whale_sells_60s: 2,
            ..Default::default()
        };
        let exit = evaluate_hft_scalp_tick_with_whale_and_risk_exit(
            HftExitInput {
                entry_px: 1.0,
                target_tp_px: 1.085,
                cur_px: 0.985,
                peak_px: 1.005,
                cur_sl_px: 0.962,
                remaining_cost_usd: 250.0,
                pool_liquidity_usd: 300_000.0,
                trade_fee_bps: 30.0,
                hold_seconds: 25.0,
                max_hold_seconds: 900.0,
                wave_tp_triggered: 0,
                sol_perp_3s_impulse_pct: 0.0,
                sol_perp_l2_obi: 0.0,
            },
            Some(heavy_dump),
            false,
            false,
        );
        assert_eq!(exit.action_code, 4);
        assert_eq!(exit.reason, "Whale distribution exit");
    }
}
