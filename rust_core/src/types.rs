//! C-compatible FFI structs (`#[repr(C)]`) shared between Rust and Python (`ctypes`).

#[repr(C)]
#[derive(Clone, Copy, Debug, Default)]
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
#[derive(Clone, Copy, Debug, Default)]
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
#[derive(Clone, Copy, Debug, Default)]
pub struct LimitTickResultC {
    pub action_code: i32, // 0 = WAIT, 1 = FILL_LIMIT, -1 = CANCEL_RUNAWAY, -2 = CANCEL_TTL, -3 = CANCEL_GAP_KNIFE
    pub best_favorable_px: f64,
    pub runaway_pct: f64,
    pub expires_in_minutes: f64,
    pub maker_fee_usd: f64,
    pub size_coins: f64,
}

#[repr(C)]
#[derive(Clone, Copy, Debug, Default)]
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
#[derive(Clone, Copy, Debug, Default)]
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
#[derive(Clone, Copy, Debug, Default)]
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

#[repr(C)]
#[derive(Clone, Copy, Debug)]
pub struct SolanaPoolC { pub status: i32, pub keys: [[u8;32];4] }
impl Default for SolanaPoolC { fn default() -> Self { Self {status: -1, keys: [[0;32];4]} } }
#[repr(C)]
#[derive(Clone, Copy, Debug)]
pub struct SolanaTokenC { pub status: i32, pub decimals: i32, pub amount: u64, pub mint: [u8;32] }
impl Default for SolanaTokenC { fn default() -> Self { Self {status:-1, decimals:0, amount:0, mint:[0;32]} } }
#[repr(C)]
#[derive(Clone, Copy, Debug)]
pub struct SolanaPriceC { pub status: i32, pub price: f64, pub liquidity: f64, pub token_amount: f64, pub quote_amount: f64 }
impl Default for SolanaPriceC { fn default() -> Self { Self {status:-1, price:0.0, liquidity:0.0, token_amount:0.0, quote_amount:0.0} } }

#[repr(C)]
#[derive(Clone, Copy, Debug, Default)]
pub struct L2HftEntryC { pub action_code: i32, pub mid: f64, pub spread_bps: f64, pub depth_usd: f64, pub obi_5: f64, pub micro_edge_bps: f64, pub vel_8s_bps: f64, pub score: f64, pub entry_fee: f64, pub bullet_usd: f64, pub tp_px: f64, pub sl_px: f64, }

#[repr(C)]
#[derive(Clone, Copy, Debug, Default)]
pub struct L2HftTickC { pub action_code: i32, pub fraction: f64, pub peak_move: f64, pub peak_px: f64, pub gain_pct: f64, pub peak_gain_pct: f64, pub upnl: f64, pub value: f64, pub stop: f64, pub cost_sold: f64, pub fee: f64, pub pnl: f64, pub proceeds: f64, pub remaining: f64, }
