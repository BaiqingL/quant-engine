//! Shared perpetuals and legacy spot portfolio schema, legacy snapshot migration, and
//! LMAX-Disruptor 64-byte cache-line-aligned (`#[repr(C, align(64))]`) atomic tick telemetry (`schema.rs`).

use crate::config::{DEFAULT_ARCHITECTURE, DEFAULT_JITO_BUNDLE_URL, DEFAULT_TOTAL_CAPITAL_USD};
use crate::util::{parse_f64, round1, round2};
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use std::collections::BTreeMap;
use std::sync::atomic::{AtomicU64, Ordering};

const RETAINED_ENTRY_ATTEMPTS: usize = 32;
const STATE_FIELDS: &[&str] = &[
    "version",
    "architecture",
    "mode",
    "created_at",
    "updated_at",
    "balances",
    "hft_positions",
    "yield_sweep_state",
    "tokens_bought_once",
    "trade_log",
    "hl_entry_attempts",
    "hft_token_cooldowns",
    "hft_token_strikes",
    "cross_chain_sensor",
    "ws_stream_telemetry",
    "execution_blocked_reason",
    "persistence_error",
];

const BALANCE_FIELDS: &[&str] = &[
    "hft_cash_usd",
    "hft_invested_usd",
    "sweep_cash_usd",
    "realized_pnl_usd",
    "accrued_yield_usd",
    "profit_reserve_usd",
    "last_ratchet_watermark_usd",
    "last_yield_accrual_epoch",
];

const RETIRED_STATE_KEYS: &[&str] = &[
    "perp_positions",
    "spot_positions",
    "polymarket_positions",
    "vault_allocations",
    "perp_resting_limit_orders",
    "spot_resting_limit_orders",
    "sleeve5_funding_arb_positions",
    "sleeve5_spot_perp_carry_positions",
];

const RETIRED_INVESTED_BALANCE_KEYS: &[&str] = &[
    "perp_margin_used_usd",
    "spot_invested_usd",
    "polymarket_invested_usd",
    "vault_allocated_usd",
    "sleeve5_core_allocated_usd",
];

const LEGACY_HFT_CASH_FIELDS: &[&str] = &[
    "perp_cash_usd",
    "spot_cash_usd",
    "polymarket_cash_usd",
    "vault_cash_usd",
];
const LEGACY_BALANCE_ALIASES: &[(&str, &str)] = &[
    ("sleeve5_core_cash_usd", "sweep_cash_usd"),
    ("accrued_funding_and_carry_usd", "accrued_yield_usd"),
    ("skimmed_profit_vault_usd", "profit_reserve_usd"),
    ("skimmed_profit_hlp_vault_usd", "profit_reserve_usd"),
];

const ALLOWED_WS_TELEMETRY_KEYS: &[&str] = &[
    "status",
    "endpoints",
    "solana_failover_endpoints",
    "tcp_nodelay_enabled",
    "http_keepalive_latency_ms",
    "mids_ticks_received",
    "l2_book_updates_received",
    "solana_slot_events_pushed",
    "latest_solana_slot",
    "events_per_second",
    "last_tick_utc",
    "last_tick_processing_ns",
    "ema_tick_processing_ns",
    "io_uring_flush_ns",
    "network_rtt_ms",
];

/// One atomic per cache line, following the Disruptor false-sharing avoidance pattern.
#[repr(C, align(64))]
pub struct CacheAlignedAtomicU64(AtomicU64);

impl CacheAlignedAtomicU64 {
    pub const fn new(value: u64) -> Self {
        Self(AtomicU64::new(value))
    }
}
impl std::ops::Deref for CacheAlignedAtomicU64 {
    type Target = AtomicU64;
    fn deref(&self) -> &AtomicU64 {
        &self.0
    }
}

#[repr(C, align(64))]
pub struct AtomicTickTelemetry {
    pub last_tick_processing_ns: CacheAlignedAtomicU64,
    pub ema_tick_processing_ns: CacheAlignedAtomicU64,
    pub io_uring_flush_ns: CacheAlignedAtomicU64,
    pub total_ticks_processed: CacheAlignedAtomicU64,
}

impl AtomicTickTelemetry {
    pub const fn new() -> Self {
        Self {
            last_tick_processing_ns: CacheAlignedAtomicU64::new(0),
            ema_tick_processing_ns: CacheAlignedAtomicU64::new(0),
            io_uring_flush_ns: CacheAlignedAtomicU64::new(0),
            total_ticks_processed: CacheAlignedAtomicU64::new(0),
        }
    }

    #[inline]
    pub fn record_tick_processing_ns(&self, ns: u64) {
        let clamped = ns.max(1);
        self.last_tick_processing_ns
            .store(clamped, Ordering::Relaxed);
        let prev_ticks = self.total_ticks_processed.fetch_add(1, Ordering::Relaxed);
        let prev_ema = self.ema_tick_processing_ns.load(Ordering::Relaxed);
        let next_ema = if prev_ticks == 0 || prev_ema == 0 {
            clamped
        } else {
            ((prev_ema as u128 * 7 + clamped as u128 * 3) / 10).max(1) as u64
        };
        self.ema_tick_processing_ns
            .store(next_ema, Ordering::Relaxed);
    }

    #[inline]
    pub fn record_io_uring_flush_ns(&self, ns: u64) {
        self.io_uring_flush_ns.store(ns.max(1), Ordering::Relaxed);
    }

    #[inline]
    pub fn last_tick_processing_ns(&self) -> u64 {
        self.last_tick_processing_ns.load(Ordering::Relaxed)
    }

    #[inline]
    pub fn ema_tick_processing_ns(&self) -> u64 {
        self.ema_tick_processing_ns.load(Ordering::Relaxed)
    }

    #[inline]
    pub fn io_uring_flush_ns(&self) -> u64 {
        self.io_uring_flush_ns.load(Ordering::Relaxed)
    }

    #[inline]
    pub fn total_ticks_processed(&self) -> u64 {
        self.total_ticks_processed.load(Ordering::Relaxed)
    }
}

impl Default for AtomicTickTelemetry {
    fn default() -> Self {
        Self::new()
    }
}

pub static GLOBAL_TICK_TELEMETRY: AtomicTickTelemetry = AtomicTickTelemetry::new();

#[derive(Clone, Debug, Serialize, Deserialize, PartialEq)]
#[serde(default)]
pub struct Balances {
    pub hft_cash_usd: f64,
    pub hft_invested_usd: f64,
    pub sweep_cash_usd: f64,
    pub realized_pnl_usd: f64,
    pub accrued_yield_usd: f64,
    pub profit_reserve_usd: f64,
    pub last_ratchet_watermark_usd: f64,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub last_yield_accrual_epoch: Option<f64>,
}

impl Default for Balances {
    fn default() -> Self {
        Self {
            hft_cash_usd: DEFAULT_TOTAL_CAPITAL_USD,
            hft_invested_usd: 0.0,
            sweep_cash_usd: 0.0,
            realized_pnl_usd: 0.0,
            accrued_yield_usd: 0.0,
            profit_reserve_usd: 0.0,
            last_ratchet_watermark_usd: DEFAULT_TOTAL_CAPITAL_USD,
            last_yield_accrual_epoch: None,
        }
    }
}

impl Balances {
    pub fn validate_financial_state(&self) -> Result<(), String> {
        for (name, value) in [
            ("hft_cash_usd", self.hft_cash_usd),
            ("hft_invested_usd", self.hft_invested_usd),
            ("sweep_cash_usd", self.sweep_cash_usd),
            ("profit_reserve_usd", self.profit_reserve_usd),
        ] {
            if !value.is_finite() || value < 0.0 {
                return Err(format!("{name} must be finite and nonnegative"));
            }
        }
        for (name, value) in [
            ("realized_pnl_usd", Some(self.realized_pnl_usd)),
            ("accrued_yield_usd", Some(self.accrued_yield_usd)),
            (
                "last_ratchet_watermark_usd",
                Some(self.last_ratchet_watermark_usd),
            ),
            ("last_yield_accrual_epoch", self.last_yield_accrual_epoch),
        ] {
            if value.is_some_and(|value| !value.is_finite()) {
                return Err(format!("{name} must be finite when present"));
            }
        }
        Ok(())
    }
}

