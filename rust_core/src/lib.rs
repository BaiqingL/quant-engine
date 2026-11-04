
pub mod config;
pub mod discovery;
pub mod engine;
pub mod hft_engine;
pub mod io_uring_writer;
pub mod oracle;
pub mod orderbook;
pub mod schema;
pub mod server;
pub mod streamer;
pub mod types;

use hft_engine::{HftSignalDecisionC, HftTickExitC};
use types::{AmmFillResultC, L2WalkResultC};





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
pub unsafe extern "C" fn rust_evaluate_sol_l2_sensor(bp:*const f64, bs:*const f64, nb:usize, ap:*const f64, az:*const f64, na:usize, old_mid:f64, samples:i32) -> types::SolL2SensorC {
    if bp.is_null() || bs.is_null() || ap.is_null() || az.is_null() || nb==0 || na==0 || nb>5 || na>5 {return types::SolL2SensorC::default();}
    hft_engine::evaluate_sol_l2_sensor(std::slice::from_raw_parts(bp,nb),std::slice::from_raw_parts(bs,nb),std::slice::from_raw_parts(ap,na),std::slice::from_raw_parts(az,na),old_mid,samples)
}
