//! Native result types for Solana account decoding and the L2 sensor.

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
    pub depth_usd: f64,
    pub obi_5: f64,
}