#[derive(Clone, Debug, Serialize, Deserialize, PartialEq)]
#[serde(default)]
pub struct HftPosition {
    pub execution_mode: String,
    pub execution_endpoint: String,
    pub strategy_id: String,
    pub chain: String,
    pub symbol: String,
    pub token_address: String,
    pub pool_address: String,
    pub entry_px_usd: f64,
    pub current_px_usd: f64,
    pub peak_px_usd: f64,
    pub initial_cost_usd: f64,
    pub remaining_cost_usd: f64,
    pub current_value_usd: f64,
    pub fees_paid_usd: f64,
    /// Net realized P&L for this position, including entry fees and all prior trims.
    /// None identifies legacy positions whose complete history is unavailable.
    #[serde(skip_serializing_if = "Option::is_none")]
    pub realized_pnl_usd: Option<f64>,
    pub unrealized_pnl_usd: f64,
    pub gain_pct: f64,
    pub peak_gain_pct: f64,
    pub liquidity_usd: f64,
    /// Last verified pool fee used by the paper cost model. None preserves the
    /// historical 30 bps model for legacy marks, never for a new execution quote.
    #[serde(skip_serializing_if = "Option::is_none")]
    pub trade_fee_bps: Option<f64>,
    pub target_wave_tp_px_usd: f64,
    pub stop_loss_px_usd: f64,
    pub impulse_score: f64,
    pub max_hold_seconds: f64,
    pub hold_seconds: f64,
    pub wave_tp_triggered: bool,
    pub opened_at_epoch: f64,
    pub opened_at: String,
    /// No paper execution is permitted while the pool quote is unavailable/stale.
    pub quote_stale: bool,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub quote_age_seconds: Option<f64>,
    pub security_exit_pending: bool,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub pending_security_check: Option<crate::discovery::TokenSecurityVerdict>,
    /// Original crash signal that requested an exit while execution was unavailable.
    #[serde(skip_serializing_if = "Option::is_none")]
    pub pending_cross_chain_exit: Option<CrossChainSensor>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub execution_blocked_reason: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub side: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub size_coins: Option<f64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub sz_decimals: Option<u32>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub oracle_px_usd: Option<f64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub last_funding_hour: Option<i64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub cum_funding_pnl_usd: Option<f64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub resting_tp_px_usd: Option<f64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub dynamic_band_px_usd: Option<f64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub initial_sl_dist_pct: Option<f64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub sleeve_b_whip_comb: Option<f64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub sleeve_b_z4_72h: Option<f64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub sleeve_b_ps_24h: Option<f64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub sleeve_b_s_acc_72h: Option<f64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub sleeve_b_z24_orth: Option<f64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub sleeve_b_clv_orth3: Option<f64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub sleeve_b_vr18_o1: Option<f64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub sleeve_b_sv72_o1: Option<f64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub v1013_c18n_o1: Option<f64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub v1013_fb1c_o1: Option<f64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub v1013_kf48p_o1: Option<f64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub v1013_f_disp_o1: Option<f64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub v1013_brcp_o1: Option<f64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub v1014_fp_ret_div_o1: Option<f64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub v1014_part18_o1: Option<f64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub v1014_f_flip72_o1: Option<f64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub v1014_vov72_o1: Option<f64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub v1015_clv_acc12_48_o1: Option<f64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub v1015_n_tail18_72_o1: Option<f64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub v1015_r_ac1_24_72_o1: Option<f64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub v1015_n_nt_ac1_72_o1: Option<f64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub v1015_n_p_imp12_72_o1: Option<f64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub hl_entry_oid: Option<u64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub hl_sl_oid: Option<u64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub hl_tp_oid: Option<u64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub sleeve_b_is_rollover: Option<bool>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub last_failed_orb_15m_close_sec: Option<i64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub last_v1013_shave_15m_close_sec: Option<i64>,
}

impl Default for HftPosition {
    fn default() -> Self {
        Self {
            execution_mode: crate::config::DEFAULT_MODE.to_string(),
            execution_endpoint: DEFAULT_JITO_BUNDLE_URL.to_string(),
            strategy_id: "SOLANA_JITO_SUBSLOT_HFT_ENGINE".to_string(),
            chain: "solana".to_string(),
            symbol: String::new(),
            token_address: String::new(),
            pool_address: String::new(),
            entry_px_usd: 0.0,
            current_px_usd: 0.0,
            peak_px_usd: 0.0,
            initial_cost_usd: 0.0,
            remaining_cost_usd: 0.0,
            current_value_usd: 0.0,
            fees_paid_usd: 0.0,
            realized_pnl_usd: None,
            unrealized_pnl_usd: 0.0,
            gain_pct: 0.0,
            peak_gain_pct: 0.0,
            liquidity_usd: 0.0,
            trade_fee_bps: None,
            target_wave_tp_px_usd: 0.0,
            stop_loss_px_usd: 0.0,
            impulse_score: 0.0,
            max_hold_seconds: crate::config::MAX_HOLD_SECONDS,
            hold_seconds: 0.0,
            wave_tp_triggered: false,
            opened_at_epoch: 0.0,
            opened_at: String::new(),
            quote_stale: true,
            quote_age_seconds: None,
            security_exit_pending: false,
            pending_security_check: None,
            pending_cross_chain_exit: None,
            execution_blocked_reason: None,
            side: None,
            size_coins: None,
            sz_decimals: None,
            oracle_px_usd: None,
            last_funding_hour: None,
            cum_funding_pnl_usd: None,
            resting_tp_px_usd: None,
            dynamic_band_px_usd: None,
            initial_sl_dist_pct: None,
            sleeve_b_whip_comb: None,
            sleeve_b_z4_72h: None,
            sleeve_b_ps_24h: None,
            sleeve_b_s_acc_72h: None,
            sleeve_b_z24_orth: None,
            sleeve_b_clv_orth3: None,
            sleeve_b_vr18_o1: None,
            sleeve_b_sv72_o1: None,
            v1013_c18n_o1: None,
            v1013_fb1c_o1: None,
            v1013_kf48p_o1: None,
            v1013_f_disp_o1: None,
            v1013_brcp_o1: None,
            v1014_fp_ret_div_o1: None,
            v1014_part18_o1: None,
            v1014_f_flip72_o1: None,
            v1014_vov72_o1: None,
            v1015_clv_acc12_48_o1: None,
            v1015_n_tail18_72_o1: None,
            v1015_r_ac1_24_72_o1: None,
            v1015_n_nt_ac1_72_o1: None,
            v1015_n_p_imp12_72_o1: None,
            hl_entry_oid: None,
            hl_sl_oid: None,
            hl_tp_oid: None,
            sleeve_b_is_rollover: None,
            last_failed_orb_15m_close_sec: None,
            last_v1013_shave_15m_close_sec: None,
        }
    }
}

impl HftPosition {
    #[inline]
    pub fn is_short(&self) -> bool {
        self.side
            .as_deref()
            .is_some_and(|s| s.eq_ignore_ascii_case("SHORT"))
    }

