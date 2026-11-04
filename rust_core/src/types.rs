//! C-compatible FFI structs (`#[repr(C)]`) shared between Rust and Python (`ctypes`).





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
pub struct SolL2SensorC { pub mid: f64, pub spread_bps: f64, pub depth_usd: f64, pub obi_5: f64, pub micro_edge_bps: f64, pub vel_8s_bps: f64 }

