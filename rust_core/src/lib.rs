//! Native Rust Core (`libweb3_quant_core.so`) — Modular FFI Entrypoint.
//! Organizes trading logic into domain modules:
//!   - `types`: C-compatible `#[repr(C)]` FFI structs
//!   - `perp_engine`: Perpetuals entry, tick ratchet, TP1, super-runner trail & resting limit guards
//!   - `spot_engine`: DEX Spot tick, 25% LP-drain front-runner, multi-tranche TPs & time-stops
//!   - `orderbook`: 5-level L2 book VWAP walker, OBI micro-price & AMM pool reserve verifier
//!   - `duality_sweep`: Cross-Pod Upswing/Downswing mode switch & idle cash yield sweep
//!   - `io_uring_writer`: Persistent thread-local Linux `io_uring` ring & atomic `/dev/shm` rename

pub mod duality_sweep;
pub mod hft_engine;
pub mod io_uring_writer;
pub mod orderbook;
pub mod perp_engine;
pub mod spot_engine;
pub mod types;

use hft_engine::{HftSignalDecisionC, HftTickExitC};
use types::{
    AmmFillResultC, DualitySweepResultC, L2WalkResultC, LimitTickResultC, PerpEntryDecisionC,
    PerpTickResultC, SpotTickResultC,
};

#[no_mangle]
pub extern "C" fn rust_evaluate_perp_entry(
    side_sign: i32, is_tier1_major: i32, mark_px: f64, whale_vwap_px: f64,
    pf_consensus_ratio: f64, aligned_elites_count: i32, shadow_vaults_aligned: i32,
    same_side_losers: i32, opp_side_loser_usd: f64, funding_annual_pct: f64,
    atr_14h_pct: f64, open_interest_usd: f64, volume_24h_usd: f64, base_margin_usd: f64,
) -> PerpEntryDecisionC {
    perp_engine::evaluate_perp_entry(
        side_sign, is_tier1_major, mark_px, whale_vwap_px, pf_consensus_ratio,
        aligned_elites_count, shadow_vaults_aligned, same_side_losers, opp_side_loser_usd,
        funding_annual_pct, atr_14h_pct, open_interest_usd, volume_24h_usd, base_margin_usd,
    )
}

#[no_mangle]
pub extern "C" fn rust_evaluate_perp_tick(
    side_sign: i32, entry_px: f64, mark_px: f64, prev_peak_favor_px: f64,
    cur_stop_loss_px: f64, tp1_px: f64, breakeven_px: f64, tp2_px: f64,
    margin_usd: f64, leverage: f64, hourly_atr_pct: f64, tp1_triggered: i32,
    step1_triggered: i32, hold_hours: f64, taker_fee_bps: f64, latency_drift_bps: f64,
) -> PerpTickResultC {
    perp_engine::evaluate_perp_tick(
        side_sign, entry_px, mark_px, prev_peak_favor_px, cur_stop_loss_px, tp1_px,
        breakeven_px, tp2_px, margin_usd, leverage, hourly_atr_pct, tp1_triggered,
        step1_triggered, hold_hours, taker_fee_bps, latency_drift_bps,
    )
}

#[no_mangle]
pub extern "C" fn rust_evaluate_perp_limit(
    side_sign: i32, limit_px: f64, mark_px: f64, prev_best_favorable_px: f64,
    tp1_px: f64, age_seconds: f64, ttl_seconds: f64, max_runaway_cancel_pct: f64,
    max_gap_overshoot_pct: f64, margin_usd: f64, leverage: f64, maker_fee_bps: f64,
) -> LimitTickResultC {
    perp_engine::evaluate_perp_limit(
        side_sign, limit_px, mark_px, prev_best_favorable_px, tp1_px, age_seconds,
        ttl_seconds, max_runaway_cancel_pct, max_gap_overshoot_pct, margin_usd,
        leverage, maker_fee_bps,
    )
}