    /// Validate financial identity and arithmetic inputs without inventing a
    /// replacement entry or cost basis. Zero optional marks/targets remain valid
    /// legacy defaults; the remaining open cost and entry price are indispensable.
    pub fn validate_open_position(&self, token_key: &str) -> Result<(), String> {
        if !matches!(self.chain.as_str(), "solana" | "hyperliquid")
            || token_key.is_empty()
            || self.token_address != token_key
            || self.pool_address.trim().is_empty()
        {
            return Err("invalid token/pool identity".into());
        }
        for (name, value) in [
            ("entry_px_usd", self.entry_px_usd),
            ("remaining_cost_usd", self.remaining_cost_usd),
        ] {
            if !value.is_finite() || value <= 0.0 {
                return Err(format!("{name} must be finite and positive"));
            }
        }
        for (name, value) in [
            ("initial_cost_usd", self.initial_cost_usd),
            ("current_px_usd", self.current_px_usd),
            ("peak_px_usd", self.peak_px_usd),
            ("current_value_usd", self.current_value_usd),
            ("fees_paid_usd", self.fees_paid_usd),
            ("liquidity_usd", self.liquidity_usd),
            ("target_wave_tp_px_usd", self.target_wave_tp_px_usd),
            ("stop_loss_px_usd", self.stop_loss_px_usd),
            ("max_hold_seconds", self.max_hold_seconds),
            ("hold_seconds", self.hold_seconds),
            ("opened_at_epoch", self.opened_at_epoch),
        ] {
            if !value.is_finite() || value < 0.0 {
                return Err(format!("{name} must be finite and nonnegative"));
            }
        }
        // Unknown initial cost was historically represented by the default zero.
        // Never infer it; only compare it when the original amount is available.
        if self.initial_cost_usd > 0.0 && self.remaining_cost_usd - self.initial_cost_usd > 0.005 {
            return Err("remaining cost exceeds initial cost".into());
        }
        if self
            .trade_fee_bps
            .is_some_and(|fee| !fee.is_finite() || !(0.0..10_000.0).contains(&fee))
        {
            return Err("trade_fee_bps must be finite and between 0 and 10000".into());
        }
        for (name, value) in [
            ("unrealized_pnl_usd", Some(self.unrealized_pnl_usd)),
            ("realized_pnl_usd", self.realized_pnl_usd),
            ("gain_pct", Some(self.gain_pct)),
            ("peak_gain_pct", Some(self.peak_gain_pct)),
            ("impulse_score", Some(self.impulse_score)),
            ("quote_age_seconds", self.quote_age_seconds),
            ("size_coins", self.size_coins),
            ("oracle_px_usd", self.oracle_px_usd),
            ("cum_funding_pnl_usd", self.cum_funding_pnl_usd),
            ("resting_tp_px_usd", self.resting_tp_px_usd),
            ("dynamic_band_px_usd", self.dynamic_band_px_usd),
            ("initial_sl_dist_pct", self.initial_sl_dist_pct),
            ("sleeve_b_whip_comb", self.sleeve_b_whip_comb),
            ("sleeve_b_z4_72h", self.sleeve_b_z4_72h),
            ("sleeve_b_ps_24h", self.sleeve_b_ps_24h),
            ("sleeve_b_s_acc_72h", self.sleeve_b_s_acc_72h),
            ("sleeve_b_z24_orth", self.sleeve_b_z24_orth),
            ("sleeve_b_clv_orth3", self.sleeve_b_clv_orth3),
            ("sleeve_b_vr18_o1", self.sleeve_b_vr18_o1),
            ("sleeve_b_sv72_o1", self.sleeve_b_sv72_o1),
            ("v1013_c18n_o1", self.v1013_c18n_o1),
            ("v1013_fb1c_o1", self.v1013_fb1c_o1),
            ("v1013_kf48p_o1", self.v1013_kf48p_o1),
            ("v1013_f_disp_o1", self.v1013_f_disp_o1),
            ("v1013_brcp_o1", self.v1013_brcp_o1),
            ("v1014_fp_ret_div_o1", self.v1014_fp_ret_div_o1),
            ("v1014_part18_o1", self.v1014_part18_o1),
            ("v1014_f_flip72_o1", self.v1014_f_flip72_o1),
            ("v1014_vov72_o1", self.v1014_vov72_o1),
            ("v1015_clv_acc12_48_o1", self.v1015_clv_acc12_48_o1),
            ("v1015_n_tail18_72_o1", self.v1015_n_tail18_72_o1),
            ("v1015_r_ac1_24_72_o1", self.v1015_r_ac1_24_72_o1),
            ("v1015_n_nt_ac1_72_o1", self.v1015_n_nt_ac1_72_o1),
            ("v1015_n_p_imp12_72_o1", self.v1015_n_p_imp12_72_o1),
        ] {
            if value.is_some_and(|value| !value.is_finite()) {
                return Err(format!("{name} must be finite when present"));
            }
        }
        if self.size_coins.is_some_and(|q| q <= 0.0) {
            return Err("size_coins must be positive when present".into());
        }
        Ok(())
    }
}

/// Observed on-chain whale swap & accumulation flow over trailing 12s/60s windows.
#[derive(Clone, Copy, Debug, Default, PartialEq, Serialize, Deserialize)]
#[serde(default)]
pub struct WhaleFlowMetrics {
    pub latest_whale_buy_usd: f64,
    pub latest_whale_buy_reserve_pct: f64,
    pub whale_net_flow_60s_usd: f64,
    pub whale_net_reserve_pct_60s: f64,
    pub whale_buys_60s: u32,
    pub whale_sells_60s: u32,
    pub whale_net_flow_180s_usd: f64,
    pub whale_buys_180s: u32,
    pub whale_sells_180s: u32,
    pub volume_weighted_bs_ratio: f64,
    pub whale_chase_confirmed: bool,
    pub drawdown_5m_pct: f64,
    pub drawdown_15m_pct: f64,
    pub range_15m_pct: f64,
    pub sample_span_15m_seconds: f64,
    pub bounce_60s_pct: f64,
    pub momentum_10s_quote_pct: Option<f64>,
    pub bounce_60s_quote_pct: Option<f64>,
    pub drawdown_15m_quote_pct: Option<f64>,
    pub range_15m_quote_pct: Option<f64>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub pre_coil_range_15m_pct: Option<f64>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub pre_coil_range_15m_quote_pct: Option<f64>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub pre_coil_range_5m_quote_pct: Option<f64>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub return_5m_quote_pct: Option<f64>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub bipower_continuity_5m: Option<f64>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub signed_reserve_efficiency_60s: Option<f64>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub h6_chg_pct: Option<f64>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub quote_pos_12h: Option<f64>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub quote_runup_12h_pct: Option<f64>,
    pub v_bounce_confirmed: bool,
}

/// Inputs actually used to book a paper fill. Optional on historical events.
#[derive(Clone, Debug, Serialize, Deserialize, PartialEq, Default)]
#[serde(default)]
pub struct TradeDiagnostics {
    /// Separate the decision quote from the eventual IOC acknowledgement.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub hl_ioc: Option<HlIocReport>,
    pub decision_epoch: f64,
    pub mark_px_usd: f64,
    pub quote_observed_at_epoch: f64,
    pub quote_age_seconds: f64,
    pub quote_slot: u64,
    pub quote_source: String,
    pub liquidity_usd: f64,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub trade_fee_bps: Option<f64>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub momentum_10s: Option<crate::engine::ObservedMomentum10s>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub entry_flow_confirmed: Option<bool>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub whale_flow: Option<WhaleFlowMetrics>,
    /// Pre-entry cost/risk estimates at the observed depth and fee rate. These
    /// are not a guarantee of the eventual stop fill or realized profit.
    #[serde(skip_serializing_if = "Option::is_none")]
    pub entry_economics: Option<crate::hft_engine::CostAwareEntryPlan>,
    pub stop_before_px_usd: f64,
    pub stop_after_px_usd: f64,
    /// Difference below the effective trigger, not an execution-price guarantee.
    #[serde(skip_serializing_if = "Option::is_none")]
    pub stop_overshoot_bps: Option<f64>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub cost_sold_usd: Option<f64>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub position_realized_pnl_usd: Option<f64>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub security_check: Option<crate::discovery::TokenSecurityVerdict>,
    /// Sensor at execution; None means unavailable/stale at that decision.
    #[serde(skip_serializing_if = "Option::is_none")]
    pub cross_chain_sensor: Option<CrossChainSensor>,
    /// Persisted original crash trigger, which may precede the execution sensor.
    #[serde(skip_serializing_if = "Option::is_none")]
    pub cross_chain_trigger: Option<CrossChainSensor>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub side: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub spread_bps: Option<f64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub funding_rate_1h_bps: Option<f64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub premium_bps: Option<f64>,
}

