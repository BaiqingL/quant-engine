//! Cross-Pod Upswing/Downswing Mode Switch & Idle Cash Yield Sweep:
//!   - Reads Perp Whale Short Ratio (`>= 65%` triggers Downswing Defense Mode on Spot)
//!   - Computes Kamino USDC (`8.45%`), JitoSOL (`4.86%`), and HL Carry (`7.30%`) sweeps

use crate::types::DualitySweepResultC;

pub fn compute_duality_sweep(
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