#[no_mangle]
pub extern "C" fn rust_evaluate_spot_tick(
    is_solana: i32, entry_px: f64, cur_px: f64, prev_peak_px: f64,
    prev_peak_gain_pct: f64, cur_sl_px: f64, remaining_cost_usd: f64,
    entry_liquidity_usd: f64, live_liquidity_usd: f64, hold_hours: f64,
    tp0_triggered: i32, tp1_triggered: i32, tp2_triggered: i32,
    stage1_5_locked: i32, stage2_locked: i32,
) -> SpotTickResultC {
    spot_engine::evaluate_spot_tick(
        is_solana, entry_px, cur_px, prev_peak_px, prev_peak_gain_pct, cur_sl_px,
        remaining_cost_usd, entry_liquidity_usd, live_liquidity_usd, hold_hours,
        tp0_triggered, tp1_triggered, tp2_triggered, stage1_5_locked, stage2_locked,
    )
}

#[no_mangle]
pub extern "C" fn rust_walk_l2_book(
    is_buy: i32, notional_usd: f64,
    bid_prices: *const f64, bid_sizes: *const f64, bids_len: usize,
    ask_prices: *const f64, ask_sizes: *const f64, asks_len: usize,
    max_slippage_bps: f64, min_10bps_depth_usd: f64, fee_bps: f64, latency_drift_bps: f64,
) -> L2WalkResultC {
    orderbook::walk_l2_book(
        is_buy, notional_usd, bid_prices, bid_sizes, bids_len,
        ask_prices, ask_sizes, asks_len, max_slippage_bps, min_10bps_depth_usd,
        fee_bps, latency_drift_bps,
    )
}

#[no_mangle]
pub extern "C" fn rust_verify_amm_fill(
    spot_px_usd: f64, total_liquidity_usd: f64, bullet_usd: f64,
    is_buy: i32, is_solana: i32, lp_fee_bps: f64,
) -> AmmFillResultC {
    orderbook::verify_amm_fill(spot_px_usd, total_liquidity_usd, bullet_usd, is_buy, is_solana, lp_fee_bps)
}

#[no_mangle]
pub extern "C" fn rust_evaluate_l2_microstructure(
    bid_depth_10bps: f64, ask_depth_10bps: f64, best_bid: f64, best_ask: f64,
    best_bid_sz: f64, best_ask_sz: f64, side_sign: i32,
) -> f64 {
    orderbook::evaluate_l2_microstructure(
        bid_depth_10bps, ask_depth_10bps, best_bid, best_ask, best_bid_sz, best_ask_sz, side_sign,
    )
}

#[no_mangle]
pub extern "C" fn rust_compute_duality_sweep(
    short_perps_count: i32, total_perps_count: i32, downswing_trigger_ratio: f64,
    idle_perp_usd: f64, idle_sol_spot_usd: f64, idle_base_spot_usd: f64,
    short_perp_notional_usd: f64, dt_hours: f64,
) -> DualitySweepResultC {
    duality_sweep::compute_duality_sweep(
        short_perps_count, total_perps_count, downswing_trigger_ratio, idle_perp_usd,
        idle_sol_spot_usd, idle_base_spot_usd, short_perp_notional_usd, dt_hours,
    )
}

#[no_mangle]
pub extern "C" fn rust_evaluate_hft_slot0_entry(
    spot_px_usd: f64, pool_liquidity_usd: f64, cabal_slots_delta: i32,
    buy_sell_ratio_1m: f64, price_impulse_10s_pct: f64, sol_perp_3s_impulse_pct: f64,
    sol_perp_l2_obi: f64, is_pre_cached_safe: i32, base_hft_bullet_usd: f64,
) -> HftSignalDecisionC {
    hft_engine::evaluate_hft_slot0_entry(
        spot_px_usd, pool_liquidity_usd, cabal_slots_delta, buy_sell_ratio_1m,
        price_impulse_10s_pct, sol_perp_3s_impulse_pct, sol_perp_l2_obi,
        is_pre_cached_safe, base_hft_bullet_usd,
    )
}