#[derive(Clone, Copy, Debug, Default, Serialize, Deserialize, PartialEq, Eq)]
#[serde(rename_all = "snake_case")]
pub enum IocOutcome {
    #[default]
    Skipped,
    DepthSkipped,
    Unconfirmed,
    Rejected,
    NoFill,
    Partial,
    Filled,
}

/// Local reasons stay separate from exchange acknowledgements. Never put
/// arbitrary error strings, account details or signed actions on the wire.
#[derive(Clone, Copy, Debug, Serialize, Deserialize, PartialEq, Eq)]
#[serde(rename_all = "snake_case")]
pub enum IocSkipReason {
    Plan,
    Account,
    Recheck,
    Expired,
    Preflight,
}

/// No signatures, account identifiers or raw venue responses are persisted.
/// Submission and response are local timestamps, not exchange fill times.
#[derive(Clone, Debug, Default, Serialize, Deserialize, PartialEq)]
#[serde(default)]
pub struct HlIocReport {
    pub coin: String,
    pub side: String,
    pub decision_epoch: f64,
    pub planned_qty: f64,
    pub submitted_qty: f64,
    pub outcome: IocOutcome,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub skip_reason: Option<IocSkipReason>,
    /// Size after the original depth limit, before any same-tick recheck.
    #[serde(skip_serializing_if = "Option::is_none")]
    pub depth_qty: Option<f64>,
    pub decision_mid_px: Option<f64>,
    pub limit_px: Option<f64>,
    pub sent_epoch: Option<f64>,
    pub ack_epoch: Option<f64>,
    pub filled_qty: Option<f64>,
    pub avg_px: Option<f64>,
}

impl HlIocReport {
    pub(crate) fn confirm(&mut self, qty: f64, price: f64) {
        self.outcome = if qty + 1e-12 < self.submitted_qty {
            IocOutcome::Partial
        } else {
            IocOutcome::Filled
        };
        self.filled_qty = Some(qty);
        self.avg_px = Some(price);
    }
}

#[derive(Clone, Debug, Serialize, Deserialize, PartialEq, Default)]
#[serde(default)]
pub struct TradeEvent {
    pub timestamp: String,
    pub mode: String,
    pub engine: String,
    pub action: String,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub side: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub chain: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub symbol: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub token_address: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub pool_address: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub bullet_usd: Option<f64>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub entry_px_usd: Option<f64>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub impulse_score: Option<f64>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub proceeds_usd: Option<f64>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub fee_paid_usd: Option<f64>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub realized_pnl_usd: Option<f64>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub hold_seconds: Option<f64>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub skim_amount_usd: Option<f64>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub reason: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub diagnostics: Option<TradeDiagnostics>,
}

#[derive(Clone, Debug, Serialize, Deserialize, PartialEq, Default)]
#[serde(default)]
pub struct YieldSweepBreakdown {
    pub kamino_usdc: f64,
    pub jitosol: f64,
}

#[derive(Clone, Debug, Serialize, Deserialize, PartialEq)]
#[serde(default)]
pub struct YieldSweepState {
    pub mode: String,
    pub idle_cash_swept_breakdown: YieldSweepBreakdown,
    pub total_idle_cash_swept_usd: f64,
    pub est_annual_idle_sweep_yield_usd: f64,
}

impl Default for YieldSweepState {
    fn default() -> Self {
        Self {
            mode: "MODELED_ONLY".to_string(),
            idle_cash_swept_breakdown: YieldSweepBreakdown {
                kamino_usdc: 7_000.0,
                jitosol: 3_000.0,
            },
            total_idle_cash_swept_usd: DEFAULT_TOTAL_CAPITAL_USD,
            est_annual_idle_sweep_yield_usd: 737.30,
        }
    }
}

#[derive(Clone, Debug, Serialize, Deserialize, PartialEq, Default)]
#[serde(default)]
pub struct CrossChainSensor {
    pub updated_at_epoch: f64,
    pub sol_perp_3s_impulse_pct: f64,
    pub sol_perp_l2_obi: f64,
    /// Actual time between price samples; absent during warmup or data gaps.
    #[serde(skip_serializing_if = "Option::is_none")]
    pub impulse_window_seconds: Option<f64>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub sol_mid_px_usd: Option<f64>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub sol_15m_chg_pct: Option<f64>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub sol_1h_chg_pct: Option<f64>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub sol_drawdown_6h_pct: Option<f64>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub veto_active: Option<bool>,
}

#[derive(Clone, Debug, Serialize, Deserialize, PartialEq, Default)]
#[serde(default)]
pub struct WsStreamTelemetry {
    #[serde(skip_serializing_if = "Option::is_none")]
    pub status: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub endpoints: Option<Vec<String>>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub solana_failover_endpoints: Option<Vec<String>>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub tcp_nodelay_enabled: Option<bool>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub http_keepalive_latency_ms: Option<Value>,
    /// Last complete native RPC call, including failed attempts; no endpoint URLs.
    #[serde(skip_serializing_if = "Option::is_none")]
    pub solana_rpc_snapshot: Option<Value>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub mids_ticks_received: Option<u64>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub l2_book_updates_received: Option<u64>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub solana_slot_events_pushed: Option<u64>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub latest_solana_slot: Option<u64>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub events_per_second: Option<f64>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub last_tick_utc: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub last_tick_processing_ns: Option<u64>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub ema_tick_processing_ns: Option<u64>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub io_uring_flush_ns: Option<u64>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub network_rtt_ms: Option<f64>,
}

#[derive(Clone, Debug, Serialize, Deserialize, PartialEq)]
#[serde(default)]
pub struct PortfolioState {
    pub version: String,
    pub architecture: String,
    pub mode: String,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub created_at: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub updated_at: Option<String>,
    pub balances: Balances,
    pub hft_positions: BTreeMap<String, HftPosition>,
    pub yield_sweep_state: YieldSweepState,
    pub tokens_bought_once: Vec<String>,
    pub trade_log: Vec<TradeEvent>,
    /// Entry attempts stay separate from fills and never affect accounting.
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    pub hl_entry_attempts: Vec<HlIocReport>,
    #[serde(default)]
    pub hft_token_cooldowns: BTreeMap<String, f64>,
    #[serde(default)]
    pub hft_token_strikes: BTreeMap<String, u32>,
    #[serde(default)]
    pub cross_chain_sensor: CrossChainSensor,
    #[serde(default)]
    pub ws_stream_telemetry: WsStreamTelemetry,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub execution_blocked_reason: Option<String>,
    /// A valid in-memory ledger awaits confirmed publication. New financial
    /// decisions remain blocked until retry succeeds; no balances are reset.
    #[serde(skip_serializing_if = "Option::is_none")]
    pub persistence_error: Option<String>,
}

impl Default for PortfolioState {
    fn default() -> Self {
        let now_str = crate::util::format_utc_iso(crate::util::now_epoch_seconds());
        Self {
            version: crate::config::DEFAULT_VERSION.to_string(),
            architecture: DEFAULT_ARCHITECTURE.to_string(),
            mode: crate::config::DEFAULT_MODE.to_string(),
            created_at: Some(now_str.clone()),
            updated_at: Some(now_str),
            balances: Balances::default(),
            hft_positions: BTreeMap::new(),
            yield_sweep_state: YieldSweepState::default(),
            tokens_bought_once: Vec::new(),
            trade_log: Vec::new(),
            hl_entry_attempts: Vec::new(),
            hft_token_cooldowns: BTreeMap::new(),
            hft_token_strikes: BTreeMap::new(),
            cross_chain_sensor: CrossChainSensor::default(),
            ws_stream_telemetry: WsStreamTelemetry::default(),
            execution_blocked_reason: None,
            persistence_error: None,
        }
    }
}

impl PortfolioState {
    pub(crate) fn record_entry_attempt(&mut self, report: HlIocReport) {
        self.hl_entry_attempts.push(report);
        let expired = self
            .hl_entry_attempts
            .len()
            .saturating_sub(RETAINED_ENTRY_ATTEMPTS);
        self.hl_entry_attempts.drain(..expired);
    }

