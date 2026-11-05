//! Native result types for orderbook evaluation and Solana account decoding.

#[derive(Clone, Copy, Debug, Default)]
pub struct L2WalkResult {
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

#[derive(Clone, Copy, Debug, Default)]
pub struct AmmFillResult {
    pub fillable: i32,
    pub quote_reserve_usd: f64,
    pub effective_fill_px_usd: f64,
    pub one_way_friction_bps: f64,
    pub amm_impact_bps: f64,
    pub buy_fee_usd: f64,
}

#[derive(Clone, Copy, Debug)]
pub struct SolanaPool {
    pub status: i32,
    pub keys: [[u8; 32]; 4],
}
impl Default for SolanaPool {
    fn default() -> Self {
        Self {
            status: -1,
            keys: [[0; 32]; 4],
        }
    }
}
#[derive(Clone, Copy, Debug)]
pub struct SolanaToken {
    pub status: i32,
    pub decimals: i32,
    pub amount: u64,
    pub mint: [u8; 32],
}
impl Default for SolanaToken {
    fn default() -> Self {
        Self {
            status: -1,
            decimals: 0,
            amount: 0,
            mint: [0; 32],
        }
    }
}
#[derive(Clone, Copy, Debug)]
pub struct SolanaPrice {
    pub status: i32,
    pub price: f64,
    pub liquidity: f64,
    pub token_amount: f64,
    pub quote_amount: f64,
}
impl Default for SolanaPrice {
    fn default() -> Self {
        Self {
            status: -1,
            price: 0.0,
            liquidity: 0.0,
            token_amount: 0.0,
            quote_amount: 0.0,
        }
    }
}

#[derive(Clone, Copy, Debug, Default)]
pub struct SolL2Sensor {
    pub mid: f64,
    pub spread_bps: f64,
    pub depth_usd: f64,
    pub obi_5: f64,
    pub micro_edge_bps: f64,
    pub vel_8s_bps: f64,
}