#[no_mangle]
pub extern "C" fn rust_evaluate_hft_scalp_tick(
    entry_px: f64, cur_px: f64, peak_px: f64, cur_sl_px: f64,
    remaining_cost_usd: f64, pool_liquidity_usd: f64, hold_seconds: f64,
    max_hold_seconds: f64, wave_tp_triggered: i32, sol_perp_3s_impulse_pct: f64,
    sol_perp_l2_obi: f64,
) -> HftTickExitC {
    hft_engine::evaluate_hft_scalp_tick(
        entry_px, cur_px, peak_px, cur_sl_px, remaining_cost_usd, pool_liquidity_usd,
        hold_seconds, max_hold_seconds, wave_tp_triggered, sol_perp_3s_impulse_pct,
        sol_perp_l2_obi,
    )
}

#[no_mangle]
pub extern "C" fn rust_io_uring_write_state(
    path_ptr: *const u8, path_len: usize, data_ptr: *const u8, data_len: usize,
) -> i64 {
    io_uring_writer::write_state_atomic(path_ptr, path_len, data_ptr, data_len)
}

pub mod solana_oracle;
// Pointer contracts: callers supply readable buffers for len bytes for the duration
// of each call. Null and excessive lengths fail closed before slice construction.
unsafe fn account_slice<'a>(ptr: *const u8, len: usize) -> Option<&'a [u8]> {
    if ptr.is_null() || len > 10_485_760 { None } else { Some(std::slice::from_raw_parts(ptr,len)) }
}
#[no_mangle]
pub unsafe extern "C" fn rust_decode_solana_pool(ptr: *const u8, len: usize, kind: i32) -> types::SolanaPoolC {
    account_slice(ptr,len).map(|r| solana_oracle::decode_pool(r,kind)).unwrap_or_default()
}
#[no_mangle]
pub unsafe extern "C" fn rust_decode_solana_token(ptr: *const u8, len: usize, owner: i32, vault: i32) -> types::SolanaTokenC {
    account_slice(ptr,len).map(|r| solana_oracle::token(r,owner,vault != 0)).unwrap_or_default()
}
#[no_mangle]
pub unsafe extern "C" fn rust_solana_pool_price(ptr: *const u8, len: usize, kind: i32, r0:u64, r1:u64, d0:i32, d1:i32, ti:i32, quote:f64, now:f64) -> types::SolanaPriceC {
    account_slice(ptr,len).map(|r| solana_oracle::price(r,kind,[r0,r1],[d0,d1],ti,quote,now)).unwrap_or_default()
}

#[no_mangle]
pub unsafe extern "C" fn rust_evaluate_l2_hft_entry(bp:*const f64, bs:*const f64, nb:usize, ap:*const f64, az:*const f64, na:usize, old_mid:f64, samples:i32) -> types::L2HftEntryC {
    if bp.is_null() || bs.is_null() || ap.is_null() || az.is_null() || nb==0 || na==0 || nb>5 || na>5 {return types::L2HftEntryC::default();}
    hft_engine::evaluate_l2_hft_entry(std::slice::from_raw_parts(bp,nb),std::slice::from_raw_parts(bs,nb),std::slice::from_raw_parts(ap,na),std::slice::from_raw_parts(az,na),old_mid,samples)
}
#[no_mangle]
pub extern "C" fn rust_evaluate_l2_hft_tick(side:i32,entry:f64,price:f64,peak:f64,stop:f64,margin:f64,lev:f64,hold:f64,max_hold:f64,wave:i32,obi:f64) -> types::L2HftTickC {
    hft_engine::evaluate_l2_hft_tick(side,entry,price,peak,stop,margin,lev,hold,max_hold,wave,obi)
}