    pub fn validate_financial_state(&self) -> Result<(), String> {
        self.balances.validate_financial_state()?;
        for (token, position) in &self.hft_positions {
            position
                .validate_open_position(token)
                .map_err(|reason| format!("Position {token}: {reason}"))?;
        }
        let unrealized_pnl: f64 = self
            .hft_positions
            .values()
            .map(|p| p.unrealized_pnl_usd)
            .sum();
        let b = &self.balances;
        let equity = b.hft_cash_usd
            + b.hft_invested_usd
            + unrealized_pnl
            + b.sweep_cash_usd
            + b.profit_reserve_usd;
        if !unrealized_pnl.is_finite()
            || !equity.is_finite()
            || !(b.realized_pnl_usd + unrealized_pnl).is_finite()
        {
            return Err("portfolio financial totals overflow".into());
        }
        Ok(())
    }

    pub fn refresh_position_marks(&mut self, now_epoch: f64) {
        for (token, pos) in self.hft_positions.iter_mut() {
            if let Err(error) = pos.validate_open_position(token) {
                pos.execution_blocked_reason = Some(error);
                continue;
            }
            let cost = pos.remaining_cost_usd;
            let entry = pos.entry_px_usd;
            let current = pos.current_px_usd;
            if entry > 0.0 && current > 0.0 {
                if pos.chain == "hyperliquid" {
                    let side_sign = if pos.is_short() { -1.0 } else { 1.0 };
                    let gain = side_sign * (current / entry - 1.0);
                    pos.gain_pct = round2(gain * 100.0);
                    (pos.current_value_usd, pos.unrealized_pnl_usd) =
                        crate::hl_perp::estimate_hl_liquidation(pos, current);
                } else {
                    let gain = current / entry - 1.0;
                    pos.gain_pct = round2(gain * 100.0);
                    (pos.current_value_usd, pos.unrealized_pnl_usd) =
                        crate::hft_engine::estimate_net_liquidation_value_usd_with_fee(
                            cost,
                            entry,
                            current,
                            pos.liquidity_usd,
                            pos.trade_fee_bps.unwrap_or(crate::config::DEX_LP_FEE_BPS),
                        );
                }
            }
            if pos.opened_at_epoch > 0.0 && now_epoch >= pos.opened_at_epoch {
                pos.hold_seconds = round1(now_epoch - pos.opened_at_epoch);
            }
        }
        if self.trade_log.len() > 300 {
            let drain_count = self.trade_log.len() - 300;
            self.trade_log.drain(0..drain_count);
        }
    }
}

/// A direct balance reading. Its timestamp can precede the local ledger mark.
#[derive(Clone, Copy, Debug, Serialize, Deserialize, PartialEq)]
pub struct ExchangeMark {
    pub epoch: f64,
    pub value_usd: f64,
}

#[derive(Clone, Debug, Serialize, Deserialize, PartialEq)]
pub struct EquityPoint {
    /// Absent on PAPER, legacy history and during a live sync gap.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub exchange: Option<ExchangeMark>,
    /// Trading mark before modeled sweep income. Missing on legacy and reconstructed samples.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub trading_equity_usd: Option<f64>,
    pub epoch: f64,
    pub total_equity_usd: f64,
    pub net_pnl_usd: f64,
}

#[derive(Clone, Debug, Serialize, Deserialize, PartialEq)]
pub struct PodMetrics {
    pub pod_id: String,
    pub short_name: String,
    pub engine_tag: String,
    pub market: String,
    pub allocated_capital_usd: f64,
    pub target_weight_pct: f64,
    pub status: String,
    pub fees_paid_usd: f64,
    pub realized_pnl_usd: f64,
    pub unrealized_pnl_usd: f64,
    pub net_pnl_usd: f64,
    pub gross_pnl_usd: f64,
    pub current_equity_usd: f64,
    pub open_positions_count: usize,
    pub trades_executed: usize,
    pub winning_positions: usize,
    pub losing_positions: usize,
    pub win_rate_pct: f64,
    pub roi_pct: f64,
}

#[derive(Clone, Debug, Serialize, Deserialize, PartialEq, Default)]
pub struct QuantScorecard {
    pub net_profit_factor: f64,
    pub win_rate_pct: f64,
    /// Completed trades after entry fees and all partial exits; legacy API field name.
    pub winning_exits: usize,
    pub losing_exits: usize,
    pub avg_win_usd: f64,
    pub avg_loss_usd: f64,
    pub payoff_ratio: f64,
    pub wave_tp_hits: usize,
    pub completed_round_trips: usize,
    pub wave_tp_hit_rate_pct: f64,
    /// Undefined when gross P&L is nonpositive; zero would hide actual costs.
    pub fee_drag_pct: Option<f64>,
    pub max_drawdown_usd: f64,
    pub max_drawdown_pct: f64,
    pub ema_tick_latency_us: f64,
}

/// Venue availability is separate from the strategy's volume and spread gates.
#[derive(Clone, Copy, Debug, Serialize, Deserialize, PartialEq, Eq)]
#[serde(rename_all = "SCREAMING_SNAKE_CASE")]
pub enum HlListingStatus {
    Active,
    Delisted,
    Unlisted,
}

#[derive(Clone, Debug, Default, Serialize, Deserialize, PartialEq)]
pub struct HlCoinTelemetry {
    pub coin: String,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub listing_status: Option<HlListingStatus>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub mid_px: Option<f64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub spread_bps: Option<f64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub eff_spread_bps: Option<f64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub obi_5: Option<f64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub top5_depth_usd: Option<f64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub book_age_sec: Option<f64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub day_ntl_vlm_usd: Option<f64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub open_interest_usd: Option<f64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub funding_1h_bps: Option<f64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub premium_bps: Option<f64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub z_prem_72h: Option<f64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub ema24_15m: Option<f64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub ema72_15m: Option<f64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub ema_acc_10h_bps: Option<f64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub ps_gam_24h: Option<f64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub lmsw_c2_24h: Option<f64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub jkl_nc2_24h: Option<f64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub aoib_pbd_beta4_72h: Option<f64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub dlnt_dglrng1h_aprm_exc_70h: Option<f64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub v1042_s_add_72h: Option<f64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub v1050_v_whip_z12_24h: Option<f64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub v1050_whip_comb_72h: Option<f64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub v1070_z4_72h: Option<f64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub v1080_s_acc_72h: Option<f64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub v1080_sc_ign_zcs0: Option<f64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub v1090_z6_burst: Option<f64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub v1090_z24_orth: Option<f64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub v1010_ws6_orth: Option<f64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub v1010_ws_adj: Option<f64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub v1011_vr6_orth: Option<f64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub v1011_clv_orth3: Option<f64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub v1012_vr18_o1: Option<f64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub v1012_sv72_o1: Option<f64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub v1013_c18n_o1: Option<f64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub v1013_fb1c_o1: Option<f64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub v1013_kf48p_o1: Option<f64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub v1013_f_disp_o1: Option<f64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub v1013_brcp_o1: Option<f64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub v1014_fp_ret_div_o1: Option<f64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub v1014_part18_o1: Option<f64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub v1014_f_flip72_o1: Option<f64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub v1014_vov72_o1: Option<f64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub v1015_clv_acc12_48_o1: Option<f64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub v1015_n_tail18_72_o1: Option<f64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub v1015_r_ac1_24_72_o1: Option<f64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub v1015_n_nt_ac1_72_o1: Option<f64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub v1015_n_p_imp12_72_o1: Option<f64>,
    pub trend_15m: String,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub zarattini_upper: Option<f64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub zarattini_lower: Option<f64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub vwap_00z: Option<f64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub atr15_pct: Option<f64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub dist_upper_bps: Option<f64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub dist_lower_bps: Option<f64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub z_ema24: Option<f64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub beta_lead: Option<f64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub r2_lead: Option<f64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub lag_15m_bps: Option<f64>,
    pub sleeve_a_eligible: bool,
    pub sleeve_b_eligible: bool,
    #[serde(default)]
    pub sleeve_c_eligible: bool,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub held_side: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub held_strategy: Option<String>,
    pub cooldown_rem_sec: u64,
    #[serde(default)]
    pub sleeve_c_cooldown_rem_sec: u64,
}

#[derive(Clone, Debug, Default, Serialize, Deserialize, PartialEq)]
pub struct HlDashboardTelemetry {
    pub warmup_ready: bool,
    pub fresh_books_count: usize,
    /// A BBO alone cannot refresh either depth clock.
    #[serde(default)]
    pub recent_depth_count: usize,
    #[serde(default)]
    pub full_depth_count: usize,
    pub total_universe_count: usize,
    pub warm_5m_count: usize,
    pub warm_15m_count: usize,
    pub next_5m_close_in_sec: u32,
    pub next_15m_close_in_sec: u32,
    pub utc_session_phase: String,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub btc_mid_px: Option<f64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub btc_ema24: Option<f64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub btc_ema72: Option<f64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub btc_ema_spread_bps: Option<f64>,
    pub macro_regime: String,
    pub sleeve_a_open_slots: usize,
    pub sleeve_a_max_slots: usize,
    pub sleeve_a_slot_usd: f64,
    #[serde(default)]
    pub sleeve_a_margin_usd: f64,
    pub sleeve_a_risk_usd: f64,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub lead_15m_ret_pct: Option<f64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub lead_z_score: Option<f64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub lead_vol_ratio: Option<f64>,
    pub lead_synced: bool,
    pub lead_g1_pass: bool,
    pub sleeve_b_open_slots: usize,
    pub sleeve_b_max_slots: usize,
    pub sleeve_b_slot_usd: f64,
    #[serde(default)]
    pub sleeve_b_margin_usd: f64,
    pub sleeve_b_risk_usd: f64,
    #[serde(default)]
    pub sleeve_c_open_slots: usize,
    #[serde(default)]
    pub sleeve_c_max_slots: usize,
    #[serde(default)]
    pub sleeve_c_slot_usd: f64,
    #[serde(default)]
    pub sleeve_c_margin_usd: f64,
    #[serde(default)]
    pub sleeve_c_risk_usd: f64,
    #[serde(default)]
    pub iso_margin_leverage: f64,
    #[serde(default)]
    pub dd_guard_active: bool,
    pub coins: Vec<HlCoinTelemetry>,
}

#[derive(Clone, Debug, Default, Serialize, Deserialize, PartialEq)]
pub struct HlLiveExecutionTelemetry {
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub depth_reference_usd: Option<f64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub depth_share_pct: Option<f64>,
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    pub recent_entry_attempts: Vec<HlIocReport>,
    pub requested_mode: String,
    pub active_mode: String,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub account_mode: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub ledger_capital_usd: Option<f64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub entries_blocked: Option<bool>,
    pub mainnet: bool,
    pub api_base_url: String,
    pub wallet_configured: bool,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub account_address_masked: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub agent_address: Option<String>,
    pub kill_switch_active: bool,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub kill_switch_reason: Option<String>,
    pub max_daily_loss_pct: f64,
    /// Nonnegative percentage loss at the latest positive exchange observation.
    /// Older executors and not-yet-synced accounts omit this field.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub daily_loss_pct: Option<f64>,
    /// First positive exchange balance for the snapshot's UTC day.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub daily_loss_reference_usd: Option<f64>,
    /// Balance at which the daily breaker latches, before display rounding.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub daily_loss_trigger_usd: Option<f64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub last_clearinghouse_sync_epoch: Option<f64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub exchange_account_value_usd: Option<f64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub exchange_withdrawable_usd: Option<f64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub exchange_open_positions: Option<usize>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub blocker_reason: Option<String>,
}

#[derive(Clone, Debug, Serialize, Deserialize, PartialEq)]
pub struct PortfolioSummary {
    pub quant_scorecard: QuantScorecard,
    pub version: String,
    pub architecture: String,
    pub mode: String,
    pub total_equity_usd: f64,
    pub net_pnl_usd: f64,
    /// HFT ledger cash, marked inventory and transferred profit reserve.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub trading_equity_usd: Option<f64>,
    /// HFT realized PnL after fees plus marked open PnL.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub trading_net_pnl_usd: Option<f64>,
    pub total_fees_paid_usd: f64,
    pub gross_pnl_before_fees_usd: f64,
    pub initial_capital_usd: f64,
    pub strategy_pods: Vec<PodMetrics>,
    pub balances: Balances,
    pub equity_history: Vec<EquityPoint>,
    pub open_hft_positions_count: usize,
    pub hft_positions: Vec<HftPosition>,
    pub unrealized_hft_pnl_usd: f64,
    pub yield_sweep_state: YieldSweepState,
    pub cross_chain_sensor: CrossChainSensor,
    pub ws_stream_telemetry: WsStreamTelemetry,
    pub trade_log: Vec<TradeEvent>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub hl_telemetry: Option<HlDashboardTelemetry>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub hl_live_execution: Option<HlLiveExecutionTelemetry>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub execution_blocked_reason: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub persistence_error: Option<String>,
}

fn is_nonempty_json_value(v: &Value) -> bool {
    match v {
        Value::Null => false,
        Value::Bool(b) => *b,
        Value::Number(n) => n.as_f64().map(|x| x != 0.0).unwrap_or(false),
        Value::String(s) => !s.is_empty(),
        Value::Array(a) => !a.is_empty(),
        Value::Object(o) => !o.is_empty(),
    }
}

/// Normalizes a raw JSON portfolio snapshot in place, migrating legacy cash fields while
/// failing closed on retired strategy positions or retired invested capital.
pub fn normalize_portfolio_value(state: &mut Value) -> Result<(), String> {
    let mut normalized = state.clone();
    normalize_portfolio_value_inner(&mut normalized)?;
    let parsed: PortfolioState = serde_json::from_value(normalized.clone())
        .map_err(|error| format!("Invalid portfolio schema: {error}"))?;
    parsed.validate_financial_state()?;
    *state = normalized;
    Ok(())
}

fn normalize_portfolio_value_inner(state: &mut Value) -> Result<(), String> {
    let Some(obj) = state.as_object() else {
        return Err("Portfolio state must be a JSON object".to_string());
    };

    // 1. Validate retired strategy exposure before any mutation
    for &key in RETIRED_STATE_KEYS {
        if let Some(val) = obj.get(key) {
            if is_nonempty_json_value(val) {
                return Err(
                    "Portfolio contains retired strategy exposure; reconcile it before starting the trading engine"
                        .to_string(),
                );
            }
        }
    }
    if let Some(value) = obj.get("hft_positions") {
        let hft_pos = value
            .as_object()
            .ok_or("HFT positions must be a JSON object")?;
        for (k, p) in hft_pos {
            let chain = p.get("chain").and_then(Value::as_str).unwrap_or("solana");
            if !matches!(chain, "solana" | "hyperliquid") || k.starts_with("L2:") {
                return Err(
                    "Portfolio contains retired strategy exposure; reconcile it before starting the trading engine"
                        .to_string(),
                );
            }
            let position: HftPosition = serde_json::from_value(p.clone())
                .map_err(|error| format!("Invalid open position {k}: {error}"))?;
            position
                .validate_open_position(k)
                .map_err(|error| format!("Invalid open position {k}: {error}"))?;
        }
    }

    // 2. Validate retired invested capital and balance types before any mutation
    {
        let Some(b_obj) = obj.get("balances").and_then(Value::as_object) else {
            return Err(
                "Portfolio balances must be a JSON object; refusing to reset capital".to_string(),
            );
        };
        if !b_obj.contains_key("hft_cash_usd")
            && !LEGACY_HFT_CASH_FIELDS
                .iter()
                .any(|k| b_obj.contains_key(*k))
        {
            return Err("Portfolio cash balance missing; refusing to reset capital".to_string());
        }
        for (k, v) in b_obj {
            if (BALANCE_FIELDS.contains(&k.as_str())
                || RETIRED_INVESTED_BALANCE_KEYS.contains(&k.as_str())
                || LEGACY_HFT_CASH_FIELDS.contains(&k.as_str())
                || LEGACY_BALANCE_ALIASES.iter().any(|(old, _)| *old == k))
                && !(k == "last_yield_accrual_epoch" && v.is_null())
                && v.as_f64().filter(|x| x.is_finite()).is_none()
            {
                return Err(format!("Invalid numeric balance field: {k}"));
            }
        }
        for &k in RETIRED_INVESTED_BALANCE_KEYS {
            if parse_f64(b_obj.get(k)) != 0.0 {
                return Err(
                    "Portfolio contains retired invested capital; reconcile it before starting the trading engine"
                        .to_string(),
                );
            }
        }
        let mut cash = parse_f64(b_obj.get("hft_cash_usd"));
        for &key in LEGACY_HFT_CASH_FIELDS {
            if let Some(value) = b_obj.get(key) {
                cash = round2(cash + value.as_f64().expect("validated cash"));
                if !cash.is_finite() {
                    return Err("Portfolio cash migration overflow".to_string());
                }
            }
        }
    }

    let obj = state.as_object_mut().expect("verified object");

    if let Some(b) = obj.get_mut("balances").and_then(Value::as_object_mut) {
        for &legacy_cash in LEGACY_HFT_CASH_FIELDS {
            if let Some(removed) = b.remove(legacy_cash) {
                let added = parse_f64(Some(&removed));
                let cur = parse_f64(b.get("hft_cash_usd"));
                b.insert("hft_cash_usd".to_string(), json!(round2(cur + added)));
            }
        }

        for &(old_k, new_k) in LEGACY_BALANCE_ALIASES {
            if let Some(old_val) = b.remove(old_k) {
                b.entry(new_k.to_string()).or_insert(old_val);
            }
        }

        b.retain(|k, _| BALANCE_FIELDS.contains(&k.as_str()));
    }

    obj.retain(|k, _| STATE_FIELDS.contains(&k.as_str()));
    // Apply the same diagnostic retention on import and on the next write.
    if let Some(entries) = obj
        .get_mut("hl_entry_attempts")
        .and_then(Value::as_array_mut)
    {
        let expired = entries.len().saturating_sub(RETAINED_ENTRY_ATTEMPTS);
        entries.drain(..expired);
    }

    if let Some(hft_pos) = obj.get_mut("hft_positions").and_then(Value::as_object_mut) {
        for pos in hft_pos.values_mut() {
            if let Some(p_obj) = pos.as_object_mut() {
                p_obj.remove("sleeve");
            }
        }
    }

    if let Some(sweep_val) = obj.get("yield_sweep_state").cloned() {
        if let Some(sweep_obj) = sweep_val.as_object() {
            if !sweep_obj.is_empty() {
                let brk = sweep_obj
                    .get("idle_cash_swept_breakdown")
                    .and_then(Value::as_object);
                let kamino = brk
                    .and_then(|b| {
                        b.get("kamino_usdc")
                            .or_else(|| b.get("kamino_usdc_8_45_apy_usd"))
                    })
                    .cloned()
                    .unwrap_or_else(|| json!(0));
                let jitosol = brk
                    .and_then(|b| b.get("jitosol").or_else(|| b.get("jitosol_4_86_apy_usd")))
                    .cloned()
                    .unwrap_or_else(|| json!(0));
                let total_swept = sweep_obj
                    .get("total_idle_cash_swept_usd")
                    .cloned()
                    .unwrap_or_else(|| json!(0));
                let est_annual = sweep_obj
                    .get("est_annual_idle_sweep_yield_usd")
                    .cloned()
                    .unwrap_or_else(|| json!(0));
                obj.insert(
                    "yield_sweep_state".to_string(),
                    json!({
                        "mode": "MODELED_ONLY",
                        "idle_cash_swept_breakdown": {
                            "kamino_usdc": kamino,
                            "jitosol": jitosol,
                        },
                        "total_idle_cash_swept_usd": total_swept,
                        "est_annual_idle_sweep_yield_usd": est_annual,
                    }),
                );
            } else {
                obj.insert("yield_sweep_state".to_string(), json!({}));
            }
        }
    }

    if let Some(tel) = obj
        .get_mut("ws_stream_telemetry")
        .and_then(Value::as_object_mut)
    {
        tel.retain(|k, _| ALLOWED_WS_TELEMETRY_KEYS.contains(&k.as_str()));
    }

    Ok(())
}

/// Maximum retained equity-history points. At the normal 40-second cadence
/// one day takes about 2,160 points. Older buckets widen to retain the origin.
pub const MAX_EQUITY_HISTORY_POINTS: usize = 14_400;

/// Multi-resolution lossless-extrema equity history retention:
/// - Keeps 100% of trailing `24h` points at raw sub-minute tick resolution.
/// - When `history.len() > MAX_EQUITY_HISTORY_POINTS`, compacts points older than `24h` into
///   `15m` (`900s`) buckets while preserving the all-time start anchor, bucket min/max extrema,
///   and bucket close so multi-month All-Time curves never lose their origin or drawdowns.
pub fn compact_equity_history(history: &[EquityPoint]) -> Vec<EquityPoint> {
    if history.len() <= MAX_EQUITY_HISTORY_POINTS {
        return history.to_vec();
    }
    let last_epoch = history.last().map_or(0.0, |p| p.epoch);
    let recent_cutoff = last_epoch - 86_400.0;
    // A dense import can itself exceed the budget in a single day. Reserve
    // one origin and at least one complete min / max / close bucket.
    // LIVE also retains independently observed balance extremes. Keep the
    // original three-point budget for histories without exchange marks.
    let per_bucket = if history.iter().any(|point| point.exchange.is_some()) {
        5
    } else {
        3
    };
    let split_idx = history
        .partition_point(|p| p.epoch < recent_cutoff)
        .max(history.len() - (MAX_EQUITY_HISTORY_POINTS - (1 + per_bucket)));
    let older = &history[..split_idx];
    let recent = &history[split_idx..];

    // Anchor at the first older point. Epoch-aligned buckets can spill an
    // extra partial bucket and force an early extreme out of the result.
    let older_budget = MAX_EQUITY_HISTORY_POINTS - recent.len();
    let buckets = (older_budget - 1) / per_bucket;
    let span = older.last().unwrap().epoch - older[0].epoch;
    let width = (span / buckets as f64).ceil().max(900.0);
    let bucket =
        |point: &EquityPoint| (((point.epoch - older[0].epoch) / width) as usize).min(buckets - 1);

    let mut out = Vec::with_capacity(older_budget + recent.len());
    out.push(older[0].clone());

    let mut i = 1_usize;
    while i < older.len() {
        let b_id = bucket(&older[i]);
        let mut j = i + 1;
        while j < older.len() && bucket(&older[j]) == b_id {
            j += 1;
        }
        let slice = &older[i..j];
        let mut min_idx = 0_usize;
        let mut max_idx = 0_usize;
        for (k, pt) in slice.iter().enumerate() {
            if pt.total_equity_usd < slice[min_idx].total_equity_usd {
                min_idx = k;
            }
            if pt.total_equity_usd > slice[max_idx].total_equity_usd {
                max_idx = k;
            }
        }
        let last_idx = slice.len() - 1;
        let marks = slice
            .iter()
            .enumerate()
            .filter_map(|(idx, point)| point.exchange.map(|mark| (idx, mark.value_usd)));
        let min_mark = marks.clone().min_by(|a, b| a.1.total_cmp(&b.1));
        let max_mark = marks.max_by(|a, b| a.1.total_cmp(&b.1));
        let mut picks = [
            min_idx,
            max_idx,
            last_idx,
            min_mark.map_or(last_idx, |m| m.0),
            max_mark.map_or(last_idx, |m| m.0),
        ];
        picks.sort_unstable();
        let mut prev_pick: Option<usize> = None;
        for &pk in &picks {
            if prev_pick != Some(pk) {
                out.push(slice[pk].clone());
                prev_pick = Some(pk);
            }
        }
        i = j;
    }
    out.extend_from_slice(recent);
    debug_assert!(out.len() <= MAX_EQUITY_HISTORY_POINTS);
    out
}

/// Retains multi-resolution all-time equity history points (`<= MAX_EQUITY_HISTORY_POINTS`).
pub fn equity_history_points(history: &[EquityPoint]) -> Vec<EquityPoint> {
    compact_equity_history(history)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn migration_bounds_entry_evidence_and_accepts_older_ledgers_without_it() {
        let mut snapshot = json!(PortfolioState::default());
        assert!(snapshot.get("hl_entry_attempts").is_none());
        normalize_portfolio_value(&mut snapshot).unwrap();
        let old: PortfolioState = serde_json::from_value(snapshot.clone()).unwrap();
        assert!(old.hl_entry_attempts.is_empty());
        snapshot["hl_entry_attempts"] = Value::Array(
            (0..40)
                .map(|n| json!({"coin":"SOL","decision_epoch":n,"outcome":"no_fill"}))
                .collect(),
        );
        normalize_portfolio_value(&mut snapshot).unwrap();
        let restored: PortfolioState = serde_json::from_value(snapshot).unwrap();
        assert_eq!(restored.hl_entry_attempts.len(), 32);
        assert_eq!(restored.hl_entry_attempts[0].decision_epoch, 8.);
        assert_eq!(restored.hl_entry_attempts[31].decision_epoch, 39.);
        assert_eq!(old.balances, restored.balances);
    }

    #[test]
    fn atomic_tick_telemetry_is_64_byte_cache_line_aligned() {
        assert_eq!(std::mem::align_of::<AtomicTickTelemetry>(), 64);
        assert_eq!(std::mem::size_of::<AtomicTickTelemetry>(), 4 * 64);
        assert_eq!(std::mem::align_of::<CacheAlignedAtomicU64>(), 64);
        assert_eq!(std::mem::size_of::<CacheAlignedAtomicU64>(), 64);
        let tel = AtomicTickTelemetry::new();
        tel.record_tick_processing_ns(500);
        tel.record_tick_processing_ns(300);
        tel.record_io_uring_flush_ns(950);
        assert_eq!(tel.last_tick_processing_ns(), 300);
        assert_eq!(tel.ema_tick_processing_ns(), 440);
        assert_eq!(tel.io_uring_flush_ns(), 950);
        assert_eq!(tel.total_ticks_processed(), 2);
    }

    #[test]
    fn cash_migration_and_retired_exposure_rejection() {
        let mut state = json!({
            "balances": {
                "hft_cash_usd": 10.0,
                "spot_cash_usd": 20.0,
                "spot_solana_cash_usd": 20.0,
                "sleeve5_core_cash_usd": 3.0,
                "accrued_funding_and_carry_usd": 3.0,
                "skimmed_profit_hlp_vault_usd": 5.0
            },
            "wallet_strikes": {},
            "blacklisted_wallets": ["old"],
            "yield_sweep_state": {"combined_sleeve5_annual_yield_usd": 5.0},
            "ws_stream_telemetry": {"base_block_events_pushed": 10, "latest_solana_slot": 3}
        });
        normalize_portfolio_value(&mut state).unwrap();
        let first = state.clone();
        normalize_portfolio_value(&mut state).unwrap();
        assert_eq!(state, first);
        assert_eq!(state["balances"]["hft_cash_usd"], json!(30.0));
        assert_eq!(state["balances"]["sweep_cash_usd"], json!(3.0));
        assert_eq!(state["balances"]["accrued_yield_usd"], json!(3.0));
        assert_eq!(state["balances"]["profit_reserve_usd"], json!(5.0));
        assert!(state.get("wallet_strikes").is_none());
        assert_eq!(
            state["ws_stream_telemetry"],
            json!({"latest_solana_slot": 3})
        );

        let mut bad = json!({
            "balances": {},
            "spot_positions": {"token": {}}
        });
        let before = bad.clone();
        assert!(normalize_portfolio_value(&mut bad).is_err());
        assert_eq!(bad, before);
    }

    #[test]
    fn migration_rejects_missing_or_invalid_cash_without_mutation() {
        for mut value in [
            json!({}),
            json!({"balances": {}}),
            json!({"balances": {"hft_cash_usd": null}}),
            json!({"balances": {"hft_cash_usd": 10, "spot_cash_usd": "bad"}}),
            json!({"balances": {"spot_cash_usd": null}}),
            json!({"balances": {"hft_cash_usd": 10, "skimmed_profit_vault_usd": "NaN"}}),
            json!({"balances": {"hft_cash_usd": 1e308, "spot_cash_usd": 1e308}}),
        ] {
            let before = value.clone();
            assert!(normalize_portfolio_value(&mut value).is_err());
            assert_eq!(value, before);
        }
        let mut legacy = json!({"balances": {"spot_cash_usd": 25.0}});
        normalize_portfolio_value(&mut legacy).unwrap();
        let parsed: PortfolioState = serde_json::from_value(legacy.clone()).unwrap();
        assert_eq!(parsed.balances.hft_cash_usd, 25.0);
        let before = legacy.clone();
        normalize_portfolio_value(&mut legacy).unwrap();
        assert_eq!(legacy, before);
    }

    #[test]
    fn compacted_curve_preserves_origin_extremes_and_latest_even_on_dense_imports() {
        for interval in [1.0, 40.0, 10_000.0] {
            let mut points: Vec<_> = (0..30_000)
                .map(|i| EquityPoint {
                    exchange: None,
                    trading_equity_usd: None,
                    epoch: 1_700_000_000.0 + (i as f64) * interval,
                    total_equity_usd: 10_000.0 + f64::from(i % 3),
                    net_pnl_usd: f64::from(i % 3),
                })
                .collect();
            points[1].total_equity_usd = 5_000.0;
            points[2].total_equity_usd = 15_000.0;
            let retained = compact_equity_history(&points);
            assert!(retained.len() <= MAX_EQUITY_HISTORY_POINTS);
            assert!(retained
                .windows(2)
                .all(|pair| pair[0].epoch < pair[1].epoch));
            assert_eq!(retained.first(), points.first());
            assert_eq!(retained.last(), points.last());
            assert!(retained.contains(&points[1]) && retained.contains(&points[2]));
            if interval >= 40.0 {
                assert!(retained.ends_with(&points[points.len() - 9..]));
            }
        }
    }

    #[test]
    fn exchange_extremes_survive_independently_of_ledger_movements() {
        let mut series: Vec<_> = (0..16_000)
            .map(|i| {
                let epoch = 1_700_000_000.0 + f64::from(i) * 45.0;
                EquityPoint {
                    epoch,
                    total_equity_usd: 500.,
                    trading_equity_usd: Some(500.),
                    net_pnl_usd: 0.,
                    exchange: Some(ExchangeMark {
                        epoch,
                        value_usd: 500.,
                    }),
                }
            })
            .collect();
        series[1].total_equity_usd = 490.;
        series[2].total_equity_usd = 510.;
        series[3].exchange.as_mut().unwrap().value_usd = 488.;
        series[4].exchange.as_mut().unwrap().value_usd = 511.;
        let kept = compact_equity_history(&series);
        assert!(kept.len() <= MAX_EQUITY_HISTORY_POINTS);
        assert!(kept.starts_with(&series[..5]));
        assert_eq!(kept.last(), series.last());
    }

    #[test]
    fn equity_history_retention_bound() {
        let pts: Vec<EquityPoint> = (0..16_000)
            .map(|i| EquityPoint {
                exchange: None,
                trading_equity_usd: None,
                epoch: 1_700_000_000.0 + (i as f64) * 60.0,
                total_equity_usd: 10_000.0 + (i as f64),
                net_pnl_usd: i as f64,
            })
            .collect();
        let trimmed = equity_history_points(&pts);
        assert!(trimmed.len() <= MAX_EQUITY_HISTORY_POINTS);
        // Preserves all-time origin (index 0) AND latest point (index 15,999)!
        assert_eq!(trimmed.first().unwrap().net_pnl_usd, 0.0);
        assert_eq!(trimmed.last().unwrap().net_pnl_usd, 15_999.0);
    }
}
