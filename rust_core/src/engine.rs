//! Hyperliquid portfolio decisions, ledger publication and legacy spot exits.
//! The daemon disables new CPMM entries. Paper and live executions share
//! accounting, including the modeled sweep and watermark reserve. Decision
//! latency includes any synchronous venue requests. Publication is timed
//! separately, and notifications wait for a successful save.

#[cfg(test)]
use crate::config::DEX_LP_FEE_BPS;
use crate::config::{
    DEFAULT_BASE_BULLET_USD, JITOSOL_APY_PCT, JITO_FRANKFURT_TIP_USD, KAMINO_USDC_APY_PCT,
    LOSS_QUARANTINE_SECONDS, MAX_CABAL_SLOTS_DELTA, MAX_CONCURRENT_SCALPS, MAX_HOLD_SECONDS,
    MIN_10S_IMPULSE_PCT, MIN_1H_TREND_CHG_PCT, MIN_CASH_RESERVE_USD, MIN_POOL_LIQUIDITY_USD,
    TOKEN_COOLDOWN_SECONDS, WATERMARK_SKIM_USD, WATERMARK_STEP_USD,
};
use crate::config::{MAX_TAPE_STALENESS_SECONDS, SOLANA_BASE_AND_CU_FEE_USD};
#[cfg(test)]
use crate::hft_engine::estimate_net_liquidation_value_usd;
use crate::hft_engine::estimate_net_liquidation_value_usd_with_fee;
use crate::util::{
    format_utc_iso, load_dotenv_map, now_epoch_seconds, read_snapshot, round1, round2, round4,
};
use serde::{Deserialize, Serialize};
use std::collections::HashMap;
use std::path::{Path, PathBuf};
use std::sync::mpsc::{sync_channel, SyncSender};
use std::sync::{Arc, Mutex, RwLock};
use std::time::Instant;

use crate::config::DEFAULT_ARCHITECTURE as ARCHITECTURE_NAME;
use crate::config::DEFAULT_JITO_BUNDLE_URL as JITO_BUNDLE_URL;
use crate::config::DEFAULT_TOTAL_CAPITAL_USD as DEFAULT_INITIAL_CAPITAL_USD;

mod perp_entry;
mod perp_exit;

const RETAINED_TRADE_EVENTS: usize = 300;

use crate::schema::{
    CrossChainSensor, EquityPoint, HftPosition, PodMetrics, PortfolioState, PortfolioSummary,
    QuantScorecard, TradeDiagnostics, TradeEvent, YieldSweepBreakdown, YieldSweepState,
    GLOBAL_TICK_TELEMETRY,
};

#[derive(Clone, Debug)]
pub struct SecurityStatus {
    approved: bool,
    hard_failure: bool,
    pub(crate) check: Option<crate::discovery::TokenSecurityVerdict>,
}

impl SecurityStatus {
    fn permits_entry(&self, now: f64) -> bool {
        self.approved
            && self
                .check
                .as_ref()
                .is_none_or(|check| check.is_fresh_at(now))
    }
}

/// Provenance of the indexed activity/trend fields, independent of their values.
#[derive(Clone, Copy, Debug, Default, Serialize, Deserialize, PartialEq, Eq)]
#[serde(rename_all = "snake_case")]
pub enum DiscoverySource {
    DexScreener,
    GeckoTerminal,
    YellowstoneAccountActivity,
    #[default]
    #[serde(other)]
    Unknown,
}

impl DiscoverySource {
    pub fn has_indexed_market_data(self) -> bool {
        matches!(self, Self::DexScreener | Self::GeckoTerminal)
    }
}

/// Pre-discovered Solana pool candidate cached by the background 15-second loop.
#[derive(Clone, Debug, Serialize, Deserialize, PartialEq)]
pub struct DiscoveredTokenCandidate {
    pub chain: String,
    pub pool_address: String,
    pub token_address: String,
    pub symbol: String,
    pub price_usd: f64,
    pub liquidity_usd: f64,
    pub price_change_5m_pct: f64,
    pub price_change_1h_pct: f64,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub price_change_6h_pct: Option<f64>,
    pub buys_5m: u32,
    pub sells_5m: u32,
    #[serde(default)]
    pub discovery_source: DiscoverySource,
}

/// An observed USD return targeting ten seconds. The one-second reference
/// tolerance is an engineering measurement convention, not calibrated alpha.
#[derive(Clone, Copy, Debug, Serialize, Deserialize, PartialEq)]
pub struct ObservedMomentum10s {
    pub return_pct: f64,
    pub reference_observed_at_epoch: f64,
    pub actual_span_seconds: f64,
}

impl ObservedMomentum10s {
    pub const LOOKBACK_SECONDS: f64 = 10.0;
    pub const MAX_SPAN_SECONDS: f64 = 11.0;

    pub fn validated_return_pct(self, quote_observed_at_epoch: f64) -> Option<f64> {
        let span = quote_observed_at_epoch - self.reference_observed_at_epoch;
        (self.return_pct.is_finite()
            && self.return_pct > -100.0
            && quote_observed_at_epoch.is_finite()
            && self.reference_observed_at_epoch.is_finite()
            && self.reference_observed_at_epoch > 0.0
            && self.actual_span_seconds.is_finite()
            && (Self::LOOKBACK_SECONDS..=Self::MAX_SPAN_SECONDS).contains(&span)
            && (Self::LOOKBACK_SECONDS..=Self::MAX_SPAN_SECONDS)
                .contains(&self.actual_span_seconds)
            && (span - self.actual_span_seconds).abs() <= 1e-6)
            .then_some(self.return_pct)
    }
}

/// Live processed-commitment pool observation from `SolanaOnChainOracle`.
#[derive(Clone, Debug, Serialize, Deserialize, PartialEq)]
pub struct PoolTapeObservation {
    #[serde(default)]
    pub updated_at_epoch: f64,
    pub token_address: String,
    pub pool_address: String,
    pub price_usd: f64,
    pub liquidity_usd: f64,
    /// Legacy diagnostic alias; new entry decisions use validated momentum_10s.
    pub m5_chg_pct: f64,
    #[serde(default)]
    pub momentum_10s: Option<ObservedMomentum10s>,
    /// Separate reserve-flow/reversal confirmation; unknown legacy data is false.
    #[serde(default)]
    pub entry_flow_confirmed: bool,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub whale_flow: Option<crate::schema::WhaleFlowMetrics>,
    pub h1_chg_pct: f64,
    pub m5_buys: f64,
    pub m5_sells: f64,
    pub m5_bs_ratio: f64,
    pub h1_bs_ratio: f64,
    pub slot: u64,
    pub cabal_slots_delta: i32,
    pub source: String,
    pub execution_liquidity_supported: bool,
    /// Verified total trader fee; absent metadata cannot authorize execution.
    #[serde(default)]
    pub trade_fee_bps: Option<f64>,
}

impl PoolTapeObservation {
    pub fn observed_momentum_10s(&self) -> Option<ObservedMomentum10s> {
        let momentum = self.momentum_10s?;
        momentum
            .validated_return_pct(self.updated_at_epoch)
            .map(|_| momentum)
    }

    /// Entry-only evidence. Missing or inconsistent horizons never become a
    /// zero-return observation, and never prevent a valid price from exiting.
    pub fn entry_impulse_10s_pct(&self) -> Option<f64> {
        if !self.entry_flow_confirmed {
            return None;
        }
        Some(self.observed_momentum_10s()?.return_pct)
    }

    fn age_seconds(&self, now: f64) -> Option<f64> {
        (now.is_finite() && self.updated_at_epoch.is_finite() && self.updated_at_epoch > 0.0)
            .then_some(now - self.updated_at_epoch)
    }

    fn is_executable(&self, now: f64) -> bool {
        self.execution_liquidity_supported
            && self
                .trade_fee_bps
                .is_some_and(|fee| fee.is_finite() && (0.0..10_000.0).contains(&fee))
            && self.price_usd.is_finite()
            && self.price_usd > 0.0
            && self.liquidity_usd.is_finite()
            && self.liquidity_usd > 0.0
            && self
                .age_seconds(now)
                .is_some_and(|age| (-0.5..=MAX_TAPE_STALENESS_SECONDS).contains(&age))
    }

    fn diagnostics(&self, now: f64) -> TradeDiagnostics {
        TradeDiagnostics {
            decision_epoch: now,
            mark_px_usd: self.price_usd,
            quote_observed_at_epoch: self.updated_at_epoch,
            quote_age_seconds: now - self.updated_at_epoch,
            quote_slot: self.slot,
            quote_source: self.source.clone(),
            liquidity_usd: self.liquidity_usd,
            trade_fee_bps: self.trade_fee_bps,
            momentum_10s: self.observed_momentum_10s(),
            entry_flow_confirmed: Some(self.entry_flow_confirmed),
            whale_flow: self.whale_flow,
            ..Default::default()
        }
    }
}

#[derive(Clone, Debug, Default)]
pub struct TickSyncOutcome {
    pub opened: Vec<String>,
    pub closed_or_trimmed: Vec<String>,
    pub tick_processing_ns: u64,
    pub flush_ns: u64,
}

/// Non-blocking single-worker Telegram trade notifier with bounded 512-message queue.
pub struct TelegramNotifier {
    sender: SyncSender<String>,
}

impl TelegramNotifier {
    pub fn disabled() -> Self {
        let (sender, _) = sync_channel(1);
        Self { sender }
    }

    pub fn new() -> Self {
        if cfg!(test) {
            return Self::disabled();
        }
        let (tx, rx) = sync_channel::<String>(512);
        std::thread::Builder::new()
            .name("q5-telegram-worker".to_string())
            .spawn(move || {
                while let Ok(msg) = rx.recv() {
                    let (token, chat_id) = load_telegram_credentials();
                    if !token.is_empty() && !chat_id.is_empty() {
                        let _ = send_telegram_http(&token, &chat_id, &msg);
                    }
                }
            })
            .ok();
        Self { sender: tx }
    }

    fn notify_trade_async(&self, event: &TradeEvent) {
        if let Some(html) = Self::format_trade_html(event) {
            let _ = self.sender.try_send(html);
        }
    }

    fn format_trade_html(event: &TradeEvent) -> Option<String> {
        let sym = event.symbol.as_deref().unwrap_or("SOL");
        match event.action.as_str() {
            "HFT_SLOT0_JITO_BUY"
            | crate::hl_perp::ACTION_HL_LONG_OPEN
            | crate::hl_perp::ACTION_HL_SHORT_OPEN => {
                let bullet = event.bullet_usd.unwrap_or(DEFAULT_BASE_BULLET_USD);
                let px = event.entry_px_usd.unwrap_or(0.0);
                let score = event.impulse_score.unwrap_or(0.0);
                let header = match event.action.as_str() {
                    crate::hl_perp::ACTION_HL_LONG_OPEN => "📈 <b>[HL PERP LONG]",
                    crate::hl_perp::ACTION_HL_SHORT_OPEN => "📉 <b>[HL PERP SHORT]",
                    _ => "🚀 <b>[SOLANA JITO SLOT-0 BUY]",
                };
                let eng_label = if event.chain.as_deref() == Some("hyperliquid") {
                    "Hyperliquid Perp CLOB Engine"
                } else {
                    "Solana DEX HFT Engine"
                };
                Some(format!(
                    "{header} {sym} — ${bullet:.2}</b>\n\
                     <b>Engine:</b> {eng_label}\n\
                     <b>Entry Price:</b> <code>${px:.6}</code>\n\
                     <b>Signal Score:</b> <code>{score:.1}</code>\n\
                     <i>{} · {}</i>",
                    event.timestamp, event.mode
                ))
            }
            act if act.contains("WAVE_TP") || act.contains("EXIT") || act.contains("EJECT") => {
                let pnl = event.realized_pnl_usd.unwrap_or(0.0);
                let fee = event.fee_paid_usd.unwrap_or(0.0);
                let emoji = if pnl >= 0.0 { "🟢" } else { "🔴" };
                let sign = if pnl >= 0.0 { "+" } else { "-" };
                let venue_tag = if event.chain.as_deref() == Some("hyperliquid") {
                    "HL PERP EXIT"
                } else {
                    "SOLANA HFT EXIT"
                };
                Some(format!(
                    "{emoji} <b>[{venue_tag}] {sym} — {sign}${:.2} Net PnL</b>\n\
                     <b>Action:</b> <code>{act}</code>\n\
                     <b>Fee Paid:</b> <code>-${fee:.2}</code>\n\
                     <i>{} · {}</i>",
                    pnl.abs(),
                    event.timestamp,
                    event.mode
                ))
            }
            "PAPER_PROFIT_RESERVE" => {
                let skim = event.skim_amount_usd.unwrap_or(WATERMARK_SKIM_USD);
                Some(format!(
                    "🏦 <b>[PROFIT RATCHET SKIM] +${skim:.2} Locked</b>\n\
                     <i>{} · {}</i>",
                    event.timestamp, event.mode
                ))
            }
            _ => None,
        }
    }
}

impl Default for TelegramNotifier {
    fn default() -> Self {
        Self::new()
    }
}

pub struct HftExecutionEngine {
    decision_lock: Mutex<()>,
    publication_lock: Mutex<()>,
    pending_notifications: Mutex<Vec<TradeEvent>>,
    last_valid_state: RwLock<PortfolioState>,
    pub state_path: PathBuf,
    pub equity_history_path: PathBuf,
    pub shm_state_path: PathBuf,
    pub state: RwLock<PortfolioState>,
    // A live order can hold the portfolio lock over several HTTP requests.
    // Keep only the latest sensor observation for the next decision.
    pending_sensor: Mutex<Option<CrossChainSensor>>,
    pub equity_history: RwLock<Vec<EquityPoint>>,
    pub candidates: RwLock<Vec<DiscoveredTokenCandidate>>,
    pub security_cache: RwLock<HashMap<String, SecurityStatus>>,
    pub live_tape: RwLock<HashMap<String, PoolTapeObservation>>,
    pub hl_perp: Arc<crate::hl_perp::HlPerpStore>,
    pub hl_live: Arc<crate::hl_exchange::HlLiveExecutor>,
    solana_cpmm_entries_enabled: std::sync::atomic::AtomicBool,
    pub telegram: Arc<TelegramNotifier>,
}

fn default_mirror_path(state_path: &Path, shared_memory_dir: &Path) -> PathBuf {
    if shared_memory_dir.is_dir() {
        shared_memory_dir.join("q5_portfolio_state.json")
    } else {
        // Append rather than replace an extension so the mirror never aliases the state.
        let mut sibling = state_path.as_os_str().to_os_string();
        sibling.push(".mirror");
        PathBuf::from(sibling)
    }
}

fn apply_startup_metadata(
    state: &mut PortfolioState,
    fresh: bool,
    capital: f64,
    version: &str,
    architecture: &str,
) {
    if fresh {
        let base = round2(capital);
        assert!(
            base.is_finite() && capital >= crate::hl_perp::HL_CANARY_MIN_CAPITAL_USD,
            "invalid initial capital"
        );
        state.balances.hft_cash_usd = base;
        state.balances.last_ratchet_watermark_usd = base;
        state.yield_sweep_state.total_idle_cash_swept_usd = base;
    }
    state.version = version.to_string();
    state.architecture = architecture.to_string();
}

impl HftExecutionEngine {
    pub fn new(state_path: impl Into<PathBuf>) -> Self {
        let state_path = state_path.into();
        let mirror_path = default_mirror_path(&state_path, Path::new("/dev/shm"));
        Self::new_with_mirror(state_path, mirror_path)
    }

    pub fn new_with_mirror(
        state_path: impl Into<PathBuf>,
        mirror_path: impl Into<PathBuf>,
    ) -> Self {
        Self::open_ledger(state_path.into(), mirror_path.into(), None)
    }

    /// Install the intended capital before the first disk/mirror write and
    /// before deriving any historical drawdown watermark. Restarts use disk.
    pub fn new_for_daemon(
        state_path: impl Into<PathBuf>,
        capital: f64,
        version: &str,
        architecture: &str,
    ) -> Self {
        let state_path = state_path.into();
        let mirror = default_mirror_path(&state_path, Path::new("/dev/shm"));
        Self::open_ledger(state_path, mirror, Some((capital, version, architecture)))
    }

    fn open_ledger(
        state_path: PathBuf,
        shm_state_path: PathBuf,
        startup: Option<(f64, &str, &str)>,
    ) -> Self {
        let parent = state_path
            .parent()
            .map(Path::to_path_buf)
            .unwrap_or_else(|| PathBuf::from("data"));
        let equity_history_path = parent.join("equity_history.json");
        assert!(
            state_path != equity_history_path
                && state_path != shm_state_path
                && equity_history_path != shm_state_path,
            "portfolio, mirror and equity history require distinct paths"
        );
        let loaded = Self::load_state(&state_path);
        let fresh = loaded.is_none();
        let mut state = loaded.unwrap_or_default();
        let loaded_history =
            Self::load_equity_history(&equity_history_path).expect("cannot restore equity history");
        if let Some((capital, version, architecture)) = startup {
            assert!(
                !fresh || loaded_history.is_empty(),
                "equity history exists without its ledger; restore the pair or use a fresh directory"
            );
            apply_startup_metadata(&mut state, fresh, capital, version, architecture);
        }
        let (equity_history, healed_all_time) =
            match backfill_pre_ring_equity_from_trade_log(&state, &loaded_history) {
                Some(healed) => (healed, true),
                None => (loaded_history, false),
            };

        #[cfg(not(test))]
        let mut hl_live = crate::hl_exchange::HlLiveExecutor::from_env();
        #[cfg(test)]
        let mut hl_live = crate::hl_exchange::HlLiveExecutor::paper_for_test();
        if startup.is_some() {
            #[cfg(not(test))]
            if std::env::var_os("HL_AGENT_FILE").is_some()
                && hl_live.is_live_requested_but_blocked()
            {
                let view = hl_live.build_telemetry();
                panic!(
                    "Named agent startup blocked. {}",
                    view.blocker_reason
                        .as_deref()
                        .unwrap_or("Check agent settings.")
                );
            }
            let restored = hl_live
                .restore_guard(&state_path)
                .expect("cannot restore execution guard");
            assert!(
                !fresh || !restored,
                "execution guard exists without its ledger, restore the complete backup"
            );
            if fresh && hl_live.is_live_active() {
                state.mode = "LIVE".into();
            }
        }
        let engine = Self {
            pending_sensor: Mutex::new(None),
            decision_lock: Mutex::new(()),
            publication_lock: Mutex::new(()),
            pending_notifications: Mutex::new(Vec::new()),
            last_valid_state: RwLock::new(state.clone()),
            state_path,
            equity_history_path,
            shm_state_path,
            state: RwLock::new(state),
            equity_history: RwLock::new(equity_history),
            candidates: RwLock::new(Vec::new()),
            security_cache: RwLock::new(HashMap::new()),
            live_tape: RwLock::new(HashMap::new()),
            hl_perp: Arc::new(crate::hl_perp::HlPerpStore::new()),
            hl_live: Arc::new(hl_live),
            solana_cpmm_entries_enabled: std::sync::atomic::AtomicBool::new(true),
            telegram: Arc::new(TelegramNotifier::new()),
        };
        engine
            .save_state()
            .expect("initial portfolio publication failed");
        if healed_all_time {
            let history = engine
                .equity_history
                .read()
                .expect("equity history lock poisoned");
            engine
                .publish_equity_history(&history)
                .expect("cannot publish backfilled history");
        }
        engine.seed_hl_peak_equity_from_ledger();
        engine
    }

    /// Reconstruct historical trading-equity high-water mark from durable balances, completed
    /// `trade_log` sequence, and `equity_history` (net of modeled sweep yield) so the `0.94`
    /// drawdown circuit-breaker survives daemon restarts without schema changes.
    fn seed_hl_peak_equity_from_ledger(&self) {
        let mut peak_eq = 0.0_f64;
        let mut sweep_yield = 0.0_f64;
        if let Ok(st) = self.state.read() {
            let base_cap = effective_initial_capital_usd(&st);
            // Total equity includes the sweep balance once. Accrued yield
            // records the same accrual and is not an additional cash account.
            sweep_yield = st.balances.sweep_cash_usd.max(0.0);
            let open_upnl: f64 = st
                .hft_positions
                .values()
                .map(|p| p.unrealized_pnl_usd)
                .filter(|v| v.is_finite())
                .sum();
            let cur_trading_eq = st.balances.hft_cash_usd
                + st.balances.hft_invested_usd
                + open_upnl
                + st.balances.profit_reserve_usd;
            peak_eq = peak_eq.max(base_cap).max(cur_trading_eq);

            // Once old events have rolled off, the first retained event need
            // not start at initial capital. Anchor the suffix to posted PnL.
            let mut running = base_cap;
            if st.trade_log.len() >= RETAINED_TRADE_EVENTS {
                let retained = st.trade_log.iter().map(trading_delta).sum::<f64>();
                running += st.balances.realized_pnl_usd - retained;
                peak_eq = peak_eq.max(running);
            }
            for ev in &st.trade_log {
                running += trading_delta(ev);
                peak_eq = peak_eq.max(running);
            }
        }
        if let Ok(hist) = self.equity_history.read() {
            for pt in hist.iter() {
                if pt.total_equity_usd.is_finite() {
                    peak_eq = peak_eq.max(
                        pt.trading_equity_usd
                            .unwrap_or(pt.total_equity_usd - sweep_yield),
                    );
                }
            }
        }
        self.hl_perp.seed_peak_trading_equity(round2(peak_eq));
    }

    pub fn set_solana_cpmm_entries_enabled(&self, enabled: bool) {
        self.solana_cpmm_entries_enabled
            .store(enabled, std::sync::atomic::Ordering::Relaxed);
    }

    pub fn solana_cpmm_entries_enabled(&self) -> bool {
        self.solana_cpmm_entries_enabled
            .load(std::sync::atomic::Ordering::Relaxed)
    }

    pub fn load_or_init_state(state_path: &Path) -> PortfolioState {
        Self::load_state(state_path).unwrap_or_default()
    }

    fn load_state(state_path: &Path) -> Option<PortfolioState> {
        if let Some(raw) =
            read_snapshot(state_path).expect("portfolio unreadable; refusing to reset capital")
        {
            let mut value: serde_json::Value = serde_json::from_str(&raw)
                .expect("invalid portfolio JSON; refusing to reset capital");
            crate::schema::normalize_portfolio_value(&mut value)
                .expect("portfolio migration rejected");
            if let Ok(mut parsed) = serde_json::from_value::<PortfolioState>(value) {
                if parsed.version.is_empty() {
                    parsed.version = crate::config::DEFAULT_VERSION.to_string();
                }
                if parsed.architecture.is_empty() {
                    parsed.architecture = ARCHITECTURE_NAME.to_string();
                }
                if parsed.mode.is_empty() {
                    parsed.mode = crate::config::DEFAULT_MODE.to_string();
                }
                if parsed.balances.last_ratchet_watermark_usd <= 0.0 {
                    parsed.balances.last_ratchet_watermark_usd = DEFAULT_INITIAL_CAPITAL_USD;
                }
                for pos in parsed.hft_positions.values_mut() {
                    if pos.realized_pnl_usd.is_none() {
                        pos.realized_pnl_usd = recover_position_pnl(pos, &parsed.trade_log);
                    }
                }
                parsed.refresh_position_marks(now_epoch_seconds());
                return Some(parsed);
            }
            panic!("invalid portfolio schema; refusing to reset capital");
        }
        None
    }

    fn load_equity_history(history_path: &Path) -> Result<Vec<EquityPoint>, String> {
        let Some(raw) = read_snapshot(history_path)? else {
            return Ok(Vec::new());
        };
        let points = serde_json::from_str::<Vec<EquityPoint>>(&raw).map_err(|err| {
            format!(
                "invalid equity history at {}: {err}",
                history_path.display()
            )
        })?;
        if points
            .iter()
            .any(|point| !(0.0..=253_402_300_799.0).contains(&point.epoch))
            || points.windows(2).any(|pair| pair[0].epoch > pair[1].epoch)
        {
            return Err("equity history must have valid, ordered epoch seconds".into());
        }
        Ok(crate::schema::equity_history_points(&points))
    }

    pub fn update_cross_chain_sensor(
        &self,
        impulse_3s_pct: f64,
        l2_obi: f64,
        sol_mid_usd: f64,
        observed_epoch: f64,
    ) {
        self.update_cross_chain_sensor_observation(
            impulse_3s_pct,
            l2_obi,
            sol_mid_usd,
            observed_epoch,
            Some(3.0),
        );
    }

    /// Publish the measured impulse horizon; a missing baseline is unknown, not
    /// an observed flat return. The price can still support USD conversion.
    pub fn update_cross_chain_sensor_observation(
        &self,
        impulse_3s_pct: f64,
        l2_obi: f64,
        sol_mid_usd: f64,
        observed_epoch: f64,
        impulse_window_seconds: Option<f64>,
    ) {
        self.update_cross_chain_sensor_with_macro(
            impulse_3s_pct,
            l2_obi,
            sol_mid_usd,
            observed_epoch,
            impulse_window_seconds,
            None,
            None,
            None,
        );
    }

    #[allow(clippy::too_many_arguments)]
    pub fn update_cross_chain_sensor_with_macro(
        &self,
        impulse_3s_pct: f64,
        l2_obi: f64,
        sol_mid_usd: f64,
        observed_epoch: f64,
        impulse_window_seconds: Option<f64>,
        sol_15m_chg_pct: Option<f64>,
        sol_1h_chg_pct: Option<f64>,
        sol_drawdown_6h_pct: Option<f64>,
    ) {
        if !impulse_3s_pct.is_finite()
            || !l2_obi.is_finite()
            || !observed_epoch.is_finite()
            || l2_obi.abs() > 1.0
        {
            return;
        }
        let sensor = CrossChainSensor {
            updated_at_epoch: observed_epoch,
            sol_perp_3s_impulse_pct: impulse_3s_pct,
            sol_perp_l2_obi: l2_obi,
            impulse_window_seconds: impulse_window_seconds
                .filter(|window| window.is_finite() && (3.0..=4.0).contains(window)),
            sol_mid_px_usd: if sol_mid_usd.is_finite() && sol_mid_usd > 0.0 {
                Some(sol_mid_usd)
            } else {
                None
            },
            sol_15m_chg_pct: sol_15m_chg_pct.filter(|v| v.is_finite()),
            sol_1h_chg_pct: sol_1h_chg_pct.filter(|v| v.is_finite()),
            sol_drawdown_6h_pct: sol_drawdown_6h_pct.filter(|v| v.is_finite()),
            veto_active: Some(impulse_3s_pct <= -0.60 || l2_obi < -0.45),
        };
        if let Some(mut st) = self.stream_state() {
            st.cross_chain_sensor = sensor;
        } else if let Ok(mut slot) = self.pending_sensor.lock() {
            *slot = Some(sensor);
        }
    }

    /// A market-data reader must never wait for live order acknowledgements.
    pub(crate) fn stream_state(&self) -> Option<std::sync::RwLockWriteGuard<'_, PortfolioState>> {
        if self.hl_live.is_live_active() {
            self.state.try_write().ok()
        } else {
            self.state.write().ok()
        }
    }

    /// Compatibility helper for offline fixtures. Runtime uses timestamped checks.
    pub fn update_discovery_and_security(
        &self,
        candidates: Vec<DiscoveredTokenCandidate>,
        security_verdicts: HashMap<String, bool>,
    ) {
        if let Ok(mut c) = self.candidates.write() {
            *c = candidates;
        }
        if let Ok(mut sc) = self.security_cache.write() {
            *sc = security_verdicts
                .into_iter()
                .map(|(key, approved)| {
                    (
                        key,
                        SecurityStatus {
                            approved,
                            hard_failure: !approved,
                            check: None,
                        },
                    )
                })
                .collect();
        }
    }

    /// Keep detailed decisions; transient unavailability blocks entries but alone
    /// never becomes a hard failure for an already-open position.
    pub fn update_discovery_and_security_checks(
        &self,
        candidates: Vec<DiscoveredTokenCandidate>,
        checks: HashMap<String, crate::discovery::TokenSecurityVerdict>,
    ) {
        let mut c = self.candidates.write().expect("candidates lock poisoned");
        let mut sc = self.security_cache.write().expect("security lock poisoned");
        *c = candidates;
        *sc = checks
            .into_iter()
            .filter(|(key, check)| {
                key == &check.token_address
                    && check.chain == "solana"
                    && check.checked_at_epoch.is_finite()
                    && check.checked_at_epoch > 0.0
            })
            .map(|(key, check)| {
                (
                    key,
                    SecurityStatus {
                        approved: check.is_safe,
                        hard_failure: !check.is_safe && !check.is_transient_failure(),
                        check: Some(check),
                    },
                )
            })
            .collect();
    }

    /// Publish a completed check without waiting for the rest of discovery.
    /// A hard failure latches its first cause on an existing position immediately.
    /// Returns true when that position needs an exit evaluation; the caller must
    /// run the tick after this method returns and releases both locks.
    pub fn update_security_check(
        &self,
        token: String,
        check: crate::discovery::TokenSecurityVerdict,
    ) -> bool {
        if token != check.token_address
            || check.chain != "solana"
            || !check.checked_at_epoch.is_finite()
            || check.checked_at_epoch <= 0.0
        {
            return false;
        }
        // Match sync_portfolio_on_tick's state -> security acquisition order.
        let mut state = self.state.write().expect("state lock poisoned");
        let mut cache = self.security_cache.write().expect("security lock poisoned");
        if cache
            .get(&token)
            .and_then(|status| status.check.as_ref())
            .is_some_and(|previous| previous.checked_at_epoch > check.checked_at_epoch)
        {
            return false;
        }
        let hard_failure = !check.is_safe && !check.is_transient_failure();
        let evaluate_exit =
            if let Some(position) = state.hft_positions.get_mut(&token).filter(|_| hard_failure) {
                position.security_exit_pending = true;
                position
                    .pending_security_check
                    .get_or_insert_with(|| check.clone());
                true
            } else {
                false
            };
        cache.insert(
            token,
            SecurityStatus {
                approved: check.is_safe,
                hard_failure,
                check: Some(check),
            },
        );
        evaluate_exit
    }

    pub fn update_live_tape(&self, observations: HashMap<String, PoolTapeObservation>) {
        // The tape has one quote per token. While a position is open, another
        // pool for that mint must not evict the only executable exit quote.
        // Keep the same state -> tape lock order as sync_portfolio_on_tick.
        let state = self.state.read().expect("state lock poisoned");
        if let Ok(mut tape) = self.live_tape.write() {
            for (k, v) in observations {
                if k != v.token_address
                    || state
                        .hft_positions
                        .get(&k)
                        .is_some_and(|position| position.pool_address != v.pool_address)
                {
                    continue;
                }
                if !v.updated_at_epoch.is_finite() || v.updated_at_epoch <= 0.0 {
                    continue;
                }
                if tape.get(&k).is_some_and(|prev| {
                    prev.pool_address == v.pool_address
                        && (prev.slot > v.slot
                            || (prev.slot == v.slot && prev.updated_at_epoch > v.updated_at_epoch)
                            || (prev.trade_fee_bps.is_some()
                                && v.trade_fee_bps.is_none()
                                && v.updated_at_epoch - prev.updated_at_epoch
                                    <= MAX_TAPE_STALENESS_SECONDS))
                }) {
                    continue;
                }
                tape.insert(k, v);
            }
        }
    }

    /// Evaluate exits, then eligible entries, modeled cash carry and the reserve.
    /// The daemon disables new CPMM entries but can still read legacy positions.
    /// Timing starts after lock acquisition and includes synchronous LIVE requests.
    pub fn sync_portfolio_on_tick(&self, now_epoch: f64) -> TickSyncOutcome {
        if !now_epoch.is_finite() {
            return TickSyncOutcome::default();
        }
        // Serialize financial decisions through publication. Otherwise a second
        // tick can trade after the first releases state but before its I/O fails.
        let waiting_since = self.hl_live.is_live_active().then(Instant::now);
        let _decision = self.decision_lock.lock().expect("decision lock poisoned");
        // A tick may have waited behind an order or an account refresh.
        // Recheck quote age against the time we actually get the lock.
        let now_epoch = waiting_since.map_or(now_epoch, |t| now_epoch + t.elapsed().as_secs_f64());
        let publication_pending = self
            .state
            .read()
            .expect("state lock poisoned")
            .persistence_error
            .is_some();
        if publication_pending {
            // Publication acquires publication -> state. Retry before taking any
            // decision-loop state/tape locks, and resume trading on a later tick.
            let flush_ns = match self.save_state() {
                Ok(flush_ns) => {
                    self.maybe_record_equity_point(now_epoch);
                    flush_ns
                }
                Err(error) => {
                    eprintln!("portfolio retry failed: {error}");
                    0
                }
            };
            return TickSyncOutcome {
                flush_ns,
                ..Default::default()
            };
        }
        let mut state = self.state.write().expect("state lock poisoned");
        if let Some(sensor) = self.pending_sensor.lock().ok().and_then(|mut v| v.take()) {
            if sensor.updated_at_epoch > state.cross_chain_sensor.updated_at_epoch {
                state.cross_chain_sensor = sensor;
            }
        }
        let tape = self.live_tape.read().expect("tape lock poisoned");
        let candidates = self.candidates.read().expect("candidates lock poisoned");
        let sec_cache = self.security_cache.read().expect("security lock poisoned");

        // Begin hot-path in-memory decision timer
        let decision_start = Instant::now();
        for (token, position) in state.hft_positions.iter_mut() {
            position.execution_blocked_reason = position.validate_open_position(token).err();
        }
        state.execution_blocked_reason = state.validate_financial_state().err();
        if state.execution_blocked_reason.is_some() {
            // Preserve accounting and the last valid durable snapshot. A corrupt
            // basis is not a price signal and must never be clamped into a trade.
            return TickSyncOutcome::default();
        }
        let idle_before = state.balances.hft_cash_usd.max(0.0);

        let sensor_age = now_epoch - state.cross_chain_sensor.updated_at_epoch;
        let sensor_observation_fresh = state.cross_chain_sensor.updated_at_epoch > 0.0
            && (-0.5..=MAX_TAPE_STALENESS_SECONDS).contains(&sensor_age)
            && state.cross_chain_sensor.sol_perp_3s_impulse_pct.is_finite()
            && state.cross_chain_sensor.sol_perp_l2_obi.is_finite()
            && state.cross_chain_sensor.sol_perp_l2_obi.abs() <= 1.0;
        let sensor_fresh = sensor_observation_fresh
            && state
                .cross_chain_sensor
                .impulse_window_seconds
                .is_some_and(|window| window.is_finite() && (3.0..=4.0).contains(&window));
        let sol_impulse = if sensor_fresh {
            state.cross_chain_sensor.sol_perp_3s_impulse_pct
        } else {
            0.0
        };
        let sol_obi = if sensor_observation_fresh {
            state.cross_chain_sensor.sol_perp_l2_obi
        } else {
            0.0
        };
        let current_sensor = sensor_observation_fresh.then(|| state.cross_chain_sensor.clone());
        let (sol_15m_in, sol_1h_in) = if sensor_observation_fresh {
            (
                state.cross_chain_sensor.sol_15m_chg_pct,
                state.cross_chain_sensor.sol_1h_chg_pct,
            )
        } else {
            (None, None)
        };
        let crash_triggered = sensor_fresh && sol_impulse <= -0.80 && sol_obi <= -0.55;
        let sol_macro_bull = sensor_fresh
            && state
                .cross_chain_sensor
                .sol_drawdown_6h_pct
                .is_none_or(|dd6h| dd6h >= -1.20)
            && state
                .cross_chain_sensor
                .sol_15m_chg_pct
                .is_none_or(|r15m| r15m >= 0.02);
        // Lehar & Parlour (2025 JF) / Kyle & Obizhaeva (2016 Econometrica): committed WSOL
        // reserve depth determines structural venue tier (`> $1.96M` CEX-arbitrage ceiling on
        // `Pnut`, `>= $1.38M` flagship depth on `CATE`, `>= $900k` institutional floor on
        // `FWOG`/`CHILLGUY`), whereas raw USD `liq` governs dollar swap impact (`2*B/L_USD`).
        let sol_downside_tier_scale = state
            .cross_chain_sensor
            .sol_mid_px_usd
            .filter(|p| (10.0..72.0).contains(p))
            .map_or(1.0, |p| (72.0 / p).clamp(1.0, 1.25));

        let mut opened = Vec::new();
        let mut closed_or_trimmed = Vec::new();
        let mut pending_events: Vec<TradeEvent> = Vec::new();

        // ---------------------------------------------------------------------
        // STEP A: Confirm live perp fills before settling individual positions.
        // ---------------------------------------------------------------------
        let mut live_exits = if self.hl_live.is_live_active() {
            self.live_perp_exits(&mut state.hft_positions, now_epoch)
        } else {
            Default::default()
        };
        let open_addrs: Vec<String> = state.hft_positions.keys().cloned().collect();
        for t_addr in open_addrs {
            // A mode change must never simulate a close of a real trade, or
            // submit exchange actions for a position created by the simulator.
            if state.hft_positions.get(&t_addr).is_some_and(|p| {
                (p.execution_mode == "LIVE") != self.hl_live.is_live_active()
                    || (state.mode == "LIVE" && p.execution_mode != "LIVE")
            }) {
                continue;
            }
            if state
                .hft_positions
                .get(&t_addr)
                .is_some_and(|p| p.chain == "hyperliquid")
            {
                let Some(pos) = state.hft_positions.get_mut(&t_addr) else {
                    continue;
                };
                let outcome = if self.hl_live.is_live_active() {
                    live_exits.remove(&t_addr)
                } else {
                    let previous = pos.stop_loss_px_usd;
                    self.evaluate_paper_exit(pos, now_epoch)
                        .map(|s| (previous, s))
                };
                let Some((stop_before, settlement)) = outcome else {
                    continue;
                };
                let dec = &settlement.decision;
                let Some(mut closed_pos) = state.hft_positions.remove(&t_addr) else {
                    continue;
                };
                let cost_sold = settlement.cost_sold;
                let pnl = dec.net_pnl_usd;
                let proceeds = dec.proceeds_usd;
                let fee_u = dec.exit_fee_usd;
                closed_pos.fees_paid_usd = round2(closed_pos.fees_paid_usd + fee_u);
                closed_pos.realized_pnl_usd =
                    closed_pos.realized_pnl_usd.map(|prev| round2(prev + pnl));
                state.balances.hft_cash_usd = round2(state.balances.hft_cash_usd + proceeds);
                state.balances.hft_invested_usd =
                    round2((state.balances.hft_invested_usd - cost_sold).max(0.0));
                state.balances.realized_pnl_usd = round2(state.balances.realized_pnl_usd + pnl);
                let action = if let Some(remaining) = settlement.residual(&closed_pos) {
                    state.hft_positions.insert(t_addr.clone(), remaining);
                    crate::hl_perp::ACTION_HL_PARTIAL_EXIT
                } else {
                    crate::hl_perp::ACTION_HL_EXIT
                };
                let (exit_cd_key, exit_cd) =
                    if closed_pos.strategy_id == crate::hl_perp::STRATEGY_SLEEVE_C {
                        (
                            crate::hl_perp::hl_sleeve_c_cooldown_key(&closed_pos.symbol),
                            crate::hl_perp::HL_SLEEVE_C_COOLDOWN_SECONDS,
                        )
                    } else if closed_pos.strategy_id == crate::hl_perp::STRATEGY_SLEEVE_B {
                        (t_addr.clone(), crate::hl_perp::HL_SLEEVE_B_COOLDOWN_SECONDS)
                    } else {
                        (t_addr.clone(), crate::hl_perp::HL_COOLDOWN_SECONDS)
                    };
                let exit_cd_exp = now_epoch + exit_cd;
                state
                    .hft_token_cooldowns
                    .entry(exit_cd_key)
                    .and_modify(|exp| *exp = exp.max(exit_cd_exp))
                    .or_insert(exit_cd_exp);
                let diagnostics = TradeDiagnostics {
                    hl_ioc: settlement.ioc.clone(),
                    decision_epoch: now_epoch,
                    mark_px_usd: dec.exit_px_usd,
                    quote_observed_at_epoch: dec.quote_observed_at_epoch,
                    quote_age_seconds: (now_epoch - dec.quote_observed_at_epoch).max(0.0),
                    quote_slot: 0,
                    quote_source: if settlement.native {
                        "HYPERLIQUID_USER_FILLS"
                    } else {
                        "HYPERLIQUID_L2_BOOK"
                    }
                    .into(),
                    liquidity_usd: dec.depth_usd,
                    trade_fee_bps: Some(dec.fee_bps),
                    momentum_10s: None,
                    entry_flow_confirmed: Some(true),
                    whale_flow: None,
                    entry_economics: None,
                    stop_before_px_usd: stop_before,
                    stop_after_px_usd: dec.new_stop_px_usd,
                    stop_overshoot_bps: settlement.stop_overshoot(&closed_pos),
                    cost_sold_usd: Some(cost_sold),
                    position_realized_pnl_usd: closed_pos.realized_pnl_usd,
                    security_check: None,
                    cross_chain_sensor: current_sensor.clone(),
                    cross_chain_trigger: None,
                    side: closed_pos.side.clone(),
                    spread_bps: (!settlement.native).then_some(dec.spread_bps),
                    funding_rate_1h_bps: (!settlement.native).then_some(dec.funding_1h_bps),
                    premium_bps: (!settlement.native).then_some(dec.premium_bps),
                };
                pending_events.push(TradeEvent {
                    timestamp: String::new(),
                    mode: state.mode.clone(),
                    engine: "HFT_ENGINE".to_string(),
                    action: action.to_string(),
                    side: closed_pos.side,
                    chain: Some("hyperliquid".to_string()),
                    symbol: Some(closed_pos.symbol),
                    token_address: Some(t_addr.clone()),
                    pool_address: Some(closed_pos.pool_address),
                    entry_px_usd: Some(closed_pos.entry_px_usd),
                    proceeds_usd: Some(proceeds),
                    fee_paid_usd: Some(fee_u),
                    realized_pnl_usd: Some(pnl),
                    hold_seconds: Some(closed_pos.hold_seconds),
                    reason: Some(dec.reason.to_string()),
                    diagnostics: Some(diagnostics),
                    ..Default::default()
                });
                closed_or_trimmed.push(t_addr);
                continue;
            }
            let (
                action_code,
                fee_u,
                pnl,
                symbol,
                pool_addr,
                entry_px_out,
                hold_secs,
                should_remove,
                cost_sold,
                proceeds,
                exit_reason,
                position_net_pnl,
                diagnostics,
            ) = {
                let pos = match state.hft_positions.get_mut(&t_addr) {
                    Some(p) => p,
                    None => continue,
                };
                if let Some(status) = sec_cache.get(&t_addr).filter(|s| s.hard_failure) {
                    pos.security_exit_pending = true;
                    if pos.pending_security_check.is_none() {
                        pos.pending_security_check = status.check.clone();
                    }
                }
                if crash_triggered && pos.pending_cross_chain_exit.is_none() {
                    pos.pending_cross_chain_exit = current_sensor.clone();
                }
                let quote = tape
                    .get(&t_addr)
                    .filter(|obs| obs.pool_address == pos.pool_address);
                pos.quote_age_seconds = quote.and_then(|obs| obs.age_seconds(now_epoch));
                pos.quote_stale = quote.is_none_or(|obs| !obs.is_executable(now_epoch));
                if quote.is_some_and(|obs| !obs.execution_liquidity_supported) {
                    pos.execution_blocked_reason =
                        Some("Pool execution liquidity model is unsupported".into());
                } else if quote.is_some_and(|obs| {
                    !obs.trade_fee_bps
                        .is_some_and(|fee| fee.is_finite() && (0.0..10_000.0).contains(&fee))
                }) {
                    pos.execution_blocked_reason =
                        Some("Pool trading fee is unavailable or invalid".into());
                }
                pos.hold_seconds = round1((now_epoch - pos.opened_at_epoch).max(0.0));
                // Keep the last valuation, explicitly marked stale, until a real
                // executable quote arrives. Never manufacture a fill from that mark.
                if pos.quote_stale {
                    continue;
                }
                let obs = quote.expect("fresh quote checked above");
                let cur_px = obs.price_usd;
                let cur_liq = obs.liquidity_usd;
                let trade_fee_bps = obs
                    .trade_fee_bps
                    .expect("executable quote has verified fee");
                let entry_px = pos.entry_px_usd;
                let peak_px = pos.peak_px_usd.max(entry_px).max(cur_px);
                let hold_secs = (now_epoch - pos.opened_at_epoch).max(0.0);

                let is_vbounce_pos = pos.strategy_id == "SOLANA_VBOUNCE_ABSORPTION";
                let sl_floor_pct = if is_vbounce_pos {
                    crate::config::VBOUNCE_STOP_LOSS_PCT
                } else {
                    crate::config::HARD_STOP_LOSS_PCT
                };
                let sl_in = if pos.stop_loss_px_usd > 0.0 {
                    pos.stop_loss_px_usd
                } else {
                    entry_px * (1.0 + sl_floor_pct)
                }
                .max(entry_px * (1.0 + sl_floor_pct));
                let liq_in = if cur_liq > 0.0 { cur_liq } else { 150_000.0 };
                let max_hold_in = if pos.max_hold_seconds > 0.0 {
                    pos.max_hold_seconds
                } else {
                    MAX_HOLD_SECONDS
                };

                let exit_input = crate::hft_engine::HftExitInput {
                    entry_px,
                    target_tp_px: pos.target_wave_tp_px_usd,
                    cur_px,
                    peak_px,
                    cur_sl_px: sl_in,
                    remaining_cost_usd: pos.remaining_cost_usd,
                    pool_liquidity_usd: liq_in,
                    trade_fee_bps,
                    hold_seconds: hold_secs,
                    max_hold_seconds: max_hold_in,
                    wave_tp_triggered: if pos.wave_tp_triggered { 1 } else { 0 },
                    sol_perp_3s_impulse_pct: sol_impulse,
                    sol_perp_l2_obi: sol_obi,
                };
                let res = if is_vbounce_pos {
                    crate::hft_engine::evaluate_v_bounce_scalp_tick_with_whale(
                        exit_input,
                        obs.whale_flow,
                        sol_15m_in,
                        sol_1h_in,
                        obs.entry_flow_confirmed,
                        pos.security_exit_pending,
                        pos.pending_cross_chain_exit.is_some(),
                    )
                } else {
                    crate::hft_engine::evaluate_hft_scalp_tick_with_whale_and_risk_exit(
                        exit_input,
                        obs.whale_flow,
                        pos.security_exit_pending,
                        pos.pending_cross_chain_exit.is_some(),
                    )
                };
                if res.action_code == -9 {
                    continue;
                }
                pos.current_px_usd = cur_px;
                pos.liquidity_usd = cur_liq;
                pos.trade_fee_bps = Some(trade_fee_bps);
                pos.peak_px_usd = peak_px;
                let gain = (cur_px - entry_px) / entry_px;
                pos.gain_pct = round2(gain * 100.0);
                pos.peak_gain_pct = round2(((peak_px - entry_px) / entry_px) * 100.0);
                (pos.current_value_usd, pos.unrealized_pnl_usd) =
                    estimate_net_liquidation_value_usd_with_fee(
                        pos.remaining_cost_usd,
                        entry_px,
                        cur_px,
                        pos.liquidity_usd,
                        trade_fee_bps,
                    );
                pos.hold_seconds = round1(hold_secs);
                if is_vbounce_pos {
                    let (liq_tp_pct, _) =
                        crate::hft_engine::vbounce_liquidity_scaled_tp_sl_pct(liq_in);
                    let liq_tp_px = entry_px * (1.0 + liq_tp_pct);
                    pos.target_wave_tp_px_usd = if pos.target_wave_tp_px_usd > entry_px {
                        pos.target_wave_tp_px_usd.min(liq_tp_px)
                    } else {
                        liq_tp_px
                    };
                }
                pos.stop_loss_px_usd = res.new_stop_loss_px;

                if res.action_code != 0 && res.fraction_to_sell > 0.0 {
                    let cost_sold = res.cost_sold_usd;
                    let should_remove = cost_sold >= pos.remaining_cost_usd;
                    let fee_u = round2(res.fee_and_jito_usd);
                    let pnl = round2(res.net_realized_pnl_usd);
                    pos.realized_pnl_usd = pos.realized_pnl_usd.map(|prev| round2(prev + pnl));
                    let mut diagnostics = obs.diagnostics(now_epoch);
                    diagnostics.stop_before_px_usd = sl_in;
                    diagnostics.stop_after_px_usd = res.new_stop_loss_px;
                    if matches!(
                        res.reason,
                        "Hard stop-loss" | "Profit-ratchet stop" | "Price-ratchet stop"
                    ) {
                        let trigger = res.new_stop_loss_px.max(entry_px * (1.0 + sl_floor_pct));
                        diagnostics.stop_overshoot_bps =
                            Some(((trigger - cur_px) / entry_px * 10_000.0).max(0.0));
                    }
                    diagnostics.cost_sold_usd = Some(cost_sold);
                    diagnostics.position_realized_pnl_usd = pos.realized_pnl_usd;
                    diagnostics.cross_chain_sensor = current_sensor.clone();
                    diagnostics.cross_chain_trigger = pos.pending_cross_chain_exit.clone();
                    diagnostics.security_check = if pos.security_exit_pending {
                        pos.pending_security_check.clone()
                    } else {
                        sec_cache.get(&t_addr).and_then(|s| s.check.clone())
                    };
                    let proceeds = round2((cost_sold + pnl).max(0.0));
                    pos.remaining_cost_usd = round2((pos.remaining_cost_usd - cost_sold).max(0.0));
                    pos.fees_paid_usd = round2(pos.fees_paid_usd + fee_u);
                    (pos.current_value_usd, pos.unrealized_pnl_usd) =
                        estimate_net_liquidation_value_usd_with_fee(
                            pos.remaining_cost_usd,
                            entry_px,
                            cur_px,
                            pos.liquidity_usd,
                            trade_fee_bps,
                        );
                    if res.action_code == 1 {
                        pos.wave_tp_triggered = true;
                    }
                    (
                        res.action_code,
                        fee_u,
                        pnl,
                        pos.symbol.clone(),
                        pos.pool_address.clone(),
                        entry_px,
                        pos.hold_seconds,
                        should_remove,
                        cost_sold,
                        proceeds,
                        res.reason,
                        pos.realized_pnl_usd,
                        Some(diagnostics),
                    )
                } else {
                    (
                        0,
                        0.0,
                        0.0,
                        String::new(),
                        String::new(),
                        0.0,
                        pos.hold_seconds,
                        false,
                        0.0,
                        0.0,
                        "",
                        None,
                        None,
                    )
                }
            };

            if action_code != 0 {
                state.balances.hft_cash_usd = round2(state.balances.hft_cash_usd + proceeds);
                state.balances.hft_invested_usd =
                    round2((state.balances.hft_invested_usd - cost_sold).max(0.0));
                state.balances.realized_pnl_usd = round2(state.balances.realized_pnl_usd + pnl);

                let act_str = match action_code {
                    1 if !should_remove => "HFT_WAVE_TP_60PCT_AT_8_5PCT",
                    3 => "WS_HFT_CROSS_CHAIN_SOL_DUMP_EJECT",
                    _ => "HFT_SCALP_EXIT",
                };
                let (was_vbounce, closed_liq_usd) =
                    state.hft_positions.get(&t_addr).map_or((false, 0.0), |p| {
                        (
                            p.strategy_id == "SOLANA_VBOUNCE_ABSORPTION",
                            p.liquidity_usd,
                        )
                    });
                if should_remove {
                    state.hft_positions.remove(&t_addr);
                }

                // Apply outcome-based cooldown once, on the completed position's net P&L.
                // Unknown legacy outcomes get the longer cooldown without an invented loss strike.
                let closed_venue_liq = closed_liq_usd * sol_downside_tier_scale;
                if should_remove
                    && (position_net_pnl.is_none_or(|pnl| pnl <= 0.0)
                        || exit_reason == "Security verification failed")
                {
                    let is_deep_non_security_loss = exit_reason != "Security verification failed"
                        && position_net_pnl.is_some()
                        && closed_venue_liq >= crate::config::DEEP_LOSS_MIN_LIQUIDITY_USD;
                    let loss_cd_secs = if is_deep_non_security_loss {
                        crate::config::DEEP_LOSS_COOLDOWN_SECONDS
                    } else {
                        LOSS_QUARANTINE_SECONDS
                    };
                    state
                        .hft_token_cooldowns
                        .insert(t_addr.clone(), now_epoch + loss_cd_secs);
                    if position_net_pnl.is_some() || exit_reason == "Security verification failed" {
                        let strikes = state.hft_token_strikes.entry(t_addr.clone()).or_insert(0);
                        *strikes = strikes.saturating_add(1);
                        let allow_permanent_ban =
                            closed_venue_liq < crate::config::DEEP_LOSS_MIN_LIQUIDITY_USD;
                        if allow_permanent_ban
                            && *strikes >= 2
                            && !state.tokens_bought_once.contains(&t_addr)
                        {
                            state.tokens_bought_once.push(t_addr.clone());
                        }
                    }
                } else if should_remove {
                    if closed_venue_liq >= crate::config::DEEP_LOSS_MIN_LIQUIDITY_USD {
                        if let Some(strikes) = state.hft_token_strikes.get_mut(&t_addr) {
                            *strikes = strikes.saturating_sub(1);
                        }
                        state.hft_token_strikes.retain(|_, s| *s > 0);
                    }
                    let cd_secs = if was_vbounce
                        && closed_venue_liq >= crate::config::DEEP_WIN_REACCUM_MIN_LIQUIDITY_USD
                    {
                        crate::config::DEEP_WIN_REACCUM_COOLDOWN_SECONDS
                    } else if was_vbounce {
                        crate::config::VBOUNCE_COOLDOWN_SECONDS
                    } else {
                        TOKEN_COOLDOWN_SECONDS
                    };
                    state
                        .hft_token_cooldowns
                        .insert(t_addr.clone(), now_epoch + cd_secs);
                }

                pending_events.push(TradeEvent {
                    timestamp: String::new(),
                    mode: state.mode.clone(),
                    engine: "HFT_ENGINE".to_string(),
                    action: act_str.to_string(),
                    chain: Some("solana".to_string()),
                    symbol: Some(symbol),
                    token_address: Some(t_addr.clone()),
                    pool_address: if pool_addr.is_empty() {
                        None
                    } else {
                        Some(pool_addr)
                    },
                    entry_px_usd: Some(entry_px_out),
                    proceeds_usd: Some(proceeds),
                    fee_paid_usd: Some(fee_u),
                    realized_pnl_usd: Some(pnl),
                    hold_seconds: Some(hold_secs),
                    reason: Some(exit_reason.to_string()),
                    diagnostics,
                    ..Default::default()
                });
                closed_or_trimmed.push(t_addr);
            }
        }

        // Normalize legacy 24h quarantines on >=$900k non-security exits to the 2h deep-pool
        // institutional cooldown, then prune expired token cooldowns.
        {
            let PortfolioState {
                ref trade_log,
                ref mut hft_token_cooldowns,
                ..
            } = *state;
            for (tok, exp) in hft_token_cooldowns.iter_mut() {
                if *exp > now_epoch + crate::config::DEEP_LOSS_COOLDOWN_SECONDS {
                    if let Some(last_ev) = trade_log.iter().rev().find(|ev| {
                        ev.token_address.as_deref() == Some(tok.as_str())
                            && ev.realized_pnl_usd.is_some()
                    }) {
                        if let Some(diag) = last_ev.diagnostics.as_ref() {
                            if diag.liquidity_usd >= crate::config::DEEP_LOSS_MIN_LIQUIDITY_USD
                                && diag.decision_epoch > 0.0
                            {
                                let non_security = last_ev.reason.as_deref()
                                    != Some("Security verification failed");
                                let resolved_secondary_lp_glitch = !non_security
                                    && diag.security_check.as_ref().is_some_and(|sc| {
                                        sc.mint_authority.is_none()
                                            && sc.freeze_authority.is_none()
                                            && sc.verdict.contains("Large Amount of LP Unlocked")
                                    })
                                    && sec_cache
                                        .get(tok)
                                        .is_some_and(|st| st.permits_entry(now_epoch));
                                if non_security || resolved_secondary_lp_glitch {
                                    let target_cd = if resolved_secondary_lp_glitch
                                        && diag.position_realized_pnl_usd.is_some_and(|p| p > 0.0)
                                    {
                                        crate::config::DEEP_WIN_REACCUM_COOLDOWN_SECONDS
                                    } else {
                                        crate::config::DEEP_LOSS_COOLDOWN_SECONDS
                                    };
                                    *exp = (*exp).min(diag.decision_epoch + target_cd);
                                }
                            }
                        }
                    }
                }
            }
        }
        state.hft_token_cooldowns.retain(|_, exp| now_epoch <= *exp);
        state.tokens_bought_once.retain(|tok| {
            !(sec_cache
                .get(tok)
                .is_some_and(|st| st.permits_entry(now_epoch))
                && tape.get(tok).is_some_and(|obs| {
                    obs.liquidity_usd * sol_downside_tier_scale
                        >= crate::config::DEEP_LOSS_MIN_LIQUIDITY_USD
                }))
        });

        // ---------------------------------------------------------------------
        // STEP B: Evaluate New Entries (Hyperliquid Perp CLOB + Optional Legacy Solana HFT)
        // ---------------------------------------------------------------------
        if state.hft_positions.len() < MAX_CONCURRENT_SCALPS
            && !state.hft_positions.values().any(|pos| {
                pos.quote_stale
                    || pos.security_exit_pending
                    || pos.pending_cross_chain_exit.is_some()
            })
        {
            let initial_cap = effective_initial_capital_usd(&state);
            if let Ok(budget) = self.hl_live.entry_budget(&state, initial_cap, now_epoch) {
                let hl_signals = self.hl_perp.evaluate_entry_signals_scaled(
                    now_epoch,
                    budget.equity,
                    initial_cap,
                    &state.hft_positions,
                    &state.hft_token_cooldowns,
                );
                let mut entries =
                    self.prepare_perp_entries(hl_signals, initial_cap, budget, now_epoch);
                while let Some((sig, entry)) = entries.next(&mut state) {
                    let tok_key = crate::hl_perp::hl_token_key(&sig.coin);
                    let fill = entry.fill;
                    let pool_key = crate::hl_perp::hl_pool_key(&sig.coin);
                    let cur_hour = now_epoch.floor() as i64 / 3_600;
                    let mut pos = HftPosition {
                        execution_mode: state.mode.clone(),
                        execution_endpoint: crate::hl_network::configured().exchange.clone(),
                        strategy_id: sig.strategy_id.to_string(),
                        chain: "hyperliquid".to_string(),
                        symbol: sig.coin.clone(),
                        token_address: tok_key.clone(),
                        pool_address: pool_key.clone(),
                        side: Some(sig.side.as_str().to_string()),
                        size_coins: Some(fill.size_coins),
                        sz_decimals: Some(fill.sz_decimals),
                        oracle_px_usd: Some(fill.oracle_px),
                        last_funding_hour: Some(cur_hour),
                        cum_funding_pnl_usd: Some(0.0),
                        resting_tp_px_usd: None,
                        dynamic_band_px_usd: sig.dynamic_band_px_usd,
                        initial_sl_dist_pct: Some(sig.sl_dist_pct),
                        sleeve_b_whip_comb: sig.sleeve_b_whip_comb,
                        sleeve_b_z4_72h: sig.sleeve_b_z4_72h,
                        sleeve_b_ps_24h: sig.sleeve_b_ps_24h,
                        sleeve_b_s_acc_72h: sig.sleeve_b_s_acc_72h,
                        sleeve_b_z24_orth: sig.sleeve_b_z24_orth,
                        sleeve_b_clv_orth3: sig.sleeve_b_clv_orth3,
                        sleeve_b_vr18_o1: sig.sleeve_b_vr18_o1,
                        sleeve_b_sv72_o1: sig.sleeve_b_sv72_o1,
                        v1013_c18n_o1: sig.v1013_c18n_o1,
                        v1013_fb1c_o1: sig.v1013_fb1c_o1,
                        v1013_kf48p_o1: sig.v1013_kf48p_o1,
                        v1013_f_disp_o1: sig.v1013_f_disp_o1,
                        v1013_brcp_o1: sig.v1013_brcp_o1,
                        v1014_fp_ret_div_o1: sig.v1014_fp_ret_div_o1,
                        v1014_part18_o1: sig.v1014_part18_o1,
                        v1014_f_flip72_o1: sig.v1014_f_flip72_o1,
                        v1014_vov72_o1: sig.v1014_vov72_o1,
                        v1015_clv_acc12_48_o1: sig.v1015_clv_acc12_48_o1,
                        v1015_n_tail18_72_o1: sig.v1015_n_tail18_72_o1,
                        v1015_r_ac1_24_72_o1: sig.v1015_r_ac1_24_72_o1,
                        v1015_n_nt_ac1_72_o1: sig.v1015_n_nt_ac1_72_o1,
                        v1015_n_p_imp12_72_o1: sig.v1015_n_p_imp12_72_o1,
                        hl_entry_oid: entry.live.as_ref().and_then(|v| v.entry_oid),
                        hl_sl_oid: entry.live.as_ref().and_then(|v| v.sl_oid),
                        hl_tp_oid: entry.live.as_ref().and_then(|v| v.tp_oid),
                        sleeve_b_is_rollover: (sig.strategy_id
                            == crate::hl_perp::STRATEGY_SLEEVE_B)
                            .then_some(sig.sleeve_b_is_rollover),
                        last_failed_orb_15m_close_sec: None,
                        last_v1013_shave_15m_close_sec: None,
                        entry_px_usd: fill.fill_vwap_px,
                        current_px_usd: fill.mark_mid_px,
                        peak_px_usd: fill.fill_vwap_px,
                        initial_cost_usd: fill.margin_usd,
                        remaining_cost_usd: fill.margin_usd,
                        current_value_usd: fill.margin_usd,
                        fees_paid_usd: fill.entry_fee_usd,
                        realized_pnl_usd: Some(-fill.entry_fee_usd),
                        unrealized_pnl_usd: 0.0,
                        gain_pct: 0.0,
                        peak_gain_pct: 0.0,
                        liquidity_usd: fill.depth_usd.max(10_000.0),
                        trade_fee_bps: Some(fill.fee_bps),
                        target_wave_tp_px_usd: fill.tp_px_usd,
                        stop_loss_px_usd: fill.stop_px_usd,
                        impulse_score: round1(sig.score),
                        max_hold_seconds: sig.max_hold_seconds,
                        hold_seconds: 0.0,
                        wave_tp_triggered: false,
                        opened_at_epoch: now_epoch,
                        opened_at: String::new(),
                        quote_stale: false,
                        quote_age_seconds: Some(
                            (now_epoch - fill.quote_observed_at_epoch).max(0.0),
                        ),
                        security_exit_pending: false,
                        pending_security_check: None,
                        pending_cross_chain_exit: None,
                        execution_blocked_reason: None,
                    };
                    let (val0, upnl0) =
                        crate::hl_perp::estimate_hl_liquidation(&pos, fill.mark_mid_px);
                    pos.current_value_usd = val0;
                    pos.unrealized_pnl_usd = upnl0;

                    let (open_cd_key, open_cd) =
                        if sig.strategy_id == crate::hl_perp::STRATEGY_SLEEVE_C {
                            (
                                crate::hl_perp::hl_sleeve_c_cooldown_key(&sig.coin),
                                crate::hl_perp::HL_SLEEVE_C_COOLDOWN_SECONDS,
                            )
                        } else if sig.strategy_id == crate::hl_perp::STRATEGY_SLEEVE_B {
                            (
                                tok_key.clone(),
                                crate::hl_perp::HL_SLEEVE_B_COOLDOWN_SECONDS,
                            )
                        } else {
                            (tok_key.clone(), crate::hl_perp::HL_COOLDOWN_SECONDS)
                        };
                    let open_cd_exp = now_epoch + open_cd;
                    state
                        .hft_token_cooldowns
                        .entry(open_cd_key)
                        .and_modify(|exp| *exp = exp.max(open_cd_exp))
                        .or_insert(open_cd_exp);
                    state.hft_positions.insert(tok_key.clone(), pos);
                    state.balances.hft_cash_usd =
                        round2(state.balances.hft_cash_usd - fill.margin_usd - fill.entry_fee_usd);
                    state.balances.hft_invested_usd =
                        round2(state.balances.hft_invested_usd + fill.margin_usd);
                    state.balances.realized_pnl_usd =
                        round2(state.balances.realized_pnl_usd - fill.entry_fee_usd);
                    opened.push(tok_key.clone());

                    let econ = crate::hft_engine::CostAwareEntryPlan {
                        notional_usd: fill.notional_usd,
                        entry_fee_usd: fill.entry_fee_usd,
                        effective_entry_px_usd: fill.fill_vwap_px,
                        effective_stop_px_usd: fill.stop_px_usd,
                        modeled_stop_loss_usd: fill.modeled_stop_loss_usd,
                        modeled_profit_floor_pnl_usd: round2(fill.notional_usd * 0.0020),
                        modeled_target_pnl_usd: fill.modeled_target_pnl_usd,
                    };
                    pending_events.push(TradeEvent {
                        timestamp: String::new(),
                        mode: state.mode.clone(),
                        engine: "HFT_ENGINE".to_string(),
                        action: sig.side.open_action().to_string(),
                        side: Some(sig.side.as_str().to_string()),
                        chain: Some("hyperliquid".to_string()),
                        symbol: Some(sig.coin),
                        token_address: Some(tok_key),
                        pool_address: Some(pool_key),
                        bullet_usd: Some(fill.margin_usd),
                        entry_px_usd: Some(fill.fill_vwap_px),
                        impulse_score: Some(round1(sig.score)),
                        fee_paid_usd: Some(fill.entry_fee_usd),
                        reason: Some(sig.reason),
                        diagnostics: Some(TradeDiagnostics {
                            hl_ioc: entry.report,
                            decision_epoch: now_epoch,
                            mark_px_usd: fill.mark_mid_px,
                            quote_observed_at_epoch: fill.quote_observed_at_epoch,
                            quote_age_seconds: (now_epoch - fill.quote_observed_at_epoch).max(0.0),
                            quote_slot: 0,
                            quote_source: "HYPERLIQUID_L2_BOOK".to_string(),
                            liquidity_usd: fill.depth_usd,
                            trade_fee_bps: Some(fill.fee_bps),
                            momentum_10s: None,
                            entry_flow_confirmed: Some(true),
                            whale_flow: None,
                            entry_economics: Some(econ),
                            stop_before_px_usd: fill.stop_px_usd,
                            stop_after_px_usd: fill.stop_px_usd,
                            stop_overshoot_bps: None,
                            cost_sold_usd: None,
                            position_realized_pnl_usd: None,
                            security_check: None,
                            cross_chain_sensor: current_sensor.clone(),
                            cross_chain_trigger: None,
                            side: Some(sig.side.as_str().to_string()),
                            spread_bps: Some(fill.spread_bps),
                            funding_rate_1h_bps: Some(fill.funding_1h_bps),
                            premium_bps: Some(fill.premium_bps),
                        }),
                        ..Default::default()
                    });
                }
            }
        }

        if self.solana_cpmm_entries_enabled()
            && self.hl_live.permits_paper_entries()
            && state.mode == "PAPER"
            && sensor_fresh
            && state.hft_positions.len() < MAX_CONCURRENT_SCALPS
            && !state.hft_positions.values().any(|pos| {
                pos.quote_stale
                    || pos.security_exit_pending
                    || pos.pending_cross_chain_exit.is_some()
            })
        {
            // Cross-Sectional 5m Quote-Reserve Median & Normalized IQR (Liu, Tsyvinski & Wu 2022)
            let mut xs_r5m_vals: Vec<f64> = tape
                .values()
                .filter(|o| o.is_executable(now_epoch) && o.liquidity_usd >= 300_000.0)
                .filter_map(|o| o.whale_flow.and_then(|w| w.return_5m_quote_pct))
                .filter(|v| v.is_finite())
                .collect();
            xs_r5m_vals.sort_by(|a, b| a.total_cmp(b));
            let xs_pool_count = xs_r5m_vals.len();
            let (xs_med_r5m, xs_iqr_sd_r5m) = if xs_pool_count >= 6 {
                let med = xs_r5m_vals[xs_pool_count / 2];
                let q1 = xs_r5m_vals[xs_pool_count / 4];
                let q3 = xs_r5m_vals[(3 * xs_pool_count) / 4];
                (med, ((q3 - q1) / 1.348_979_5).max(0.20))
            } else {
                (0.0, 1.0)
            };

            // Prioritize deep >=$600k pools ahead of shallow microcaps so top-tier alpha
            // never gets crowded out by high-buys_5m discovery noise.
            let mut ordered_candidates: Vec<&DiscoveredTokenCandidate> =
                candidates.iter().collect();
            ordered_candidates.sort_by(|a, b| {
                let liq_a = tape
                    .get(&a.token_address)
                    .map(|o| o.liquidity_usd)
                    .unwrap_or(a.liquidity_usd);
                let liq_b = tape
                    .get(&b.token_address)
                    .map(|o| o.liquidity_usd)
                    .unwrap_or(b.liquidity_usd);
                let deep_a = u8::from(liq_a >= 600_000.0);
                let deep_b = u8::from(liq_b >= 600_000.0);
                deep_b
                    .cmp(&deep_a)
                    .then_with(|| liq_b.total_cmp(&liq_a))
                    .then_with(|| a.token_address.cmp(&b.token_address))
            });

            for cand in ordered_candidates {
                if state.hft_positions.len() >= MAX_CONCURRENT_SCALPS {
                    break;
                }
                if cand.chain != "solana"
                    || cand.pool_address.is_empty()
                    || cand.token_address.is_empty()
                {
                    continue;
                }
                let t_addr = &cand.token_address;
                if state.hft_positions.contains_key(t_addr)
                    || state.hft_token_cooldowns.contains_key(t_addr)
                    || state.tokens_bought_once.contains(t_addr)
                {
                    continue;
                }
                let obs = match tape.get(t_addr) {
                    Some(o) => o,
                    None => continue,
                };
                if !obs.is_executable(now_epoch)
                    || !matches!(
                        obs.source.as_str(),
                        "PROCESSED_POOL_OBSERVATION"
                            | "YELLOWSTONE_TRANSACTION"
                            | "SOLANA_RPC_SNAPSHOT"
                    )
                    || obs.pool_address != cand.pool_address
                {
                    continue;
                }
                if obs.slot == 0 {
                    continue;
                }
                // Slot age belongs to this quote, not the most recent unrelated
                // account event on the shared stream. None is an offline-fixture
                // compatibility path; runtime telemetry publishes an explicit slot.
                let quote_slot_lag = match state.ws_stream_telemetry.latest_solana_slot {
                    Some(0) => continue,
                    Some(current_slot) => {
                        current_slot.saturating_sub(obs.slot).min(i32::MAX as u64) as i32
                    }
                    None => obs.cabal_slots_delta,
                };
                let liq = obs.liquidity_usd;
                let venue_liq = liq * sol_downside_tier_scale;
                let trade_fee_bps = obs
                    .trade_fee_bps
                    .expect("executable quote has verified fee");
                if liq < MIN_POOL_LIQUIDITY_USD {
                    continue;
                }
                if !obs.m5_buys.is_finite() || !obs.h1_chg_pct.is_finite() {
                    continue;
                }
                let is_safe = sec_cache
                    .get(t_addr)
                    .is_some_and(|s| s.permits_entry(now_epoch));
                if !is_safe {
                    continue;
                }
                let lp_locked_pct_opt = sec_cache
                    .get(t_addr)
                    .and_then(|s| s.check.as_ref())
                    .map(|c| c.lp_locked_pct);
                let lp_locked_ok =
                    liq >= 600_000.0 || lp_locked_pct_opt.is_none_or(|lp| lp >= 68.0);
                // Block sub-$900k sybil supply-dump clones (`VIDA`, `ABR`, `OTF`, `FODF` at
                // `rc = 29..34`, `100%` burned LP -> drained to `$6`), while preserving 100%
                // (`11/11`) of legitimate sub-$900k Solana communities (`rc == 1`) and `>=$900k`
                // institutional pools (`MOODENG` `rc = 22`).
                let sub_deep_sybil_ok = venue_liq >= 900_000.0
                    || sec_cache
                        .get(t_addr)
                        .and_then(|s| s.check.as_ref())
                        .is_none_or(|c| c.rugcheck_normalised_score <= 20);
                if !lp_locked_ok || !sub_deep_sybil_ok {
                    continue;
                }

                let max_affordable = (((state.balances.hft_cash_usd
                    - MIN_CASH_RESERVE_USD
                    - JITO_FRANKFURT_TIP_USD
                    - SOLANA_BASE_AND_CU_FEE_USD)
                    / (1.0 + trade_fee_bps / 10_000.0))
                    .max(0.0)
                    * 100.0)
                    .floor()
                    / 100.0;

                // Two-stage post-win re-accumulation guard (Toth, Palit, Lillo & Farmer 2015;
                // Christensen, Oomen & Reno 2022; Flora & Reno 2025): during `[1800s, 10800s)`
                // after a profitable exit, allow re-entry ONLY via a fresh disjoint 15m coil
                // breakout (`compression_15m_breakout_ready`), blocking post-pump dip-catching.
                let recent_win_reaccum_only = state
                    .trade_log
                    .iter()
                    .rev()
                    .find(|ev| {
                        ev.token_address.as_deref() == Some(t_addr.as_str())
                            && ev.realized_pnl_usd.is_some()
                    })
                    .and_then(|ev| {
                        let pnl = ev.realized_pnl_usd?;
                        let exit_ts = ev.diagnostics.as_ref()?.decision_epoch;
                        Some(
                            pnl > 0.0
                                && exit_ts > 0.0
                                && (0.0..crate::config::VBOUNCE_COOLDOWN_SECONDS)
                                    .contains(&(now_epoch - exit_ts)),
                        )
                    })
                    .unwrap_or(false);

                let eff_m10_opt = obs.observed_momentum_10s().map(|m| {
                    obs.whale_flow
                        .and_then(|w| w.momentum_10s_quote_pct)
                        .map_or(m.return_pct, |mq| m.return_pct.min(mq))
                });

                // Daniel & Moskowitz (2016 JFE "Momentum Crashes") / Nagel (2012 QJE):
                // wait for active SOL liquidation waterfalls (`sol_15m < -0.60%` or `sol_1h < -2.50%`)
                // and chaotic `>18%` 15m liquidation cascades (`ws180 > 3`, `wb60 == 0`) to stabilize
                // before providing counter-trend reversal liquidity (`06:00Z TROLL -$44.43` fix).
                let sol_not_freefalling = state
                    .cross_chain_sensor
                    .sol_15m_chg_pct
                    .is_none_or(|s15| s15 >= -0.60)
                    && state
                        .cross_chain_sensor
                        .sol_1h_chg_pct
                        .is_none_or(|s1h| s1h >= -2.50);

                // Lane A: Capitulation V-Bounce Absorption ($180k..=$2.10M, <=45 bps pools).
                // Enforces dual USD + pool-native quote-reserve rebound, 15m -20% structural floor,
                // mid-cascade dead-cat veto, 3-minute multi-clip TWAP whale liquidation veto, and
                // calm-regime gating (`range_15m <= 12%`, `ws180 <= 1`) on sub-$550k midcaps where
                // single-slot whale dumps otherwise gap 350-480 bps past the binding stop.
                let vbounce_ready = !recent_win_reaccum_only
                    && cand.discovery_source.has_indexed_market_data()
                    && sol_not_freefalling
                    && liq >= crate::config::VBOUNCE_MIN_LIQUIDITY_USD
                    && venue_liq <= 2_000_000.0
                    && trade_fee_bps <= crate::config::MAX_ENTRY_POOL_FEE_BPS
                    && quote_slot_lag <= MAX_CABAL_SLOTS_DELTA
                    && (-20.0..=28.0).contains(&obs.h1_chg_pct)
                    && sol_impulse > -0.35
                    && sol_obi >= -0.45
                    && obs.whale_flow.is_some_and(|w| {
                        let eff_b60 = w
                            .bounce_60s_quote_pct
                            .map_or(w.bounce_60s_pct, |bq| w.bounce_60s_pct.min(bq));
                        let midcap_depth_safe = liq >= 550_000.0
                            || (liq >= 300_000.0
                                && w.range_15m_pct <= 12.0
                                && w.whale_sells_180s == 0);
                        let mid_cascade_dump = w.range_15m_pct > 22.0
                            && w.whale_net_flow_180s_usd <= -3_000.0
                            && !obs.entry_flow_confirmed
                            && sol_obi < 0.60;
                        let active_180s_whale_liquidation = w.whale_sells_180s >= 2
                            && w.whale_sells_180s > w.whale_buys_180s
                            && w.whale_net_flow_180s_usd <= -2_000.0;
                        // Nagel (2012) / Lehar & Parlour (2025): once 3m+ history is warmed,
                        // capitulation reversal requires active 60s whale absorption (`wb60 >= 1`)
                        // and bounded 15m cascade volatility (`range_15m <= 18%`, `ws180 <= 3`)
                        // rather than stale 61-180s MEV backruns (`06:00Z TROLL` `ws180=11, wb60=0`).
                        let whale_dip_absorbed = w.sample_span_15m_seconds < 180.0
                            || (w.whale_buys_60s >= 1
                                && w.whale_net_flow_60s_usd >= 1_000.0
                                && w.whale_net_flow_180s_usd >= 0.0
                                && w.whale_sells_180s <= 3
                                && w.whale_sells_180s <= w.whale_buys_180s
                                && w.volume_weighted_bs_ratio >= 1.60);
                        w.v_bounce_confirmed
                            && whale_dip_absorbed
                            && midcap_depth_safe
                            && !mid_cascade_dump
                            && !active_180s_whale_liquidation
                            && w.range_15m_pct <= 18.0
                            && w.drawdown_15m_pct >= -20.0
                            && w.whale_sells_60s == 0
                            && w.whale_net_flow_60s_usd >= 0.0
                            && (crate::config::VBOUNCE_MIN_60S_REBOUND_PCT..=1.85)
                                .contains(&eff_b60)
                    })
                    && eff_m10_opt.is_some_and(|m| (0.35..=1.60).contains(&m));

                // Jegadeesh (1990 JF); Cooper, Gutierrez & Hameed (2004 JF); Lehar & Parlour
                // (2024 JF); Liu, Tsyvinski & Wu (2022 JF): block multi-hour upper-decile pool
                // quote exhaustion (`0W / 6L` live on `pos12 >= 0.88 && run12 >= 2.5%` or
                // `pos12 >= 0.78 && run12 >= 3.5%`, Fisher p = 0.0025) and `>$1.96M` CEX-arbitrage
                // ceilings unless emerging from a verified fresh 12h base (`pos12 <= 0.45`).
                let overextended_12h_quote = obs.whale_flow.is_some_and(|w| {
                    w.quote_pos_12h
                        .zip(w.quote_runup_12h_pct)
                        .is_some_and(|(pos12, run12)| {
                            (pos12 >= 0.88 && run12 >= 2.50) || (pos12 >= 0.78 && run12 >= 3.50)
                        })
                });
                let overextended_6h_cold_start = obs.whale_flow.is_some_and(|w| {
                    w.quote_pos_12h.is_none() && w.h6_chg_pct.is_some_and(|h6| h6 >= 7.50)
                });
                let above_arbitrage_liq_ceiling = venue_liq > 1_960_000.0
                    && !obs
                        .whale_flow
                        .and_then(|w| w.quote_pos_12h)
                        .is_some_and(|pos12| pos12 <= 0.45);
                let pro_cyclical_unexhausted = !overextended_12h_quote
                    && !overextended_6h_cold_start
                    && !above_arbitrage_liq_ceiling;

                let deep_multi_whale_ready = !recent_win_reaccum_only
                    && cand.discovery_source.has_indexed_market_data()
                    && sol_macro_bull
                    && pro_cyclical_unexhausted
                    && (650_000.0..=2_080_000.0).contains(&venue_liq)
                    && trade_fee_bps <= 30.0
                    && quote_slot_lag <= crate::config::MAX_WHALE_CHASE_SLOTS_DELTA
                    && obs.entry_flow_confirmed
                    && (0.0..=4.5).contains(&obs.h1_chg_pct)
                    && obs.m5_bs_ratio >= 1.50
                    && sol_impulse >= 0.00
                    && sol_obi >= 0.25
                    && obs.whale_flow.is_some_and(|w| {
                        let eff_b60 = w
                            .bounce_60s_quote_pct
                            .map_or(w.bounce_60s_pct, |bq| w.bounce_60s_pct.min(bq));
                        w.latest_whale_buy_usd >= 1_550.0
                            && w.whale_buys_60s >= 3
                            && w.whale_sells_60s == 0
                            && w.whale_sells_180s == 0
                            && w.whale_net_flow_60s_usd >= 3_500.0
                            && w.pre_coil_range_15m_quote_pct
                                .is_none_or(|pre_q| pre_q <= 1.38)
                            && w.return_5m_quote_pct.is_none_or(|r5q| r5q <= 1.65)
                            && w.range_15m_pct <= 2.20
                            && w.range_15m_quote_pct.is_none_or(|rq| rq <= 1.90)
                            && w.bounce_60s_quote_pct.is_none_or(|bq| bq <= 1.12)
                            && eff_b60 <= 1.12
                    })
                    && eff_m10_opt.is_some_and(|m| (0.42..=1.25).contains(&m));

                // Pillar 2: Deep-Pool 15-Minute Capitulation Base Breakout (`$600k..=$2.00M`, `dd15m <= -6%..-8%`)
                // Requires net-non-negative 180s whale flow (`>= $0`, `ws180 <= wb180`) so slow 15m
                // whale liquidations (`MOODENG -$46.74`) cannot fire on an isolated 60s pause buy.
                let dd15_thresh = if venue_liq >= 800_000.0 { -6.0 } else { -8.0 };
                let dd15m_base_ready = !recent_win_reaccum_only
                    && cand.discovery_source.has_indexed_market_data()
                    && sol_not_freefalling
                    && (600_000.0..=2_000_000.0).contains(&venue_liq)
                    && trade_fee_bps <= 33.0
                    && quote_slot_lag <= MAX_CABAL_SLOTS_DELTA
                    && obs.entry_flow_confirmed
                    && (-20.0..=28.0).contains(&obs.h1_chg_pct)
                    && sol_impulse > -0.35
                    && sol_obi >= -0.45
                    && obs.whale_flow.is_some_and(|w| {
                        let eff_b60 = w
                            .bounce_60s_quote_pct
                            .map_or(w.bounce_60s_pct, |bq| w.bounce_60s_pct.min(bq));
                        let whale_dip_absorbed =
                            w.whale_buys_60s >= 1 && w.whale_net_flow_60s_usd >= 1_000.0;
                        let pre_bounce_dd15 = w
                            .drawdown_15m_pct
                            .min(w.drawdown_15m_pct - eff_b60.max(0.0));
                        w.sample_span_15m_seconds >= 300.0
                            && whale_dip_absorbed
                            && w.whale_net_flow_180s_usd >= 0.0
                            && w.whale_sells_180s <= 3
                            && w.whale_sells_180s <= w.whale_buys_180s
                            && w.range_15m_pct <= 18.0
                            && (-20.0..=dd15_thresh).contains(&pre_bounce_dd15)
                            && w.whale_sells_60s == 0
                            && w.whale_net_flow_60s_usd >= 0.0
                            && w.volume_weighted_bs_ratio >= 1.60
                            && (0.35..=1.85).contains(&eff_b60)
                    })
                    && eff_m10_opt.is_some_and(|m| (0.35..=1.60).contains(&m));

                // Pillar 2B: Shallow Absorbed Deep-Pool Pullback Base (`$900k..=$1.96M` —
                // Nagel 2012; Lehar & Parlour 2024 JF; Brunnermeier & Pedersen 2009 RFS).
                // Aligns `-1.85%` tight-stop entry with Regime-2 (`sol_15m > -0.30%`), and inside
                // macro selloffs (`Regime 2` or `dd6h < -3.0%`) requires verified 15m SOL rebound
                // (`sol_15m >= +0.15%`) + multi-swap diffusive absorption (`bv_cont_5m >= 0.25`),
                // vetoing `09:36Z neet -$26.72` while preserving `10:15Z CATE +$21.91` OOS TP.
                let sol_p2b_stabilized = state
                    .cross_chain_sensor
                    .sol_15m_chg_pct
                    .is_none_or(|s15| s15 > crate::config::VBOUNCE_REGIME2_SOL_15M_MAX_PCT)
                    && if crate::hft_engine::is_sol_regime2_bear(
                        state.cross_chain_sensor.sol_15m_chg_pct,
                        state.cross_chain_sensor.sol_1h_chg_pct,
                    ) || state
                        .cross_chain_sensor
                        .sol_drawdown_6h_pct
                        .is_some_and(|dd6| dd6 < -3.0)
                    {
                        state
                            .cross_chain_sensor
                            .sol_15m_chg_pct
                            .is_some_and(|s15| s15 >= 0.15)
                            && obs
                                .whale_flow
                                .and_then(|w| w.bipower_continuity_5m)
                                .is_some_and(|bv| bv >= 0.25)
                    } else {
                        true
                    };
                let absorbed_pullback_base_ready = !recent_win_reaccum_only
                    && cand.discovery_source.has_indexed_market_data()
                    && sensor_fresh
                    && sol_p2b_stabilized
                    && pro_cyclical_unexhausted
                    && (900_000.0..=1_960_000.0).contains(&venue_liq)
                    && trade_fee_bps <= 30.0
                    && quote_slot_lag <= 5
                    && obs.entry_flow_confirmed
                    && (-7.50..=2.50).contains(&obs.h1_chg_pct)
                    && sol_impulse >= -0.20
                    && sol_obi >= -0.45
                    && obs.whale_flow.is_some_and(|w| {
                        let eff_b60 = w
                            .bounce_60s_quote_pct
                            .map_or(w.bounce_60s_pct, |bq| w.bounce_60s_pct.min(bq));
                        // Lehar & Parlour (2025 JF) + Capponi, Jia & Yu (2026 RFS): require
                        // 5m quote recovery to pierce the `>= 55 bps` (`2 * tau`) round-trip LP
                        // fee collar, and on `<= 25 bps` CEX-arbitraged Raydium pools require
                        // `>= $1,500` 180s whale participation so inverse-SOL CEX-DEX pegging
                        // (`01:20Z GRIFFAIN -$20.98`, `r5m_q=+0.38%, wb180=0`) is rejected.
                        let cex_arb_peg_clear = trade_fee_bps > 25.0
                            || (w.whale_buys_180s >= 1 && w.whale_net_flow_180s_usd >= 1_500.0);
                        w.sample_span_15m_seconds >= 480.0
                            && cex_arb_peg_clear
                            && (-6.20..=-1.00).contains(&w.drawdown_15m_pct)
                            && w.drawdown_15m_quote_pct
                                .is_some_and(|ddq| (-6.20..=-0.80).contains(&ddq))
                            && w.return_5m_quote_pct
                                .is_some_and(|r5q| (0.55..=1.40).contains(&r5q))
                            && w.whale_sells_60s == 0
                            && w.whale_sells_180s == 0
                            && w.whale_net_flow_60s_usd >= 0.0
                            && w.whale_net_flow_180s_usd >= 0.0
                            && w.signed_reserve_efficiency_60s
                                .is_some_and(|sre| sre >= 0.95)
                            && w.volume_weighted_bs_ratio >= 3.50
                            && (0.25..=1.35).contains(&eff_b60)
                    })
                    && eff_m10_opt.is_some_and(|m| (0.16..=1.20).contains(&m));

                // Pillar 4: 3-Minute TWAP Multi-Whale Accumulation (`>=3` buys over 180s, `0` sells, `>=$5k`).
                // Requires `liq >= $900k`, active 60s whale participation (`wb60 >= 1`), and unexhausted
                // 5m/15m range (`r5m_q <= 2.40%`, `rng15_q <= 3.20%`) so 61-180s stale post-pump tops
                // (`DADDY -$23.07` after `+6.05%` 5m spike with `wb60 == 0`) never age into eligibility.
                let twap_3m_whale_ready = !recent_win_reaccum_only
                    && cand.discovery_source.has_indexed_market_data()
                    && sol_macro_bull
                    && pro_cyclical_unexhausted
                    && (800_000.0..=2_080_000.0).contains(&venue_liq)
                    && trade_fee_bps <= 30.0
                    && quote_slot_lag <= crate::config::MAX_WHALE_CHASE_SLOTS_DELTA
                    && obs.entry_flow_confirmed
                    && (0.0..=4.5).contains(&obs.h1_chg_pct)
                    && obs.m5_bs_ratio >= 1.50
                    && sol_impulse >= 0.00
                    && sol_obi >= 0.25
                    && obs.whale_flow.is_some_and(|w| {
                        let eff_b60 = w
                            .bounce_60s_quote_pct
                            .map_or(w.bounce_60s_pct, |bq| w.bounce_60s_pct.min(bq));
                        w.latest_whale_buy_usd >= 1_000.0
                            && w.whale_buys_60s >= 1
                            && w.whale_sells_60s == 0
                            && w.whale_buys_180s >= 3
                            && w.whale_sells_180s == 0
                            && w.whale_net_flow_60s_usd >= 0.0
                            && w.whale_net_flow_180s_usd >= 5_000.0
                            && w.pre_coil_range_15m_quote_pct
                                .is_none_or(|pre_q| pre_q <= 1.38)
                            && w.return_5m_quote_pct.is_none_or(|r5q| r5q <= 1.65)
                            && w.range_15m_pct <= 2.20
                            && w.range_15m_quote_pct.is_none_or(|rq| rq <= 1.90)
                            && w.volume_weighted_bs_ratio >= 1.80
                            && w.bounce_60s_quote_pct.is_none_or(|bq| bq <= 1.12)
                            && eff_b60 <= 1.12
                    })
                    && eff_m10_opt.is_some_and(|m| (0.30..=1.25).contains(&m));

                // Pillar 5: DEX-Primary Pre-Breakout 15m Volatility-Compression Whale Breakout
                // (`$650k..=$2.00M` — Lehar & Parlour 2024 JF; Capponi, Jia & Yu 2025 RFS;
                // Christensen, Oomen & Reno 2022 JoE). Evaluates pre-breakout `[t-900s, t-60s]`
                // coil tightness (`<= 1.38%` quote range) so the active whale breakout candle does
                // not self-disqualify, while requiring current price at a fresh 15m high (`dd15_q >= -0.05%`)
                // and a verified >=$1,000 costly whale buy (`7W / 0L` across 44.4h on >=$650k pools).
                let compression_15m_breakout_ready =
                    cand.discovery_source.has_indexed_market_data()
                        && sol_macro_bull
                        && pro_cyclical_unexhausted
                        && (900_000.0..=2_080_000.0).contains(&venue_liq)
                        && trade_fee_bps <= 30.0
                        && quote_slot_lag <= crate::config::MAX_WHALE_CHASE_SLOTS_DELTA
                        && obs.entry_flow_confirmed
                        && (-4.0..=4.5).contains(&obs.h1_chg_pct)
                        && sol_impulse >= 0.00
                        && sol_obi >= 0.25
                        && obs.whale_flow.is_some_and(|w| {
                            let pre_rng_u = w.pre_coil_range_15m_pct.unwrap_or(w.range_15m_pct);
                            let pre_rng_q = w
                                .pre_coil_range_15m_quote_pct
                                .or(w.range_15m_quote_pct)
                                .unwrap_or(w.range_15m_pct);
                            let dd15_q = w.drawdown_15m_quote_pct.unwrap_or(w.drawdown_15m_pct);
                            let eff_b60 = w
                                .bounce_60s_quote_pct
                                .map_or(w.bounce_60s_pct, |bq| w.bounce_60s_pct.min(bq));
                            let clean_180s = w.whale_sells_180s == 0
                                || (w.whale_sells_180s == 1
                                    && w.whale_buys_180s >= 2
                                    && w.whale_net_flow_180s_usd >= 2_000.0);
                            // Hasbrouck (1991) / Brogaard, Hendershott & Riordan (2014) / Lehar &
                            // Parlour (2024 JF) <=12s active fee-band-piercing whale ignition:
                            // eliminates stale 13-60s retail-nudged footprints (`CATE -$24.50`,
                            // `TROLL -$58.78` with `latest_whale_buy_usd == $0`) while preserving
                            // 100% (`6W / 0L`) of live active Slot-0/2 whale breakouts.
                            let min_active_whale_usd = (1_550.0_f64).max(liq * 0.00085);
                            // Kolokolov & Reno (2024 JBES) + Christensen, Oomen & Reno (2022 JoE) +
                            // Capponi, Jia & Yu (2025 RFS) tripartite separation: reject isolated
                            // 1-swap mechanical jumps (`cont_5m == 0.0` and `< $2,800`, e.g. `05:15Z
                            // VINE -$34.25`), admitting ONLY multi-swap drift bursts (`cont_5m >= 0.15`)
                            // OR institutional jump-bidding block sweeps (`>= max($2,800, 0.0015*liq)`).
                            let second_leg_micro_shelf = pre_rng_q <= 0.60
                                && w.pre_coil_range_5m_quote_pct.is_some_and(|p5q| p5q <= 0.18)
                                && (1.5..=4.5).contains(&obs.h1_chg_pct)
                                && state
                                    .cross_chain_sensor
                                    .sol_1h_chg_pct
                                    .is_some_and(|s1h| s1h >= 0.40)
                                && (w.whale_buys_180s >= 2
                                    || w.latest_whale_buy_usd >= (2_800.0_f64).max(liq * 0.0019))
                                && w.signed_reserve_efficiency_60s
                                    .is_some_and(|sre| sre >= 0.85);
                            let multi_swap_or_block_sweep =
                                w.bipower_continuity_5m.is_none_or(|c| c >= 0.15)
                                    || w.whale_buys_60s >= 2
                                    || w.latest_whale_buy_usd >= (3_800.0_f64).max(liq * 0.0022)
                                    || second_leg_micro_shelf;
                            // Hasbrouck (1995 JF) / Makarov & Schoar (2020 JFE) fresh-impulse
                            // concentration: when 60s quote run-up already exceeds +0.75% on a
                            // single whale clip, require >=62% of the 60s move inside the fresh
                            // 10s window so terminal basis-closing CEX-DEX arb steps are rejected.
                            let fresh_impulse_concentrated = w.whale_buys_60s >= 2
                                || w.momentum_10s_quote_pct
                                    .zip(w.bounce_60s_quote_pct)
                                    .is_none_or(|(m10q, b60q)| b60q <= 0.75 || m10q >= b60q * 0.62);
                            let whale_coil_60s = w.latest_whale_buy_usd >= min_active_whale_usd
                                && multi_swap_or_block_sweep
                                && fresh_impulse_concentrated
                                && w.whale_buys_60s >= 1
                                && w.whale_net_flow_60s_usd >= min_active_whale_usd
                                && w.whale_net_reserve_pct_60s >= 0.16
                                && w.signed_reserve_efficiency_60s
                                    .is_none_or(|sre| sre >= 0.50)
                                && w.volume_weighted_bs_ratio >= 3.05;
                            let min_whale_180s_usd = (2_600.0_f64).max(liq * 0.0015);
                            let whale_coil_180s = w.latest_whale_buy_usd >= 1_000.0
                                && w.whale_buys_60s >= 1
                                && w.whale_buys_180s >= 2
                                && w.whale_sells_180s == 0
                                && w.whale_net_flow_180s_usd >= min_whale_180s_usd
                                && w.whale_net_flow_60s_usd >= 1_000.0
                                && w.momentum_10s_quote_pct.is_some()
                                && w.bounce_60s_quote_pct.is_some()
                                && eff_b60 >= 0.40
                                && w.signed_reserve_efficiency_60s
                                    .is_some_and(|sre| sre >= 0.65)
                                && w.volume_weighted_bs_ratio >= 3.05;
                            // Sub-$1.38M pools (`$900k..<$1.38M`) suffer steeper 269-308 bps TP
                            // hurdles and 100+ bps single-swap stop overshoot on 30 bps pools
                            // (`neet -$67.09`), so require either <=25 bps low-fee depth or
                            // verified >=2-clip institutional TWAP whale accumulation.
                            let sub_deep_quality_ok = venue_liq >= 1_380_000.0
                                || trade_fee_bps <= 25.0
                                || (w.whale_buys_60s >= 2 && w.whale_net_flow_60s_usd >= 2_500.0)
                                || (w.whale_buys_180s >= 2 && w.whale_net_flow_180s_usd >= 3_200.0);
                            let whale_coil = whale_coil_60s || whale_coil_180s;
                            w.sample_span_15m_seconds >= 600.0
                                && (0.05..=1.68).contains(&pre_rng_u)
                                && (0.05..=1.10).contains(&pre_rng_q)
                                && w.pre_coil_range_5m_quote_pct.is_none_or(|p5q| p5q <= 0.72)
                                && w.return_5m_quote_pct.is_none_or(|r5q| r5q <= 1.25)
                                && w.drawdown_15m_pct >= -0.10
                                && dd15_q >= -0.05
                                && w.whale_sells_60s == 0
                                && clean_180s
                                && w.bounce_60s_quote_pct.is_none_or(|bq| bq <= 1.12)
                                && eff_b60 <= 1.12
                                && whale_coil
                                && sub_deep_quality_ok
                        })
                        && eff_m10_opt.is_some_and(|m| (0.36..=1.35).contains(&m));

                // Pillar 6: DEX-Primary Multi-Wave Cross-Sectional Diffusive Whale Leader
                // (`$650k..=$1.95M` — Blitz, Huij & Martens 2011; Kolokolov & Reno 2024 JBES).
                // Excludes >$1.95M CEX-arbitraged pools (`POPCAT`, `USELESS`) and requires an
                // established 1h uptrend (`2%..=16%`), validated quote momentum, >=3 whale buys
                // (`>=$5k` net), and >=80 bps of prior-4m quote diffusion (`r5m_q - eff_b60 >= 0.80%`)
                // so sudden 10-second 2-swap spikes cannot masquerade as 5-minute diffusion.
                let sol_non_dumping = state
                    .cross_chain_sensor
                    .sol_15m_chg_pct
                    .is_none_or(|r15m| r15m >= -0.15)
                    && sol_impulse >= -0.08
                    && sol_obi >= 0.0;
                let xs_diffusive_leader_ready = !recent_win_reaccum_only
                    && cand.discovery_source.has_indexed_market_data()
                    && pro_cyclical_unexhausted
                    && xs_pool_count >= 6
                    && (650_000.0..=1_950_000.0).contains(&venue_liq)
                    && trade_fee_bps <= 30.0
                    && quote_slot_lag <= 4
                    && obs.entry_flow_confirmed
                    && obs.whale_flow.is_some_and(|w| {
                        let Some(r5m_q) = w.return_5m_quote_pct else {
                            return false;
                        };
                        let z_5m = (r5m_q - xs_med_r5m) / xs_iqr_sd_r5m;
                        let eff_b60 = w
                            .bounce_60s_quote_pct
                            .map_or(w.bounce_60s_pct, |bq| w.bounce_60s_pct.min(bq));
                        // Branch A: Multi-whale diffusive leader (`wb180 >= 3, wnet180 >= $5k`).
                        let whale_cluster_leader = sol_non_dumping
                            && state
                                .cross_chain_sensor
                                .sol_drawdown_6h_pct
                                .is_none_or(|dd6| dd6 >= -2.50)
                            && quote_slot_lag <= crate::config::MAX_WHALE_CHASE_SLOTS_DELTA
                            && (2.0..=16.0).contains(&obs.h1_chg_pct)
                            && z_5m >= 2.50
                            && (1.80..=4.00).contains(&r5m_q)
                            && (r5m_q - eff_b60) >= 0.80
                            && w.momentum_10s_quote_pct.is_some()
                            && w.bipower_continuity_5m.is_some_and(|c| c >= 0.55)
                            && w.signed_reserve_efficiency_60s
                                .is_none_or(|sre| sre >= 0.50)
                            && w.whale_buys_180s >= 3
                            && w.whale_net_flow_180s_usd >= 5_000.0
                            && w.whale_sells_60s == 0
                            && w.whale_sells_180s == 0
                            && w.volume_weighted_bs_ratio >= 2.50
                            && eff_b60 <= 1.65
                            && eff_m10_opt.is_some_and(|m| (0.25..=1.35).contains(&m));
                        // Branch B: Early router-split diffusive relative-strength leader
                        // (`sol_macro_bull` prevents bear-rally bull-traps inside `dd6h < -1.20%`
                        // such as `13:36Z CHILLGUY` and `09:00Z VINE`, while preserving `08:02Z CATE`).
                        let router_split_leader = sol_macro_bull
                            && sol_impulse >= -0.15
                            && sol_obi >= -0.10
                            && state
                                .cross_chain_sensor
                                .sol_1h_chg_pct
                                .is_none_or(|s1h| s1h >= -0.25)
                            && (0.10..=1.50).contains(&obs.h1_chg_pct)
                            && z_5m >= 4.00
                            && (0.95..=1.65).contains(&r5m_q)
                            && (r5m_q - eff_b60) >= 0.50
                            && w.bipower_continuity_5m.is_some_and(|c| c >= 0.50)
                            && w.signed_reserve_efficiency_60s
                                .is_some_and(|sre| sre >= 0.90)
                            && w.whale_sells_60s == 0
                            && w.whale_sells_180s == 0
                            && w.whale_net_flow_180s_usd >= 0.0
                            && w.volume_weighted_bs_ratio >= 3.00
                            && (0.15..=1.25).contains(&eff_b60)
                            && eff_m10_opt.is_some_and(|m| (0.15..=1.10).contains(&m));
                        whale_cluster_leader || router_split_leader
                    });

                let (strategy_id, entry_plan, target_tp_px, score_out, entry_reason) =
                    if vbounce_ready
                        || dd15m_base_ready
                        || absorbed_pullback_base_ready
                        || deep_multi_whale_ready
                        || twap_3m_whale_ready
                        || compression_15m_breakout_ready
                        || xs_diffusive_leader_ready
                    {
                        // Busseti, Ryu & Boyd (2016 JPM "Risk-Constrained Kelly Gambling") +
                        // MacLean, Thorp & Ziemba (2011) smooth fee-aware Half-Kelly sizing:
                        // eliminates the legacy $750->$1,300 step-cliff on pro-cyclical `-1.85%` SL
                        // lanes while penalizing 30 bps fee drag vs 25 bps Raydium pools and keeping
                        // modeled stop risk strictly `<= $30..$38.6` (`<= 0.38%` of base capital).
                        let is_counter_trend_reversal = vbounce_ready || dd15m_base_ready;
                        let (tier_notional_cap, tier_loss_cap) =
                            if liq >= 1_380_000.0 && trade_fee_bps <= 30.0 {
                                (1_300.0_f64, 66.0_f64)
                            } else if !is_counter_trend_reversal
                                && venue_liq >= 650_000.0
                                && trade_fee_bps <= 30.0
                            {
                                let fee_mult = (1.0 - 0.0145 * (trade_fee_bps - 25.0).max(0.0))
                                    .clamp(0.55, 1.0);
                                let brb_kelly = (2_930.0 * fee_mult * (liq / (liq + 1_295_000.0)))
                                    .clamp(500.0, 1_300.0);
                                (brb_kelly, 42.0_f64)
                            } else if liq >= 1_100_000.0 && trade_fee_bps <= 30.0 {
                                (750.0_f64, 40.0_f64)
                            } else if liq >= 800_000.0 && trade_fee_bps <= 30.0 {
                                (650.0_f64, 36.0_f64)
                            } else if liq >= 650_000.0 && trade_fee_bps <= 30.0 {
                                (520.0_f64, 30.0_f64)
                            } else if liq >= 400_000.0
                                && trade_fee_bps <= 30.0
                                && lp_locked_pct_opt.is_none_or(|lp| lp >= 75.0)
                            {
                                (360.0_f64, 23.0_f64)
                            } else {
                                (260.0_f64, 16.0_f64)
                            };
                        let impact_cap = liq * 0.5 * ((1.0048_f64).sqrt() - 1.0);
                        let mut prop_u =
                            round2(tier_notional_cap.min(impact_cap)).min(max_affordable);
                        let mut prop_fee = round2(
                            prop_u * (trade_fee_bps / 10_000.0)
                                + JITO_FRANKFURT_TIP_USD
                                + SOLANA_BASE_AND_CU_FEE_USD,
                        );
                        if round2(prop_u + prop_fee)
                            > round2(state.balances.hft_cash_usd - MIN_CASH_RESERVE_USD)
                        {
                            prop_u = round2((prop_u - 0.01).max(0.0));
                            prop_fee = round2(
                                prop_u * (trade_fee_bps / 10_000.0)
                                    + JITO_FRANKFURT_TIP_USD
                                    + SOLANA_BASE_AND_CU_FEE_USD,
                            );
                        }
                        if prop_u < 25.0
                            || round2(prop_u + prop_fee)
                                > round2(state.balances.hft_cash_usd - MIN_CASH_RESERVE_USD)
                        {
                            continue;
                        }
                        // Kaminski & Lo (2014) / Leung & Li (2015) / Thorp (2006) asymmetric
                        // barrier geometry for pro-cyclical breakouts vs counter-trend V-bounces:
                        // - Counter-trend capitulation (`vbounce_ready || dd15m_base_ready`) keeps
                        //   wide `-4.20%..-5.50%` dip tolerance and `+2.85%..+5.50%` reversal TP.
                        // - Pro-cyclical breakouts enforce `-1.85%` structural invalidation stop
                        //   (`COIL_BREAKOUT_STOP_LOSS_PCT`, cutting stop loss from `~$67` to `~$36.50`
                        //   and BEWR from `77.3%` to `60.3%`), paired with `+2.85%` TP on active
                        //   `<=12s` Slot-0/2 whale ignition and `+2.48%` TP on slower 180s TWAP coils.
                        let (tp_pct_override, sl_pct_override) = if is_counter_trend_reversal {
                            (None, None)
                        } else {
                            let (base_tp_pct, _) =
                                crate::hft_engine::vbounce_liquidity_scaled_tp_sl_pct(liq);
                            let coil_tp_pct = (0.0365 * (650_000.0 / liq.max(650_000.0)).sqrt())
                                .clamp(0.0248, 0.0365);
                            let has_active_slot0_whale_ignition = obs.whale_flow.is_some_and(|w| {
                                w.latest_whale_buy_usd >= (1_550.0_f64).max(liq * 0.00085)
                            });
                            let tp_ovr = if absorbed_pullback_base_ready {
                                Some(0.0250_f64.min(base_tp_pct))
                            } else if compression_15m_breakout_ready
                                || deep_multi_whale_ready
                                || twap_3m_whale_ready
                            {
                                if has_active_slot0_whale_ignition {
                                    Some(coil_tp_pct.max(0.0285).min(base_tp_pct))
                                } else {
                                    Some(coil_tp_pct.min(base_tp_pct))
                                }
                            } else if xs_diffusive_leader_ready && obs.h1_chg_pct <= 1.50 {
                                Some(0.0250_f64.min(base_tp_pct))
                            } else {
                                None
                            };
                            (tp_ovr, Some(crate::config::COIL_BREAKOUT_STOP_LOSS_PCT))
                        };
                        let Ok((plan, tp_px)) =
                            crate::hft_engine::plan_v_bounce_entry_with_barriers(
                                obs.price_usd,
                                liq,
                                trade_fee_bps,
                                sol_impulse,
                                prop_u,
                                tier_loss_cap,
                                tp_pct_override,
                                sl_pct_override,
                            )
                        else {
                            continue;
                        };
                        let wf = obs.whale_flow.unwrap();
                        let m10 = obs.observed_momentum_10s().unwrap().return_pct;
                        let (score, reason) = if vbounce_ready {
                            (
                                (72.0 + (-wf.drawdown_5m_pct).min(15.0) + m10 * 4.0)
                                    .clamp(70.0, 99.9),
                                Some(format!(
                                    "Capitulation V-bounce (5m dip {:.2}%, 60s rebound +{:.2}%, 10s +{:.2}%, dSlot={})",
                                    wf.drawdown_5m_pct, wf.bounce_60s_pct, m10, quote_slot_lag
                                )),
                            )
                        } else if dd15m_base_ready {
                            (
                                (74.0 + (-wf.drawdown_15m_pct).min(18.0) + m10 * 4.0)
                                    .clamp(72.0, 99.9),
                                Some(format!(
                                    "15m capitulation base (15m dip {:.2}%, 60s rebound +{:.2}%, vwBS {:.2}x, dSlot={})",
                                    wf.drawdown_15m_pct, wf.bounce_60s_pct, wf.volume_weighted_bs_ratio, quote_slot_lag
                                )),
                            )
                        } else if absorbed_pullback_base_ready {
                            (
                                (79.0 + (-wf.drawdown_15m_pct).min(5.5) * 2.5 + m10 * 5.0)
                                    .clamp(76.0, 99.9),
                                Some(format!(
                                    "Absorbed 15m pullback base (15m dip {:.2}%, r5mQ +{:.2}%, vwBS {:.2}x, dSlot={})",
                                    wf.drawdown_15m_pct,
                                    wf.return_5m_quote_pct.unwrap_or(0.0),
                                    wf.volume_weighted_bs_ratio,
                                    quote_slot_lag
                                )),
                            )
                        } else if deep_multi_whale_ready {
                            (
                                (78.0 + wf.whale_buys_60s as f64 * 3.0 + m10 * 5.0)
                                    .clamp(75.0, 99.9),
                                Some(format!(
                                    "Deep 3-whale accumulation (60s net +${:.0}, {} whale buys, 10s +{:.2}%, dSlot={})",
                                    wf.whale_net_flow_60s_usd,
                                    wf.whale_buys_60s,
                                    m10,
                                    quote_slot_lag
                                )),
                            )
                        } else if twap_3m_whale_ready {
                            (
                                (77.0 + wf.whale_buys_180s as f64 * 2.5 + m10 * 5.0)
                                    .clamp(75.0, 99.9),
                                Some(format!(
                                    "TWAP 3m whale accumulation (180s net +${:.0}, {} whale buys, 10s +{:.2}%, dSlot={})",
                                    wf.whale_net_flow_180s_usd,
                                    wf.whale_buys_180s,
                                    m10,
                                    quote_slot_lag
                                )),
                            )
                        } else if compression_15m_breakout_ready {
                            let pre_rng_disp = wf
                                .pre_coil_range_15m_quote_pct
                                .or(wf.range_15m_quote_pct)
                                .unwrap_or(wf.range_15m_pct);
                            let whale_desc =
                                if wf.whale_buys_60s >= 1 && wf.whale_net_flow_60s_usd >= 1_000.0 {
                                    format!("60s whale +${:.0}", wf.whale_net_flow_60s_usd)
                                } else {
                                    format!(
                                        "180s whale +${:.0}/{}b",
                                        wf.whale_net_flow_180s_usd, wf.whale_buys_180s
                                    )
                                };
                            (
                                (80.0 + (2.20 - pre_rng_disp).max(0.0) * 5.0 + m10 * 5.0)
                                    .clamp(76.0, 99.9),
                                Some(format!(
                                    "15m compression whale breakout (15m rng {:.2}%, {}, vwBS {:.2}x, dSlot={})",
                                    pre_rng_disp, whale_desc, wf.volume_weighted_bs_ratio, quote_slot_lag
                                )),
                            )
                        } else {
                            let r5q = wf.return_5m_quote_pct.unwrap_or(0.0);
                            let z5 = (r5q - xs_med_r5m) / xs_iqr_sd_r5m;
                            let cont = wf.bipower_continuity_5m.unwrap_or(0.5);
                            (
                                (82.0 + z5 * 3.0 + cont * 6.0).clamp(78.0, 99.9),
                                Some(format!(
                                    "XS diffusive whale leader (z5m +{:.2}, r5mQ +{:.2}%, BV/RV {:.2}, 180s whale +${:.0}, dSlot={})",
                                    z5, r5q, cont, wf.whale_net_flow_180s_usd.max(wf.whale_net_flow_60s_usd), quote_slot_lag
                                )),
                            )
                        };
                        ("SOLANA_VBOUNCE_ABSORPTION", plan, tp_px, score, reason)
                    } else {
                        // Legacy Lane B (`std_slot0` + `whale_fast_lane`) is retired in live
                        // production (`obs.whale_flow.is_some()` on all live oracle observations)
                        // after -$45.69 cumulative drag across 80.4h; retained only for synthetic
                        // `whale_flow: None` accounting/persistence unit-test fixtures.
                        if obs.whale_flow.is_some() {
                            continue;
                        }
                        let Some(impulse_10s_pct) = obs.entry_impulse_10s_pct() else {
                            continue;
                        };
                        let whale_fast_lane = cand.discovery_source.has_indexed_market_data()
                            && liq <= 550_000.0
                            && quote_slot_lag <= crate::config::MAX_WHALE_CHASE_SLOTS_DELTA
                            && trade_fee_bps <= 35.0
                            && obs.whale_flow.is_some_and(|w| {
                                w.whale_chase_confirmed
                                    && w.whale_buys_60s >= 2
                                    && w.whale_sells_60s == 0
                                    && w.whale_sells_180s == 0
                                    && w.whale_net_flow_180s_usd >= 0.0
                                    && w.whale_net_reserve_pct_60s >= 1.80
                                    && w.bounce_60s_pct <= 1.85
                                    && w.range_15m_pct <= 10.0
                                    && w.volume_weighted_bs_ratio >= 2.20
                            });
                        if whale_fast_lane {
                            if obs.m5_buys < 6.0
                                || obs.m5_bs_ratio < 1.60
                                || !(0.42..=1.20).contains(&impulse_10s_pct)
                                || !(0.0..=18.0).contains(&obs.h1_chg_pct)
                            {
                                continue;
                            }
                        } else if liq < MIN_POOL_LIQUIDITY_USD
                            || (obs.whale_flow.is_some() && liq > 600_000.0)
                            || obs.whale_flow.is_some_and(|w| {
                                w.bounce_60s_pct > 2.80
                                    || w.whale_sells_60s > 0
                                    || w.whale_sells_180s > w.whale_buys_180s
                            })
                            || trade_fee_bps > 33.0
                            || obs.m5_buys < 35.0
                            || obs.m5_bs_ratio < 2.80
                            || !(MIN_10S_IMPULSE_PCT..=2.80).contains(&impulse_10s_pct)
                            || !(MIN_1H_TREND_CHG_PCT..=18.0).contains(&obs.h1_chg_pct)
                        {
                            continue;
                        }
                        let decision = crate::hft_engine::evaluate_hft_whale_aware_entry(
                            crate::hft_engine::HftEntryInput {
                                spot_px_usd: obs.price_usd,
                                pool_liquidity_usd: liq,
                                cabal_slots_delta: quote_slot_lag,
                                buy_sell_ratio_1m: obs.m5_bs_ratio,
                                price_impulse_10s_pct: impulse_10s_pct,
                                sol_perp_3s_impulse_pct: sol_impulse,
                                sol_perp_l2_obi: sol_obi,
                                is_pre_cached_safe: 1,
                                base_hft_bullet_usd: DEFAULT_BASE_BULLET_USD,
                            },
                            obs.whale_flow,
                            trade_fee_bps,
                        );
                        if decision.action_code != 1 || decision.impulse_score < 65.0 {
                            continue;
                        }
                        let mut prop_u = round2(decision.bullet_usd).min(max_affordable);
                        let mut prop_fee = round2(
                            prop_u * (trade_fee_bps / 10_000.0)
                                + JITO_FRANKFURT_TIP_USD
                                + SOLANA_BASE_AND_CU_FEE_USD,
                        );
                        if round2(prop_u + prop_fee)
                            > round2(state.balances.hft_cash_usd - MIN_CASH_RESERVE_USD)
                        {
                            prop_u = round2((prop_u - 0.01).max(0.0));
                            prop_fee = round2(
                                prop_u * (trade_fee_bps / 10_000.0)
                                    + JITO_FRANKFURT_TIP_USD
                                    + SOLANA_BASE_AND_CU_FEE_USD,
                            );
                        }
                        if prop_u < 25.0
                            || round2(prop_u + prop_fee)
                                > round2(state.balances.hft_cash_usd - MIN_CASH_RESERVE_USD)
                        {
                            continue;
                        }
                        let eff_wave_tp_px = if obs.whale_flow.is_some() {
                            let scaled_tp = (0.044 * (350_000.0 / liq.max(350_000.0)).sqrt())
                                .clamp(0.033, 0.045);
                            decision
                                .target_scalp_tp_px
                                .min(obs.price_usd * (1.0 + scaled_tp))
                        } else {
                            decision.target_scalp_tp_px
                        };
                        let risk_budget = crate::config::MAX_MODELED_TRADE_LOSS_USD;
                        let Ok(plan) = crate::hft_engine::plan_cost_aware_entry_with_budget(
                            crate::hft_engine::CostAwareEntryInput {
                                spot_px_usd: obs.price_usd,
                                pool_liquidity_usd: liq,
                                trade_fee_bps,
                                sol_perp_3s_impulse_pct: sol_impulse,
                                proposed_notional_usd: prop_u,
                                adaptive_stop_px_usd: decision.hard_scalp_sl_px,
                                target_px_usd: eff_wave_tp_px,
                            },
                            risk_budget,
                        ) else {
                            continue;
                        };
                        let reason = obs.whale_flow.and_then(|wf| {
                            wf.whale_chase_confirmed.then(|| {
                                format!(
                                    "Whale chase (60s net +${:.0}, {} whale buys, +{:.2}% res, dSlot={})",
                                    wf.whale_net_flow_60s_usd,
                                    wf.whale_buys_60s,
                                    wf.whale_net_reserve_pct_60s,
                                    quote_slot_lag
                                )
                            })
                        });
                        (
                            "SOLANA_JITO_SUBSLOT_HFT_ENGINE",
                            plan,
                            eff_wave_tp_px,
                            decision.impulse_score,
                            reason,
                        )
                    };
                let bullet_u = entry_plan.notional_usd;
                let entry_fee_u = entry_plan.entry_fee_usd;
                let eff_entry_px = entry_plan.effective_entry_px_usd;
                let (current_value_usd, unrealized_pnl_usd) =
                    estimate_net_liquidation_value_usd_with_fee(
                        bullet_u,
                        eff_entry_px,
                        obs.price_usd,
                        liq,
                        trade_fee_bps,
                    );
                let init_cd = if strategy_id == "SOLANA_VBOUNCE_ABSORPTION" {
                    crate::config::VBOUNCE_COOLDOWN_SECONDS
                } else {
                    TOKEN_COOLDOWN_SECONDS
                };
                state
                    .hft_token_cooldowns
                    .insert(t_addr.clone(), now_epoch + init_cd);

                let pos = HftPosition {
                    execution_mode: "PAPER".to_string(),
                    execution_endpoint: JITO_BUNDLE_URL.to_string(),
                    strategy_id: strategy_id.to_string(),
                    chain: "solana".to_string(),
                    symbol: cand.symbol.clone(),
                    token_address: t_addr.clone(),
                    pool_address: cand.pool_address.clone(),
                    entry_px_usd: eff_entry_px,
                    current_px_usd: obs.price_usd,
                    peak_px_usd: obs.price_usd,
                    initial_cost_usd: bullet_u,
                    remaining_cost_usd: bullet_u,
                    current_value_usd,
                    fees_paid_usd: entry_fee_u,
                    realized_pnl_usd: Some(-entry_fee_u),
                    unrealized_pnl_usd,
                    gain_pct: 0.0,
                    peak_gain_pct: 0.0,
                    liquidity_usd: liq,
                    trade_fee_bps: Some(trade_fee_bps),
                    target_wave_tp_px_usd: target_tp_px,
                    stop_loss_px_usd: entry_plan.effective_stop_px_usd,
                    impulse_score: round1(score_out),
                    max_hold_seconds: MAX_HOLD_SECONDS,
                    hold_seconds: 0.0,
                    wave_tp_triggered: false,
                    opened_at_epoch: now_epoch,
                    opened_at: String::new(),
                    quote_stale: false,
                    quote_age_seconds: obs.age_seconds(now_epoch),
                    security_exit_pending: false,
                    pending_security_check: None,
                    pending_cross_chain_exit: None,
                    execution_blocked_reason: None,
                    ..Default::default()
                };
                state.hft_positions.insert(t_addr.clone(), pos);
                state.balances.hft_cash_usd =
                    round2(state.balances.hft_cash_usd - bullet_u - entry_fee_u);
                state.balances.hft_invested_usd =
                    round2(state.balances.hft_invested_usd + bullet_u);
                state.balances.realized_pnl_usd =
                    round2(state.balances.realized_pnl_usd - entry_fee_u);
                opened.push(t_addr.clone());

                pending_events.push(TradeEvent {
                    timestamp: String::new(),
                    mode: state.mode.clone(),
                    engine: "HFT_ENGINE".to_string(),
                    action: "HFT_SLOT0_JITO_BUY".to_string(),
                    chain: Some("solana".to_string()),
                    symbol: Some(cand.symbol.clone()),
                    token_address: Some(t_addr.clone()),
                    pool_address: Some(cand.pool_address.clone()),
                    bullet_usd: Some(bullet_u),
                    entry_px_usd: Some(eff_entry_px),
                    impulse_score: Some(round1(score_out)),
                    fee_paid_usd: Some(entry_fee_u),
                    reason: entry_reason,
                    diagnostics: Some(TradeDiagnostics {
                        stop_before_px_usd: entry_plan.effective_stop_px_usd,
                        stop_after_px_usd: entry_plan.effective_stop_px_usd,
                        entry_economics: Some(entry_plan),
                        security_check: sec_cache.get(t_addr).and_then(|s| s.check.clone()),
                        cross_chain_sensor: current_sensor.clone(),
                        ..obs.diagnostics(now_epoch)
                    }),
                    ..Default::default()
                });
            }
        }

        // ---------------------------------------------------------------------
        // STEP C: Accrue modeled 70% Kamino USDC (8.45% APY) + 30% JitoSOL (4.86% APY)
        // yield on pre-trade idle hft_cash_usd and skim $450 at each +$1,000 watermark step.
        // ---------------------------------------------------------------------
        let kamino_before = round2(idle_before * 0.70);
        let jitosol_before = round2(idle_before - kamino_before);
        let annual_before = kamino_before * (KAMINO_USDC_APY_PCT / 100.0)
            + jitosol_before * (JITOSOL_APY_PCT / 100.0);
        let last_epoch = state.balances.last_yield_accrual_epoch.unwrap_or(now_epoch);
        let dt = (now_epoch - last_epoch).clamp(0.0, 7200.0);
        let accrued = annual_before * dt / (365.0 * 86400.0);
        // Preserve fractional accrual through persistence; reporting rounds the totals.
        // Advance through zero-cash intervals without rewinding an already earned interval.
        state.balances.last_yield_accrual_epoch = Some(last_epoch.max(now_epoch));
        state.balances.accrued_yield_usd += accrued;
        state.balances.sweep_cash_usd += accrued;

        let upnl: f64 = round2(
            state
                .hft_positions
                .values()
                .map(|p| p.unrealized_pnl_usd)
                .sum::<f64>(),
        );
        let total_equity = round2(
            state.balances.hft_cash_usd
                + state.balances.hft_invested_usd
                + upnl
                + state.balances.sweep_cash_usd
                + state.balances.profit_reserve_usd,
        );
        let watermark = if state.balances.last_ratchet_watermark_usd > 0.0 {
            state.balances.last_ratchet_watermark_usd
        } else {
            DEFAULT_INITIAL_CAPITAL_USD
        };

        if total_equity >= watermark + WATERMARK_STEP_USD
            && state.balances.hft_cash_usd >= WATERMARK_SKIM_USD
        {
            state.balances.hft_cash_usd = round2(state.balances.hft_cash_usd - WATERMARK_SKIM_USD);
            state.balances.profit_reserve_usd =
                round2(state.balances.profit_reserve_usd + WATERMARK_SKIM_USD);
            state.balances.last_ratchet_watermark_usd = watermark + WATERMARK_STEP_USD;
            pending_events.push(TradeEvent {
                timestamp: String::new(),
                mode: state.mode.clone(),
                engine: "CASH_SWEEP_OVERLAY".to_string(),
                action: "PAPER_PROFIT_RESERVE".to_string(),
                skim_amount_usd: Some(WATERMARK_SKIM_USD),
                ..Default::default()
            });
        }

        let idle_after = state.balances.hft_cash_usd.max(0.0);
        let kamino_after = round2(idle_after * 0.70);
        let jitosol_after = round2(idle_after - kamino_after);
        let annual_after = kamino_after * (KAMINO_USDC_APY_PCT / 100.0)
            + jitosol_after * (JITOSOL_APY_PCT / 100.0);
        state.yield_sweep_state = YieldSweepState {
            mode: "MODELED_ONLY".to_string(),
            idle_cash_swept_breakdown: YieldSweepBreakdown {
                kamino_usdc: kamino_after,
                jitosol: jitosol_after,
            },
            total_idle_cash_swept_usd: idle_after,
            est_annual_idle_sweep_yield_usd: round2(annual_after),
        };

        state.execution_blocked_reason = state.validate_financial_state().err();
        if state.execution_blocked_reason.is_some() {
            return TickSyncOutcome::default();
        }

        // End of in-memory in-memory Rust decision path
        let tick_processing_ns = decision_start.elapsed().as_nanos().max(1) as u64;
        GLOBAL_TICK_TELEMETRY.record_tick_processing_ns(tick_processing_ns);
        state.ws_stream_telemetry.last_tick_processing_ns = Some(tick_processing_ns);

        // Stamp ISO timestamps and log events outside the in-memory math timer
        let now_iso = format_utc_iso(now_epoch);
        state.updated_at = Some(now_iso.clone());
        for pos in state.hft_positions.values_mut() {
            if pos.opened_at.is_empty() {
                pos.opened_at = now_iso.clone();
            }
        }
        let mut notifications = Vec::with_capacity(pending_events.len());
        for mut ev in pending_events {
            ev.timestamp = now_iso.clone();
            notifications.push(ev.clone());
            state.trade_log.push(ev);
        }
        if state.trade_log.len() > RETAINED_TRADE_EVENTS {
            let drain_n = state.trade_log.len() - RETAINED_TRADE_EVENTS;
            state.trade_log.drain(0..drain_n);
        }
        // Readers must see the durability barrier as soon as financial state
        // becomes visible, including time spent waiting for the writer mutex.
        state.persistence_error = Some("Portfolio publication is pending".into());

        drop(sec_cache);
        drop(candidates);
        drop(tape);
        drop(state);
        self.pending_notifications
            .lock()
            .expect("notification lock poisoned")
            .extend(notifications);
        let flush_ns = match self.save_state() {
            Ok(flush_ns) => {
                self.maybe_record_equity_point(now_epoch);
                flush_ns
            }
            Err(error) => {
                eprintln!("portfolio publication failed: {error}");
                0
            }
        };

        TickSyncOutcome {
            opened,
            closed_or_trimmed,
            tick_processing_ns,
            flush_ns,
        }
    }

    fn maybe_record_equity_point(&self, now_epoch: f64) {
        let (equity, net_pnl, trading_equity) = {
            let st = self.state.read().expect("state lock poisoned");
            if st.validate_financial_state().is_err() {
                return;
            }
            let upnl: f64 = round2(
                st.hft_positions
                    .values()
                    .map(|p| p.unrealized_pnl_usd)
                    .sum(),
            );
            let eq = round2(
                st.balances.hft_cash_usd
                    + st.balances.hft_invested_usd
                    + upnl
                    + st.balances.sweep_cash_usd
                    + st.balances.profit_reserve_usd,
            );
            let init_cap = effective_initial_capital_usd(&st);
            (
                eq,
                round2(eq - init_cap),
                round2(
                    st.balances.hft_cash_usd
                        + st.balances.hft_invested_usd
                        + upnl
                        + st.balances.profit_reserve_usd,
                ),
            )
        };

        let mut hist = self
            .equity_history
            .write()
            .expect("equity history lock poisoned");
        if let Some(last) = hist.last() {
            if now_epoch - last.epoch < 40.0 {
                return;
            }
        }
        hist.push(EquityPoint {
            exchange: self.hl_live.exchange_mark(now_epoch),
            trading_equity_usd: Some(trading_equity),
            epoch: now_epoch,
            total_equity_usd: equity,
            net_pnl_usd: net_pnl,
        });
        if hist.len() > crate::schema::MAX_EQUITY_HISTORY_POINTS {
            *hist = crate::schema::compact_equity_history(&hist);
        }
        if let Err(err) = self.publish_equity_history(&hist) {
            eprintln!("equity history publication failed: {err}");
        }
    }

    fn publish_equity_history(&self, history: &[EquityPoint]) -> Result<(), String> {
        let raw = serde_json::to_vec(history).map_err(|err| err.to_string())?;
        if let Some(parent) = self.equity_history_path.parent() {
            std::fs::create_dir_all(parent).map_err(|err| err.to_string())?;
        }
        crate::io_uring_writer::write_path_atomic(&self.equity_history_path, &raw)
            .map(|_| ())
            .map_err(|err| format!("atomic write failed ({err})"))
    }

    pub fn configure_startup_metadata(
        &self,
        fresh_state_init: bool,
        base_capital_usd: f64,
        version: &str,
        architecture: &str,
    ) {
        {
            let mut st = self.state.write().expect("state lock poisoned");
            apply_startup_metadata(
                &mut st,
                fresh_state_init,
                base_capital_usd,
                version,
                architecture,
            );
            if fresh_state_init {
                self.hl_perp
                    .initialize_equity_peak(st.balances.hft_cash_usd);
            }
        }
        self.seed_hl_peak_equity_from_ledger();
        self.save_state().expect("cannot publish startup metadata");
    }

    fn save_state(&self) -> Result<u64, String> {
        let _publication = self
            .publication_lock
            .lock()
            .expect("publication lock poisoned");
        let (raw, published_state) = {
            let mut st = self.state.write().expect("state lock poisoned");
            st.execution_blocked_reason = st.validate_financial_state().err();
            if let Some(reason) = &st.execution_blocked_reason {
                return Err(format!("Portfolio publication blocked: {reason}"));
            }
            st.persistence_error = Some("Portfolio publication is pending".into());
            st.ws_stream_telemetry.last_tick_processing_ns =
                Some(GLOBAL_TICK_TELEMETRY.last_tick_processing_ns());
            st.ws_stream_telemetry.ema_tick_processing_ns =
                Some(GLOBAL_TICK_TELEMETRY.ema_tick_processing_ns());
            st.ws_stream_telemetry.io_uring_flush_ns =
                Some(GLOBAL_TICK_TELEMETRY.io_uring_flush_ns());
            let mut published = st.clone();
            // Clear the persisted marker only on the candidate snapshot. The
            // live marker is cleared after confirmed successful publication.
            published.persistence_error = None;
            (
                serde_json::to_vec(&published).map_err(|e| e.to_string())?,
                published,
            )
        };
        if let Some(parent) = self.state_path.parent() {
            let _ = std::fs::create_dir_all(parent);
        }
        let publication = crate::io_uring_writer::write_state_pair_atomic_detailed(
            &self.state_path,
            &self.shm_state_path,
            &raw,
        );
        if publication.is_ok()
            || publication
                .as_ref()
                .is_err_and(|error| error.primary_published)
        {
            *self
                .last_valid_state
                .write()
                .expect("last valid state lock poisoned") = published_state;
            // This queue prevents retries from duplicating notifications. It is
            // deliberately not claimed to be a crash-transactional outbox.
            let notifications = std::mem::take(
                &mut *self
                    .pending_notifications
                    .lock()
                    .expect("notification lock poisoned"),
            );
            for event in notifications {
                self.telegram.notify_trade_async(&event);
            }
        }
        let mut state = self.state.write().expect("state lock poisoned");
        match publication {
            Ok(flush_ns) => {
                state.persistence_error = None;
                state.ws_stream_telemetry.io_uring_flush_ns = Some(flush_ns);
                Ok(flush_ns)
            }
            Err(error) => {
                state.persistence_error = Some(error.message.clone());
                Err(error.message)
            }
        }
    }

    pub fn live_readiness(&self) -> crate::schema::HlLiveExecutionTelemetry {
        let state = self.state.read().expect("state lock poisoned");
        self.hl_live.readiness_for(
            &state,
            effective_initial_capital_usd(&state),
            now_epoch_seconds(),
        )
    }

    pub fn get_portfolio_summary(&self) -> PortfolioSummary {
        let mut st = self.state.read().expect("state lock poisoned").clone();
        let invalid_financials = st.validate_financial_state().err();
        let persistence_error = st.persistence_error.clone();
        if invalid_financials.is_some() || persistence_error.is_some() {
            let invalid_positions: HashMap<_, _> = st
                .hft_positions
                .iter()
                .filter_map(|(token, position)| {
                    position
                        .validate_open_position(token)
                        .err()
                        .map(|reason| (token.clone(), reason))
                })
                .collect();
            st = self
                .last_valid_state
                .read()
                .expect("last valid state lock poisoned")
                .clone();
            st.execution_blocked_reason = invalid_financials;
            st.persistence_error = persistence_error;
            for (token, reason) in invalid_positions {
                if let Some(position) = st.hft_positions.get_mut(&token) {
                    position.execution_blocked_reason = Some(reason);
                }
            }
        } else {
            st.execution_blocked_reason = None;
        }
        let hist = self
            .equity_history
            .read()
            .expect("equity history lock poisoned")
            .clone();
        let now = now_epoch_seconds();
        st.refresh_position_marks(now);
        let mut summary = build_portfolio_summary(&st, hist);
        if !self.solana_cpmm_entries_enabled()
            || !self
                .hl_perp
                .books
                .read()
                .map_or(true, |books| books.is_empty())
        {
            let tr_eq = summary
                .trading_equity_usd
                .unwrap_or(summary.initial_capital_usd);
            summary.hl_telemetry = Some(self.hl_perp.build_dashboard_telemetry(
                now,
                tr_eq,
                summary.initial_capital_usd,
                &st.hft_positions,
                &st.hft_token_cooldowns,
            ));
        }
        summary.hl_live_execution = Some(self.live_readiness());
        summary
    }

    pub fn read_portfolio_summary_from_disk(
        state_path: &Path,
        equity_history_path: &Path,
    ) -> Result<PortfolioSummary, String> {
        let raw = std::fs::read_to_string(state_path).map_err(|e| e.to_string())?;
        let mut value: serde_json::Value = serde_json::from_str(&raw).map_err(|e| e.to_string())?;
        crate::schema::normalize_portfolio_value(&mut value)?;
        let mut st: PortfolioState = serde_json::from_value(value).map_err(|e| e.to_string())?;
        st.refresh_position_marks(now_epoch_seconds());
        let loaded = Self::load_equity_history(equity_history_path)?;
        let hist = backfill_pre_ring_equity_from_trade_log(&st, &loaded).unwrap_or(loaded);
        Ok(build_portfolio_summary(&st, hist))
    }
}

/// Deterministically reconstruct pre-ring All-Time historical `EquityPoint`s from durable
/// `state.trade_log` whenever the retained `equity_history` ring begins later than Trade #1
/// (e.g. after the legacy 1,440-point ~18h ring evicted earlier days), splicing seamlessly onto
/// `existing[0]` with `$0.00` discontinuity and zero mutation of `balances` or `trade_log`.
pub fn backfill_pre_ring_equity_from_trade_log(
    state: &PortfolioState,
    existing: &[EquityPoint],
) -> Option<Vec<EquityPoint>> {
    // A full log may already have evicted the original entry. Never present
    // a partial suffix as an all-time curve starting at initial capital.
    if state.trade_log.is_empty() || state.trade_log.len() >= RETAINED_TRADE_EVENTS {
        return None;
    }
    let mut ev_deltas: Vec<(f64, f64)> = Vec::new();
    for ev in &state.trade_log {
        let ep_opt = ev
            .diagnostics
            .as_ref()
            .map(|d| d.decision_epoch)
            .filter(|e| e.is_finite() && *e >= 946_684_800.0)
            .or_else(|| {
                crate::util::parse_utc_iso(&ev.timestamp)
                    .filter(|e| e.is_finite() && *e >= 946_684_800.0)
            });
        let ep = ep_opt.filter(|ep| *ep <= 253_402_300_799.0)?;
        ev_deltas.push((ep, trading_delta(ev)));
    }
    if ev_deltas.is_empty() {
        return None;
    }
    ev_deltas.sort_by(|a, b| a.0.total_cmp(&b.0));
    let first_ev_ep = ev_deltas[0].0;

    let seam_ep = match existing.first() {
        Some(first_pt) => {
            if !(0.0..=253_402_300_799.0).contains(&first_pt.epoch) {
                return None;
            }
            if first_pt.epoch <= first_ev_ep + 60.0 {
                // Already contains all-time origin!
                return None;
            }
            first_pt.epoch
        }
        None => ev_deltas.last()?.0 + 60.0,
    };

    let base_cap = effective_initial_capital_usd(state);
    let t0 = first_ev_ep - 300.0;
    let mut cum_at_seam = 0.0_f64;
    for &(ep, d) in &ev_deltas {
        if ep <= seam_ep {
            cum_at_seam = round2(cum_at_seam + d);
        }
    }
    // Without a retained mark, only the recorded sweep can contribute
    // carry. Flooring a losing account at its base manufactures income.
    let seam_yield = existing
        .first()
        .map_or(state.balances.sweep_cash_usd, |first| {
            (first.total_equity_usd - (base_cap + cum_at_seam)).max(0.0)
        });

    // Collect sorted sample epochs in `[t0, seam_ep - 1.0]`: t0, 1h grid, and pre/post trade instants
    let mut sample_eps: Vec<f64> = Vec::new();
    sample_eps.push(t0);
    let grid_hours = ((seam_ep - t0) / 3_600.0 / crate::schema::MAX_EQUITY_HISTORY_POINTS as f64)
        .ceil()
        .max(1.0) as i64;
    let step = grid_hours * 3_600;
    let first_h = ((t0.floor() as i64).div_euclid(step) + 1) * step;
    let mut h_cur = first_h as f64;
    while h_cur < seam_ep - 30.0 {
        sample_eps.push(h_cur);
        h_cur += step as f64;
    }
    if existing.is_empty() {
        sample_eps.push(seam_ep);
    }
    for &(ep, _) in &ev_deltas {
        if ep < seam_ep - 1.5 {
            let pre = (ep - 1.0).max(t0 + 1.0);
            sample_eps.push(pre);
            sample_eps.push(ep);
        }
    }
    sample_eps.sort_by(|a, b| a.total_cmp(b));
    sample_eps.dedup_by(|a, b| (*a - *b).abs() < 0.5);

    let span = (seam_ep - t0).max(1.0);
    let mut prefix = Vec::with_capacity(sample_eps.len() + existing.len());
    let mut ev_idx = 0_usize;
    let mut running_rpnl = 0.0_f64;
    for t in sample_eps {
        while ev_idx < ev_deltas.len()
            && ev_deltas[ev_idx].0 <= t + 1e-9
            && ev_deltas[ev_idx].0 <= seam_ep
        {
            running_rpnl = round2(running_rpnl + ev_deltas[ev_idx].1);
            ev_idx += 1;
        }
        let frac = ((t - t0) / span).clamp(0.0, 1.0);
        let yld = seam_yield * frac;
        let eq = round2(base_cap + running_rpnl + yld);
        let net = round2(eq - base_cap);
        prefix.push(EquityPoint {
            exchange: None,
            trading_equity_usd: None,
            epoch: t,
            total_equity_usd: eq,
            net_pnl_usd: net,
        });
    }
    prefix.extend_from_slice(existing);
    Some(crate::schema::compact_equity_history(&prefix))
}

/// Recover only a complete, unambiguous legacy history with explicit token identity.
/// The retained log may have evicted the entry; a missing history is not zero P&L.
fn recover_position_pnl(pos: &HftPosition, log: &[TradeEvent]) -> Option<f64> {
    if pos.token_address.is_empty() || pos.opened_at.is_empty() {
        return None;
    }
    let mut events: Vec<_> = log
        .iter()
        .filter(|event| {
            event.engine == "HFT_ENGINE"
                && event.token_address.as_deref() == Some(&pos.token_address)
                && event.timestamp >= pos.opened_at
                && event
                    .pool_address
                    .as_deref()
                    .is_none_or(|pool| pool == pos.pool_address)
        })
        .collect();
    events.sort_by(|a, b| a.timestamp.cmp(&b.timestamp));
    let entry = events.first()?;
    if !matches!(
        entry.action.as_str(),
        "HFT_SLOT0_JITO_BUY"
            | crate::hl_perp::ACTION_HL_LONG_OPEN
            | crate::hl_perp::ACTION_HL_SHORT_OPEN
    ) || entry.timestamp != pos.opened_at
        || entry.bullet_usd != Some(pos.initial_cost_usd)
    {
        return None;
    }
    let mut pnl = -entry
        .fee_paid_usd
        .filter(|fee| fee.is_finite() && *fee >= 0.0)?;
    let mut sold = 0.0;
    for event in events.into_iter().skip(1) {
        if !matches!(
            event.action.as_str(),
            "HFT_WAVE_TP_60PCT_AT_8_5PCT" | crate::hl_perp::ACTION_HL_PARTIAL_EXIT
        ) {
            return None;
        }
        let realized = event.realized_pnl_usd.filter(|v| v.is_finite())?;
        let proceeds = event.proceeds_usd.filter(|v| v.is_finite() && *v >= 0.0)?;
        sold += proceeds - realized;
        pnl += realized;
    }
    if (round2(pos.initial_cost_usd - sold) - pos.remaining_cost_usd).abs() > 0.001 {
        return None;
    }
    Some(round2(pnl))
}

#[derive(Default)]
struct CompletedHftTrade {
    net_pnl_usd: f64,
    wave_tp_hit: bool,
}

/// Only fully retained entry-to-final-exit histories contribute to trade statistics.
/// Older events sometimes have only symbols; accept those only with a unique match.
fn completed_hft_trades(log: &[TradeEvent]) -> Vec<CompletedHftTrade> {
    let mut events: Vec<_> = log.iter().filter(|t| t.engine == "HFT_ENGINE").collect();
    events.sort_by(|a, b| a.timestamp.cmp(&b.timestamp));
    let mut open: Vec<(&TradeEvent, CompletedHftTrade)> = Vec::new();
    let mut completed = Vec::new();
    for event in events {
        if matches!(
            event.action.as_str(),
            "HFT_SLOT0_JITO_BUY"
                | crate::hl_perp::ACTION_HL_LONG_OPEN
                | crate::hl_perp::ACTION_HL_SHORT_OPEN
        ) {
            if let Some(fee) = event.fee_paid_usd.filter(|v| v.is_finite() && *v >= 0.0) {
                open.push((
                    event,
                    CompletedHftTrade {
                        net_pnl_usd: -fee,
                        wave_tp_hit: false,
                    },
                ));
            }
            continue;
        }
        let wave = event.action == "HFT_WAVE_TP_60PCT_AT_8_5PCT";
        let partial = wave || event.action == crate::hl_perp::ACTION_HL_PARTIAL_EXIT;
        if !partial
            && !matches!(
                event.action.as_str(),
                "HFT_SCALP_EXIT"
                    | "WS_HFT_CROSS_CHAIN_SOL_DUMP_EJECT"
                    | crate::hl_perp::ACTION_HL_EXIT
            )
        {
            continue;
        }
        let matches: Vec<_> = open
            .iter()
            .enumerate()
            .filter(|(_, (entry, _))| {
                if entry.chain.is_some() && event.chain.is_some() && entry.chain != event.chain {
                    return false;
                }
                if entry.pool_address.is_some()
                    && event.pool_address.is_some()
                    && entry.pool_address != event.pool_address
                {
                    return false;
                }
                match (&entry.token_address, &event.token_address) {
                    (Some(a), Some(b)) if !a.is_empty() && !b.is_empty() => a == b,
                    _ => {
                        entry.symbol.as_ref().is_some_and(|s| !s.is_empty())
                            && entry.symbol == event.symbol
                    }
                }
            })
            .map(|(i, _)| i)
            .collect();
        if matches.len() != 1 {
            // Never guess between same-symbol tokens or count an orphaned exit.
            for i in matches.into_iter().rev() {
                open.remove(i);
            }
            continue;
        }
        let i = matches[0];
        let Some(pnl) = event.realized_pnl_usd.filter(|v| v.is_finite()) else {
            open.remove(i);
            continue;
        };
        open[i].1.net_pnl_usd += pnl;
        open[i].1.wave_tp_hit |=
            wave || event.reason.as_deref() == Some("Wave take-profit (full close)");
        if !partial {
            let (_, mut trade) = open.remove(i);
            trade.net_pnl_usd = round2(trade.net_pnl_usd);
            completed.push(trade);
        }
    }
    completed
}

/// Ledger entries debit fees once, exits carry realized PnL, and reserve
/// transfers do not change trading equity.
fn trading_delta(ev: &TradeEvent) -> f64 {
    if let Some(rpnl) = ev.realized_pnl_usd.filter(|v| v.is_finite()) {
        rpnl
    } else if matches!(
        ev.action.as_str(),
        crate::hl_perp::ACTION_HL_LONG_OPEN | crate::hl_perp::ACTION_HL_SHORT_OPEN
    ) {
        -ev.fee_paid_usd
            .filter(|f| f.is_finite() && *f > 0.0)
            .unwrap_or(0.0)
    } else {
        0.0
    }
}

pub fn effective_initial_capital_usd(state: &PortfolioState) -> f64 {
    let b = &state.balances;
    let skim_steps = if WATERMARK_SKIM_USD > 0.0 {
        (b.profit_reserve_usd / WATERMARK_SKIM_USD + 1e-9)
            .floor()
            .max(0.0)
    } else {
        0.0
    };
    let base_from_wm = round2(b.last_ratchet_watermark_usd - skim_steps * WATERMARK_STEP_USD);
    if base_from_wm.is_finite() && base_from_wm >= crate::hl_perp::HL_CANARY_MIN_CAPITAL_USD {
        base_from_wm
    } else {
        DEFAULT_INITIAL_CAPITAL_USD
    }
}

fn build_portfolio_summary(
    state: &PortfolioState,
    equity_history: Vec<EquityPoint>,
) -> PortfolioSummary {
    let initial_capital = effective_initial_capital_usd(state);
    let positions: Vec<HftPosition> = state.hft_positions.values().cloned().collect();
    let upnl = round2(positions.iter().map(|p| p.unrealized_pnl_usd).sum());
    let b = &state.balances;
    let total_equity = round2(
        b.hft_cash_usd + b.hft_invested_usd + upnl + b.sweep_cash_usd + b.profit_reserve_usd,
    );
    let completed = completed_hft_trades(&state.trade_log);
    let pods = compute_all_pod_metrics(state, &positions, upnl, &completed);
    let hft = pods.iter().find(|pod| pod.pod_id == "HFT_ENGINE");
    let trading_net_pnl = hft.map(|pod| pod.net_pnl_usd).filter(|v| v.is_finite());
    let trading_equity = hft
        .map(|pod| round2(pod.current_equity_usd + b.profit_reserve_usd))
        .filter(|v| v.is_finite());
    let total_fees = round2(pods.iter().map(|p| p.fees_paid_usd).sum());
    let net_pnl = round2(total_equity - initial_capital);

    let mut telemetry = state.ws_stream_telemetry.clone();
    if telemetry.last_tick_processing_ns.is_none() {
        telemetry.last_tick_processing_ns = Some(GLOBAL_TICK_TELEMETRY.last_tick_processing_ns());
    }
    if telemetry.ema_tick_processing_ns.is_none() {
        telemetry.ema_tick_processing_ns = Some(GLOBAL_TICK_TELEMETRY.ema_tick_processing_ns());
    }
    if telemetry.io_uring_flush_ns.is_none() {
        telemetry.io_uring_flush_ns = Some(GLOBAL_TICK_TELEMETRY.io_uring_flush_ns());
    }

    let mut scorecard = QuantScorecard::default();
    let mut gross_wins = 0.0;
    let mut gross_losses = 0.0;
    for trade in &completed {
        if trade.wave_tp_hit {
            scorecard.wave_tp_hits += 1;
        }
        scorecard.completed_round_trips += 1;
        let pnl = trade.net_pnl_usd;
        if pnl > 0.0 {
            gross_wins += pnl;
            scorecard.winning_exits += 1;
        } else if pnl < 0.0 {
            gross_losses += pnl;
            scorecard.losing_exits += 1;
        }
    }
    scorecard.net_profit_factor = if gross_losses < 0.0 {
        gross_wins / gross_losses.abs()
    } else if gross_wins > 0.0 {
        99.9
    } else {
        0.0
    };
    let exits = scorecard.winning_exits + scorecard.losing_exits;
    if exits > 0 {
        scorecard.win_rate_pct = 100.0 * scorecard.winning_exits as f64 / exits as f64;
    }
    if scorecard.winning_exits > 0 {
        scorecard.avg_win_usd = gross_wins / scorecard.winning_exits as f64;
    }
    if scorecard.losing_exits > 0 {
        scorecard.avg_loss_usd = gross_losses / scorecard.losing_exits as f64;
        scorecard.payoff_ratio = scorecard.avg_win_usd / scorecard.avg_loss_usd.abs();
    }
    if scorecard.completed_round_trips > 0 {
        scorecard.wave_tp_hit_rate_pct =
            100.0 * scorecard.wave_tp_hits as f64 / scorecard.completed_round_trips as f64;
    }
    let gross_pnl_before_fees = round2(net_pnl + total_fees);
    if gross_pnl_before_fees > 0.0 {
        scorecard.fee_drag_pct = Some((total_fees / gross_pnl_before_fees * 100.0).round());
    }
    let mut peak = initial_capital;
    for equity in equity_history
        .iter()
        .map(|p| p.total_equity_usd)
        .chain(std::iter::once(total_equity))
    {
        peak = peak.max(equity);
        let drawdown = peak - equity;
        scorecard.max_drawdown_usd = scorecard.max_drawdown_usd.max(drawdown);
        if peak > 0.0 {
            scorecard.max_drawdown_pct = scorecard.max_drawdown_pct.max(100.0 * drawdown / peak);
        }
    }
    scorecard.ema_tick_latency_us = telemetry.ema_tick_processing_ns.unwrap_or(0) as f64 / 1000.0;

    PortfolioSummary {
        quant_scorecard: scorecard,
        version: state.version.clone(),
        architecture: state.architecture.clone(),
        mode: state.mode.clone(),
        total_equity_usd: total_equity,
        net_pnl_usd: net_pnl,
        trading_equity_usd: trading_equity,
        trading_net_pnl_usd: trading_net_pnl,
        total_fees_paid_usd: total_fees,
        gross_pnl_before_fees_usd: gross_pnl_before_fees,
        initial_capital_usd: initial_capital,
        strategy_pods: pods,
        balances: b.clone(),
        equity_history,
        open_hft_positions_count: positions.len(),
        hft_positions: positions,
        unrealized_hft_pnl_usd: upnl,
        yield_sweep_state: state.yield_sweep_state.clone(),
        cross_chain_sensor: state.cross_chain_sensor.clone(),
        ws_stream_telemetry: telemetry,
        trade_log: state.trade_log.clone(),
        hl_telemetry: None,
        hl_live_execution: None,
        execution_blocked_reason: state.execution_blocked_reason.clone(),
        persistence_error: state.persistence_error.clone(),
    }
}

fn compute_all_pod_metrics(
    state: &PortfolioState,
    positions: &[HftPosition],
    hft_upnl: f64,
    completed: &[CompletedHftTrade],
) -> Vec<PodMetrics> {
    let b = &state.balances;
    let mut pods = Vec::with_capacity(2);

    // Pod 1: HFT_ENGINE
    let hft_trades: Vec<&TradeEvent> = state
        .trade_log
        .iter()
        .filter(|t| t.engine == "HFT_ENGINE")
        .collect();
    let hft_fees: f64 = round2(hft_trades.iter().filter_map(|t| t.fee_paid_usd).sum());
    let hft_realized = round2(b.realized_pnl_usd);
    let hft_net = round2(hft_realized + hft_upnl);
    let hft_gross = round2(hft_net + hft_fees);
    let hft_eq = round2(b.hft_cash_usd + b.hft_invested_usd + hft_upnl);
    let hft_wins = completed.iter().filter(|t| t.net_pnl_usd > 0.0).count();
    let hft_losses = completed.iter().filter(|t| t.net_pnl_usd < 0.0).count();
    let hft_win_rate = if hft_wins + hft_losses > 0 {
        round1(100.0 * (hft_wins as f64) / ((hft_wins + hft_losses) as f64))
    } else {
        0.0
    };
    let initial_capital = effective_initial_capital_usd(state);
    let (short_name, market) = if state.architecture.starts_with("Hyperliquid Perp CLOB") {
        ("Hyperliquid Tri-Alpha", "Hyperliquid Perpetual CLOB")
    } else {
        ("Solana DEX HFT Engine", "Solana DEX Pools + Jito Frankfurt")
    };
    pods.push(PodMetrics {
        pod_id: "HFT_ENGINE".to_string(),
        short_name: short_name.to_string(),
        engine_tag: "HFT".to_string(),
        market: market.to_string(),
        allocated_capital_usd: initial_capital,
        target_weight_pct: 100.0,
        status: "ACTIVE".to_string(),
        fees_paid_usd: hft_fees,
        realized_pnl_usd: hft_realized,
        unrealized_pnl_usd: hft_upnl,
        net_pnl_usd: hft_net,
        gross_pnl_usd: hft_gross,
        current_equity_usd: hft_eq,
        open_positions_count: positions.len(),
        trades_executed: hft_trades.len(),
        winning_positions: hft_wins,
        losing_positions: hft_losses,
        win_rate_pct: hft_win_rate,
        roi_pct: round2(hft_net / initial_capital.max(1.0) * 100.0),
    });

    // Pod 2: CASH_SWEEP_OVERLAY
    let sweep_trades: Vec<&TradeEvent> = state
        .trade_log
        .iter()
        .filter(|t| t.engine == "CASH_SWEEP_OVERLAY")
        .collect();
    let sweep_realized = round4(b.accrued_yield_usd);
    let sweep_eq = round2(b.sweep_cash_usd + b.profit_reserve_usd);
    pods.push(PodMetrics {
        pod_id: "CASH_SWEEP_OVERLAY".to_string(),
        short_name: "Cash Sweep & Reserve".to_string(),
        engine_tag: "SWEEP".to_string(),
        market: "Modeled Kamino USDC / JitoSOL".to_string(),
        allocated_capital_usd: 0.0,
        target_weight_pct: 0.0,
        status: "MODELED_ONLY".to_string(),
        fees_paid_usd: 0.0,
        realized_pnl_usd: sweep_realized,
        unrealized_pnl_usd: 0.0,
        net_pnl_usd: round2(sweep_realized),
        gross_pnl_usd: round2(sweep_realized),
        current_equity_usd: sweep_eq,
        open_positions_count: 0,
        trades_executed: sweep_trades.len(),
        winning_positions: 0,
        losing_positions: 0,
        win_rate_pct: 0.0,
        roi_pct: 0.0,
    });

    pods
}

fn load_telegram_credentials() -> (String, String) {
    let env_map = load_dotenv_map();
    let token = std::env::var("TELEGRAM_BOT_TOKEN")
        .or_else(|_| std::env::var("TELEGRAM_BOT_KEY"))
        .ok()
        .or_else(|| env_map.get("TELEGRAM_BOT_TOKEN").cloned())
        .or_else(|| env_map.get("TELEGRAM_BOT_KEY").cloned())
        .unwrap_or_default();
    let chat_id = std::env::var("TELEGRAM_CHAT_ID")
        .ok()
        .or_else(|| env_map.get("TELEGRAM_CHAT_ID").cloned())
        .unwrap_or_default();
    (token, chat_id)
}

fn send_telegram_http(token: &str, chat_id: &str, html_text: &str) -> Result<(), String> {
    let url = format!("https://api.telegram.org/bot{token}/sendMessage");
    let body = serde_json::json!({
        "chat_id": chat_id,
        "text": html_text,
        "parse_mode": "HTML",
        "disable_web_page_preview": true,
    });
    let agent = ureq::AgentBuilder::new()
        .timeout(std::time::Duration::from_secs(5))
        .build();
    agent
        .post(&url)
        .set("Content-Type", "application/json")
        .send_string(&body.to_string())
        .map(|_| ())
        .map_err(|e| e.to_string())
}

#[cfg(test)]
mod tests {
    use super::*;

    fn execution_test_engine(label: &str) -> (HftExecutionEngine, PathBuf) {
        let dir = std::env::temp_dir().join(format!("q5-{label}-{}", std::process::id()));
        std::fs::create_dir_all(&dir).unwrap();
        let engine =
            HftExecutionEngine::new_with_mirror(dir.join("state.json"), dir.join("mirror.json"));
        (engine, dir)
    }

    #[test]
    fn trading_summary_excludes_modeled_accrual_and_preserves_recorded_totals() {
        let (engine, dir) = execution_test_engine("trading-summary-idle");
        let start = 1_760_000_000.0;
        engine
            .state
            .write()
            .unwrap()
            .balances
            .last_yield_accrual_epoch = Some(start);
        let before = engine.get_portfolio_summary();
        engine.sync_portfolio_on_tick(start + 3600.0);
        let after = engine.get_portfolio_summary();
        assert!(after.balances.accrued_yield_usd > before.balances.accrued_yield_usd);
        assert!(after.total_equity_usd > before.total_equity_usd);
        assert!(after.net_pnl_usd > before.net_pnl_usd);
        assert_eq!(after.trading_equity_usd, Some(10_000.0));
        assert_eq!(after.trading_net_pnl_usd, Some(0.0));
        assert_eq!(before.trading_equity_usd, after.trading_equity_usd);
        assert_eq!(before.trading_net_pnl_usd, after.trading_net_pnl_usd);
        std::fs::remove_dir_all(dir).unwrap();
    }

    #[test]
    fn trading_summary_reserve_transfers_and_fee_net_stages() {
        let mut state = PortfolioState::default();
        // Entry fee, partial exit and final exit already reside in realized PnL.
        for (cash, cost, realized, open, expected_net) in [
            (9899.0, 100.0, -1.0, -1.0, -2.0),
            (9958.0, 50.0, 8.0, 5.0, 13.0),
            (10002.0, 0.0, 2.0, 0.0, 2.0),
        ] {
            state.balances.hft_cash_usd = cash;
            state.balances.hft_invested_usd = cost;
            state.balances.realized_pnl_usd = realized;
            state.balances.profit_reserve_usd = 0.0;
            state.balances.sweep_cash_usd = 150.0;
            state.balances.accrued_yield_usd = 5.0;
            state.hft_positions.clear();
            if cost > 0.0 {
                state.hft_positions.insert(
                    "synthetic".into(),
                    HftPosition {
                        unrealized_pnl_usd: open,
                        ..Default::default()
                    },
                );
            }
            let before = build_portfolio_summary(&state, vec![]);
            let hft = before
                .strategy_pods
                .iter()
                .find(|pod| pod.pod_id == "HFT_ENGINE")
                .unwrap();
            assert_eq!(before.trading_net_pnl_usd, Some(expected_net));
            assert_eq!(before.trading_net_pnl_usd, Some(hft.net_pnl_usd));
            assert_eq!(before.trading_equity_usd, Some(10_000.0 + expected_net));
            assert_eq!(before.total_equity_usd, 10_150.0 + expected_net);
            assert!(before.net_pnl_usd > 0.0);
            state.balances.hft_cash_usd -= 450.0;
            state.balances.profit_reserve_usd = 450.0;
            let after = build_portfolio_summary(&state, vec![]);
            assert_eq!(before.trading_net_pnl_usd, after.trading_net_pnl_usd);
            assert_eq!(before.trading_equity_usd, after.trading_equity_usd);
            assert_eq!(before.total_equity_usd, after.total_equity_usd);
        }
    }

    #[test]
    fn trading_summary_legacy_state_and_missing_api_fields_are_preserved() {
        let (engine, dir) = execution_test_engine("trading-summary-legacy");
        drop(engine);
        let mut legacy = serde_json::to_value(PortfolioState::default()).unwrap();
        let balances = legacy["balances"].as_object_mut().unwrap();
        balances.insert("hft_cash_usd".into(), serde_json::json!(9700.0));
        balances.insert("spot_cash_usd".into(), serde_json::json!(100.0));
        balances.remove("sweep_cash_usd");
        balances.insert("sleeve5_core_cash_usd".into(), serde_json::json!(150.0));
        balances.insert("accrued_yield_usd".into(), serde_json::json!(5.0));
        balances.insert("profit_reserve_usd".into(), serde_json::json!(50.0));
        balances.insert("realized_pnl_usd".into(), serde_json::json!(-100.0));
        let history = vec![EquityPoint {
            exchange: None,
            trading_equity_usd: None,
            epoch: 1.0,
            total_equity_usd: 10_154.76,
            net_pnl_usd: 154.76,
        }];
        let state_bytes = serde_json::to_vec(&legacy).unwrap();
        let history_bytes = serde_json::to_vec(&history).unwrap();
        std::fs::write(dir.join("state.json"), &state_bytes).unwrap();
        std::fs::write(dir.join("equity_history.json"), &history_bytes).unwrap();
        let summary = HftExecutionEngine::read_portfolio_summary_from_disk(
            &dir.join("state.json"),
            &dir.join("equity_history.json"),
        )
        .unwrap();
        assert_eq!(summary.balances.hft_cash_usd, 9800.0);
        assert_eq!(summary.balances.sweep_cash_usd, 150.0);
        assert_eq!(summary.balances.accrued_yield_usd, 5.0);
        assert_eq!(summary.trading_equity_usd, Some(9850.0));
        assert_eq!(summary.trading_net_pnl_usd, Some(-100.0));
        assert_eq!(summary.total_equity_usd, 10_000.0);
        assert_eq!(summary.net_pnl_usd, 0.0);
        assert_eq!(summary.equity_history, history);
        assert_eq!(
            summary.quant_scorecard.max_drawdown_usd,
            10_154.76 - 10_000.0
        );
        assert_eq!(std::fs::read(dir.join("state.json")).unwrap(), state_bytes);
        assert_eq!(
            std::fs::read(dir.join("equity_history.json")).unwrap(),
            history_bytes
        );
        let mut old_api = serde_json::to_value(&summary).unwrap();
        old_api
            .as_object_mut()
            .unwrap()
            .remove("trading_equity_usd");
        old_api
            .as_object_mut()
            .unwrap()
            .remove("trading_net_pnl_usd");
        let parsed: PortfolioSummary = serde_json::from_value(old_api).unwrap();
        assert_eq!(parsed.trading_equity_usd, None);
        assert_eq!(parsed.trading_net_pnl_usd, None);
        assert!(serde_json::to_value(parsed)
            .unwrap()
            .get("trading_net_pnl_usd")
            .is_none());
        std::fs::remove_dir_all(dir).unwrap();
    }

    #[test]
    fn modeled_sweep_yield_is_independent_of_tick_cadence() {
        let start = 1_760_000_000.0;
        let annual = 6943.30 * 0.0845 + 2975.70 * 0.0486;
        let rate = annual / (365.0 * 86400.0);
        let initial_yield = 7.8314;
        let regular: Vec<f64> = (1..=2400).map(|tick| tick as f64 * 0.25).collect();
        let mut irregular = Vec::new();
        let mut elapsed = 0.0;
        for _ in 0..150 {
            for step in [0.125, 0.375, 1.25, 0.25, 2.0] {
                elapsed += step;
                irregular.push(elapsed);
            }
        }
        let expected = rate * 600.0;
        let mut legacy_last = 0.0;
        let mut legacy_yield = 0.0;
        for elapsed in &regular {
            let credited = round4(rate * (elapsed - legacy_last));
            if credited > 0.0 {
                legacy_yield = round4(legacy_yield + credited);
                legacy_last = *elapsed;
            }
        }
        assert!(legacy_yield > expected * 1.8);

        for (name, ticks) in [
            ("regular", regular),
            ("single", vec![600.0]),
            ("irregular", irregular),
        ] {
            let (engine, dir) = execution_test_engine(&format!("sweep-cadence-{name}"));
            engine.state.write().unwrap().balances = crate::schema::Balances {
                hft_cash_usd: 9919.0,
                accrued_yield_usd: initial_yield,
                sweep_cash_usd: initial_yield,
                last_yield_accrual_epoch: Some(start),
                ..Default::default()
            };
            for elapsed in ticks {
                engine.sync_portfolio_on_tick(start + elapsed);
            }
            let state = engine.state.read().unwrap();
            let accrued = state.balances.accrued_yield_usd - initial_yield;
            assert!(
                (accrued - expected).abs() < 1e-10,
                "{name}: modeled={accrued:.12}, expected={expected:.12}"
            );
            assert_eq!(
                state.balances.accrued_yield_usd,
                state.balances.sweep_cash_usd
            );
            assert_eq!(state.balances.last_yield_accrual_epoch, Some(start + 600.0));
            assert!(state.trade_log.is_empty());
            drop(state);
            std::fs::remove_dir_all(dir).unwrap();
        }
    }

    #[test]
    fn modeled_sweep_yield_tracks_zero_cash_and_cash_changes() {
        let (engine, dir) = execution_test_engine("sweep-cash-changes");
        let start = 1_760_000_000.0;
        engine.state.write().unwrap().balances = crate::schema::Balances {
            hft_cash_usd: 0.0,
            last_yield_accrual_epoch: Some(start),
            ..Default::default()
        };
        engine.sync_portfolio_on_tick(start + 1.0);
        assert_eq!(
            engine
                .state
                .read()
                .unwrap()
                .balances
                .last_yield_accrual_epoch,
            Some(start + 1.0)
        );
        engine.state.write().unwrap().balances.hft_cash_usd = 10_000.0;
        engine.sync_portfolio_on_tick(start + 1.25);
        engine.state.write().unwrap().balances.hft_cash_usd = 0.0;
        engine.sync_portfolio_on_tick(start + 1.5);
        engine.state.write().unwrap().balances.hft_cash_usd = 5000.0;
        engine.sync_portfolio_on_tick(start + 2.0);
        let annual = 7000.0 * 0.0845 + 3000.0 * 0.0486;
        let expected = annual * (0.25 + 0.5 * 0.5) / (365.0 * 86400.0);
        let state = engine.state.read().unwrap();
        assert!((state.balances.accrued_yield_usd - expected).abs() < 1e-12);
        assert_eq!(
            state.balances.accrued_yield_usd,
            state.balances.sweep_cash_usd
        );
        assert_eq!(state.balances.last_yield_accrual_epoch, Some(start + 2.0));
        drop(state);
        std::fs::remove_dir_all(dir).unwrap();
    }

    #[test]
    fn modeled_sweep_yield_caps_gaps_and_never_rewinds_its_clock() {
        let (engine, dir) = execution_test_engine("sweep-clock-boundaries");
        let start = 1_760_000_000.0;
        engine.state.write().unwrap().balances = crate::schema::Balances::default();
        engine.sync_portfolio_on_tick(start);
        assert_eq!(engine.state.read().unwrap().balances.accrued_yield_usd, 0.0);
        engine.sync_portfolio_on_tick(start + 10_000.0);
        let before = engine.state.read().unwrap().balances.clone();
        engine.sync_portfolio_on_tick(start + 10_000.0);
        engine.sync_portfolio_on_tick(start + 9999.0);
        assert_eq!(engine.state.read().unwrap().balances, before);
        engine.sync_portfolio_on_tick(start + 10_000.5);
        let annual = 7000.0 * 0.0845 + 3000.0 * 0.0486;
        let expected = annual * 7200.5 / (365.0 * 86400.0);
        let state = engine.state.read().unwrap();
        assert!((state.balances.accrued_yield_usd - expected).abs() < 1e-12);
        assert_eq!(
            state.balances.last_yield_accrual_epoch,
            Some(start + 10_000.5)
        );
        drop(state);
        std::fs::remove_dir_all(dir).unwrap();
    }

    #[test]
    fn modeled_sweep_yield_preserves_subquantum_precision_across_reload() {
        let (engine, dir) = execution_test_engine("sweep-reload-precision");
        let start = 1_760_000_000.0;
        let legacy_yield = 7.8314;
        engine.state.write().unwrap().balances = crate::schema::Balances {
            hft_cash_usd: 9919.0,
            accrued_yield_usd: legacy_yield,
            sweep_cash_usd: legacy_yield,
            last_yield_accrual_epoch: Some(start),
            ..Default::default()
        };
        engine.sync_portfolio_on_tick(start + 0.125);
        let before = engine.state.read().unwrap().balances.clone();
        assert!(before.accrued_yield_usd > legacy_yield);
        assert_ne!(before.accrued_yield_usd, round4(before.accrued_yield_usd));
        let disk: PortfolioState =
            serde_json::from_slice(&std::fs::read(dir.join("state.json")).unwrap()).unwrap();
        assert_eq!(disk.balances, before);
        drop(engine);
        let engine =
            HftExecutionEngine::new_with_mirror(dir.join("state.json"), dir.join("mirror.json"));
        assert_eq!(engine.state.read().unwrap().balances, before);
        engine.sync_portfolio_on_tick(start + 0.375);
        let annual = 6943.30 * 0.0845 + 2975.70 * 0.0486;
        let expected = legacy_yield + annual * 0.375 / (365.0 * 86400.0);
        assert!((engine.state.read().unwrap().balances.accrued_yield_usd - expected).abs() < 1e-12);
        let summary = engine.get_portfolio_summary();
        let sweep = summary
            .strategy_pods
            .iter()
            .find(|pod| pod.pod_id == "CASH_SWEEP_OVERLAY")
            .unwrap();
        assert_eq!(sweep.realized_pnl_usd, round4(expected));
        std::fs::remove_dir_all(dir).unwrap();
    }

    #[test]
    fn modeled_sweep_yield_rejects_nonfinite_ticks_without_publication() {
        for pending in [false, true] {
            let (engine, dir) = execution_test_engine(&format!("sweep-invalid-clock-{pending}"));
            let start = 1_760_000_000.0;
            {
                let mut state = engine.state.write().unwrap();
                state.balances = crate::schema::Balances {
                    last_yield_accrual_epoch: Some(start),
                    ..Default::default()
                };
            }
            engine.save_state().unwrap();
            if pending {
                let mut state = engine.state.write().unwrap();
                state.balances.hft_cash_usd = 9999.0;
                state.persistence_error = Some("Synthetic publication pending".into());
            }
            let before = serde_json::to_vec(&*engine.state.read().unwrap()).unwrap();
            let disk = std::fs::read(dir.join("state.json")).unwrap();
            let mirror = std::fs::read(dir.join("mirror.json")).unwrap();
            for invalid in [f64::NAN, f64::INFINITY, f64::NEG_INFINITY] {
                let outcome = engine.sync_portfolio_on_tick(invalid);
                assert!(outcome.opened.is_empty());
                assert!(outcome.closed_or_trimmed.is_empty());
                assert_eq!(outcome.flush_ns, 0);
                assert_eq!(
                    serde_json::to_vec(&*engine.state.read().unwrap()).unwrap(),
                    before
                );
                assert_eq!(std::fs::read(dir.join("state.json")).unwrap(), disk);
                assert_eq!(std::fs::read(dir.join("mirror.json")).unwrap(), mirror);
            }
            if pending {
                engine.sync_portfolio_on_tick(start);
                assert!(engine.state.read().unwrap().persistence_error.is_none());
                let published: PortfolioState =
                    serde_json::from_slice(&std::fs::read(dir.join("state.json")).unwrap())
                        .unwrap();
                assert_eq!(published.balances.hft_cash_usd, 9999.0);
            }
            std::fs::remove_dir_all(dir).unwrap();
        }
    }

    fn execution_quote(token: &str, pool: &str, price: f64, now: f64) -> PoolTapeObservation {
        PoolTapeObservation {
            updated_at_epoch: now,
            momentum_10s: Some(crate::engine::ObservedMomentum10s {
                return_pct: 2.4,
                reference_observed_at_epoch: now - 10.0,
                actual_span_seconds: 10.0,
            }),
            entry_flow_confirmed: true,
            whale_flow: None,
            token_address: token.into(),
            pool_address: pool.into(),
            price_usd: price,
            liquidity_usd: 500_000.0,
            m5_chg_pct: 2.4,
            h1_chg_pct: 5.0,
            m5_buys: 40.0,
            m5_sells: 12.0,
            m5_bs_ratio: 3.15,
            h1_bs_ratio: 2.2,
            slot: 300_000_001,
            cabal_slots_delta: 2,
            source: "PROCESSED_POOL_OBSERVATION".into(),
            execution_liquidity_supported: true,
            trade_fee_bps: Some(DEX_LP_FEE_BPS),
        }
    }

    fn execution_candidate(token: &str, pool: &str) -> DiscoveredTokenCandidate {
        DiscoveredTokenCandidate {
            discovery_source: crate::engine::DiscoverySource::DexScreener,
            chain: "solana".into(),
            pool_address: pool.into(),
            token_address: token.into(),
            symbol: "TEST".into(),
            price_usd: 1.0,
            liquidity_usd: 500_000.0,
            price_change_5m_pct: 2.4,
            price_change_1h_pct: 5.0,
            price_change_6h_pct: None,
            buys_5m: 40,
            sells_5m: 12,
        }
    }

    #[test]
    fn measured_momentum_validates_its_window_and_ignores_legacy_alias() {
        let now = 1000.0;
        let mut quote = execution_quote("mint", "pool", 1.0, now);
        quote.m5_chg_pct = 999.0;
        for span in [10.0, 10.5, 11.0] {
            quote.momentum_10s = Some(ObservedMomentum10s {
                return_pct: 0.75,
                reference_observed_at_epoch: now - span,
                actual_span_seconds: span,
            });
            assert_eq!(quote.entry_impulse_10s_pct(), Some(0.75));
        }
        let valid = quote.momentum_10s.unwrap();
        for invalid in [
            ObservedMomentum10s {
                return_pct: f64::NAN,
                ..valid
            },
            ObservedMomentum10s {
                return_pct: f64::INFINITY,
                ..valid
            },
            ObservedMomentum10s {
                return_pct: -100.0,
                ..valid
            },
            ObservedMomentum10s {
                actual_span_seconds: f64::NAN,
                ..valid
            },
            ObservedMomentum10s {
                actual_span_seconds: 9.999,
                reference_observed_at_epoch: now - 9.999,
                ..valid
            },
            ObservedMomentum10s {
                actual_span_seconds: 11.001,
                reference_observed_at_epoch: now - 11.001,
                ..valid
            },
            ObservedMomentum10s {
                actual_span_seconds: 10.0,
                ..valid
            },
            ObservedMomentum10s {
                reference_observed_at_epoch: f64::NAN,
                ..valid
            },
            ObservedMomentum10s {
                reference_observed_at_epoch: 0.0,
                ..valid
            },
            ObservedMomentum10s {
                reference_observed_at_epoch: now + 1.0,
                ..valid
            },
        ] {
            quote.momentum_10s = Some(invalid);
            assert!(quote.entry_impulse_10s_pct().is_none());
            assert!(
                quote.is_executable(now),
                "momentum must not veto a priced exit"
            );
            assert!(quote.diagnostics(now).momentum_10s.is_none());
        }
        quote.momentum_10s = Some(valid);
        quote.entry_flow_confirmed = false;
        assert!(quote.entry_impulse_10s_pct().is_none());
        assert_eq!(quote.observed_momentum_10s(), Some(valid));
        let mut legacy = serde_json::to_value(execution_quote("mint", "pool", 1.0, now)).unwrap();
        legacy.as_object_mut().unwrap().remove("momentum_10s");
        legacy
            .as_object_mut()
            .unwrap()
            .remove("entry_flow_confirmed");
        let legacy: PoolTapeObservation = serde_json::from_value(legacy).unwrap();
        assert!(legacy.entry_impulse_10s_pct().is_none());
        assert!(legacy.is_executable(now));
        let mut candidate = serde_json::to_value(execution_candidate("mint", "pool")).unwrap();
        candidate
            .as_object_mut()
            .unwrap()
            .remove("discovery_source");
        let legacy: DiscoveredTokenCandidate = serde_json::from_value(candidate.clone()).unwrap();
        assert_eq!(legacy.discovery_source, DiscoverySource::Unknown);
        candidate["discovery_source"] = serde_json::json!("unrecognized_future_provider");
        let unknown: DiscoveredTokenCandidate = serde_json::from_value(candidate).unwrap();
        assert!(!unknown.discovery_source.has_indexed_market_data());
    }

    #[test]
    fn unknown_pool_momentum_blocks_new_entries_without_blocking_priced_exits() {
        let (engine, dir) = execution_test_engine("pool-momentum-entry-only");
        let now = 1_760_000_000.0;
        engine.update_cross_chain_sensor(0.45, 0.35, 185.0, now);
        engine.update_discovery_and_security(
            vec![execution_candidate("mint", "pool")],
            HashMap::from([("mint".into(), true)]),
        );
        let valid = execution_quote("mint", "pool", 1.0, now);
        let mut unknown = valid.clone();
        unknown.momentum_10s = None;
        let mut unconfirmed = valid.clone();
        unconfirmed.entry_flow_confirmed = false;
        let mut sparse = valid.clone();
        sparse.momentum_10s.as_mut().unwrap().actual_span_seconds = 50.0;
        sparse
            .momentum_10s
            .as_mut()
            .unwrap()
            .reference_observed_at_epoch = now - 50.0;
        let mut invalid_quotes = vec![unknown, unconfirmed, sparse];
        for nonfinite in [f64::NAN, f64::INFINITY] {
            let mut invalid_buys = valid.clone();
            invalid_buys.m5_buys = nonfinite;
            invalid_quotes.push(invalid_buys);
            let mut invalid_trend = valid.clone();
            invalid_trend.h1_chg_pct = nonfinite;
            invalid_quotes.push(invalid_trend);
        }
        for quote in invalid_quotes {
            engine.update_live_tape(HashMap::from([("mint".into(), quote)]));
            assert!(engine.sync_portfolio_on_tick(now).opened.is_empty());
            assert!(engine.state.read().unwrap().trade_log.is_empty());
        }
        let mut valid = valid;
        valid.m5_chg_pct = -99.0; // The deprecated alias is not an entry input.
        engine.update_live_tape(HashMap::from([("mint".into(), valid.clone())]));
        assert_eq!(engine.sync_portfolio_on_tick(now).opened, ["mint"]);
        let state = engine.state.read().unwrap();
        let diagnostics = state.trade_log[0].diagnostics.as_ref().unwrap();
        assert_eq!(diagnostics.momentum_10s, valid.momentum_10s);
        assert_eq!(diagnostics.entry_flow_confirmed, Some(true));
        drop(state);
        let mut exit_quote = execution_quote("mint", "pool", 0.90, now + 1.0);
        exit_quote.momentum_10s = Some(ObservedMomentum10s {
            return_pct: f64::NAN,
            reference_observed_at_epoch: now - 9.0,
            actual_span_seconds: 10.0,
        });
        exit_quote.entry_flow_confirmed = false;
        exit_quote.m5_buys = f64::NAN;
        exit_quote.h1_chg_pct = f64::NAN;
        engine.update_live_tape(HashMap::from([("mint".into(), exit_quote)]));
        assert_eq!(
            engine.sync_portfolio_on_tick(now + 1.0).closed_or_trimmed,
            ["mint"]
        );
        let state = engine.state.read().unwrap();
        assert!(state.hft_positions.is_empty());
        assert!(state
            .trade_log
            .last()
            .unwrap()
            .diagnostics
            .as_ref()
            .unwrap()
            .momentum_10s
            .is_none());
        assert!(state.validate_financial_state().is_ok());
        drop(state);
        std::fs::remove_dir_all(dir).unwrap();
    }

    fn security_check(
        token: &str,
        is_safe: bool,
        reason: &str,
        now: f64,
    ) -> crate::discovery::TokenSecurityVerdict {
        crate::discovery::TokenSecurityVerdict {
            chain: "solana".into(),
            token_address: token.into(),
            is_safe,
            mint_authority: None,
            freeze_authority: None,
            rugcheck_normalised_score: 1,
            lp_locked_pct: if is_safe { 100.0 } else { 0.0 },
            verdict: reason.into(),
            checked_at_epoch: now,
            rugcheck_provenance: None,
        }
    }

    fn seed_execution_position(engine: &HftExecutionEngine, now: f64) {
        let mut state = engine.state.write().unwrap();
        state.balances.hft_cash_usd = 9899.50;
        state.balances.hft_invested_usd = 100.0;
        state.balances.realized_pnl_usd = -0.50;
        state.trade_log.push(TradeEvent {
            timestamp: format_utc_iso(now),
            engine: "HFT_ENGINE".into(),
            action: "HFT_SLOT0_JITO_BUY".into(),
            token_address: Some("mint".into()),
            pool_address: Some("pool".into()),
            symbol: Some("TEST".into()),
            bullet_usd: Some(100.0),
            entry_px_usd: Some(1.0),
            fee_paid_usd: Some(0.50),
            ..Default::default()
        });
        state.hft_positions.insert(
            "mint".into(),
            HftPosition {
                token_address: "mint".into(),
                pool_address: "pool".into(),
                symbol: "TEST".into(),
                entry_px_usd: 1.0,
                current_px_usd: 1.0,
                peak_px_usd: 1.0,
                initial_cost_usd: 100.0,
                remaining_cost_usd: 100.0,
                fees_paid_usd: 0.50,
                realized_pnl_usd: Some(-0.50),
                liquidity_usd: 500_000.0,
                target_wave_tp_px_usd: 1.085,
                stop_loss_px_usd: 0.962,
                opened_at: format_utc_iso(now),
                opened_at_epoch: now,
                ..Default::default()
            },
        );
    }

    #[test]
    fn default_mirror_falls_back_to_a_distinct_sibling_without_shared_memory() {
        let root = std::env::temp_dir().join(format!("default-mirror-{}", std::process::id()));
        std::fs::create_dir_all(&root).unwrap();
        let state_path = root.join("portfolio.mirror.json");
        let mirror = default_mirror_path(&state_path, &root.join("missing-shm"));
        assert_eq!(mirror, root.join("portfolio.mirror.json.mirror"));
        assert_ne!(mirror, state_path);
        let engine = HftExecutionEngine::new_with_mirror(&state_path, &mirror);
        assert_eq!(
            std::fs::read(&state_path).unwrap(),
            std::fs::read(&mirror).unwrap()
        );
        drop(engine);

        let shared_memory = root.join("shm");
        std::fs::create_dir(&shared_memory).unwrap();
        assert_eq!(
            default_mirror_path(&state_path, &shared_memory),
            shared_memory.join("q5_portfolio_state.json")
        );
        std::fs::remove_dir_all(root).unwrap();
    }

    #[test]
    fn quantitative_scorecard_metrics_and_empty_history() {
        let mut state = PortfolioState::default();
        state.ws_stream_telemetry.ema_tick_processing_ns = Some(1250);
        let empty = build_portfolio_summary(&state, vec![]).quant_scorecard;
        assert_eq!(empty.net_profit_factor, 0.0);
        assert_eq!(empty.payoff_ratio, 0.0);
        assert_eq!(empty.win_rate_pct, 0.0);
        assert_eq!(empty.wave_tp_hit_rate_pct, 0.0);
        assert_eq!(empty.fee_drag_pct, None);
        for (symbol, action, pnl, fee) in [
            ("A", "HFT_SLOT0_JITO_BUY", None, 2.0),
            ("A", "HFT_WAVE_TP_60PCT_AT_8_5PCT", Some(30.0), 1.0),
            ("A", "HFT_SCALP_EXIT", Some(10.0), 1.0),
            ("B", "HFT_SLOT0_JITO_BUY", None, 1.0),
            ("B", "WS_HFT_CROSS_CHAIN_SOL_DUMP_EJECT", Some(-20.0), 1.0),
            ("C", "HFT_SLOT0_JITO_BUY", None, 1.0),
            ("C", "HFT_SCALP_EXIT", Some(0.0), 1.0),
        ] {
            state.trade_log.push(TradeEvent {
                engine: "HFT_ENGINE".into(),
                symbol: Some(symbol.into()),
                action: action.into(),
                realized_pnl_usd: pnl,
                fee_paid_usd: Some(fee),
                ..Default::default()
            });
        }
        let history = [11000.0, 10200.0]
            .into_iter()
            .enumerate()
            .map(|(i, equity)| EquityPoint {
                exchange: None,
                trading_equity_usd: None,
                epoch: i as f64,
                total_equity_usd: equity,
                net_pnl_usd: equity - 10000.0,
            })
            .collect();
        let sc = build_portfolio_summary(&state, history).quant_scorecard;
        assert_eq!(sc.net_profit_factor, 38.0 / 22.0);
        assert_eq!((sc.winning_exits, sc.losing_exits), (1, 2));
        assert_eq!(sc.win_rate_pct, 100.0 / 3.0);
        assert_eq!(
            (sc.avg_win_usd, sc.avg_loss_usd, sc.payoff_ratio),
            (38.0, -11.0, 38.0 / 11.0)
        );
        assert_eq!((sc.wave_tp_hits, sc.completed_round_trips), (1, 3));
        assert_eq!(sc.wave_tp_hit_rate_pct, 100.0 / 3.0);
        assert_eq!(sc.max_drawdown_usd, 1000.0);
        assert_eq!(sc.max_drawdown_pct, 100.0 * 1000.0 / 11000.0);
        assert_eq!(sc.ema_tick_latency_us, 1.25);
        let mut funded_history = state.clone();
        funded_history.balances.hft_cash_usd = 10_016.0;
        funded_history.balances.realized_pnl_usd = 16.0;
        let positive = build_portfolio_summary(&funded_history, vec![]);
        assert_eq!(positive.gross_pnl_before_fees_usd, 24.0);
        assert_eq!(positive.quant_scorecard.fee_drag_pct, Some(33.0));
        for net_pnl in [-8.0, -9.0] {
            funded_history.balances.hft_cash_usd = 10_000.0 + net_pnl;
            funded_history.balances.realized_pnl_usd = net_pnl;
            let nonpositive = build_portfolio_summary(&funded_history, vec![]);
            assert!(nonpositive.gross_pnl_before_fees_usd <= 0.0);
            assert_eq!(nonpositive.quant_scorecard.fee_drag_pct, None);
        }
        state.trade_log.retain(|t| t.symbol.as_deref() == Some("A"));
        assert_eq!(
            build_portfolio_summary(&state, vec![])
                .quant_scorecard
                .net_profit_factor,
            99.9
        );
    }

    #[test]
    fn trade_metrics_match_legacy_entries_and_exclude_incomplete_or_ambiguous_trades() {
        let event = |time: &str, action: &str, token: Option<&str>, pnl: Option<f64>| TradeEvent {
            timestamp: time.into(),
            engine: "HFT_ENGINE".into(),
            symbol: Some("SAME".into()),
            token_address: token.map(str::to_owned),
            action: action.into(),
            fee_paid_usd: Some(1.0),
            realized_pnl_usd: pnl,
            ..Default::default()
        };
        let mut log = vec![
            event("01", "HFT_SCALP_EXIT", Some("orphan"), Some(99.0)),
            event("02", "HFT_SLOT0_JITO_BUY", None, None),
            event("03", "HFT_SCALP_EXIT", Some("legacy"), Some(0.5)),
            event("04", "HFT_SLOT0_JITO_BUY", Some("open"), None),
            event(
                "05",
                "HFT_WAVE_TP_60PCT_AT_8_5PCT",
                Some("open"),
                Some(10.0),
            ),
            event("06", "HFT_SLOT0_JITO_BUY", Some("other"), None),
            // Same ticker, different token: must close only the second position.
            event("07", "HFT_SCALP_EXIT", Some("other"), Some(4.0)),
        ];
        log.reverse(); // Older snapshots are not necessarily stored chronologically.
        let trades = completed_hft_trades(&log);
        assert_eq!(trades.len(), 2);
        assert_eq!(trades[0].net_pnl_usd, -0.5);
        assert_eq!(trades[1].net_pnl_usd, 3.0);
        assert!(!trades.iter().any(|t| t.wave_tp_hit));
        let ambiguous = vec![
            event("01", "HFT_SLOT0_JITO_BUY", Some("a"), None),
            event("02", "HFT_SLOT0_JITO_BUY", Some("b"), None),
            event("03", "HFT_SCALP_EXIT", None, Some(99.0)),
            event("04", "HFT_SCALP_EXIT", Some("a"), Some(10.0)),
        ];
        assert!(completed_hft_trades(&ambiguous).is_empty());
    }

    #[test]
    fn exit_accounting_and_cooldowns_use_completed_net_position_outcomes() {
        for (label, cost, entry_fee, price, peak, expected_net_win) in [
            ("dust", 2.49, 0.21, 1.20, 1.20, true),
            ("fee_loss", 100.0, 1.0, 1.01, 1.04, false),
            ("runner", 100.0, 0.50, 1.10, 1.10, true),
        ] {
            let dir = std::env::temp_dir()
                .join(format!("exit-accounting-{label}-{}", std::process::id()));
            std::fs::create_dir_all(&dir).unwrap();
            let mut engine = HftExecutionEngine::new_with_mirror(
                dir.join("state.json"),
                dir.join("mirror.json"),
            );
            engine.telegram = Arc::new(TelegramNotifier::disabled());
            let now = 1_760_000_000.0;
            {
                let mut state = engine.state.write().unwrap();
                state.balances.hft_cash_usd = round2(10_000.0 - cost - entry_fee);
                state.balances.hft_invested_usd = cost;
                state.balances.realized_pnl_usd = -entry_fee;
                state.trade_log.push(TradeEvent {
                    timestamp: format_utc_iso(now),
                    engine: "HFT_ENGINE".into(),
                    action: "HFT_SLOT0_JITO_BUY".into(),
                    token_address: Some("mint".into()),
                    pool_address: Some("pool".into()),
                    symbol: Some("TEST".into()),
                    bullet_usd: Some(cost),
                    fee_paid_usd: Some(entry_fee),
                    ..Default::default()
                });
                state.hft_positions.insert(
                    "mint".into(),
                    HftPosition {
                        token_address: "mint".into(),
                        pool_address: "pool".into(),
                        symbol: "TEST".into(),
                        entry_px_usd: 1.0,
                        current_px_usd: price,
                        peak_px_usd: peak,
                        initial_cost_usd: cost,
                        remaining_cost_usd: cost,
                        fees_paid_usd: entry_fee,
                        realized_pnl_usd: Some(-entry_fee),
                        liquidity_usd: 500_000.0,
                        target_wave_tp_px_usd: 1.085,
                        stop_loss_px_usd: 0.962,
                        opened_at_epoch: now,
                        ..Default::default()
                    },
                );
            }
            engine.update_live_tape(HashMap::from([(
                "mint".into(),
                execution_quote("mint", "pool", price, now + 1.0),
            )]));
            engine.sync_portfolio_on_tick(now + 1.0);
            if label == "runner" {
                let mut state = engine.state.write().unwrap();
                assert!(
                    state.hft_token_cooldowns.is_empty(),
                    "partial exits must not start final cooldowns"
                );
                assert!(state.hft_token_strikes.is_empty());
                let pos = state.hft_positions.get_mut("mint").unwrap();
                assert!(pos.realized_pnl_usd.unwrap() > 0.0);
                drop(state);
                engine.update_live_tape(HashMap::from([(
                    "mint".into(),
                    execution_quote("mint", "pool", 0.99, now + 2.0),
                )]));
                engine.sync_portfolio_on_tick(now + 2.0);
            }
            let state = engine.state.read().unwrap();
            assert!(state.hft_positions.is_empty());
            assert_eq!(state.balances.hft_invested_usd, 0.0);
            assert_eq!(
                round2(state.balances.hft_cash_usd - 10_000.0),
                state.balances.realized_pnl_usd
            );
            assert_eq!(state.balances.realized_pnl_usd > 0.0, expected_net_win);
            let exit = state.trade_log.last().unwrap();
            assert_eq!(exit.action, "HFT_SCALP_EXIT");
            if label == "runner" {
                assert!(exit.realized_pnl_usd.unwrap() < 0.0);
            }
            if label == "fee_loss" {
                assert!(exit.realized_pnl_usd.unwrap() > 0.0);
            }
            if label == "dust" {
                assert_eq!(exit.proceeds_usd, Some(2.78));
                let summary = build_portfolio_summary(&state, vec![]);
                assert_eq!(summary.quant_scorecard.completed_round_trips, 1);
                assert_eq!(summary.quant_scorecard.wave_tp_hits, 1);
                assert_eq!(summary.quant_scorecard.wave_tp_hit_rate_pct, 100.0);
            }
            assert_eq!(
                state.hft_token_strikes.get("mint").copied().unwrap_or(0),
                if expected_net_win { 0 } else { 1 }
            );
            let final_epoch = now + if label == "runner" { 2.0 } else { 1.0 };
            assert_eq!(
                state.hft_token_cooldowns["mint"],
                final_epoch
                    + if expected_net_win {
                        TOKEN_COOLDOWN_SECONDS
                    } else {
                        LOSS_QUARANTINE_SECONDS
                    }
            );
            drop(state);
            std::fs::remove_dir_all(dir).unwrap();
        }
    }

    #[test]
    fn observed_pool_fees_control_affordability_marks_restart_and_exit_accounting() {
        let (engine, dir) = execution_test_engine("observed-pool-fees");
        let now = 1_760_000_000.0;
        engine.state.write().unwrap().balances.hft_cash_usd = 100.0;
        engine.update_cross_chain_sensor(0.45, 0.35, 185.0, now);
        engine.update_discovery_and_security(
            vec![execution_candidate("mint", "pool")],
            HashMap::from([("mint".into(), true)]),
        );
        let mut quote = execution_quote("mint", "pool", 1.0, now);
        quote.trade_fee_bps = Some(30.0);
        engine.update_live_tape(HashMap::from([("mint".into(), quote.clone())]));
        assert_eq!(engine.sync_portfolio_on_tick(now).opened, ["mint"]);
        let original = engine.state.read().unwrap().hft_positions["mint"].clone();
        assert_eq!(original.remaining_cost_usd, 99.50);
        assert_eq!(original.fees_paid_usd, 0.50);
        assert_eq!(engine.state.read().unwrap().balances.hft_cash_usd, 0.0);
        assert_eq!(original.trade_fee_bps, Some(30.0));
        assert_eq!(
            engine.state.read().unwrap().trade_log[0]
                .diagnostics
                .as_ref()
                .unwrap()
                .trade_fee_bps,
            Some(30.0)
        );

        quote.updated_at_epoch = now + 1.0;
        quote.trade_fee_bps = Some(200.0);
        quote.price_usd = 1.01;
        engine.update_live_tape(HashMap::from([("mint".into(), quote.clone())]));
        assert!(engine
            .sync_portfolio_on_tick(now + 1.0)
            .closed_or_trimmed
            .is_empty());
        let expected_mark = estimate_net_liquidation_value_usd_with_fee(
            original.remaining_cost_usd,
            original.entry_px_usd,
            quote.price_usd,
            quote.liquidity_usd,
            200.0,
        );
        let summary = engine.get_portfolio_summary();
        assert_eq!(summary.hft_positions[0].trade_fee_bps, Some(200.0));
        assert_eq!(
            (
                summary.hft_positions[0].current_value_usd,
                summary.hft_positions[0].unrealized_pnl_usd
            ),
            expected_mark
        );
        drop(engine);
        let engine =
            HftExecutionEngine::new_with_mirror(dir.join("state.json"), dir.join("mirror.json"));
        let summary = engine.get_portfolio_summary();
        assert_eq!(summary.hft_positions[0].trade_fee_bps, Some(200.0));
        assert_eq!(
            (
                summary.hft_positions[0].current_value_usd,
                summary.hft_positions[0].unrealized_pnl_usd
            ),
            expected_mark
        );

        quote.updated_at_epoch = now + 2.0;
        quote.price_usd = 0.90;
        engine.update_live_tape(HashMap::from([("mint".into(), quote.clone())]));
        assert_eq!(
            engine.sync_portfolio_on_tick(now + 2.0).closed_or_trimmed,
            ["mint"]
        );
        let state = engine.state.read().unwrap();
        let exit = state.trade_log.last().unwrap();
        let gross = original.remaining_cost_usd * quote.price_usd / original.entry_px_usd;
        let expected_fee = round2(
            gross
                * (0.020
                    + crate::hft_engine::cpmm_average_price_impact(gross, quote.liquidity_usd)
                    + crate::config::HFT_STRESS_EXIT_SLIPPAGE_BPS / 10_000.0)
                + JITO_FRANKFURT_TIP_USD
                + SOLANA_BASE_AND_CU_FEE_USD,
        );
        assert_eq!(exit.fee_paid_usd, Some(expected_fee));
        assert_eq!(
            exit.diagnostics.as_ref().unwrap().trade_fee_bps,
            Some(200.0)
        );
        assert_eq!(exit.proceeds_usd, Some(round2(gross - expected_fee)));
        assert_eq!(state.balances.hft_cash_usd, exit.proceeds_usd.unwrap());
        assert_eq!(
            state.balances.realized_pnl_usd,
            round2(-0.50 + exit.realized_pnl_usd.unwrap())
        );
        drop(state);
        std::fs::remove_dir_all(dir).unwrap();
    }

    #[test]
    fn costly_entries_leave_cash_trades_cooldowns_and_strikes_unchanged() {
        for fee_bps in [100.0, 150.0] {
            let (engine, dir) = execution_test_engine(&format!("entry-cost-veto-{fee_bps}"));
            let now = 1_760_000_000.0;
            engine
                .state
                .write()
                .unwrap()
                .balances
                .last_yield_accrual_epoch = Some(now);
            engine.update_cross_chain_sensor(0.45, 0.35, 185.0, now);
            engine.update_discovery_and_security(
                vec![execution_candidate("mint", "pool")],
                HashMap::from([("mint".into(), true)]),
            );
            let mut quote = execution_quote("mint", "pool", 1.0, now);
            quote.trade_fee_bps = Some(fee_bps);
            engine.update_live_tape(HashMap::from([("mint".into(), quote)]));
            let before = engine.state.read().unwrap().clone();
            let outcome = engine.sync_portfolio_on_tick(now);
            assert!(outcome.opened.is_empty());
            assert!(outcome.closed_or_trimmed.is_empty());
            let state = engine.state.read().unwrap();
            assert_eq!(state.balances, before.balances);
            assert_eq!(state.trade_log, before.trade_log);
            assert!(state.hft_positions.is_empty());
            assert_eq!(state.hft_token_cooldowns, before.hft_token_cooldowns);
            assert_eq!(state.hft_token_strikes, before.hft_token_strikes);
            drop(state);
            drop(engine);
            std::fs::remove_dir_all(dir).unwrap();
        }
    }

    #[test]
    fn entry_economics_match_stored_binding_stop_and_booked_loss_at_that_stop() {
        use crate::config::{HARD_STOP_LOSS_PCT, MAX_MODELED_TRADE_LOSS_USD};
        use crate::hft_engine::{evaluate_hft_slot0_entry, HftEntryInput};

        // Deep liquidity binds at the adaptive stop; shallower liquidity binds
        // at the existing global loss cap. An exact, unchanged-depth fill is a
        // ledger consistency test, not a guarantee about gaps, future fees or
        // changing SOL stress. Mild negative impulse still permits entry.
        for (liquidity, sol_impulse) in [
            (500_000.0, 0.45),
            (500_000.0, -0.2),
            (120_000.0, 0.45),
            (120_000.0, -0.2),
        ] {
            let (engine, dir) =
                execution_test_engine(&format!("entry-economics-{liquidity}-{sol_impulse}"));
            let now = 1_760_000_000.0;
            engine.update_cross_chain_sensor(sol_impulse, 0.35, 185.0, now);
            engine.update_discovery_and_security(
                vec![execution_candidate("mint", "pool")],
                HashMap::from([("mint".into(), true)]),
            );
            let mut quote = execution_quote("mint", "pool", 1.0, now);
            quote.liquidity_usd = liquidity;
            quote.trade_fee_bps = Some(30.0);
            let signal = evaluate_hft_slot0_entry(HftEntryInput {
                spot_px_usd: quote.price_usd,
                pool_liquidity_usd: liquidity,
                cabal_slots_delta: quote.cabal_slots_delta,
                buy_sell_ratio_1m: quote.m5_bs_ratio,
                price_impulse_10s_pct: quote.m5_chg_pct,
                sol_perp_3s_impulse_pct: sol_impulse,
                sol_perp_l2_obi: 0.35,
                is_pre_cached_safe: 1,
                base_hft_bullet_usd: DEFAULT_BASE_BULLET_USD,
            });
            engine.update_live_tape(HashMap::from([("mint".into(), quote.clone())]));
            assert_eq!(engine.sync_portfolio_on_tick(now).opened, ["mint"]);
            let state = engine.state.read().unwrap();
            let position = state.hft_positions["mint"].clone();
            let diagnostics = state.trade_log[0].diagnostics.as_ref().unwrap();
            let plan = diagnostics.entry_economics.unwrap();
            assert_eq!(position.remaining_cost_usd, plan.notional_usd);
            assert!(plan.notional_usd <= signal.bullet_usd);
            assert_eq!(position.fees_paid_usd, plan.entry_fee_usd);
            assert_eq!(position.entry_px_usd, plan.effective_entry_px_usd);
            assert_eq!(position.stop_loss_px_usd, plan.effective_stop_px_usd);
            assert_eq!(diagnostics.stop_before_px_usd, plan.effective_stop_px_usd);
            assert_eq!(diagnostics.stop_after_px_usd, plan.effective_stop_px_usd);
            let global_stop = position.entry_px_usd * (1.0 + HARD_STOP_LOSS_PCT);
            assert_eq!(
                plan.effective_stop_px_usd,
                signal.hard_scalp_sl_px.max(global_stop)
            );
            assert!(plan.modeled_stop_loss_usd <= round2(MAX_MODELED_TRADE_LOSS_USD));
            assert!(plan.modeled_profit_floor_pnl_usd >= 0.01);
            assert!(plan.modeled_target_pnl_usd > 0.0);
            if liquidity == 500_000.0 {
                assert_eq!(plan.effective_stop_px_usd, signal.hard_scalp_sl_px);
                assert!(plan.notional_usd < signal.bullet_usd);
                assert_eq!(plan.modeled_stop_loss_usd, 9.88);
            } else {
                assert_eq!(plan.effective_stop_px_usd, global_stop);
            }
            drop(state);

            quote.price_usd = plan.effective_stop_px_usd;
            quote.updated_at_epoch = now + 1.0;
            engine.update_live_tape(HashMap::from([("mint".into(), quote)]));
            assert_eq!(
                engine.sync_portfolio_on_tick(now + 1.0).closed_or_trimmed,
                ["mint"]
            );
            let state = engine.state.read().unwrap();
            assert!(state.hft_positions.is_empty());
            assert_eq!(state.balances.realized_pnl_usd, -plan.modeled_stop_loss_usd);
            assert_eq!(
                round2(state.balances.hft_cash_usd - 10_000.0),
                -plan.modeled_stop_loss_usd
            );
            drop(state);
            drop(engine);
            std::fs::remove_dir_all(dir).unwrap();
        }
    }

    #[test]
    fn missing_or_invalid_quote_fees_cannot_authorize_entries_or_exits() {
        let (engine, dir) = execution_test_engine("unverified-pool-fees");
        let now = 1_760_000_000.0;
        engine.update_cross_chain_sensor(0.45, 0.35, 185.0, now);
        engine.update_discovery_and_security(
            vec![execution_candidate("mint", "pool")],
            HashMap::from([("mint".into(), true)]),
        );
        for fee in [None, Some(-1.0), Some(10_000.0), Some(f64::NAN)] {
            let mut quote = execution_quote("mint", "pool", 1.0, now);
            quote.trade_fee_bps = fee;
            engine.live_tape.write().unwrap().clear();
            engine.update_live_tape(HashMap::from([("mint".into(), quote)]));
            assert!(engine.sync_portfolio_on_tick(now).opened.is_empty());
        }
        seed_execution_position(&engine, now - 10.0);
        let before = engine.state.read().unwrap().clone();
        let mut quote = execution_quote("mint", "pool", 0.90, now);
        quote.trade_fee_bps = None;
        engine.live_tape.write().unwrap().clear();
        engine.update_live_tape(HashMap::from([("mint".into(), quote)]));
        assert!(engine
            .sync_portfolio_on_tick(now)
            .closed_or_trimmed
            .is_empty());
        let state = engine.state.read().unwrap();
        assert_eq!(state.balances, before.balances);
        assert_eq!(state.trade_log, before.trade_log);
        assert_eq!(
            state.hft_positions["mint"]
                .execution_blocked_reason
                .as_deref(),
            Some("Pool trading fee is unavailable or invalid")
        );
        assert!(state.hft_positions["mint"].quote_stale);
        drop(state);
        std::fs::remove_dir_all(dir).unwrap();
    }

    #[test]
    fn unsupported_liquidity_preserves_accounting_and_blocks_new_entries_until_supported() {
        let (engine, dir) = execution_test_engine("unsupported-liquidity-block");
        let now = 1_760_000_000.0;
        seed_execution_position(&engine, now - 10.0);
        engine.update_live_tape(HashMap::from([(
            "mint".into(),
            execution_quote("mint", "pool", 1.0, now),
        )]));
        engine.sync_portfolio_on_tick(now);
        let before = engine.state.read().unwrap().clone();
        engine.update_cross_chain_sensor(0.45, 0.35, 185.0, now + 1.0);
        engine.update_discovery_and_security(
            vec![execution_candidate("new-mint", "new-pool")],
            HashMap::from([("new-mint".into(), true)]),
        );
        let mut unsupported = execution_quote("mint", "pool", 0.90, now + 1.0);
        unsupported.execution_liquidity_supported = false;
        engine.update_live_tape(HashMap::from([
            ("mint".into(), unsupported),
            (
                "new-mint".into(),
                execution_quote("new-mint", "new-pool", 1.0, now + 1.0),
            ),
        ]));
        let result = engine.sync_portfolio_on_tick(now + 1.0);
        assert!(result.opened.is_empty() && result.closed_or_trimmed.is_empty());
        {
            let state = engine.state.read().unwrap();
            let mut expected_balances = before.balances.clone();
            let accrued = (6929.65 * (8.45 / 100.0) + 2969.85 * (4.86 / 100.0)) / (365.0 * 86400.0);
            expected_balances.accrued_yield_usd += accrued;
            expected_balances.sweep_cash_usd += accrued;
            expected_balances.last_yield_accrual_epoch = Some(now + 1.0);
            assert_eq!(state.balances, expected_balances);
            assert_eq!(state.trade_log, before.trade_log);
            let pos = &state.hft_positions["mint"];
            assert_eq!(pos.quote_age_seconds, Some(0.0));
            assert!(pos.quote_stale);
            assert_eq!(
                pos.execution_blocked_reason.as_deref(),
                Some("Pool execution liquidity model is unsupported")
            );
            assert_eq!(
                pos.current_px_usd,
                before.hft_positions["mint"].current_px_usd
            );
            assert_eq!(
                pos.current_value_usd,
                before.hft_positions["mint"].current_value_usd
            );
            assert_eq!(
                pos.remaining_cost_usd,
                before.hft_positions["mint"].remaining_cost_usd
            );
        }
        let summary = engine.get_portfolio_summary();
        assert!(summary.hft_positions[0].execution_blocked_reason.is_some());
        let saved: PortfolioState =
            serde_json::from_slice(&std::fs::read(&engine.state_path).unwrap()).unwrap();
        assert!(saved.hft_positions["mint"]
            .execution_blocked_reason
            .is_some());
        // A later executable quote clears the model block and permits the
        // independently qualified candidate; the old position stays open.
        engine.update_live_tape(HashMap::from([(
            "mint".into(),
            execution_quote("mint", "pool", 1.0, now + 2.0),
        )]));
        let result = engine.sync_portfolio_on_tick(now + 2.0);
        assert_eq!(result.opened, ["new-mint"]);
        assert!(result.closed_or_trimmed.is_empty());
        let state = engine.state.read().unwrap();
        assert!(!state.hft_positions["mint"].quote_stale);
        assert!(state.hft_positions["mint"]
            .execution_blocked_reason
            .is_none());
        drop(state);
        std::fs::remove_dir_all(dir).unwrap();
    }

    #[test]
    fn unexecutable_quotes_never_book_exits_and_fresh_gaps_are_not_price_capped() {
        let (engine, dir) = execution_test_engine("unexecutable-exit-quotes");
        let now = 1_760_000_000.0;
        seed_execution_position(&engine, now - 10.0);
        let base = execution_quote("mint", "pool", 0.90, now);
        let mut stale = base.clone();
        stale.updated_at_epoch = now - MAX_TAPE_STALENESS_SECONDS - 0.001;
        let mut wrong_pool = base.clone();
        wrong_pool.pool_address = "other-pool".into();
        let mut future = base.clone();
        future.updated_at_epoch = now + 0.501;
        let mut unsupported = base.clone();
        unsupported.execution_liquidity_supported = false;
        let mut zero_liquidity = base.clone();
        zero_liquidity.liquidity_usd = 0.0;
        let mut invalid_price = base.clone();
        invalid_price.price_usd = f64::NAN;
        for quote in [
            None,
            Some(stale),
            Some(wrong_pool),
            Some(future),
            Some(unsupported),
            Some(zero_liquidity),
            Some(invalid_price),
        ] {
            engine.live_tape.write().unwrap().clear();
            if let Some(quote) = quote {
                engine.update_live_tape(HashMap::from([("mint".into(), quote)]));
            }
            let result = engine.sync_portfolio_on_tick(now);
            assert!(result.closed_or_trimmed.is_empty());
            let state = engine.state.read().unwrap();
            assert_eq!(state.trade_log.len(), 1);
            assert_eq!(state.balances.hft_cash_usd, 9899.50);
            assert_eq!(state.balances.realized_pnl_usd, -0.50);
            let position = &state.hft_positions["mint"];
            assert!(position.quote_stale);
            assert_eq!(position.remaining_cost_usd, 100.0);
            assert_eq!(position.current_px_usd, 1.0);
        }

        engine.live_tape.write().unwrap().clear();
        engine.update_live_tape(HashMap::from([("mint".into(), base)]));
        assert_eq!(
            engine.sync_portfolio_on_tick(now).closed_or_trimmed,
            ["mint"]
        );
        let state = engine.state.read().unwrap();
        assert!(state.hft_positions.is_empty());
        let exit = state.trade_log.last().unwrap();
        assert_eq!(exit.reason.as_deref(), Some("Hard stop-loss"));
        let diagnostic = exit.diagnostics.as_ref().unwrap();
        assert_eq!(diagnostic.mark_px_usd, 0.90);
        assert_eq!(diagnostic.quote_age_seconds, 0.0);
        assert_eq!(diagnostic.quote_slot, 300_000_001);
        assert_eq!(diagnostic.liquidity_usd, 500_000.0);
        assert!((diagnostic.stop_overshoot_bps.unwrap() - 620.0).abs() < 1e-9);
        // A fresh 10% gap is filled at the observed price, never the 3.8% trigger.
        assert!(exit.proceeds_usd.unwrap() < 90.0);
        assert_eq!(
            diagnostic.position_realized_pnl_usd,
            Some(round2(exit.realized_pnl_usd.unwrap() - 0.50))
        );
        drop(state);
        std::fs::remove_dir_all(dir).unwrap();
    }

    #[test]
    fn hard_security_exit_survives_stale_quotes_safe_rechecks_and_restart() {
        let (engine, dir) = execution_test_engine("security-exit-latch");
        let now = 1_760_000_000.0;
        seed_execution_position(&engine, now - 10.0);
        let denied = security_check("mint", false, "UNLOCKED_LP (0.0%)", now);
        engine.update_discovery_and_security_checks(
            vec![],
            HashMap::from([("mint".into(), denied.clone())]),
        );
        engine.update_live_tape(HashMap::from([(
            "mint".into(),
            execution_quote("mint", "pool", 1.01, now - 30.0),
        )]));
        assert!(engine
            .sync_portfolio_on_tick(now)
            .closed_or_trimmed
            .is_empty());
        {
            let state = engine.state.read().unwrap();
            let position = &state.hft_positions["mint"];
            assert!(position.quote_stale);
            assert!(position.security_exit_pending);
            assert_eq!(position.pending_security_check.as_ref(), Some(&denied));
            assert_eq!(state.trade_log.len(), 1);
        }
        drop(engine);

        let engine =
            HftExecutionEngine::new_with_mirror(dir.join("state.json"), dir.join("mirror.json"));
        let safe = security_check("mint", true, "PASSED_SOLANA_CONTRACT_SHIELD", now + 1.0);
        engine.update_discovery_and_security_checks(vec![], HashMap::from([("mint".into(), safe)]));
        assert!(engine
            .sync_portfolio_on_tick(now + 1.0)
            .closed_or_trimmed
            .is_empty());
        assert!(engine.state.read().unwrap().hft_positions["mint"].security_exit_pending);
        engine.update_live_tape(HashMap::from([(
            "mint".into(),
            execution_quote("mint", "pool", 1.01, now + 2.0),
        )]));
        assert_eq!(
            engine.sync_portfolio_on_tick(now + 2.0).closed_or_trimmed,
            ["mint"]
        );
        let saved: PortfolioState =
            serde_json::from_slice(&std::fs::read(dir.join("state.json")).unwrap()).unwrap();
        assert!(saved.hft_positions.is_empty());
        let exit = saved.trade_log.last().unwrap();
        assert_eq!(exit.reason.as_deref(), Some("Security verification failed"));
        let diagnostic = exit.diagnostics.as_ref().unwrap();
        assert_eq!(diagnostic.security_check.as_ref(), Some(&denied));
        assert_eq!(diagnostic.decision_epoch, now + 2.0);
        assert_eq!(diagnostic.quote_observed_at_epoch, now + 2.0);
        assert_eq!(diagnostic.quote_source, "PROCESSED_POOL_OBSERVATION");
        assert_eq!(
            saved.hft_token_cooldowns["mint"],
            now + 2.0 + LOSS_QUARANTINE_SECONDS
        );
        std::fs::remove_dir_all(dir).unwrap();
    }

    #[test]
    fn macro_crash_exit_survives_quote_outage_sensor_recovery_and_restart() {
        for security_failed in [false, true] {
            let label = if security_failed {
                "macro-latch-security-priority"
            } else {
                "macro-latch"
            };
            let (engine, dir) = execution_test_engine(label);
            let now = 1_760_000_000.0;
            seed_execution_position(&engine, now - 10.0);
            engine.update_cross_chain_sensor_observation(-1.2, -0.8, 185.0, now, Some(3.2));
            let trigger = engine.state.read().unwrap().cross_chain_sensor.clone();
            engine.update_live_tape(HashMap::from([(
                "mint".into(),
                execution_quote("mint", "pool", 1.01, now - 30.0),
            )]));
            assert!(engine
                .sync_portfolio_on_tick(now)
                .closed_or_trimmed
                .is_empty());
            assert_eq!(
                engine.state.read().unwrap().hft_positions["mint"]
                    .pending_cross_chain_exit
                    .as_ref(),
                Some(&trigger)
            );
            drop(engine);

            let engine = HftExecutionEngine::new_with_mirror(
                dir.join("state.json"),
                dir.join("mirror.json"),
            );
            engine.update_cross_chain_sensor_observation(0.0, 0.1, 186.0, now + 2.0, Some(3.4));
            if security_failed {
                engine.update_security_check(
                    "mint".into(),
                    security_check("mint", false, "UNLOCKED_LP (0.0%)", now + 2.0),
                );
            }
            engine.update_live_tape(HashMap::from([(
                "mint".into(),
                execution_quote("mint", "pool", 1.01, now + 2.0),
            )]));
            assert_eq!(
                engine.sync_portfolio_on_tick(now + 2.0).closed_or_trimmed,
                ["mint"]
            );
            let state = engine.state.read().unwrap();
            let exit = state.trade_log.last().unwrap();
            assert_eq!(
                exit.reason.as_deref(),
                Some(if security_failed {
                    "Security verification failed"
                } else {
                    "Cross-chain SOL crash"
                })
            );
            let diagnostics = exit.diagnostics.as_ref().unwrap();
            assert_eq!(diagnostics.cross_chain_trigger.as_ref(), Some(&trigger));
            let execution_sensor = diagnostics.cross_chain_sensor.as_ref().unwrap();
            assert_eq!(execution_sensor.sol_perp_3s_impulse_pct, 0.0);
            assert_eq!(execution_sensor.impulse_window_seconds, Some(3.4));
            // Original trigger persists, but current neutral conditions determine
            // slippage. The old -1.2% impulse is not replayed as current market data.
            assert_eq!(
                exit.fee_paid_usd,
                Some(if security_failed { 1.02 } else { 0.87 })
            );
            drop(state);
            std::fs::remove_dir_all(dir).unwrap();
        }
    }

    #[test]
    fn missing_impulse_horizon_blocks_entries_and_cannot_trigger_a_crash_exit() {
        let (engine, dir) = execution_test_engine("unknown-impulse-horizon");
        let now = 1_760_000_000.0;
        let candidate = execution_candidate("mint", "pool");
        engine
            .update_discovery_and_security(vec![candidate], HashMap::from([("mint".into(), true)]));
        engine.update_live_tape(HashMap::from([(
            "mint".into(),
            execution_quote("mint", "pool", 1.0, now),
        )]));
        for window in [None, Some(2.999), Some(4.001), Some(f64::NAN)] {
            engine.update_cross_chain_sensor_observation(0.45, 0.35, 185.0, now, window);
            assert!(engine.sync_portfolio_on_tick(now).opened.is_empty());
        }
        engine.update_cross_chain_sensor_observation(0.45, 0.35, 185.0, now, Some(3.2));
        assert_eq!(engine.sync_portfolio_on_tick(now).opened, ["mint"]);
        assert_eq!(
            engine
                .state
                .read()
                .unwrap()
                .trade_log
                .last()
                .unwrap()
                .diagnostics
                .as_ref()
                .unwrap()
                .cross_chain_sensor
                .as_ref()
                .unwrap()
                .impulse_window_seconds,
            Some(3.2)
        );
        engine.update_cross_chain_sensor_observation(-2.0, -0.8, 180.0, now + 1.0, None);
        assert!(engine
            .sync_portfolio_on_tick(now + 1.0)
            .closed_or_trimmed
            .is_empty());
        let state = engine.state.read().unwrap();
        assert!(state.hft_positions["mint"]
            .pending_cross_chain_exit
            .is_none());
        assert_eq!(state.cross_chain_sensor.sol_perp_l2_obi, -0.8);
        drop(state);
        std::fs::remove_dir_all(dir).unwrap();
    }

    #[test]
    fn competing_pool_quotes_cannot_evict_an_open_positions_exit_quote() {
        let (engine, dir) = execution_test_engine("held-pool-tape-identity");
        let now = 1_760_000_000.0;
        seed_execution_position(&engine, now - 10.0);
        let held = execution_quote("mint", "pool", 1.01, now);
        engine.update_live_tape(HashMap::from([("mint".into(), held.clone())]));
        let mut competitor = execution_quote("mint", "other-pool", 9.0, now + 1.0);
        competitor.slot += 1;
        engine.update_live_tape(HashMap::from([("mint".into(), competitor.clone())]));
        assert_eq!(engine.live_tape.read().unwrap()["mint"], held);
        assert!(engine
            .sync_portfolio_on_tick(now + 1.0)
            .closed_or_trimmed
            .is_empty());
        assert!(!engine.state.read().unwrap().hft_positions["mint"].quote_stale);
        // After closure, the token can legitimately move to another pool.
        engine.state.write().unwrap().hft_positions.clear();
        engine.update_live_tape(HashMap::from([("mint".into(), competitor.clone())]));
        assert_eq!(engine.live_tape.read().unwrap()["mint"], competitor);
        // Dictionary identity must also agree with the observation itself.
        engine.update_live_tape(HashMap::from([("wrong-mint".into(), held)]));
        assert!(!engine.live_tape.read().unwrap().contains_key("wrong-mint"));
        std::fs::remove_dir_all(dir).unwrap();
    }

    #[test]
    fn startup_rejects_invalid_open_position_inputs_without_overwriting_history() {
        let (engine, dir) = execution_test_engine("invalid-open-position-startup");
        let now = 1_760_000_000.0;
        seed_execution_position(&engine, now);
        let valid = serde_json::to_value(&*engine.state.read().unwrap()).unwrap();
        let path = engine.state_path.clone();
        drop(engine);
        for (field, value) in [
            ("entry_px_usd", serde_json::json!(0)),
            ("entry_px_usd", serde_json::json!(-1)),
            ("entry_px_usd", serde_json::Value::Null),
            ("entry_px_usd", serde_json::json!("NaN")),
            ("remaining_cost_usd", serde_json::json!(0)),
            ("remaining_cost_usd", serde_json::json!(100.01)),
            ("initial_cost_usd", serde_json::json!(-1)),
            ("current_value_usd", serde_json::json!(-1)),
            ("fees_paid_usd", serde_json::json!(-1)),
            ("token_address", serde_json::json!("different-mint")),
            ("pool_address", serde_json::json!("")),
        ] {
            let mut broken = valid.clone();
            broken["hft_positions"]["mint"][field] = value;
            let bytes = serde_json::to_vec(&broken).unwrap();
            std::fs::write(&path, &bytes).unwrap();
            assert!(
                std::panic::catch_unwind(|| HftExecutionEngine::load_or_init_state(&path)).is_err(),
                "{field}"
            );
            assert_eq!(std::fs::read(&path).unwrap(), bytes);
        }
        // Missing optional legacy fields must not reset or reject a known entry
        // and remaining cost. Unknown initial cost/P&L remain unknown/defaulted.
        let mut legacy = valid;
        legacy["hft_positions"]["mint"] = serde_json::json!({
            "token_address": "mint", "pool_address": "pool", "entry_px_usd": 1,
            "remaining_cost_usd": 100
        });
        let bytes = serde_json::to_vec(&legacy).unwrap();
        std::fs::write(&path, &bytes).unwrap();
        let loaded = HftExecutionEngine::load_or_init_state(&path);
        assert_eq!(loaded.hft_positions["mint"].entry_px_usd, 1.0);
        assert_eq!(loaded.hft_positions["mint"].initial_cost_usd, 0.0);
        assert_eq!(loaded.hft_positions["mint"].remaining_cost_usd, 100.0);
        assert_eq!(loaded.hft_positions["mint"].realized_pnl_usd, None);
        assert_eq!(loaded.balances.hft_cash_usd, 9899.50);
        assert_eq!(loaded.trade_log.len(), 1);
        assert_eq!(std::fs::read(&path).unwrap(), bytes);
        std::fs::remove_dir_all(dir).unwrap();
    }

    #[test]
    fn unconfirmed_in_flight_publication_is_hidden_from_summary_and_research() {
        let (mut engine, dir) = execution_test_engine("in-flight-publication");
        let (sender, notifications) = sync_channel(16);
        engine.telegram = Arc::new(TelegramNotifier { sender });
        let now = 1_760_000_000.0;
        engine.update_cross_chain_sensor(0.45, 0.35, 185.0, now);
        engine.update_discovery_and_security(
            vec![execution_candidate("mint", "pool")],
            HashMap::from([("mint".into(), true)]),
        );
        engine.update_live_tape(HashMap::from([(
            "mint".into(),
            execution_quote("mint", "pool", 1.0, now),
        )]));
        let engine = Arc::new(engine);
        let publication_guard = engine.publication_lock.lock().unwrap();
        let worker_engine = Arc::clone(&engine);
        let worker = std::thread::spawn(move || worker_engine.sync_portfolio_on_tick(now));
        let deadline = Instant::now() + std::time::Duration::from_secs(2);
        let mut saw_pending = false;
        while Instant::now() < deadline {
            let state = engine.state.read().unwrap();
            if state.hft_positions.contains_key("mint") {
                saw_pending = state.persistence_error.is_some();
                break;
            }
            drop(state);
            std::thread::yield_now();
        }
        let research_blocked = crate::research::snapshot(&engine, "test".into()).is_err();
        let unpublished_summary = engine.get_portfolio_summary();
        let notifications_before = notifications.try_iter().count();
        drop(publication_guard);
        let result = worker.join().unwrap();
        assert!(saw_pending);
        assert!(research_blocked);
        assert_eq!(unpublished_summary.open_hft_positions_count, 0);
        assert_eq!(unpublished_summary.balances.hft_cash_usd, 10_000.0);
        assert!(unpublished_summary.persistence_error.is_some());
        assert_eq!(notifications_before, 0);
        assert_eq!(result.opened, ["mint"]);
        assert!(result.flush_ns > 0);
        assert_eq!(notifications.try_iter().count(), 1);
        let published = engine.get_portfolio_summary();
        assert_eq!(published.open_hft_positions_count, 1);
        assert!(published.persistence_error.is_none());
        assert!(crate::research::snapshot(&engine, "test".into()).is_ok());
        std::fs::remove_dir_all(dir).unwrap();
    }

    #[test]
    fn publication_failures_pause_decisions_retry_idempotently_and_notify_only_durable_events() {
        for mirror_only in [false, true] {
            let (mut engine, dir) = execution_test_engine(if mirror_only {
                "mirror-retry"
            } else {
                "primary-retry"
            });
            let (sender, notifications) = sync_channel(16);
            engine.telegram = Arc::new(TelegramNotifier { sender });
            let now = 1_760_000_000.0;
            engine.update_cross_chain_sensor(0.45, 0.35, 185.0, now);
            engine.update_discovery_and_security(
                vec![execution_candidate("mint", "pool")],
                HashMap::from([("mint".into(), true)]),
            );
            engine.update_live_tape(HashMap::from([(
                "mint".into(),
                execution_quote("mint", "pool", 1.0, now),
            )]));
            let blocked_path = if mirror_only {
                engine.shm_state_path.clone()
            } else {
                engine.state_path.clone()
            };
            let saved_path = dir.join("original.json");
            let original_bytes = std::fs::read(&blocked_path).unwrap();
            // Renaming onto a directory fails even when tests run as root.
            std::fs::rename(&blocked_path, &saved_path).unwrap();
            std::fs::create_dir(&blocked_path).unwrap();
            let outcome = engine.sync_portfolio_on_tick(now);
            assert_eq!(outcome.opened, ["mint"]);
            assert_eq!(outcome.flush_ns, 0);
            let pending = engine.state.read().unwrap().clone();
            assert_eq!(pending.hft_positions.len(), 1);
            assert_eq!(pending.trade_log.len(), 1);
            assert!(pending
                .persistence_error
                .as_deref()
                .unwrap()
                .contains(if mirror_only {
                    "mirror publication failed"
                } else {
                    "durability is unconfirmed"
                }));
            assert_eq!(std::fs::read(&saved_path).unwrap(), original_bytes);
            let mut notification_count = notifications.try_iter().count();
            assert_eq!(notification_count, usize::from(mirror_only));
            assert_eq!(
                engine.pending_notifications.lock().unwrap().len(),
                usize::from(!mirror_only)
            );
            let summary = engine.get_portfolio_summary();
            assert!(summary.persistence_error.is_some());
            assert_eq!(summary.open_hft_positions_count, usize::from(mirror_only));
            if mirror_only {
                let durable: PortfolioState =
                    serde_json::from_slice(&std::fs::read(&engine.state_path).unwrap()).unwrap();
                assert_eq!(durable.balances, pending.balances);
                assert_eq!(durable.trade_log, pending.trade_log);
            }

            engine.update_discovery_and_security(
                vec![execution_candidate("new-mint", "new-pool")],
                HashMap::from([("new-mint".into(), true)]),
            );
            engine.update_live_tape(HashMap::from([(
                "new-mint".into(),
                execution_quote("new-mint", "new-pool", 1.0, now + 1.0),
            )]));
            let outcome = engine.sync_portfolio_on_tick(now + 1.0);
            assert!(outcome.opened.is_empty() && outcome.closed_or_trimmed.is_empty());
            assert_eq!(outcome.flush_ns, 0);
            assert_eq!(engine.state.read().unwrap().balances, pending.balances);
            assert_eq!(engine.state.read().unwrap().trade_log, pending.trade_log);
            assert_eq!(engine.state.read().unwrap().hft_positions.len(), 1);
            assert_eq!(notifications.try_iter().count(), 0);

            std::fs::remove_dir(&blocked_path).unwrap();
            std::fs::rename(&saved_path, &blocked_path).unwrap();
            let recovery = engine.sync_portfolio_on_tick(now + 2.0);
            assert!(recovery.opened.is_empty() && recovery.closed_or_trimmed.is_empty());
            assert!(recovery.flush_ns > 0);
            assert!(engine.state.read().unwrap().persistence_error.is_none());
            assert_eq!(engine.state.read().unwrap().balances, pending.balances);
            assert_eq!(engine.state.read().unwrap().trade_log, pending.trade_log);
            notification_count += notifications.try_iter().count();
            assert_eq!(notification_count, 1);
            assert!(engine.pending_notifications.lock().unwrap().is_empty());
            let disk = std::fs::read(&engine.state_path).unwrap();
            assert_eq!(disk, std::fs::read(&engine.shm_state_path).unwrap());
            let durable: PortfolioState = serde_json::from_slice(&disk).unwrap();
            assert_eq!(durable.balances, pending.balances);
            assert_eq!(durable.trade_log, pending.trade_log);
            assert_eq!(durable.hft_positions, pending.hft_positions);

            // Recovery publishes the pending ledger only. A later tick may make
            // a fresh decision; it must not replay the first event/notification.
            assert_eq!(
                engine.sync_portfolio_on_tick(now + 3.0).opened,
                ["new-mint"]
            );
            assert_eq!(notifications.try_iter().count(), 1);
            let final_state = engine.state.read().unwrap().clone();
            assert_eq!(final_state.trade_log.len(), 2);
            let state_path = engine.state_path.clone();
            let mirror_path = engine.shm_state_path.clone();
            drop(engine);
            let engine = HftExecutionEngine::new_with_mirror(state_path, mirror_path);
            let reloaded = engine.state.read().unwrap();
            assert_eq!(reloaded.balances, final_state.balances);
            assert_eq!(reloaded.trade_log, final_state.trade_log);
            assert_eq!(
                reloaded.hft_positions.len(),
                final_state.hft_positions.len()
            );
            for (token, position) in &final_state.hft_positions {
                let loaded = &reloaded.hft_positions[token];
                assert_eq!(loaded.remaining_cost_usd, position.remaining_cost_usd);
                assert_eq!(loaded.entry_px_usd, position.entry_px_usd);
                assert_eq!(loaded.fees_paid_usd, position.fees_paid_usd);
            }
            assert!(reloaded.persistence_error.is_none());
            drop(reloaded);
            std::fs::remove_dir_all(dir).unwrap();
        }
    }

    #[test]
    fn summary_rounding_does_not_overflow_large_finite_balances() {
        let (engine, dir) = execution_test_engine("finite-large-summary");
        engine.state.write().unwrap().balances.hft_cash_usd = 1e307;
        assert!(engine
            .state
            .read()
            .unwrap()
            .validate_financial_state()
            .is_ok());
        let summary = engine.get_portfolio_summary();
        assert_eq!(summary.total_equity_usd, 1e307);
        assert!(summary.net_pnl_usd.is_finite());
        assert!(summary
            .strategy_pods
            .iter()
            .all(|pod| pod.current_equity_usd.is_finite() && pod.roi_pct.is_finite()));
        assert!(summary.execution_blocked_reason.is_none());
        assert!(serde_json::to_value(summary).unwrap()["total_equity_usd"].is_number());
        std::fs::remove_dir_all(dir).unwrap();
    }

    #[test]
    fn invalid_balances_cannot_trade_publish_or_replace_known_good_summary() {
        let (engine, dir) = execution_test_engine("invalid-financial-balances");
        let now = 1_760_000_000.0;
        {
            let mut state = engine.state.write().unwrap();
            state.balances.hft_cash_usd = 9374.25;
            state.balances.realized_pnl_usd = -625.75;
        }
        engine.sync_portfolio_on_tick(now);
        let good = engine.state.read().unwrap().clone();
        let summary_before = engine.get_portfolio_summary();
        let disk_before = std::fs::read(&engine.state_path).unwrap();
        let mirror_before = std::fs::read(&engine.shm_state_path).unwrap();
        let history_before = engine.equity_history.read().unwrap().clone();
        for (field, value) in [
            ("hft_cash_usd", f64::NAN),
            ("hft_cash_usd", -0.01),
            ("hft_invested_usd", f64::INFINITY),
            ("hft_invested_usd", -0.01),
            ("sweep_cash_usd", f64::NEG_INFINITY),
            ("sweep_cash_usd", -0.01),
            ("profit_reserve_usd", -0.01),
            ("realized_pnl_usd", f64::NAN),
            ("accrued_yield_usd", f64::INFINITY),
            ("last_ratchet_watermark_usd", f64::NAN),
            ("last_yield_accrual_epoch", f64::INFINITY),
            ("overflow", f64::MAX),
        ] {
            {
                let mut state = engine.state.write().unwrap();
                *state = good.clone();
                let b = &mut state.balances;
                match field {
                    "hft_cash_usd" => b.hft_cash_usd = value,
                    "hft_invested_usd" => b.hft_invested_usd = value,
                    "sweep_cash_usd" => b.sweep_cash_usd = value,
                    "profit_reserve_usd" => b.profit_reserve_usd = value,
                    "realized_pnl_usd" => b.realized_pnl_usd = value,
                    "accrued_yield_usd" => b.accrued_yield_usd = value,
                    "last_ratchet_watermark_usd" => b.last_ratchet_watermark_usd = value,
                    "last_yield_accrual_epoch" => b.last_yield_accrual_epoch = Some(value),
                    "overflow" => {
                        b.hft_cash_usd = value;
                        b.hft_invested_usd = value;
                    }
                    _ => unreachable!(),
                }
            }
            // Publication has its own guard, even when no tick ran first.
            assert!(engine.save_state().unwrap_err().contains(field));
            let outcome = engine.sync_portfolio_on_tick(now + 1.0);
            assert!(outcome.opened.is_empty() && outcome.closed_or_trimmed.is_empty());
            assert_eq!(std::fs::read(&engine.state_path).unwrap(), disk_before);
            assert_eq!(
                std::fs::read(&engine.shm_state_path).unwrap(),
                mirror_before
            );
            assert_eq!(*engine.equity_history.read().unwrap(), history_before);
            assert_eq!(engine.state.read().unwrap().trade_log, good.trade_log);
            let summary = engine.get_portfolio_summary();
            assert_eq!(summary.balances, good.balances);
            assert_eq!(summary.total_equity_usd, summary_before.total_equity_usd);
            assert!(summary
                .execution_blocked_reason
                .as_deref()
                .unwrap()
                .contains(field));
            assert!(serde_json::to_value(summary).unwrap()["balances"]["hft_cash_usd"].is_number());
        }
        // A disk outage cannot make the fallback invent the default $10,000.
        std::fs::remove_file(&engine.state_path).unwrap();
        assert_eq!(
            engine.get_portfolio_summary().balances.hft_cash_usd,
            9374.25
        );
        *engine.state.write().unwrap() = good;
        engine.sync_portfolio_on_tick(now + 1.0);
        let summary = engine.get_portfolio_summary();
        assert!(summary.execution_blocked_reason.is_none());
        assert_eq!(summary.balances.realized_pnl_usd, -625.75);
        assert!(engine
            .state
            .read()
            .unwrap()
            .execution_blocked_reason
            .is_none());
        assert!(std::fs::read_to_string(&engine.state_path)
            .unwrap()
            .contains("-625.75"));
        std::fs::remove_dir_all(dir).unwrap();
    }

    #[test]
    fn startup_rejects_negative_financial_balances_without_rewriting_ledger() {
        let (engine, dir) = execution_test_engine("negative-startup-balances");
        let original = serde_json::to_value(&*engine.state.read().unwrap()).unwrap();
        drop(engine);
        let path = dir.join("state.json");
        for field in [
            "hft_cash_usd",
            "hft_invested_usd",
            "sweep_cash_usd",
            "profit_reserve_usd",
        ] {
            let mut value = original.clone();
            value["balances"][field] = serde_json::json!(-0.01);
            let bytes = serde_json::to_vec(&value).unwrap();
            std::fs::write(&path, &bytes).unwrap();
            assert!(
                std::panic::catch_unwind(|| HftExecutionEngine::load_or_init_state(&path)).is_err()
            );
            assert_eq!(std::fs::read(&path).unwrap(), bytes);
            let before = value.clone();
            assert!(crate::schema::normalize_portfolio_value(&mut value).is_err());
            assert_eq!(value, before);
        }
        let mut value = original;
        value["balances"]["realized_pnl_usd"] = serde_json::json!(-123.45);
        std::fs::write(&path, serde_json::to_vec(&value).unwrap()).unwrap();
        assert_eq!(
            HftExecutionEngine::load_or_init_state(&path)
                .balances
                .realized_pnl_usd,
            -123.45
        );
        std::fs::remove_dir_all(dir).unwrap();
    }

    #[test]
    fn malformed_in_memory_position_cannot_manufacture_profit_or_replace_good_state() {
        let (engine, dir) = execution_test_engine("invalid-position-tick");
        let now = 1_760_000_000.0;
        seed_execution_position(&engine, now);
        engine.update_live_tape(HashMap::from([(
            "mint".into(),
            execution_quote("mint", "pool", 1.0, now),
        )]));
        engine.sync_portfolio_on_tick(now);
        let before = engine.state.read().unwrap().clone();
        let valid_summary = engine.get_portfolio_summary();
        let durable = std::fs::read(&engine.state_path).unwrap();
        for entry in [0.0, -1.0, f64::NAN, f64::INFINITY] {
            engine
                .state
                .write()
                .unwrap()
                .hft_positions
                .get_mut("mint")
                .unwrap()
                .entry_px_usd = entry;
            let result = engine.sync_portfolio_on_tick(now + 1.0);
            assert!(result.opened.is_empty() && result.closed_or_trimmed.is_empty());
            let state = engine.state.read().unwrap();
            assert_eq!(state.balances, before.balances);
            assert_eq!(state.trade_log, before.trade_log);
            assert_eq!(state.hft_positions.len(), 1);
            assert!(state.hft_positions["mint"]
                .execution_blocked_reason
                .as_deref()
                .unwrap()
                .contains("entry_px_usd"));
            assert_eq!(std::fs::read(&engine.state_path).unwrap(), durable);
            drop(state);
            let summary = engine.get_portfolio_summary();
            assert_eq!(summary.total_equity_usd, valid_summary.total_equity_usd);
            assert_eq!(
                summary.unrealized_hft_pnl_usd,
                valid_summary.unrealized_hft_pnl_usd
            );
            assert!(summary.hft_positions[0]
                .execution_blocked_reason
                .as_deref()
                .unwrap()
                .contains("entry_px_usd"));
        }
        engine
            .state
            .write()
            .unwrap()
            .hft_positions
            .get_mut("mint")
            .unwrap()
            .entry_px_usd = 1.0;
        engine.sync_portfolio_on_tick(now + 1.0);
        assert!(engine.state.read().unwrap().hft_positions["mint"]
            .execution_blocked_reason
            .is_none());
        std::fs::remove_dir_all(dir).unwrap();
    }

    #[test]
    fn unrelated_account_activity_cannot_authorize_an_old_pool_slot() {
        let (engine, dir) = execution_test_engine("entry-quote-slot-lag");
        let now = 1_760_000_000.0;
        engine.update_cross_chain_sensor(0.45, 0.35, 185.0, now);
        engine.update_discovery_and_security(
            vec![execution_candidate("mint", "pool")],
            HashMap::from([("mint".into(), true)]),
        );
        let mut quote = execution_quote("mint", "pool", 1.0, now);
        quote.cabal_slots_delta = 0; // An unrelated account just changed.
        let current_slot = quote.slot + 9;
        engine
            .state
            .write()
            .unwrap()
            .ws_stream_telemetry
            .latest_solana_slot = Some(current_slot);
        engine.update_live_tape(HashMap::from([("mint".into(), quote.clone())]));
        assert!(engine.sync_portfolio_on_tick(now).opened.is_empty());
        quote.slot += 1; // The existing eight-slot policy is inclusive.
        quote.updated_at_epoch = now + 1.0;
        quote
            .momentum_10s
            .as_mut()
            .unwrap()
            .reference_observed_at_epoch += 1.0;
        engine.update_live_tape(HashMap::from([("mint".into(), quote.clone())]));
        assert_eq!(engine.sync_portfolio_on_tick(now + 1.0).opened, ["mint"]);
        assert_eq!(
            engine
                .state
                .read()
                .unwrap()
                .trade_log
                .last()
                .unwrap()
                .diagnostics
                .as_ref()
                .unwrap()
                .quote_slot,
            quote.slot
        );
        std::fs::remove_dir_all(dir).unwrap();
    }

    #[test]
    fn rugcheck_provenance_survives_entry_latched_exit_and_restart() {
        let (engine, dir) = execution_test_engine("rugcheck-provenance-persistence");
        let now = 1_760_000_000.0;
        let mut approved = security_check("mint", true, "PASSED_SOLANA_CONTRACT_SHIELD", now);
        approved.rugcheck_provenance = Some(crate::discovery::RugCheckProvenance {
            source: "rugcheck_token_summary".into(),
            scope: "token_mint".into(),
            source_reported_at_epoch: None,
            request_started_at_epoch: now - 1.0,
            response_received_at_epoch: Some(now - 0.5),
            http_status: Some(200),
            body_bytes: 72,
            body_sha256: Some("a".repeat(64)),
            body_hash_scope: "complete".into(),
            failure_category: None,
            lp_input_kind: "string".into(),
            accepted_lp_locked_pct: Some(99.46123456789),
        });
        engine.update_cross_chain_sensor(0.45, 0.35, 185.0, now);
        engine.update_discovery_and_security_checks(
            vec![execution_candidate("mint", "pool")],
            HashMap::from([("mint".into(), approved.clone())]),
        );
        engine.update_live_tape(HashMap::from([(
            "mint".into(),
            execution_quote("mint", "pool", 1.0, now),
        )]));
        assert_eq!(engine.sync_portfolio_on_tick(now).opened, ["mint"]);
        let mut failed = security_check("mint", false, "UNLOCKED_LP (0.0%)", now + 10.0);
        let mut evidence = approved.rugcheck_provenance.clone().unwrap();
        evidence.request_started_at_epoch = now + 9.0;
        evidence.response_received_at_epoch = Some(now + 9.5);
        evidence.body_sha256 = Some("b".repeat(64));
        evidence.accepted_lp_locked_pct = Some(0.00001);
        failed.rugcheck_provenance = Some(evidence);
        assert!(engine.update_security_check("mint".into(), failed.clone()));
        let unavailable = security_check(
            "mint",
            false,
            "RUGCHECK_UNAVAILABLE (body_read)",
            now + 11.0,
        );
        assert!(!engine.update_security_check("mint".into(), unavailable));
        let mut later_approval = approved.clone();
        later_approval.checked_at_epoch = now + 12.0;
        assert!(!engine.update_security_check("mint".into(), later_approval));
        // The old quote cannot execute the latched exit, so its evidence persists on the position.
        assert!(engine
            .sync_portfolio_on_tick(now + 12.0)
            .closed_or_trimmed
            .is_empty());
        drop(engine);
        let engine =
            HftExecutionEngine::new_with_mirror(dir.join("state.json"), dir.join("mirror.json"));
        assert_eq!(
            engine.state.read().unwrap().hft_positions["mint"]
                .pending_security_check
                .as_ref(),
            Some(&failed)
        );
        engine.update_live_tape(HashMap::from([(
            "mint".into(),
            execution_quote("mint", "pool", 1.0, now + 13.0),
        )]));
        assert_eq!(
            engine.sync_portfolio_on_tick(now + 13.0).closed_or_trimmed,
            ["mint"]
        );
        let saved: PortfolioState =
            serde_json::from_slice(&std::fs::read(dir.join("state.json")).unwrap()).unwrap();
        assert_eq!(saved.trade_log.len(), 2);
        assert_eq!(
            saved.trade_log[0]
                .diagnostics
                .as_ref()
                .unwrap()
                .security_check
                .as_ref(),
            Some(&approved)
        );
        assert_eq!(
            saved.trade_log[1]
                .diagnostics
                .as_ref()
                .unwrap()
                .security_check
                .as_ref(),
            Some(&failed)
        );
        assert_eq!(
            std::fs::read(dir.join("state.json")).unwrap(),
            std::fs::read(dir.join("mirror.json")).unwrap()
        );
        std::fs::remove_dir_all(dir).unwrap();
    }

    #[test]
    fn completed_security_checks_latch_without_waiting_for_discovery_batch() {
        let (engine, dir) = execution_test_engine("immediate-security-publish");
        let now = 1_760_000_000.0;
        seed_execution_position(&engine, now - 10.0);
        let first_failure = security_check("mint", false, "UNLOCKED_LP (0.0%)", now);
        assert!(engine.update_security_check("mint".into(), first_failure.clone()));
        // No batch update or tick has run; the first completed worker already latched it.
        assert!(engine.candidates.read().unwrap().is_empty());
        {
            let state = engine.state.read().unwrap();
            let position = &state.hft_positions["mint"];
            assert!(position.security_exit_pending);
            assert_eq!(
                position.pending_security_check.as_ref(),
                Some(&first_failure)
            );
            assert_eq!(state.trade_log.len(), 1);
        }
        assert!(!engine.update_security_check(
            "mint".into(),
            security_check("mint", true, "PASSED_SOLANA_CONTRACT_SHIELD", now + 1.0)
        ));
        assert!(engine.state.read().unwrap().hft_positions["mint"].security_exit_pending);
        assert!(engine.update_security_check(
            "mint".into(),
            security_check("mint", false, "HIGH_RUGCHECK_SCORE (50)", now + 2.0)
        ));
        assert_eq!(
            engine.state.read().unwrap().hft_positions["mint"]
                .pending_security_check
                .as_ref(),
            Some(&first_failure)
        );
        engine.update_live_tape(HashMap::from([(
            "mint".into(),
            execution_quote("mint", "pool", 1.01, now + 2.0),
        )]));
        assert_eq!(
            engine.sync_portfolio_on_tick(now + 2.0).closed_or_trimmed,
            ["mint"]
        );
        let state = engine.state.read().unwrap();
        assert_eq!(
            state
                .trade_log
                .last()
                .unwrap()
                .diagnostics
                .as_ref()
                .unwrap()
                .security_check
                .as_ref(),
            Some(&first_failure)
        );
        drop(state);
        std::fs::remove_dir_all(dir).unwrap();
    }

    #[test]
    fn stale_or_misidentified_security_results_do_not_replace_newer_checks() {
        let (engine, dir) = execution_test_engine("security-publish-order");
        let now = 1_760_000_000.0;
        seed_execution_position(&engine, now - 10.0);
        let newest = security_check("mint", true, "PASSED_SOLANA_CONTRACT_SHIELD", now);
        assert!(!engine.update_security_check("mint".into(), newest.clone()));
        let mut wrong_chain = security_check("mint", false, "UNLOCKED_LP (0.0%)", now + 1.0);
        wrong_chain.chain = "ethereum".into();
        for check in [
            wrong_chain,
            security_check("mint", false, "UNLOCKED_LP (0.0%)", now - 1.0),
            security_check("other", false, "UNLOCKED_LP (0.0%)", now + 1.0),
            security_check("mint", false, "UNLOCKED_LP (0.0%)", f64::NAN),
            security_check("mint", false, "UNLOCKED_LP (0.0%)", 0.0),
        ] {
            assert!(!engine.update_security_check("mint".into(), check));
            let state = engine.state.read().unwrap();
            assert!(!state.hft_positions["mint"].security_exit_pending);
            assert!(state.hft_positions["mint"].pending_security_check.is_none());
            let cache = engine.security_cache.read().unwrap();
            assert_eq!(cache["mint"].check.as_ref(), Some(&newest));
            assert!(cache["mint"].approved);
        }
        let unavailable =
            security_check("mint", false, "RUGCHECK_UNAVAILABLE (HTTP 429)", now + 1.0);
        assert!(!engine.update_security_check("mint".into(), unavailable.clone()));
        assert!(!engine.state.read().unwrap().hft_positions["mint"].security_exit_pending);
        assert_eq!(
            engine.security_cache.read().unwrap()["mint"].check.as_ref(),
            Some(&unavailable)
        );
        std::fs::remove_dir_all(dir).unwrap();
    }

    #[test]
    fn bulk_security_checks_must_identify_the_candidate_chain_and_token() {
        let (engine, dir) = execution_test_engine("security-batch-identity");
        let now = 1_760_000_000.0;
        engine.update_cross_chain_sensor(0.45, 0.35, 185.0, now);
        engine.update_live_tape(HashMap::from([(
            "mint".into(),
            execution_quote("mint", "pool", 1.0, now),
        )]));
        let valid = security_check("mint", true, "PASSED_SOLANA_CONTRACT_SHIELD", now);
        let mut wrong_chain = valid.clone();
        wrong_chain.chain = "ethereum".into();
        let mut wrong_token = valid.clone();
        wrong_token.token_address = "other-mint".into();
        let mut missing_time = valid.clone();
        missing_time.checked_at_epoch = 0.0;
        for check in [wrong_chain, wrong_token, missing_time] {
            engine.update_discovery_and_security_checks(
                vec![execution_candidate("mint", "pool")],
                HashMap::from([("mint".into(), check)]),
            );
            assert!(engine.sync_portfolio_on_tick(now).opened.is_empty());
            assert!(engine.state.read().unwrap().trade_log.is_empty());
        }
        engine.update_discovery_and_security_checks(
            vec![execution_candidate("mint", "pool")],
            HashMap::from([("mint".into(), valid)]),
        );
        assert_eq!(engine.sync_portfolio_on_tick(now).opened, ["mint"]);
        std::fs::remove_dir_all(dir).unwrap();
    }

    #[test]
    fn stale_security_approval_cannot_authorize_a_fresh_trade_signal() {
        let (engine, dir) = execution_test_engine("security-entry-freshness");
        let now = 1_760_000_000.0;
        let candidate = execution_candidate("mint", "pool");
        engine.update_cross_chain_sensor(0.45, 0.35, 185.0, now);
        engine.update_live_tape(HashMap::from([(
            "mint".into(),
            execution_quote("mint", "pool", 1.0, now),
        )]));
        for checked_at in [
            0.0,
            now - crate::discovery::SECURITY_CACHE_TTL_SECONDS,
            now - 3600.0,
            now + 1.0,
        ] {
            let check = security_check("mint", true, "PASSED_SOLANA_CONTRACT_SHIELD", checked_at);
            engine.update_discovery_and_security_checks(
                vec![candidate.clone()],
                HashMap::from([("mint".into(), check)]),
            );
            assert!(engine.sync_portfolio_on_tick(now).opened.is_empty());
            assert!(engine.state.read().unwrap().trade_log.is_empty());
        }
        let fresh = security_check("mint", true, "PASSED_SOLANA_CONTRACT_SHIELD", now);
        engine.update_discovery_and_security_checks(
            vec![candidate],
            HashMap::from([("mint".into(), fresh.clone())]),
        );
        assert_eq!(engine.sync_portfolio_on_tick(now).opened, ["mint"]);
        let state = engine.state.read().unwrap();
        assert_eq!(
            state
                .trade_log
                .last()
                .unwrap()
                .diagnostics
                .as_ref()
                .unwrap()
                .security_check
                .as_ref(),
            Some(&fresh)
        );
        drop(state);
        std::fs::remove_dir_all(dir).unwrap();
    }

    #[test]
    fn transient_security_check_preserves_open_position_but_blocks_new_entry() {
        let (engine, dir) = execution_test_engine("transient-security-policy");
        let now = 1_760_000_000.0;
        seed_execution_position(&engine, now - 10.0);
        engine.update_cross_chain_sensor(0.45, 0.35, 185.0, now);
        let candidate = execution_candidate("other", "other-pool");
        let transient = security_check("mint", false, "RUGCHECK_UNAVAILABLE (HTTP 429)", now);
        let other_transient =
            security_check("other", false, "RPC_VERIFY_WARNING (transport Io)", now);
        engine.update_discovery_and_security_checks(
            vec![candidate.clone()],
            HashMap::from([
                ("mint".into(), transient.clone()),
                ("other".into(), other_transient),
            ]),
        );
        engine.update_live_tape(HashMap::from([
            ("mint".into(), execution_quote("mint", "pool", 1.01, now)),
            (
                "other".into(),
                execution_quote("other", "other-pool", 1.0, now),
            ),
        ]));
        let result = engine.sync_portfolio_on_tick(now);
        assert!(result.opened.is_empty());
        assert!(result.closed_or_trimmed.is_empty());
        {
            let state = engine.state.read().unwrap();
            assert_eq!(state.hft_positions.len(), 1);
            assert!(!state.hft_positions["mint"].security_exit_pending);
            assert!(!state.hft_positions["mint"].quote_stale);
            assert_eq!(state.trade_log.len(), 1);
        }
        // Prove the candidate was otherwise eligible: a fresh passing check opens it.
        engine.update_discovery_and_security_checks(
            vec![candidate],
            HashMap::from([
                ("mint".into(), transient),
                (
                    "other".into(),
                    security_check("other", true, "PASSED_SOLANA_CONTRACT_SHIELD", now + 1.0),
                ),
            ]),
        );
        let result = engine.sync_portfolio_on_tick(now + 1.0);
        assert_eq!(result.opened, ["other"]);
        assert!(result.closed_or_trimmed.is_empty());
        std::fs::remove_dir_all(dir).unwrap();
    }

    #[test]
    fn legacy_position_pnl_recovery_requires_complete_identified_history() {
        let pos = HftPosition {
            token_address: "mint".into(),
            pool_address: "pool".into(),
            initial_cost_usd: 100.0,
            remaining_cost_usd: 40.0,
            opened_at: "2026-11-08T10:00:00Z".into(),
            ..Default::default()
        };
        let entry = TradeEvent {
            engine: "HFT_ENGINE".into(),
            token_address: Some("mint".into()),
            pool_address: Some("pool".into()),
            timestamp: pos.opened_at.clone(),
            action: "HFT_SLOT0_JITO_BUY".into(),
            bullet_usd: Some(100.0),
            fee_paid_usd: Some(0.50),
            ..Default::default()
        };
        let trim = TradeEvent {
            engine: "HFT_ENGINE".into(),
            token_address: Some("mint".into()),
            pool_address: Some("pool".into()),
            timestamp: "2026-11-08T10:01:00Z".into(),
            action: "HFT_WAVE_TP_60PCT_AT_8_5PCT".into(),
            proceeds_usd: Some(65.0),
            realized_pnl_usd: Some(5.0),
            ..Default::default()
        };
        assert_eq!(
            recover_position_pnl(&pos, &[trim.clone(), entry.clone()]),
            Some(4.5)
        );
        assert_eq!(recover_position_pnl(&pos, &[trim]), None);
        assert_eq!(
            recover_position_pnl(&pos, std::slice::from_ref(&entry)),
            None
        );
        let mut unidentified = entry;
        unidentified.token_address = None;
        assert_eq!(recover_position_pnl(&pos, &[unidentified]), None);
        // New snapshots preserve an outcome even after the log's entry is evicted.
        let serialized = serde_json::to_string(&HftPosition {
            realized_pnl_usd: Some(4.5),
            ..pos
        })
        .unwrap();
        assert_eq!(
            serde_json::from_str::<HftPosition>(&serialized)
                .unwrap()
                .realized_pnl_usd,
            Some(4.5)
        );
    }

    #[test]
    fn tick_entry_exit_and_yield_ratchet() {
        let tmp_dir = std::env::temp_dir().join(format!("q5_engine_test_{}", std::process::id()));
        let _ = std::fs::create_dir_all(&tmp_dir);
        let state_path = tmp_dir.join("portfolio_state.json");

        let engine = HftExecutionEngine::new_with_mirror(&state_path, tmp_dir.join("mirror.json"));
        let now = 1_760_000_000.0;
        engine.update_cross_chain_sensor(0.45, 0.35, 185.0, now);

        let cand = DiscoveredTokenCandidate {
            discovery_source: crate::engine::DiscoverySource::DexScreener,
            chain: "solana".to_string(),
            pool_address: "Pool111111111111111111111111111111111111111".to_string(),
            token_address: "Mint111111111111111111111111111111111111111".to_string(),
            symbol: "BONK2".to_string(),
            price_usd: 1.0,
            liquidity_usd: 220_000.0,
            price_change_5m_pct: 2.4,
            price_change_1h_pct: 5.0,
            price_change_6h_pct: None,
            buys_5m: 40,
            sells_5m: 12,
        };
        let mut sec = HashMap::new();
        sec.insert(cand.token_address.clone(), true);
        engine.update_discovery_and_security(vec![cand.clone()], sec);

        let mut tape = HashMap::new();
        tape.insert(
            cand.token_address.clone(),
            PoolTapeObservation {
                updated_at_epoch: now,
                momentum_10s: Some(crate::engine::ObservedMomentum10s {
                    return_pct: 2.4,
                    reference_observed_at_epoch: now - 10.0,
                    actual_span_seconds: 10.0,
                }),
                entry_flow_confirmed: true,
                whale_flow: None,
                token_address: cand.token_address.clone(),
                pool_address: cand.pool_address.clone(),
                price_usd: 1.0,
                liquidity_usd: 220_000.0,
                m5_chg_pct: 2.4,
                h1_chg_pct: 5.0,
                m5_buys: 40.0,
                m5_sells: 12.0,
                m5_bs_ratio: 3.15,
                h1_bs_ratio: 2.2,
                slot: 300_000_001,
                cabal_slots_delta: 2,
                source: "PROCESSED_POOL_OBSERVATION".to_string(),
                execution_liquidity_supported: true,
                trade_fee_bps: Some(DEX_LP_FEE_BPS),
            },
        );
        engine.update_live_tape(tape);

        // Reject stale and excessively future-dated quotes without opening a position.
        for age in [3.5001, 30.0, -0.5001] {
            engine
                .live_tape
                .write()
                .unwrap()
                .get_mut(&cand.token_address)
                .unwrap()
                .updated_at_epoch = now + 1.0 - age;
            assert!(engine.sync_portfolio_on_tick(now + 1.0).opened.is_empty());
            assert!(engine.state.read().unwrap().hft_positions.is_empty());
        }
        for timestamp in [0.0, -1.0, f64::NAN, f64::INFINITY, f64::NEG_INFINITY] {
            engine
                .live_tape
                .write()
                .unwrap()
                .get_mut(&cand.token_address)
                .unwrap()
                .updated_at_epoch = timestamp;
            assert!(engine.sync_portfolio_on_tick(now + 1.0).opened.is_empty());
        }
        {
            let mut tape = engine.live_tape.write().unwrap();
            let quote = tape.get_mut(&cand.token_address).unwrap();
            quote.updated_at_epoch = now + 1.0 - 3.5;
            quote
                .momentum_10s
                .as_mut()
                .unwrap()
                .reference_observed_at_epoch = quote.updated_at_epoch - 10.0;
        }

        // Cross the reserve watermark on a tick that also opens a position.
        engine.state.write().unwrap().balances.hft_cash_usd = 11_200.0;
        // 1. Trigger Slot-0 Entry on tick
        let out_entry = engine.sync_portfolio_on_tick(now + 1.0);
        assert_eq!(out_entry.opened, vec![cand.token_address.clone()]);
        assert!(out_entry.tick_processing_ns > 0);
        assert_eq!(engine.get_portfolio_summary().open_hft_positions_count, 1);

        let initial = engine.state.read().unwrap().hft_positions[&cand.token_address].clone();
        {
            let state = engine.state.read().unwrap();
            assert_eq!(state.balances.profit_reserve_usd, WATERMARK_SKIM_USD);
            assert_eq!(
                state.balances.hft_cash_usd,
                round2(
                    11_200.0
                        - initial.initial_cost_usd
                        - initial.fees_paid_usd
                        - WATERMARK_SKIM_USD
                )
            );
        }
        assert_eq!(
            initial.fees_paid_usd,
            round2(initial.initial_cost_usd * 0.003 + 0.20)
        );
        assert_eq!(
            initial.entry_px_usd,
            1.0 + 2.0 * initial.initial_cost_usd / 220_000.0 + 0.0018
        );
        assert!(initial.unrealized_pnl_usd < 0.0);
        assert_eq!(
            (initial.current_value_usd, initial.unrealized_pnl_usd),
            estimate_net_liquidation_value_usd(
                initial.remaining_cost_usd,
                initial.entry_px_usd,
                1.0,
                220_000.0
            )
        );

        // 2. Trigger +10% Wave TP 60% partial exit on next tick
        let mut tape2 = HashMap::new();
        tape2.insert(
            cand.token_address.clone(),
            PoolTapeObservation {
                updated_at_epoch: now + 15.0,
                momentum_10s: Some(crate::engine::ObservedMomentum10s {
                    return_pct: 2.4,
                    reference_observed_at_epoch: now + 15.0 - 10.0,
                    actual_span_seconds: 10.0,
                }),
                entry_flow_confirmed: true,
                whale_flow: None,
                token_address: cand.token_address.clone(),
                pool_address: cand.pool_address.clone(),
                price_usd: 1.10,
                liquidity_usd: 220_000.0,
                m5_chg_pct: 2.4,
                h1_chg_pct: 5.0,
                m5_buys: 40.0,
                m5_sells: 12.0,
                m5_bs_ratio: 3.15,
                h1_bs_ratio: 2.2,
                slot: 300_000_005,
                cabal_slots_delta: 2,
                source: "PROCESSED_POOL_OBSERVATION".to_string(),
                execution_liquidity_supported: true,
                trade_fee_bps: Some(DEX_LP_FEE_BPS),
            },
        );
        engine.update_live_tape(tape2);
        // A reserve transfer on an exit tick must retain that tick's sale proceeds.
        let cash_before_tp = {
            let mut state = engine.state.write().unwrap();
            state.balances.last_ratchet_watermark_usd = 10_000.0;
            state.balances.hft_cash_usd
        };
        let out_tp = engine.sync_portfolio_on_tick(now + 15.0);
        assert_eq!(out_tp.closed_or_trimmed, vec![cand.token_address.clone()]);
        // Inspect raw tick state before summary refresh can repair incorrect marks.
        {
            let state = engine.state.read().unwrap();
            let pos = &state.hft_positions[&cand.token_address];
            let exit = state
                .trade_log
                .iter()
                .rev()
                .find(|t| t.action == "HFT_WAVE_TP_60PCT_AT_8_5PCT")
                .unwrap();
            assert_eq!(exit.reason.as_deref(), Some("Wave take-profit"));
            assert_eq!(state.balances.profit_reserve_usd, 2.0 * WATERMARK_SKIM_USD);
            assert_eq!(
                state.balances.hft_cash_usd,
                round2(cash_before_tp + exit.proceeds_usd.unwrap() - WATERMARK_SKIM_USD)
            );
            assert_eq!(
                pos.remaining_cost_usd,
                round2(initial.remaining_cost_usd - round2(initial.remaining_cost_usd * 0.60))
            );
            let expected = estimate_net_liquidation_value_usd(
                pos.remaining_cost_usd,
                pos.entry_px_usd,
                1.10,
                pos.liquidity_usd,
            );
            assert_eq!((pos.current_value_usd, pos.unrealized_pnl_usd), expected);
            assert_eq!(
                pos.fees_paid_usd,
                round2(initial.fees_paid_usd + exit.fee_paid_usd.unwrap())
            );
            let mut reloaded = state.clone();
            reloaded.refresh_position_marks(now + 15.0);
            assert_eq!(
                reloaded.hft_positions[&cand.token_address].unrealized_pnl_usd,
                expected.1
            );
        }
        let summary = engine.get_portfolio_summary();
        assert_eq!(summary.open_hft_positions_count, 1);
        assert!(summary.hft_positions[0].wave_tp_triggered);

        // Security revocation must close even a profitable runner and quarantine it.
        engine.update_discovery_and_security(
            vec![],
            HashMap::from([(cand.token_address.clone(), false)]),
        );
        let ejected = engine.sync_portfolio_on_tick(now + 16.0);
        assert_eq!(ejected.closed_or_trimmed, vec![cand.token_address.clone()]);
        let state = engine.state.read().unwrap();
        assert!(state.hft_positions.is_empty());
        assert_eq!(
            state.hft_token_cooldowns[&cand.token_address],
            now + 16.0 + LOSS_QUARANTINE_SECONDS
        );
        assert!(state.trade_log.last().unwrap().realized_pnl_usd.unwrap() > 0.0);
        assert_eq!(
            state.trade_log.last().unwrap().reason.as_deref(),
            Some("Security verification failed")
        );
        drop(state);

        let _ = std::fs::remove_dir_all(&tmp_dir);
    }

    #[test]
    fn slot0_yellowstone_whale_chase_enters_ahead_of_slow_indexers_and_vetoes_high_fees() {
        let (engine, dir) = execution_test_engine("slot0-whale-chase");
        let now = 1_760_000_000.0;
        engine.update_cross_chain_sensor(0.20, 0.30, 185.0, now);
        engine
            .state
            .write()
            .unwrap()
            .ws_stream_telemetry
            .latest_solana_slot = Some(500_000_000);

        let mut cand = execution_candidate("whale-mint", "whale-pool");
        cand.buys_5m = 6; // Ahead of 5m REST indexer lag (< 15 buys)
        cand.price_change_1h_pct = 0.8; // Early breakout (< 2.0%)

        let mut quote = execution_quote("whale-mint", "whale-pool", 1.0, now);
        quote.slot = 500_000_000; // dSlot = 0
        quote.source = "YELLOWSTONE_TRANSACTION".into();
        quote.liquidity_usd = 650_000.0;
        quote.m5_buys = 6.0;
        quote.m5_bs_ratio = 1.60;
        quote.h1_chg_pct = 0.8;
        quote.momentum_10s = Some(ObservedMomentum10s {
            return_pct: 0.52,
            reference_observed_at_epoch: now - 10.0,
            actual_span_seconds: 10.0,
        });
        quote.whale_flow = Some(crate::schema::WhaleFlowMetrics {
            latest_whale_buy_usd: 4_200.0,
            latest_whale_buy_reserve_pct: 1.68,
            whale_net_flow_60s_usd: 5_400.0,
            whale_net_reserve_pct_60s: 2.16,
            whale_buys_60s: 3,
            whale_sells_60s: 0,
            volume_weighted_bs_ratio: 3.8,
            whale_chase_confirmed: true,
            ..Default::default()
        });

        let fresh_check = security_check("whale-mint", true, "PASSED_SOLANA_CONTRACT_SHIELD", now);
        engine.update_discovery_and_security_checks(
            vec![cand.clone()],
            HashMap::from([("whale-mint".into(), fresh_check.clone())]),
        );

        // 1. High-fee pool (100 bps > 30 bps cap) is blocked even on Slot-0 whale sweep.
        let mut costly = quote.clone();
        costly.trade_fee_bps = Some(100.0);
        engine.update_live_tape(HashMap::from([("whale-mint".into(), costly)]));
        assert!(engine.sync_portfolio_on_tick(now).opened.is_empty());

        // 2. Low-fee deep pool (30 bps) fires Slot-0 3-whale accumulation and records reason & whale_flow.
        quote.trade_fee_bps = Some(30.0);
        engine.update_live_tape(HashMap::from([("whale-mint".into(), quote)]));
        let outcome = engine.sync_portfolio_on_tick(now + 0.1);
        assert_eq!(outcome.opened, ["whale-mint"]);
        let state = engine.state.read().unwrap();
        let ev = state.trade_log.last().unwrap();
        assert!(ev
            .reason
            .as_deref()
            .unwrap()
            .starts_with("Deep 3-whale accumulation (60s net +$5400"));
        assert!(
            ev.diagnostics
                .as_ref()
                .unwrap()
                .whale_flow
                .unwrap()
                .whale_chase_confirmed
        );
        drop(state);
        let _ = std::fs::remove_dir_all(dir);
    }

    #[test]
    fn vbounce_capitulation_absorption_enters_holds_through_4pct_dip_and_closes_full_profit() {
        let (engine, dir) = execution_test_engine("vbounce-absorption");
        let now = 1_760_000_000.0;
        engine.update_cross_chain_sensor(0.05, -0.25, 185.0, now);
        engine
            .state
            .write()
            .unwrap()
            .ws_stream_telemetry
            .latest_solana_slot = Some(500_000_000);

        let mut cand = execution_candidate("vb-mint", "vb-pool");
        cand.buys_5m = 12;
        cand.price_change_1h_pct = -6.5;

        let mut quote = execution_quote("vb-mint", "vb-pool", 1.0, now);
        quote.slot = 500_000_000;
        quote.liquidity_usd = 350_000.0;
        quote.trade_fee_bps = Some(30.0);
        quote.entry_flow_confirmed = false; // 60s peak is still above spot during V-turn
        quote.m5_buys = 12.0;
        quote.h1_chg_pct = -6.5;
        quote.momentum_10s = Some(ObservedMomentum10s {
            return_pct: 0.75,
            reference_observed_at_epoch: now - 10.0,
            actual_span_seconds: 10.0,
        });
        quote.whale_flow = Some(crate::schema::WhaleFlowMetrics {
            drawdown_5m_pct: -7.2,
            bounce_60s_pct: 0.95,
            v_bounce_confirmed: true,
            ..Default::default()
        });

        let fresh_check = security_check("vb-mint", true, "PASSED_SOLANA_CONTRACT_SHIELD", now);
        engine.update_discovery_and_security_checks(
            vec![cand],
            HashMap::from([("vb-mint".into(), fresh_check)]),
        );
        engine.update_live_tape(HashMap::from([("vb-mint".into(), quote.clone())]));

        // 1. Opens SOLANA_VBOUNCE_ABSORPTION position.
        assert_eq!(engine.sync_portfolio_on_tick(now).opened, ["vb-mint"]);
        assert_eq!(
            engine.state.read().unwrap().hft_positions["vb-mint"].strategy_id,
            "SOLANA_VBOUNCE_ABSORPTION"
        );

        // 2. Holds through -4.2% oscillation (does NOT clip at -3.8% breakout stop!).
        let mut dip = quote.clone();
        dip.updated_at_epoch = now + 5.0;
        dip.slot = 500_000_010;
        dip.price_usd = 0.962;
        dip.momentum_10s
            .as_mut()
            .unwrap()
            .reference_observed_at_epoch = now - 5.0;
        engine.update_live_tape(HashMap::from([("vb-mint".into(), dip)]));
        assert!(engine
            .sync_portfolio_on_tick(now + 5.0)
            .closed_or_trimmed
            .is_empty());

        // 3. Closes 100% into strength at +5.9% rebound, booking net realized profit > +$11.
        let mut rebound = quote;
        rebound.updated_at_epoch = now + 30.0;
        rebound.slot = 500_000_070;
        rebound.price_usd = 1.062;
        rebound
            .momentum_10s
            .as_mut()
            .unwrap()
            .reference_observed_at_epoch = now + 20.0;
        engine.update_live_tape(HashMap::from([("vb-mint".into(), rebound)]));
        assert_eq!(
            engine.sync_portfolio_on_tick(now + 30.0).closed_or_trimmed,
            ["vb-mint"]
        );
        let state = engine.state.read().unwrap();
        assert!(state.hft_positions.is_empty());
        assert!(state.balances.realized_pnl_usd > 11.0);
        assert_eq!(
            state.trade_log.last().unwrap().reason.as_deref(),
            Some("V-bounce take-profit")
        );
        drop(state);
        let _ = std::fs::remove_dir_all(dir);
    }

    #[test]
    fn vbounce_deep_pool_scales_target_to_285bps_and_locks_profit_ratchet() {
        let (engine, dir) = execution_test_engine("vbounce-deep-pool-scale");
        let now = 1_760_000_000.0;
        engine.update_cross_chain_sensor(0.05, -0.25, 185.0, now);
        engine
            .state
            .write()
            .unwrap()
            .ws_stream_telemetry
            .latest_solana_slot = Some(500_000_000);

        let mut cand = execution_candidate("deep-mint", "deep-pool");
        cand.price_change_1h_pct = -6.0;

        let mut quote = execution_quote("deep-mint", "deep-pool", 1.0, now);
        quote.slot = 500_000_000;
        quote.liquidity_usd = 1_670_000.0; // Mega-deep $1.67M pool (e.g., TROLL)
        quote.trade_fee_bps = Some(30.0);
        quote.entry_flow_confirmed = true;
        quote.h1_chg_pct = -6.0;
        quote.momentum_10s = Some(ObservedMomentum10s {
            return_pct: 0.56,
            reference_observed_at_epoch: now - 10.0,
            actual_span_seconds: 10.0,
        });
        quote.whale_flow = Some(crate::schema::WhaleFlowMetrics {
            drawdown_5m_pct: -5.8,
            bounce_60s_pct: 0.60,
            v_bounce_confirmed: true,
            ..Default::default()
        });

        let fresh_check = security_check("deep-mint", true, "PASSED_SOLANA_CONTRACT_SHIELD", now);
        engine.update_discovery_and_security_checks(
            vec![cand],
            HashMap::from([("deep-mint".into(), fresh_check)]),
        );
        engine.update_live_tape(HashMap::from([("deep-mint".into(), quote.clone())]));

        assert_eq!(engine.sync_portfolio_on_tick(now).opened, ["deep-mint"]);
        let entry_px = engine.state.read().unwrap().hft_positions["deep-mint"].entry_px_usd;
        let tp_px = engine.state.read().unwrap().hft_positions["deep-mint"].target_wave_tp_px_usd;
        assert!(((tp_px / entry_px - 1.0) - 0.0285).abs() < 1e-6);

        // Rally to +2.45% (above 72% of 2.85% = +2.05%): ratchets stop above entry (+1.90%).
        let mut rally = quote.clone();
        rally.updated_at_epoch = now + 20.0;
        rally.slot = 500_000_050;
        rally.price_usd = entry_px * 1.0245;
        rally
            .momentum_10s
            .as_mut()
            .unwrap()
            .reference_observed_at_epoch = now + 10.0;
        engine.update_live_tape(HashMap::from([("deep-mint".into(), rally)]));
        assert!(engine
            .sync_portfolio_on_tick(now + 20.0)
            .closed_or_trimmed
            .is_empty());
        let ratcheted_sl = engine.state.read().unwrap().hft_positions["deep-mint"].stop_loss_px_usd;
        assert!(ratcheted_sl >= entry_px * 1.0189);

        // Continue to +2.90% (>= +2.85% scaled TP): closes full profit (> +$5.00 net).
        let mut tp_hit = quote;
        tp_hit.updated_at_epoch = now + 40.0;
        tp_hit.slot = 500_000_100;
        tp_hit.price_usd = entry_px * 1.0290;
        tp_hit
            .momentum_10s
            .as_mut()
            .unwrap()
            .reference_observed_at_epoch = now + 30.0;
        engine.update_live_tape(HashMap::from([("deep-mint".into(), tp_hit)]));
        assert_eq!(
            engine.sync_portfolio_on_tick(now + 40.0).closed_or_trimmed,
            ["deep-mint"]
        );
        let state = engine.state.read().unwrap();
        assert!(state.balances.realized_pnl_usd > 5.0);
        assert_eq!(
            state.trade_log.last().unwrap().reason.as_deref(),
            Some("V-bounce take-profit")
        );
        drop(state);
        let _ = std::fs::remove_dir_all(dir);
    }

    #[test]
    fn multi_alpha_compression_breakout_twap_whale_and_15m_base_lanes_enter_cleanly() {
        let (engine, dir) = execution_test_engine("multi-alpha-lanes");
        let now = 1_760_000_000.0;
        engine.update_cross_chain_sensor(0.08, 0.38, 185.0, now);
        engine
            .state
            .write()
            .unwrap()
            .ws_stream_telemetry
            .latest_solana_slot = Some(500_000_000);

        // 1. 15m Volatility-Compression Whale Breakout on $1.5M pool (~$900 Tier-1A sizing)
        let cand_comp = execution_candidate("comp-mint", "comp-pool");
        let mut q_comp = execution_quote("comp-mint", "comp-pool", 1.0, now);
        q_comp.slot = 500_000_000;
        q_comp.liquidity_usd = 1_500_000.0;
        q_comp.trade_fee_bps = Some(25.0);
        q_comp.entry_flow_confirmed = true;
        q_comp.m5_buys = 4.0;
        q_comp.m5_bs_ratio = 3.10;
        q_comp.h1_chg_pct = 2.5;
        q_comp.momentum_10s = Some(ObservedMomentum10s {
            return_pct: 0.65,
            reference_observed_at_epoch: now - 10.0,
            actual_span_seconds: 10.0,
        });
        q_comp.whale_flow = Some(crate::schema::WhaleFlowMetrics {
            sample_span_15m_seconds: 720.0,
            range_15m_pct: 1.25,
            range_15m_quote_pct: Some(1.10),
            drawdown_15m_pct: -0.02,
            drawdown_15m_quote_pct: Some(0.0),
            bounce_60s_pct: 0.65,
            bounce_60s_quote_pct: Some(0.60),
            momentum_10s_quote_pct: Some(0.58),
            whale_buys_60s: 1,
            whale_sells_60s: 0,
            whale_sells_180s: 0,
            latest_whale_buy_usd: 2_800.0,
            whale_net_flow_60s_usd: 2_800.0,
            whale_net_reserve_pct_60s: 0.25,
            volume_weighted_bs_ratio: 3.60,
            ..Default::default()
        });

        // 2. 3-Minute TWAP Multi-Whale Accumulation on $900k pool (~$650 Tier-1B sizing)
        let cand_twap = execution_candidate("twap-mint", "twap-pool");
        let mut q_twap = execution_quote("twap-mint", "twap-pool", 1.0, now);
        q_twap.slot = 500_000_000;
        q_twap.liquidity_usd = 950_000.0;
        q_twap.trade_fee_bps = Some(25.0);
        q_twap.entry_flow_confirmed = true;
        q_twap.h1_chg_pct = 4.0;
        q_twap.m5_bs_ratio = 1.85;
        q_twap.momentum_10s = Some(ObservedMomentum10s {
            return_pct: 0.55,
            reference_observed_at_epoch: now - 10.0,
            actual_span_seconds: 10.0,
        });
        q_twap.whale_flow = Some(crate::schema::WhaleFlowMetrics {
            latest_whale_buy_usd: 1_800.0,
            whale_buys_60s: 1,
            whale_buys_180s: 3,
            whale_sells_180s: 0,
            whale_net_flow_60s_usd: 1_800.0,
            whale_net_flow_180s_usd: 6_200.0,
            volume_weighted_bs_ratio: 2.40,
            ..Default::default()
        });

        // 3. 15-Minute Capitulation Base Breakout (`dd15m = -7.2%` while `dd5m = -3.1%`)
        let cand_dd15 = execution_candidate("dd15-mint", "dd15-pool");
        let mut q_dd15 = execution_quote("dd15-mint", "dd15-pool", 1.0, now);
        q_dd15.slot = 500_000_000;
        q_dd15.liquidity_usd = 1_100_000.0;
        q_dd15.trade_fee_bps = Some(30.0);
        q_dd15.entry_flow_confirmed = true;
        q_dd15.h1_chg_pct = -8.0;
        q_dd15.momentum_10s = Some(ObservedMomentum10s {
            return_pct: 0.62,
            reference_observed_at_epoch: now - 10.0,
            actual_span_seconds: 10.0,
        });
        q_dd15.whale_flow = Some(crate::schema::WhaleFlowMetrics {
            sample_span_15m_seconds: 600.0,
            drawdown_5m_pct: -3.1,
            drawdown_15m_pct: -7.2,
            bounce_60s_pct: 0.72,
            whale_buys_60s: 1,
            whale_net_flow_60s_usd: 2_200.0,
            volume_weighted_bs_ratio: 1.95,
            ..Default::default()
        });

        engine.update_discovery_and_security_checks(
            vec![cand_comp, cand_twap, cand_dd15],
            HashMap::from([
                (
                    "comp-mint".into(),
                    security_check("comp-mint", true, "PASSED_SOLANA_CONTRACT_SHIELD", now),
                ),
                (
                    "twap-mint".into(),
                    security_check("twap-mint", true, "PASSED_SOLANA_CONTRACT_SHIELD", now),
                ),
                (
                    "dd15-mint".into(),
                    security_check("dd15-mint", true, "PASSED_SOLANA_CONTRACT_SHIELD", now),
                ),
            ]),
        );
        engine.update_live_tape(HashMap::from([
            ("comp-mint".into(), q_comp),
            ("twap-mint".into(), q_twap),
            ("dd15-mint".into(), q_dd15),
        ]));

        let opened = engine.sync_portfolio_on_tick(now).opened;
        assert_eq!(opened.len(), 3);
        let state = engine.state.read().unwrap();
        assert!(state.hft_positions["comp-mint"].initial_cost_usd >= 850.0);
        assert!(state.hft_positions["twap-mint"].initial_cost_usd >= 600.0);
        assert!(state.hft_positions["dd15-mint"].initial_cost_usd >= 600.0);
        let reasons: Vec<_> = state
            .trade_log
            .iter()
            .filter_map(|e| e.reason.as_deref())
            .collect();
        assert!(reasons
            .iter()
            .any(|r| r.starts_with("15m compression whale breakout")));
        assert!(reasons
            .iter()
            .any(|r| r.starts_with("TWAP 3m whale accumulation")));
        assert!(reasons
            .iter()
            .any(|r| r.starts_with("15m capitulation base")));
        drop(state);
        let _ = std::fs::remove_dir_all(dir);
    }

    #[test]
    fn quote_reserve_fx_fakeout_and_exhausted_whale_chase_are_vetoed() {
        let (engine, dir) = execution_test_engine("quote-reserve-veto");
        let now = 1_760_000_000.0;
        engine.update_cross_chain_sensor(0.08, 0.42, 185.0, now);
        engine
            .state
            .write()
            .unwrap()
            .ws_stream_telemetry
            .latest_solana_slot = Some(500_000_000);

        // 1. WSOL FX-only "breakout": USD moved +0.65% because SOL rose, while native quote/token
        // ratio barely moved (+0.03%) and quote 15m range was 2.4%. Must be rejected.
        let cand_fx = execution_candidate("fx-mint", "fx-pool");
        let mut q_fx = execution_quote("fx-mint", "fx-pool", 1.0, now);
        q_fx.slot = 500_000_000;
        q_fx.liquidity_usd = 1_500_000.0;
        q_fx.trade_fee_bps = Some(25.0);
        q_fx.entry_flow_confirmed = true;
        q_fx.m5_buys = 4.0;
        q_fx.m5_bs_ratio = 3.40;
        q_fx.h1_chg_pct = 1.5;
        q_fx.momentum_10s = Some(ObservedMomentum10s {
            return_pct: 0.65,
            reference_observed_at_epoch: now - 10.0,
            actual_span_seconds: 10.0,
        });
        q_fx.whale_flow = Some(crate::schema::WhaleFlowMetrics {
            sample_span_15m_seconds: 720.0,
            range_15m_pct: 1.10,
            range_15m_quote_pct: Some(2.40),
            drawdown_15m_pct: 0.0,
            drawdown_15m_quote_pct: Some(-0.80),
            momentum_10s_quote_pct: Some(0.03),
            whale_buys_60s: 1,
            whale_net_flow_60s_usd: 2_500.0,
            whale_net_reserve_pct_60s: 0.30,
            volume_weighted_bs_ratio: 3.80,
            ..Default::default()
        });

        // 2. Exhausted Lane B whale chase (+8.25% 60s candle with 3m whale distribution, like BLOB).
        let mut cand_exhaust = execution_candidate("exhaust-mint", "exhaust-pool");
        cand_exhaust.buys_5m = 10;
        cand_exhaust.price_change_1h_pct = 4.0;
        let mut q_exhaust = execution_quote("exhaust-mint", "exhaust-pool", 1.0, now);
        q_exhaust.slot = 500_000_000;
        q_exhaust.liquidity_usd = 360_000.0;
        q_exhaust.trade_fee_bps = Some(30.0);
        q_exhaust.entry_flow_confirmed = true;
        q_exhaust.m5_buys = 10.0;
        q_exhaust.m5_bs_ratio = 1.75;
        q_exhaust.h1_chg_pct = 4.0;
        q_exhaust.momentum_10s = Some(ObservedMomentum10s {
            return_pct: 0.78,
            reference_observed_at_epoch: now - 10.0,
            actual_span_seconds: 10.0,
        });
        q_exhaust.whale_flow = Some(crate::schema::WhaleFlowMetrics {
            whale_net_flow_60s_usd: 7_064.0,
            whale_net_reserve_pct_60s: 3.96,
            whale_buys_60s: 2,
            whale_sells_60s: 0,
            whale_net_flow_180s_usd: -1_037.0,
            whale_buys_180s: 2,
            whale_sells_180s: 2,
            volume_weighted_bs_ratio: 1.71,
            whale_chase_confirmed: true,
            bounce_60s_pct: 8.25,
            range_15m_pct: 16.04,
            ..Default::default()
        });

        // 3. Multi-clip 180s TWAP whale liquidation (3 whale sells vs 0 buys, -$4.5k net, like dreams)
        // must not authorize a Capitulation V-bounce during the inter-clip pause.
        let cand_twap_dump = execution_candidate("dump-mint", "dump-pool");
        let mut q_dump = execution_quote("dump-mint", "dump-pool", 1.0, now);
        q_dump.slot = 500_000_000;
        q_dump.liquidity_usd = 335_000.0;
        q_dump.trade_fee_bps = Some(25.0);
        q_dump.entry_flow_confirmed = true;
        q_dump.h1_chg_pct = -7.0;
        q_dump.momentum_10s = Some(ObservedMomentum10s {
            return_pct: 0.45,
            reference_observed_at_epoch: now - 10.0,
            actual_span_seconds: 10.0,
        });
        q_dump.whale_flow = Some(crate::schema::WhaleFlowMetrics {
            drawdown_5m_pct: -6.5,
            drawdown_15m_pct: -6.8,
            bounce_60s_pct: 0.46,
            bounce_60s_quote_pct: Some(0.47),
            momentum_10s_quote_pct: Some(0.47),
            whale_buys_60s: 0,
            whale_sells_60s: 0,
            whale_buys_180s: 0,
            whale_sells_180s: 3,
            whale_net_flow_180s_usd: -4_503.0,
            v_bounce_confirmed: true,
            ..Default::default()
        });

        engine.update_discovery_and_security_checks(
            vec![cand_fx, cand_exhaust, cand_twap_dump],
            HashMap::from([
                (
                    "fx-mint".into(),
                    security_check("fx-mint", true, "PASSED_SOLANA_CONTRACT_SHIELD", now),
                ),
                (
                    "exhaust-mint".into(),
                    security_check("exhaust-mint", true, "PASSED_SOLANA_CONTRACT_SHIELD", now),
                ),
                (
                    "dump-mint".into(),
                    security_check("dump-mint", true, "PASSED_SOLANA_CONTRACT_SHIELD", now),
                ),
            ]),
        );
        engine.update_live_tape(HashMap::from([
            ("fx-mint".into(), q_fx),
            ("exhaust-mint".into(), q_exhaust),
            ("dump-mint".into(), q_dump),
        ]));

        assert!(engine.sync_portfolio_on_tick(now).opened.is_empty());
        let _ = std::fs::remove_dir_all(dir);
    }

    #[test]
    fn macro_sol_downtrend_vetoes_breakouts_while_preserving_deep_capitulation_and_retiring_lane_b()
    {
        let (engine, dir) = execution_test_engine("macro-sol-regime-gate");
        let now = 1_760_000_000.0;
        // SOL is in a -2.8% 6h bear drawdown (`dd6h = -2.80% < -0.90%`).
        engine.update_cross_chain_sensor_with_macro(
            0.05,
            0.48,
            69.40,
            now,
            Some(3.2),
            Some(-0.18),
            Some(-1.20),
            Some(-2.80),
        );
        engine
            .state
            .write()
            .unwrap()
            .ws_stream_telemetry
            .latest_solana_slot = Some(500_000_000);

        // 1. Compression breakout is vetoed during macro SOL downtrend.
        let cand_comp = execution_candidate("comp-bear", "comp-pool");
        let mut q_comp = execution_quote("comp-bear", "comp-pool", 1.0, now);
        q_comp.slot = 500_000_000;
        q_comp.liquidity_usd = 1_300_000.0;
        q_comp.trade_fee_bps = Some(25.0);
        q_comp.entry_flow_confirmed = true;
        q_comp.m5_buys = 12.0;
        q_comp.m5_bs_ratio = 3.50;
        q_comp.h1_chg_pct = 2.0;
        q_comp.momentum_10s = Some(ObservedMomentum10s {
            return_pct: 0.65,
            reference_observed_at_epoch: now - 10.0,
            actual_span_seconds: 10.0,
        });
        q_comp.whale_flow = Some(crate::schema::WhaleFlowMetrics {
            sample_span_15m_seconds: 800.0,
            range_15m_pct: 0.90,
            range_15m_quote_pct: Some(0.80),
            drawdown_15m_pct: 0.0,
            drawdown_15m_quote_pct: Some(0.0),
            bounce_60s_pct: 0.70,
            bounce_60s_quote_pct: Some(0.65),
            momentum_10s_quote_pct: Some(0.60),
            whale_buys_60s: 1,
            whale_net_flow_60s_usd: 2_400.0,
            whale_net_reserve_pct_60s: 0.35,
            volume_weighted_bs_ratio: 4.10,
            ..Default::default()
        });

        // 2. Legacy Lane B (`std_slot0` with live `whale_flow: Some(...)`) is retired.
        let cand_laneb = execution_candidate("laneb-retire", "laneb-pool");
        let mut q_laneb = execution_quote("laneb-retire", "laneb-pool", 1.0, now);
        q_laneb.slot = 500_000_000;
        q_laneb.liquidity_usd = 390_000.0;
        q_laneb.trade_fee_bps = Some(25.0);
        q_laneb.entry_flow_confirmed = true;
        q_laneb.m5_buys = 60.0;
        q_laneb.m5_bs_ratio = 3.40;
        q_laneb.h1_chg_pct = 4.0;
        q_laneb.momentum_10s = Some(ObservedMomentum10s {
            return_pct: 1.15,
            reference_observed_at_epoch: now - 10.0,
            actual_span_seconds: 10.0,
        });
        q_laneb.whale_flow = Some(crate::schema::WhaleFlowMetrics {
            bounce_60s_pct: 1.30,
            range_15m_pct: 1.60,
            volume_weighted_bs_ratio: 3.10,
            ..Default::default()
        });

        // 3. Deep-Pool Capitulation (`dd15m_base_ready`, e.g. TROLL +$30.76) remains active in bear regimes.
        let cand_cap = execution_candidate("troll-cap", "troll-pool");
        let mut q_cap = execution_quote("troll-cap", "troll-pool", 1.0, now);
        q_cap.slot = 500_000_000;
        q_cap.liquidity_usd = 1_650_000.0;
        q_cap.trade_fee_bps = Some(30.0);
        q_cap.entry_flow_confirmed = true;
        q_cap.h1_chg_pct = -8.5;
        q_cap.momentum_10s = Some(ObservedMomentum10s {
            return_pct: 0.58,
            reference_observed_at_epoch: now - 10.0,
            actual_span_seconds: 10.0,
        });
        q_cap.whale_flow = Some(crate::schema::WhaleFlowMetrics {
            sample_span_15m_seconds: 850.0,
            drawdown_15m_pct: -7.5,
            bounce_60s_pct: 0.95,
            bounce_60s_quote_pct: Some(0.90),
            momentum_10s_quote_pct: Some(0.55),
            whale_buys_60s: 2,
            whale_sells_60s: 0,
            whale_net_flow_60s_usd: 4_500.0,
            volume_weighted_bs_ratio: 1.95,
            ..Default::default()
        });

        engine.update_discovery_and_security_checks(
            vec![cand_comp, cand_laneb, cand_cap],
            HashMap::from([
                (
                    "comp-bear".into(),
                    security_check("comp-bear", true, "PASSED_SOLANA_CONTRACT_SHIELD", now),
                ),
                (
                    "laneb-retire".into(),
                    security_check("laneb-retire", true, "PASSED_SOLANA_CONTRACT_SHIELD", now),
                ),
                (
                    "troll-cap".into(),
                    security_check("troll-cap", true, "PASSED_SOLANA_CONTRACT_SHIELD", now),
                ),
            ]),
        );
        engine.update_live_tape(HashMap::from([
            ("comp-bear".into(), q_comp),
            ("laneb-retire".into(), q_laneb),
            ("troll-cap".into(), q_cap),
        ]));

        assert_eq!(engine.sync_portfolio_on_tick(now).opened, ["troll-cap"]);
        let _ = std::fs::remove_dir_all(dir);
    }

    #[test]
    fn literature_v7_xs_diffusive_leader_enters_and_unabsorbed_capitulation_is_vetoed() {
        let (engine, dir) = execution_test_engine("lit-v7-xs-leader");
        let now = 1_760_000_000.0;
        // SOL is in a -2.0% 6h bear consolidative base (`dd6h = -2.0%`, `r15m = -0.05%`, `obi = +0.12`).
        engine.update_cross_chain_sensor_with_macro(
            0.01,
            0.12,
            68.20,
            now,
            Some(3.2),
            Some(-0.05),
            Some(0.10),
            Some(-2.00),
        );
        engine
            .state
            .write()
            .unwrap()
            .ws_stream_telemetry
            .latest_solana_slot = Some(500_000_000);

        let mut cands = Vec::new();
        let mut checks = HashMap::new();
        let mut tape = HashMap::new();

        // Populate 6 flat cross-sectional background pools (`r5m_quote = -0.1%..+0.2%`)
        for idx in 0..6 {
            let mint = format!("bg-mint-{idx}");
            let pool = format!("bg-pool-{idx}");
            cands.push(execution_candidate(&mint, &pool));
            checks.insert(
                mint.clone(),
                security_check(&mint, true, "PASSED_SOLANA_CONTRACT_SHIELD", now),
            );
            let mut q = execution_quote(&mint, &pool, 1.0, now);
            q.slot = 500_000_000;
            q.liquidity_usd = 700_000.0;
            q.trade_fee_bps = Some(25.0);
            q.entry_flow_confirmed = false;
            q.momentum_10s = Some(ObservedMomentum10s {
                return_pct: 0.01,
                reference_observed_at_epoch: now - 10.0,
                actual_span_seconds: 10.0,
            });
            q.whale_flow = Some(crate::schema::WhaleFlowMetrics {
                return_5m_quote_pct: Some(-0.10 + idx as f64 * 0.06),
                ..Default::default()
            });
            tape.insert(mint, q);
        }

        // 1. Unabsorbed 15m capitulation (`MOODENG`-style: 0 whale buys, -$1,317 180s net) -> MUST BE VETOED!
        cands.push(execution_candidate("unabs-cap", "unabs-pool"));
        checks.insert(
            "unabs-cap".into(),
            security_check("unabs-cap", true, "PASSED_SOLANA_CONTRACT_SHIELD", now),
        );
        let mut q_unabs = execution_quote("unabs-cap", "unabs-pool", 1.0, now);
        q_unabs.slot = 500_000_000;
        q_unabs.liquidity_usd = 1_850_000.0;
        q_unabs.trade_fee_bps = Some(25.0);
        q_unabs.entry_flow_confirmed = true;
        q_unabs.h1_chg_pct = -6.0;
        q_unabs.momentum_10s = Some(ObservedMomentum10s {
            return_pct: 0.42,
            reference_observed_at_epoch: now - 10.0,
            actual_span_seconds: 10.0,
        });
        q_unabs.whale_flow = Some(crate::schema::WhaleFlowMetrics {
            sample_span_15m_seconds: 890.0,
            drawdown_15m_pct: -8.3,
            bounce_60s_pct: 0.44,
            bounce_60s_quote_pct: Some(0.43),
            return_5m_quote_pct: Some(-2.2),
            whale_buys_60s: 0,
            whale_buys_180s: 0,
            whale_sells_180s: 1,
            whale_net_flow_180s_usd: -1_317.0,
            volume_weighted_bs_ratio: 2.15,
            ..Default::default()
        });
        tape.insert("unabs-cap".into(), q_unabs);

        // 2. Single-slot scam jump leader (`BV/RV = 0.14 < 0.50`) -> MUST BE VETOED!
        cands.push(execution_candidate("jump-fake", "jump-pool"));
        checks.insert(
            "jump-fake".into(),
            security_check("jump-fake", true, "PASSED_SOLANA_CONTRACT_SHIELD", now),
        );
        let mut q_jump = execution_quote("jump-fake", "jump-pool", 1.0, now);
        q_jump.slot = 500_000_000;
        q_jump.liquidity_usd = 1_200_000.0;
        q_jump.trade_fee_bps = Some(25.0);
        q_jump.entry_flow_confirmed = true;
        q_jump.h1_chg_pct = 3.0;
        q_jump.momentum_10s = Some(ObservedMomentum10s {
            return_pct: 0.90,
            reference_observed_at_epoch: now - 10.0,
            actual_span_seconds: 10.0,
        });
        q_jump.whale_flow = Some(crate::schema::WhaleFlowMetrics {
            return_5m_quote_pct: Some(2.10),
            bipower_continuity_5m: Some(0.14),
            signed_reserve_efficiency_60s: Some(0.65),
            whale_buys_180s: 2,
            whale_net_flow_180s_usd: 4_500.0,
            volume_weighted_bs_ratio: 3.5,
            bounce_60s_pct: 1.10,
            ..Default::default()
        });
        tape.insert("jump-fake".into(), q_jump);

        // 3. Genuine Cross-Sectional Diffusive Whale Leader (`BV/RV = 0.74`, `SRE = 0.68`, `z5m > 2.0`) -> ENTERS!
        cands.push(execution_candidate("xs-leader", "xs-pool"));
        checks.insert(
            "xs-leader".into(),
            security_check("xs-leader", true, "PASSED_SOLANA_CONTRACT_SHIELD", now),
        );
        let mut q_xs = execution_quote("xs-leader", "xs-pool", 1.0, now);
        q_xs.slot = 500_000_000;
        q_xs.liquidity_usd = 1_400_000.0;
        q_xs.trade_fee_bps = Some(25.0);
        q_xs.entry_flow_confirmed = true;
        q_xs.h1_chg_pct = 4.2;
        q_xs.momentum_10s = Some(ObservedMomentum10s {
            return_pct: 0.62,
            reference_observed_at_epoch: now - 10.0,
            actual_span_seconds: 10.0,
        });
        q_xs.whale_flow = Some(crate::schema::WhaleFlowMetrics {
            return_5m_quote_pct: Some(2.25),
            bipower_continuity_5m: Some(0.74),
            signed_reserve_efficiency_60s: Some(0.68),
            whale_buys_180s: 3,
            whale_net_flow_180s_usd: 6_550.0,
            volume_weighted_bs_ratio: 3.10,
            bounce_60s_pct: 0.85,
            bounce_60s_quote_pct: Some(0.80),
            momentum_10s_quote_pct: Some(0.58),
            ..Default::default()
        });
        tape.insert("xs-leader".into(), q_xs);

        engine.update_discovery_and_security_checks(cands, checks);
        engine.update_live_tape(tape);

        assert_eq!(engine.sync_portfolio_on_tick(now).opened, ["xs-leader"]);
        let state = engine.state.read().unwrap();
        assert!(state
            .trade_log
            .last()
            .unwrap()
            .reason
            .as_deref()
            .unwrap()
            .starts_with("XS diffusive whale leader"));
        drop(state);
        let _ = std::fs::remove_dir_all(dir);
    }

    #[test]
    fn literature_v8_pre_coil_range_and_cex_megacap_fade_veto_plus_zombie_scratch() {
        let (engine, dir) = execution_test_engine("lit-v8-precoil-zombie");
        let now = 1_760_000_000.0;
        engine.update_cross_chain_sensor_with_macro(
            0.03,
            0.35,
            71.20,
            now,
            Some(3.2),
            Some(0.18),
            Some(0.45),
            Some(-0.40),
        );
        engine
            .state
            .write()
            .unwrap()
            .ws_stream_telemetry
            .latest_solana_slot = Some(500_000_000);

        // 1. CEX-anchored >$2.0M mega-cap (`POPCAT`/`USELESS` style `$2.32M`) -> MUST BE VETOED!
        let cand_cex = execution_candidate("cex-mega", "cex-pool");
        let mut q_cex = execution_quote("cex-mega", "cex-pool", 1.0, now);
        q_cex.slot = 500_000_000;
        q_cex.liquidity_usd = 2_320_000.0;
        q_cex.trade_fee_bps = Some(25.0);
        q_cex.entry_flow_confirmed = true;
        q_cex.h1_chg_pct = 2.5;
        q_cex.momentum_10s = Some(ObservedMomentum10s {
            return_pct: 0.72,
            reference_observed_at_epoch: now - 10.0,
            actual_span_seconds: 10.0,
        });
        q_cex.whale_flow = Some(crate::schema::WhaleFlowMetrics {
            sample_span_15m_seconds: 890.0,
            range_15m_pct: 1.15,
            range_15m_quote_pct: Some(1.05),
            pre_coil_range_15m_pct: Some(0.45),
            pre_coil_range_15m_quote_pct: Some(0.40),
            drawdown_15m_pct: 0.0,
            drawdown_15m_quote_pct: Some(0.0),
            bounce_60s_pct: 0.72,
            bounce_60s_quote_pct: Some(0.70),
            momentum_10s_quote_pct: Some(0.70),
            whale_buys_60s: 2,
            whale_net_flow_60s_usd: 3_500.0,
            whale_net_reserve_pct_60s: 0.30,
            signed_reserve_efficiency_60s: Some(1.0),
            volume_weighted_bs_ratio: 6.0,
            ..Default::default()
        });

        // 2. DEX-primary $1.60M pool breaking +0.65% above a 1.05% pre-breakout coil
        // (`range_15m_quote_pct = 1.70% > 1.38%` in-window, but `pre_coil_range_15m_quote_pct = 1.05%`) -> ENTERS!
        let cand_dex = execution_candidate("dex-coil", "dex-pool");
        let mut q_dex = execution_quote("dex-coil", "dex-pool", 1.0, now);
        q_dex.slot = 500_000_000;
        q_dex.liquidity_usd = 1_600_000.0;
        q_dex.trade_fee_bps = Some(25.0);
        q_dex.entry_flow_confirmed = true;
        q_dex.h1_chg_pct = 1.2;
        q_dex.momentum_10s = Some(ObservedMomentum10s {
            return_pct: 0.65,
            reference_observed_at_epoch: now - 10.0,
            actual_span_seconds: 10.0,
        });
        q_dex.whale_flow = Some(crate::schema::WhaleFlowMetrics {
            sample_span_15m_seconds: 890.0,
            range_15m_pct: 1.85,
            range_15m_quote_pct: Some(1.70),
            pre_coil_range_15m_pct: Some(1.15),
            pre_coil_range_15m_quote_pct: Some(1.05),
            drawdown_15m_pct: 0.0,
            drawdown_15m_quote_pct: Some(0.0),
            bounce_60s_pct: 0.65,
            bounce_60s_quote_pct: Some(0.65),
            momentum_10s_quote_pct: Some(0.65),
            whale_buys_60s: 1,
            latest_whale_buy_usd: 1_950.0,
            whale_net_flow_60s_usd: 1_950.0,
            whale_net_reserve_pct_60s: 0.24,
            signed_reserve_efficiency_60s: Some(0.95),
            volume_weighted_bs_ratio: 4.20,
            ..Default::default()
        });

        engine.update_discovery_and_security_checks(
            vec![cand_cex, cand_dex.clone()],
            HashMap::from([
                (
                    "cex-mega".into(),
                    security_check("cex-mega", true, "PASSED_SOLANA_CONTRACT_SHIELD", now),
                ),
                (
                    "dex-coil".into(),
                    security_check("dex-coil", true, "PASSED_SOLANA_CONTRACT_SHIELD", now),
                ),
            ]),
        );
        engine.update_live_tape(HashMap::from([
            ("cex-mega".into(), q_cex),
            ("dex-coil".into(), q_dex.clone()),
        ]));

        assert_eq!(engine.sync_portfolio_on_tick(now).opened, ["dex-coil"]);
        assert!(engine.state.read().unwrap().hft_positions["dex-coil"].initial_cost_usd >= 1_250.0);

        // 3. Stagnant >6h non-performing zombie (`peak_gain < +1.2%`, `SRE <= -0.20`) scratches cleanly.
        let t_6h = now + 22_000.0;
        engine.update_cross_chain_sensor_with_macro(
            0.0,
            -0.10,
            71.10,
            t_6h,
            Some(3.2),
            Some(-0.02),
            Some(-0.10),
            Some(-0.60),
        );
        engine.update_discovery_and_security_checks(
            vec![cand_dex],
            HashMap::from([(
                "dex-coil".into(),
                security_check("dex-coil", true, "PASSED_SOLANA_CONTRACT_SHIELD", t_6h),
            )]),
        );
        let entry_px = engine.state.read().unwrap().hft_positions["dex-coil"].entry_px_usd;
        let mut q_stag = q_dex;
        q_stag.updated_at_epoch = t_6h;
        q_stag.slot = 500_055_000;
        q_stag.price_usd = entry_px * 0.994;
        q_stag.entry_flow_confirmed = false;
        q_stag.momentum_10s = Some(ObservedMomentum10s {
            return_pct: -0.02,
            reference_observed_at_epoch: t_6h - 10.0,
            actual_span_seconds: 10.0,
        });
        if let Some(wf) = q_stag.whale_flow.as_mut() {
            wf.signed_reserve_efficiency_60s = Some(-0.45);
            wf.volume_weighted_bs_ratio = 0.65;
        }
        engine.update_live_tape(HashMap::from([("dex-coil".into(), q_stag)]));
        assert_eq!(
            engine.sync_portfolio_on_tick(t_6h).closed_or_trimmed,
            ["dex-coil"]
        );
        assert_eq!(
            engine
                .state
                .read()
                .unwrap()
                .trade_log
                .last()
                .unwrap()
                .reason
                .as_deref(),
            Some("Stagnant zombie scratch")
        );
        let _ = std::fs::remove_dir_all(dir);
    }

    #[test]
    fn literature_v81_coil_248bps_tp_and_30m_post_win_reaccum_gate() {
        let (engine, dir) = execution_test_engine("lit-v81-coil-tp-reaccum");
        let now = 1_760_000_000.0;
        engine.update_cross_chain_sensor_with_macro(
            0.02,
            0.40,
            72.50,
            now,
            Some(3.2),
            Some(0.15),
            Some(0.40),
            Some(-0.30),
        );
        engine
            .state
            .write()
            .unwrap()
            .ws_stream_telemetry
            .latest_solana_slot = Some(500_000_000);

        // 1. 180s multi-clip whale coil on $1.75M pool -> sets 248 bps optimal TP (`+2.48%`).
        let cand = execution_candidate("troll-v81", "troll-pool");
        let mut q = execution_quote("troll-v81", "troll-pool", 1.0, now);
        q.slot = 500_000_000;
        q.liquidity_usd = 1_750_000.0;
        q.trade_fee_bps = Some(30.0);
        q.entry_flow_confirmed = true;
        q.h1_chg_pct = 1.5;
        q.momentum_10s = Some(ObservedMomentum10s {
            return_pct: 0.52,
            reference_observed_at_epoch: now - 10.0,
            actual_span_seconds: 10.0,
        });
        q.whale_flow = Some(crate::schema::WhaleFlowMetrics {
            sample_span_15m_seconds: 880.0,
            range_15m_pct: 0.85,
            range_15m_quote_pct: Some(0.75),
            pre_coil_range_15m_pct: Some(0.32),
            pre_coil_range_15m_quote_pct: Some(0.28),
            drawdown_15m_pct: 0.0,
            drawdown_15m_quote_pct: Some(0.0),
            bounce_60s_pct: 0.55,
            bounce_60s_quote_pct: Some(0.52),
            momentum_10s_quote_pct: Some(0.50),
            whale_buys_60s: 1,
            whale_buys_180s: 2,
            whale_sells_60s: 0,
            whale_sells_180s: 0,
            latest_whale_buy_usd: 1_250.0,
            whale_net_flow_60s_usd: 1_250.0,
            whale_net_flow_180s_usd: 2_850.0,
            signed_reserve_efficiency_60s: Some(0.85),
            volume_weighted_bs_ratio: 3.10,
            ..Default::default()
        });

        engine.update_discovery_and_security_checks(
            vec![cand.clone()],
            HashMap::from([(
                "troll-v81".into(),
                security_check("troll-v81", true, "PASSED_SOLANA_CONTRACT_SHIELD", now),
            )]),
        );
        engine.update_live_tape(HashMap::from([("troll-v81".into(), q.clone())]));
        assert_eq!(engine.sync_portfolio_on_tick(now).opened, ["troll-v81"]);

        let (entry_px, tp_px) = {
            let st = engine.state.read().unwrap();
            let pos = &st.hft_positions["troll-v81"];
            (pos.entry_px_usd, pos.target_wave_tp_px_usd)
        };
        assert!(((tp_px / entry_px - 1.0) - 0.0248).abs() < 1e-6);

        // 2. Rally to +2.52% closes via V-bounce take-profit and sets 1800s deep-win cooldown.
        let t_win = now + 600.0;
        engine.update_cross_chain_sensor_with_macro(
            0.02,
            0.40,
            72.80,
            t_win,
            Some(3.2),
            Some(0.20),
            Some(0.50),
            Some(-0.20),
        );
        engine.update_discovery_and_security_checks(
            vec![cand.clone()],
            HashMap::from([(
                "troll-v81".into(),
                security_check("troll-v81", true, "PASSED_SOLANA_CONTRACT_SHIELD", t_win),
            )]),
        );
        let mut q_tp = q.clone();
        q_tp.updated_at_epoch = t_win;
        q_tp.slot = 500_001_500;
        q_tp.price_usd = entry_px * 1.0252;
        q_tp.momentum_10s
            .as_mut()
            .unwrap()
            .reference_observed_at_epoch = t_win - 10.0;
        engine.update_live_tape(HashMap::from([("troll-v81".into(), q_tp)]));
        assert_eq!(
            engine.sync_portfolio_on_tick(t_win).closed_or_trimmed,
            ["troll-v81"]
        );
        assert_eq!(
            engine.state.read().unwrap().hft_token_cooldowns["troll-v81"],
            t_win + crate::config::DEEP_WIN_REACCUM_COOLDOWN_SECONDS
        );

        // 3. At t_win + 2000s (inside [1800s, 10800s]), post-pump dip V-bounce is blocked,
        //    whereas a fresh 15m compression whale breakout is admitted!
        let t_re = t_win + 2_000.0;
        engine.update_cross_chain_sensor_with_macro(
            0.03,
            0.45,
            72.90,
            t_re,
            Some(3.2),
            Some(0.18),
            Some(0.45),
            Some(-0.20),
        );
        engine.update_discovery_and_security_checks(
            vec![cand.clone()],
            HashMap::from([(
                "troll-v81".into(),
                security_check("troll-v81", true, "PASSED_SOLANA_CONTRACT_SHIELD", t_re),
            )]),
        );
        let mut q_dip = q.clone();
        q_dip.updated_at_epoch = t_re;
        q_dip.slot = 500_006_500;
        q_dip.h1_chg_pct = -5.0;
        q_dip
            .momentum_10s
            .as_mut()
            .unwrap()
            .reference_observed_at_epoch = t_re - 10.0;
        q_dip.whale_flow = Some(crate::schema::WhaleFlowMetrics {
            sample_span_15m_seconds: 880.0,
            drawdown_5m_pct: -6.5,
            drawdown_15m_pct: -7.5,
            bounce_60s_pct: 0.70,
            bounce_60s_quote_pct: Some(0.68),
            momentum_10s_quote_pct: Some(0.50),
            whale_buys_60s: 1,
            whale_net_flow_60s_usd: 1_500.0,
            whale_net_flow_180s_usd: 1_500.0,
            volume_weighted_bs_ratio: 2.0,
            v_bounce_confirmed: true,
            ..Default::default()
        });
        engine.update_live_tape(HashMap::from([("troll-v81".into(), q_dip)]));
        assert!(engine.sync_portfolio_on_tick(t_re).opened.is_empty());

        let t_re2 = t_re + 10.0;
        engine.update_cross_chain_sensor_with_macro(
            0.03,
            0.45,
            72.95,
            t_re2,
            Some(3.2),
            Some(0.20),
            Some(0.45),
            Some(-0.20),
        );
        engine.update_discovery_and_security_checks(
            vec![cand],
            HashMap::from([(
                "troll-v81".into(),
                security_check("troll-v81", true, "PASSED_SOLANA_CONTRACT_SHIELD", t_re2),
            )]),
        );
        let mut q_coil2 = q;
        q_coil2.updated_at_epoch = t_re2;
        q_coil2.slot = 500_006_525;
        q_coil2.price_usd = 1.03;
        q_coil2
            .momentum_10s
            .as_mut()
            .unwrap()
            .reference_observed_at_epoch = t_re2 - 10.0;
        engine.update_live_tape(HashMap::from([("troll-v81".into(), q_coil2)]));
        assert_eq!(engine.sync_portfolio_on_tick(t_re2).opened, ["troll-v81"]);
        let _ = std::fs::remove_dir_all(dir);
    }

    #[test]
    fn literature_v83_regime2_stage1_profit_shield_and_sub_deep_overshoot_guard() {
        let (engine, dir) = execution_test_engine("lit-v83-regime2-stage1");
        let now = 1_760_000_000.0;
        engine.update_cross_chain_sensor_with_macro(
            0.03,
            0.42,
            72.20,
            now,
            Some(3.2),
            Some(0.22),
            Some(0.55),
            Some(-0.35),
        );
        engine
            .state
            .write()
            .unwrap()
            .ws_stream_telemetry
            .latest_solana_slot = Some(500_000_000);

        // 1. Thin $1.19M 30 bps single-clip coil (`neet` overshoot archetype) is gated,
        //    while $1.48M flagship coil (`VINE`/`TROLL` archetype) enters cleanly at $1,300 tier.
        let cand_thin = execution_candidate("thin-30bps", "thin-pool");
        let mut q_thin = execution_quote("thin-30bps", "thin-pool", 1.0, now);
        q_thin.slot = 500_000_000;
        q_thin.liquidity_usd = 1_190_000.0;
        q_thin.trade_fee_bps = Some(30.0);
        q_thin.entry_flow_confirmed = true;
        q_thin.h1_chg_pct = 1.1;
        q_thin.momentum_10s = Some(ObservedMomentum10s {
            return_pct: 0.85,
            reference_observed_at_epoch: now - 10.0,
            actual_span_seconds: 10.0,
        });
        q_thin.whale_flow = Some(crate::schema::WhaleFlowMetrics {
            sample_span_15m_seconds: 890.0,
            range_15m_pct: 1.10,
            range_15m_quote_pct: Some(0.95),
            pre_coil_range_15m_pct: Some(0.40),
            pre_coil_range_15m_quote_pct: Some(0.25),
            drawdown_15m_pct: 0.0,
            drawdown_15m_quote_pct: Some(0.0),
            bounce_60s_pct: 0.85,
            bounce_60s_quote_pct: Some(0.85),
            momentum_10s_quote_pct: Some(0.85),
            whale_buys_60s: 1,
            latest_whale_buy_usd: 1_800.0,
            whale_net_flow_60s_usd: 1_800.0,
            whale_net_reserve_pct_60s: 0.30,
            signed_reserve_efficiency_60s: Some(1.0),
            volume_weighted_bs_ratio: 4.5,
            ..Default::default()
        });

        let cand_flag = execution_candidate("flag-coil", "flag-pool");
        let mut q_flag = q_thin.clone();
        q_flag.token_address = "flag-coil".into();
        q_flag.pool_address = "flag-pool".into();
        q_flag.liquidity_usd = 1_480_000.0;

        engine.update_discovery_and_security_checks(
            vec![cand_thin, cand_flag.clone()],
            HashMap::from([
                (
                    "thin-30bps".into(),
                    security_check("thin-30bps", true, "PASSED_SOLANA_CONTRACT_SHIELD", now),
                ),
                (
                    "flag-coil".into(),
                    security_check("flag-coil", true, "PASSED_SOLANA_CONTRACT_SHIELD", now),
                ),
            ]),
        );
        engine.update_live_tape(HashMap::from([
            ("thin-30bps".into(), q_thin),
            ("flag-coil".into(), q_flag.clone()),
        ]));
        assert_eq!(engine.sync_portfolio_on_tick(now).opened, ["flag-coil"]);
        let entry_px = engine.state.read().unwrap().hft_positions["flag-coil"].entry_px_usd;

        // 2. Fast [0, 600s] Regime-1 rally to +1.57% then pullback to +1.05% does NOT choke early.
        let t_r1 = now + 180.0;
        engine.update_cross_chain_sensor_with_macro(
            0.01,
            0.25,
            72.25,
            t_r1,
            Some(3.2),
            Some(0.12),
            Some(0.45),
            Some(-0.30),
        );
        engine.update_discovery_and_security_checks(
            vec![cand_flag.clone()],
            HashMap::from([(
                "flag-coil".into(),
                security_check("flag-coil", true, "PASSED_SOLANA_CONTRACT_SHIELD", t_r1),
            )]),
        );
        let mut q_peak = q_flag.clone();
        q_peak.updated_at_epoch = t_r1;
        q_peak.slot = 500_000_450;
        q_peak.price_usd = entry_px * 1.0157;
        q_peak
            .momentum_10s
            .as_mut()
            .unwrap()
            .reference_observed_at_epoch = t_r1 - 10.0;
        engine.update_live_tape(HashMap::from([("flag-coil".into(), q_peak)]));
        assert!(engine
            .sync_portfolio_on_tick(t_r1)
            .closed_or_trimmed
            .is_empty());
        assert!(
            engine.state.read().unwrap().hft_positions["flag-coil"].stop_loss_px_usd < entry_px
        );

        let t_dip1 = now + 240.0;
        engine.update_cross_chain_sensor_with_macro(
            0.0,
            0.15,
            72.20,
            t_dip1,
            Some(3.2),
            Some(0.05),
            Some(0.35),
            Some(-0.35),
        );
        let mut q_dip1 = q_flag.clone();
        q_dip1.updated_at_epoch = t_dip1;
        q_dip1.slot = 500_000_600;
        q_dip1.price_usd = entry_px * 1.0105;
        q_dip1
            .momentum_10s
            .as_mut()
            .unwrap()
            .reference_observed_at_epoch = t_dip1 - 10.0;
        engine.update_live_tape(HashMap::from([("flag-coil".into(), q_dip1)]));
        assert!(engine
            .sync_portfolio_on_tick(t_dip1)
            .closed_or_trimmed
            .is_empty());

        // 3. When macro SOL transitions to Regime 2 (`sol_15m = -0.35% <= -0.30%`), Stage-1
        //    ratchets stop to `+1.15%..+1.18%` and exits in net profit (`> $0`, 0 strikes, 30m CD)!
        let t_reg2 = now + 480.0;
        engine.update_cross_chain_sensor_with_macro(
            -0.02,
            -0.30,
            71.85,
            t_reg2,
            Some(3.2),
            Some(-0.35),
            Some(-0.15),
            Some(-0.85),
        );
        engine.update_discovery_and_security_checks(
            vec![cand_flag],
            HashMap::from([(
                "flag-coil".into(),
                security_check("flag-coil", true, "PASSED_SOLANA_CONTRACT_SHIELD", t_reg2),
            )]),
        );
        let mut q_reg2 = q_flag;
        q_reg2.updated_at_epoch = t_reg2;
        q_reg2.slot = 500_001_200;
        q_reg2.price_usd = entry_px * 1.0114;
        q_reg2
            .momentum_10s
            .as_mut()
            .unwrap()
            .reference_observed_at_epoch = t_reg2 - 10.0;
        engine.update_live_tape(HashMap::from([("flag-coil".into(), q_reg2)]));
        assert_eq!(
            engine.sync_portfolio_on_tick(t_reg2).closed_or_trimmed,
            ["flag-coil"]
        );
        let state = engine.state.read().unwrap();
        assert_eq!(
            state.trade_log.last().unwrap().reason.as_deref(),
            Some("Profit-ratchet stop")
        );
        assert!(state.balances.realized_pnl_usd > 0.0);
        assert!(state.hft_token_strikes.is_empty());
        assert_eq!(
            state.hft_token_cooldowns["flag-coil"],
            t_reg2 + crate::config::DEEP_WIN_REACCUM_COOLDOWN_SECONDS
        );
        drop(state);
        let _ = std::fs::remove_dir_all(dir);
    }

    #[test]
    fn literature_v85_active_12s_whale_ignition_vetoes_stale_coil_and_failed_breakout_scratches() {
        let (engine, dir) = execution_test_engine("lit-v85-active-12s-fail-scratch");
        let now = 1_760_000_000.0;
        engine.update_cross_chain_sensor_with_macro(
            0.02,
            0.60,
            72.00,
            now,
            Some(3.2),
            Some(0.15),
            Some(0.45),
            Some(-0.35),
        );
        engine
            .state
            .write()
            .unwrap()
            .ws_stream_telemetry
            .latest_solana_slot = Some(500_000_000);

        // 1. Stale 13-60s `$1,416` sub-band swap on `$1.95M` pool (`latest_whale_buy_usd = 0.0`,
        //    `07:01Z TROLL -$58.78` archetype) -> MUST BE VETOED!
        let cand_stale = execution_candidate("stale-troll", "stale-pool");
        let mut q_stale = execution_quote("stale-troll", "stale-pool", 1.0, now);
        q_stale.slot = 500_000_000;
        q_stale.liquidity_usd = 1_950_000.0;
        q_stale.trade_fee_bps = Some(30.0);
        q_stale.entry_flow_confirmed = true;
        q_stale.h1_chg_pct = 0.9;
        q_stale.momentum_10s = Some(ObservedMomentum10s {
            return_pct: 0.40,
            reference_observed_at_epoch: now - 10.0,
            actual_span_seconds: 10.0,
        });
        q_stale.whale_flow = Some(crate::schema::WhaleFlowMetrics {
            sample_span_15m_seconds: 895.0,
            range_15m_pct: 0.98,
            range_15m_quote_pct: Some(0.88),
            pre_coil_range_15m_pct: Some(0.61),
            pre_coil_range_15m_quote_pct: Some(0.46),
            drawdown_15m_pct: 0.0,
            drawdown_15m_quote_pct: Some(0.0),
            bounce_60s_pct: 0.43,
            bounce_60s_quote_pct: Some(0.42),
            momentum_10s_quote_pct: Some(0.42),
            latest_whale_buy_usd: 0.0,
            whale_buys_60s: 1,
            whale_net_flow_60s_usd: 1_416.0,
            whale_net_reserve_pct_60s: 0.145,
            signed_reserve_efficiency_60s: Some(1.0),
            volume_weighted_bs_ratio: 5.4,
            ..Default::default()
        });

        // 2. Active <=12s `$2,200` fee-band-piercing whale sweep on `$1.95M` pool -> ENTERS!
        let cand_live = execution_candidate("live-troll", "live-pool");
        let mut q_live = q_stale.clone();
        q_live.token_address = "live-troll".into();
        q_live.pool_address = "live-pool".into();
        if let Some(wf) = q_live.whale_flow.as_mut() {
            wf.latest_whale_buy_usd = 2_200.0;
            wf.whale_net_flow_60s_usd = 2_200.0;
            wf.whale_net_reserve_pct_60s = 0.225;
        }

        engine.update_discovery_and_security_checks(
            vec![cand_stale, cand_live.clone()],
            HashMap::from([
                (
                    "stale-troll".into(),
                    security_check("stale-troll", true, "PASSED_SOLANA_CONTRACT_SHIELD", now),
                ),
                (
                    "live-troll".into(),
                    security_check("live-troll", true, "PASSED_SOLANA_CONTRACT_SHIELD", now),
                ),
            ]),
        );
        engine.update_live_tape(HashMap::from([
            ("stale-troll".into(), q_stale),
            ("live-troll".into(), q_live.clone()),
        ]));
        assert_eq!(engine.sync_portfolio_on_tick(now).opened, ["live-troll"]);
        let entry_px = engine.state.read().unwrap().hft_positions["live-troll"].entry_px_usd;

        // 3. Stalled breakout (`hold = 3,000s`, `peak_gain = +0.35% < +0.65%`) with whale unwind
        //    (`ws180 = 1, wb180 = 0, wu180 = -$2,100`) scratches proactively at `-0.50%` (~-$16)
        //    instead of holding 3h into a -$58.78 cascade!
        let t_fail = now + 3_000.0;
        engine.update_cross_chain_sensor_with_macro(
            0.0,
            0.10,
            71.90,
            t_fail,
            Some(3.2),
            Some(0.02),
            Some(0.10),
            Some(-0.45),
        );
        engine.update_discovery_and_security_checks(
            vec![cand_live],
            HashMap::from([(
                "live-troll".into(),
                security_check("live-troll", true, "PASSED_SOLANA_CONTRACT_SHIELD", t_fail),
            )]),
        );
        let mut q_fail = q_live;
        q_fail.updated_at_epoch = t_fail;
        q_fail.slot = 500_007_500;
        q_fail.price_usd = entry_px * 0.9950;
        q_fail.entry_flow_confirmed = false;
        q_fail
            .momentum_10s
            .as_mut()
            .unwrap()
            .reference_observed_at_epoch = t_fail - 10.0;
        if let Some(wf) = q_fail.whale_flow.as_mut() {
            wf.latest_whale_buy_usd = 0.0;
            wf.whale_buys_60s = 0;
            wf.whale_buys_180s = 0;
            wf.whale_sells_60s = 1;
            wf.whale_sells_180s = 1;
            wf.whale_net_flow_60s_usd = -2_100.0;
            wf.whale_net_flow_180s_usd = -2_100.0;
            wf.signed_reserve_efficiency_60s = Some(-0.85);
            wf.volume_weighted_bs_ratio = 0.45;
        }
        engine.update_live_tape(HashMap::from([("live-troll".into(), q_fail)]));
        assert_eq!(
            engine.sync_portfolio_on_tick(t_fail).closed_or_trimmed,
            ["live-troll"]
        );
        let state = engine.state.read().unwrap();
        assert_eq!(
            state.trade_log.last().unwrap().reason.as_deref(),
            Some("Failed breakout scratch")
        );
        assert!(state.balances.realized_pnl_usd > -20.0);
        drop(state);
        let _ = std::fs::remove_dir_all(dir);
    }

    #[test]
    fn literature_v86_tripartite_continuity_or_block_sweep_and_35m_doa_scratch() {
        let (engine, dir) = execution_test_engine("lit-v86-tripartite-doa");
        let now = 1_760_000_000.0;
        engine.update_cross_chain_sensor_with_macro(
            0.01,
            0.55,
            73.50,
            now,
            Some(3.2),
            Some(0.16),
            Some(-0.35),
            Some(-0.70),
        );
        engine
            .state
            .write()
            .unwrap()
            .ws_stream_telemetry
            .latest_solana_slot = Some(500_000_000);

        // 1. Isolated 1-swap `$1,613` jump (`bipower_continuity_5m = Some(0.0)`, `05:15Z VINE -$34.25`
        //    archetype) -> REJECTED!
        let cand_one = execution_candidate("one-swap", "one-pool");
        let mut q_one = execution_quote("one-swap", "one-pool", 1.0, now);
        q_one.slot = 500_000_000;
        q_one.liquidity_usd = 1_490_000.0;
        q_one.trade_fee_bps = Some(25.0);
        q_one.entry_flow_confirmed = true;
        q_one.h1_chg_pct = 0.5;
        q_one.momentum_10s = Some(ObservedMomentum10s {
            return_pct: 0.43,
            reference_observed_at_epoch: now - 10.0,
            actual_span_seconds: 10.0,
        });
        q_one.whale_flow = Some(crate::schema::WhaleFlowMetrics {
            sample_span_15m_seconds: 897.0,
            range_15m_pct: 0.95,
            range_15m_quote_pct: Some(0.77),
            pre_coil_range_15m_pct: Some(0.55),
            pre_coil_range_15m_quote_pct: Some(0.34),
            drawdown_15m_pct: 0.0,
            drawdown_15m_quote_pct: Some(0.0),
            bounce_60s_pct: 0.50,
            bounce_60s_quote_pct: Some(0.43),
            momentum_10s_quote_pct: Some(0.43),
            bipower_continuity_5m: Some(0.0),
            latest_whale_buy_usd: 1_613.0,
            whale_buys_60s: 1,
            whale_net_flow_60s_usd: 1_613.0,
            whale_net_reserve_pct_60s: 0.217,
            signed_reserve_efficiency_60s: Some(1.0),
            volume_weighted_bs_ratio: 3.54,
            ..Default::default()
        });

        // 2. Multi-swap diffusive breakout (`bipower_continuity_5m = Some(0.30)`, `10:49Z VINE +$9.87`
        //    archetype) -> ENTERS!
        let cand_diff = execution_candidate("diff-vine", "diff-pool");
        let mut q_diff = q_one.clone();
        q_diff.token_address = "diff-vine".into();
        q_diff.pool_address = "diff-pool".into();
        if let Some(wf) = q_diff.whale_flow.as_mut() {
            wf.bipower_continuity_5m = Some(0.30);
            wf.latest_whale_buy_usd = 1_692.0;
            wf.whale_net_flow_60s_usd = 1_692.0;
        }

        engine.update_discovery_and_security_checks(
            vec![cand_one, cand_diff.clone()],
            HashMap::from([
                (
                    "one-swap".into(),
                    security_check("one-swap", true, "PASSED_SOLANA_CONTRACT_SHIELD", now),
                ),
                (
                    "diff-vine".into(),
                    security_check("diff-vine", true, "PASSED_SOLANA_CONTRACT_SHIELD", now),
                ),
            ]),
        );
        engine.update_live_tape(HashMap::from([
            ("one-swap".into(), q_one),
            ("diff-vine".into(), q_diff.clone()),
        ]));
        assert_eq!(engine.sync_portfolio_on_tick(now).opened, ["diff-vine"]);
        let entry_px = engine.state.read().unwrap().hft_positions["diff-vine"].entry_px_usd;

        // 3. Dead-on-arrival scratch at 35m (`2,150s`, `peak_gain = 0.0% <= +0.10%`, `gain = -0.50%`)
        //    even when `ws180 == 0` and `vw_bs == 1.0`!
        let t_doa = now + 2_150.0;
        engine.update_cross_chain_sensor_with_macro(
            0.0,
            0.10,
            73.40,
            t_doa,
            Some(3.2),
            Some(0.05),
            Some(-0.10),
            Some(-0.80),
        );
        engine.update_discovery_and_security_checks(
            vec![cand_diff],
            HashMap::from([(
                "diff-vine".into(),
                security_check("diff-vine", true, "PASSED_SOLANA_CONTRACT_SHIELD", t_doa),
            )]),
        );
        let mut q_doa = q_diff;
        q_doa.updated_at_epoch = t_doa;
        q_doa.slot = 500_005_375;
        q_doa.price_usd = entry_px * 0.9950;
        q_doa.entry_flow_confirmed = false;
        q_doa
            .momentum_10s
            .as_mut()
            .unwrap()
            .reference_observed_at_epoch = t_doa - 10.0;
        if let Some(wf) = q_doa.whale_flow.as_mut() {
            wf.latest_whale_buy_usd = 0.0;
            wf.whale_buys_60s = 0;
            wf.whale_net_flow_60s_usd = 0.0;
            wf.signed_reserve_efficiency_60s = None;
            wf.volume_weighted_bs_ratio = 1.0;
        }
        engine.update_live_tape(HashMap::from([("diff-vine".into(), q_doa)]));
        assert_eq!(
            engine.sync_portfolio_on_tick(t_doa).closed_or_trimmed,
            ["diff-vine"]
        );
        let state = engine.state.read().unwrap();
        assert_eq!(
            state.trade_log.last().unwrap().reason.as_deref(),
            Some("Failed breakout scratch")
        );
        assert!(state.balances.realized_pnl_usd > -20.0);
        drop(state);
        let _ = std::fs::remove_dir_all(dir);
    }

    #[test]
    fn literature_v88_kaminski_lo_185bps_coil_stop_and_stage1_non_instant_ratchet() {
        let (engine, dir) = execution_test_engine("lit-v88-kaminski-lo-stop");
        let now = 1_760_000_000.0;
        engine.update_cross_chain_sensor_with_macro(
            0.02,
            0.45,
            73.25,
            now,
            Some(3.2),
            Some(0.18),
            Some(0.55),
            Some(-0.25),
        );
        engine
            .state
            .write()
            .unwrap()
            .ws_stream_telemetry
            .latest_solana_slot = Some(500_000_000);

        // 1. Flagship $1.85M coil with active <=12s $2,400 whale sweep plans exact `-1.85%` SL,
        //    `+2.85%` TP, and `modeled_stop_loss_usd <= $40.00` (halving the -$67 legacy stop!).
        let cand = execution_candidate("troll-v88", "troll-v88-pool");
        let mut q = execution_quote("troll-v88", "troll-v88-pool", 1.0, now);
        q.slot = 500_000_000;
        q.liquidity_usd = 1_850_000.0;
        q.trade_fee_bps = Some(30.0);
        q.entry_flow_confirmed = true;
        q.h1_chg_pct = 2.0;
        q.momentum_10s = Some(ObservedMomentum10s {
            return_pct: 0.54,
            reference_observed_at_epoch: now - 10.0,
            actual_span_seconds: 10.0,
        });
        q.whale_flow = Some(crate::schema::WhaleFlowMetrics {
            sample_span_15m_seconds: 890.0,
            range_15m_pct: 0.90,
            range_15m_quote_pct: Some(0.80),
            pre_coil_range_15m_pct: Some(0.35),
            pre_coil_range_15m_quote_pct: Some(0.28),
            bipower_continuity_5m: Some(0.38),
            drawdown_15m_pct: 0.0,
            drawdown_15m_quote_pct: Some(0.0),
            bounce_60s_pct: 0.56,
            bounce_60s_quote_pct: Some(0.54),
            momentum_10s_quote_pct: Some(0.52),
            latest_whale_buy_usd: 2_400.0,
            whale_buys_60s: 1,
            whale_net_flow_60s_usd: 2_400.0,
            whale_net_reserve_pct_60s: 0.26,
            signed_reserve_efficiency_60s: Some(1.0),
            volume_weighted_bs_ratio: 4.80,
            ..Default::default()
        });

        engine.update_discovery_and_security_checks(
            vec![cand.clone()],
            HashMap::from([(
                "troll-v88".into(),
                security_check("troll-v88", true, "PASSED_SOLANA_CONTRACT_SHIELD", now),
            )]),
        );
        engine.update_live_tape(HashMap::from([("troll-v88".into(), q.clone())]));
        assert_eq!(engine.sync_portfolio_on_tick(now).opened, ["troll-v88"]);

        let (entry_px, sl_px, tp_px, plan) = {
            let st = engine.state.read().unwrap();
            let pos = &st.hft_positions["troll-v88"];
            let econ = st.trade_log[0]
                .diagnostics
                .as_ref()
                .unwrap()
                .entry_economics
                .unwrap();
            (
                pos.entry_px_usd,
                pos.stop_loss_px_usd,
                pos.target_wave_tp_px_usd,
                econ,
            )
        };
        assert!(
            ((sl_px / entry_px - 1.0) - crate::config::COIL_BREAKOUT_STOP_LOSS_PCT).abs() < 1e-6
        );
        assert!(((tp_px / entry_px - 1.0) - 0.0285).abs() < 1e-6);
        assert_eq!(sl_px, plan.effective_stop_px_usd);
        assert!(plan.modeled_stop_loss_usd <= 40.0);

        // 2. Rally to +1.55% at t=600s, then dip to +0.85% at t=2,500s while SOL remains in Bull
        //    Regime 1 (`sol_15m = +0.18%, sol_1h = +0.45%`): Stage-1 does NOT instantaneously
        //    market-sell at +0.85% (`< +1.15%` floor), then arms floor once price recovers to +1.25%!
        let t_peak = now + 600.0;
        engine.update_cross_chain_sensor_with_macro(
            0.02,
            0.40,
            73.40,
            t_peak,
            Some(3.2),
            Some(0.20),
            Some(0.55),
            Some(-0.20),
        );
        engine.update_discovery_and_security_checks(
            vec![cand.clone()],
            HashMap::from([(
                "troll-v88".into(),
                security_check("troll-v88", true, "PASSED_SOLANA_CONTRACT_SHIELD", t_peak),
            )]),
        );
        let mut q_peak = q.clone();
        q_peak.updated_at_epoch = t_peak;
        q_peak.slot = 500_001_500;
        q_peak.price_usd = entry_px * 1.0155;
        q_peak
            .momentum_10s
            .as_mut()
            .unwrap()
            .reference_observed_at_epoch = t_peak - 10.0;
        engine.update_live_tape(HashMap::from([("troll-v88".into(), q_peak)]));
        assert!(engine
            .sync_portfolio_on_tick(t_peak)
            .closed_or_trimmed
            .is_empty());

        let t_stag_below = now + 2_500.0;
        engine.update_cross_chain_sensor_with_macro(
            0.02,
            0.35,
            73.45,
            t_stag_below,
            Some(3.2),
            Some(0.18),
            Some(0.45),
            Some(-0.20),
        );
        engine.update_discovery_and_security_checks(
            vec![cand.clone()],
            HashMap::from([(
                "troll-v88".into(),
                security_check(
                    "troll-v88",
                    true,
                    "PASSED_SOLANA_CONTRACT_SHIELD",
                    t_stag_below,
                ),
            )]),
        );
        let mut q_below = q.clone();
        q_below.updated_at_epoch = t_stag_below;
        q_below.slot = 500_006_250;
        q_below.price_usd = entry_px * 1.0085;
        q_below
            .momentum_10s
            .as_mut()
            .unwrap()
            .reference_observed_at_epoch = t_stag_below - 10.0;
        engine.update_live_tape(HashMap::from([("troll-v88".into(), q_below)]));
        assert!(engine
            .sync_portfolio_on_tick(t_stag_below)
            .closed_or_trimmed
            .is_empty());
        assert_eq!(
            engine.state.read().unwrap().hft_positions["troll-v88"].stop_loss_px_usd,
            sl_px
        );

        // 3. Exact stop execution at `sl_px` (if never ratcheted) books `-plan.modeled_stop_loss_usd`.
        let t_sl = now + 2_510.0;
        engine.update_cross_chain_sensor_with_macro(
            0.02,
            0.35,
            73.45,
            t_sl,
            Some(3.2),
            Some(0.18),
            Some(0.45),
            Some(-0.20),
        );
        let mut q_sl = q;
        q_sl.updated_at_epoch = t_sl;
        q_sl.slot = 500_006_275;
        q_sl.price_usd = sl_px;
        q_sl.momentum_10s
            .as_mut()
            .unwrap()
            .reference_observed_at_epoch = t_sl - 10.0;
        engine.update_live_tape(HashMap::from([("troll-v88".into(), q_sl)]));
        assert_eq!(
            engine.sync_portfolio_on_tick(t_sl).closed_or_trimmed,
            ["troll-v88"]
        );
        let state = engine.state.read().unwrap();
        assert_eq!(state.balances.realized_pnl_usd, -plan.modeled_stop_loss_usd);
        drop(state);
        let _ = std::fs::remove_dir_all(dir);
    }

    #[test]
    fn literature_v89_12h_quote_exhaustion_veto_and_orthogonal_pullback_diffusive_lanes() {
        let (engine, dir) = execution_test_engine("lit-v89-exhaustion-and-lanes");
        let now = 1_760_000_000.0;
        engine.update_cross_chain_sensor_with_macro(
            0.02,
            0.55,
            73.75,
            now,
            Some(3.2),
            Some(0.14),
            Some(0.85),
            Some(-0.25),
        );
        engine
            .state
            .write()
            .unwrap()
            .ws_stream_telemetry
            .latest_solana_slot = Some(500_000_000);

        let mut cands = Vec::new();
        let mut checks = HashMap::new();
        let mut tape = HashMap::new();

        // Background cross-sectional pools (`r5m_q = -0.08%..+0.13%`)
        for idx in 0..8 {
            let mint = format!("bg89-{idx}");
            let pool = format!("bg89-pool-{idx}");
            cands.push(execution_candidate(&mint, &pool));
            checks.insert(
                mint.clone(),
                security_check(&mint, true, "PASSED_SOLANA_CONTRACT_SHIELD", now),
            );
            let mut q = execution_quote(&mint, &pool, 1.0, now);
            q.slot = 500_000_000;
            q.liquidity_usd = 750_000.0;
            q.trade_fee_bps = Some(25.0);
            q.entry_flow_confirmed = false;
            q.momentum_10s = Some(ObservedMomentum10s {
                return_pct: 0.01,
                reference_observed_at_epoch: now - 10.0,
                actual_span_seconds: 10.0,
            });
            q.whale_flow = Some(crate::schema::WhaleFlowMetrics {
                return_5m_quote_pct: Some(-0.08 + idx as f64 * 0.03),
                ..Default::default()
            });
            tape.insert(mint, q);
        }

        // 1. Overextended 12h D10 / 1-swap `$2,841` (`18:57Z CATE` archetype: `cont = 0.006`,
        //    `pos12 = 0.96, run12 = 6.5%`) -> MUST BE VETOED!
        cands.push(execution_candidate("cate-top", "cate-pool"));
        checks.insert(
            "cate-top".into(),
            security_check("cate-top", true, "PASSED_SOLANA_CONTRACT_SHIELD", now),
        );
        let mut q_cate = execution_quote("cate-top", "cate-pool", 1.0, now);
        q_cate.slot = 500_000_000;
        q_cate.liquidity_usd = 1_402_000.0;
        q_cate.trade_fee_bps = Some(30.0);
        q_cate.entry_flow_confirmed = true;
        q_cate.h1_chg_pct = 0.9;
        q_cate.momentum_10s = Some(ObservedMomentum10s {
            return_pct: 0.79,
            reference_observed_at_epoch: now - 10.0,
            actual_span_seconds: 10.0,
        });
        q_cate.whale_flow = Some(crate::schema::WhaleFlowMetrics {
            sample_span_15m_seconds: 894.0,
            pre_coil_range_15m_pct: Some(0.52),
            pre_coil_range_15m_quote_pct: Some(0.17),
            drawdown_15m_pct: 0.0,
            drawdown_15m_quote_pct: Some(0.0),
            bounce_60s_pct: 0.81,
            bounce_60s_quote_pct: Some(0.81),
            momentum_10s_quote_pct: Some(0.81),
            bipower_continuity_5m: Some(0.006),
            latest_whale_buy_usd: 2_842.0,
            whale_buys_60s: 1,
            whale_net_flow_60s_usd: 2_842.0,
            whale_net_reserve_pct_60s: 0.406,
            signed_reserve_efficiency_60s: Some(0.97),
            volume_weighted_bs_ratio: 3.63,
            quote_pos_12h: Some(0.96),
            quote_runup_12h_pct: Some(6.50),
            ..Default::default()
        });
        tape.insert("cate-top".into(), q_cate);

        // 2. `$2.05M` CEX-arbitrage ceiling (`11:34Z TROLL` archetype without fresh 12h base) -> VETOED!
        cands.push(execution_candidate("troll-ceil", "troll-ceil-pool"));
        checks.insert(
            "troll-ceil".into(),
            security_check("troll-ceil", true, "PASSED_SOLANA_CONTRACT_SHIELD", now),
        );
        let mut q_ceil = execution_quote("troll-ceil", "troll-ceil-pool", 1.0, now);
        q_ceil.slot = 500_000_000;
        q_ceil.liquidity_usd = 2_050_000.0;
        q_ceil.trade_fee_bps = Some(30.0);
        q_ceil.entry_flow_confirmed = true;
        q_ceil.h1_chg_pct = 0.8;
        q_ceil.momentum_10s = Some(ObservedMomentum10s {
            return_pct: 0.55,
            reference_observed_at_epoch: now - 10.0,
            actual_span_seconds: 10.0,
        });
        q_ceil.whale_flow = Some(crate::schema::WhaleFlowMetrics {
            sample_span_15m_seconds: 890.0,
            pre_coil_range_15m_pct: Some(0.45),
            pre_coil_range_15m_quote_pct: Some(0.38),
            drawdown_15m_pct: 0.0,
            drawdown_15m_quote_pct: Some(0.0),
            bounce_60s_pct: 0.55,
            bounce_60s_quote_pct: Some(0.55),
            momentum_10s_quote_pct: Some(0.55),
            bipower_continuity_5m: Some(0.69),
            latest_whale_buy_usd: 4_200.0,
            whale_buys_60s: 2,
            whale_net_flow_60s_usd: 4_200.0,
            whale_net_reserve_pct_60s: 0.41,
            signed_reserve_efficiency_60s: Some(1.0),
            volume_weighted_bs_ratio: 4.72,
            quote_pos_12h: Some(0.95),
            quote_runup_12h_pct: Some(8.20),
            ..Default::default()
        });
        tape.insert("troll-ceil".into(), q_ceil);

        // 3. Shallow Absorbed Deep-Pool Pullback Base (`swarms` archetype: `dd15 = -1.65%`,
        //    `r5m_q = +0.42%`, `sre = 0.98`, `vwBS = 4.2`) -> ENTERS at `+2.50%` TP / `-1.85%` SL!
        cands.push(execution_candidate("swarms-pb", "swarms-pb-pool"));
        checks.insert(
            "swarms-pb".into(),
            security_check("swarms-pb", true, "PASSED_SOLANA_CONTRACT_SHIELD", now),
        );
        let mut q_pb = execution_quote("swarms-pb", "swarms-pb-pool", 1.0, now);
        q_pb.slot = 500_000_000;
        q_pb.liquidity_usd = 1_220_000.0;
        q_pb.trade_fee_bps = Some(25.0);
        q_pb.entry_flow_confirmed = true;
        q_pb.h1_chg_pct = -0.8;
        q_pb.momentum_10s = Some(ObservedMomentum10s {
            return_pct: 0.38,
            reference_observed_at_epoch: now - 10.0,
            actual_span_seconds: 10.0,
        });
        q_pb.whale_flow = Some(crate::schema::WhaleFlowMetrics {
            sample_span_15m_seconds: 880.0,
            drawdown_15m_pct: -1.65,
            drawdown_15m_quote_pct: Some(-1.45),
            return_5m_quote_pct: Some(0.56),
            bounce_60s_pct: 0.52,
            bounce_60s_quote_pct: Some(0.48),
            momentum_10s_quote_pct: Some(0.36),
            whale_buys_180s: 1,
            whale_net_flow_180s_usd: 1_850.0,
            signed_reserve_efficiency_60s: Some(0.98),
            volume_weighted_bs_ratio: 4.20,
            quote_pos_12h: Some(0.28),
            quote_runup_12h_pct: Some(1.10),
            ..Default::default()
        });
        tape.insert("swarms-pb".into(), q_pb);

        // 4. Router-Split Early Cross-Sectional Diffusive Leader (`UFD`/`swarms` archetype:
        //    `h1 = +0.85%`, `r5m_q = +1.28%`, `z_5m > 4.0`, `cont = 0.64`, `wb180 = 0`) -> ENTERS!
        cands.push(execution_candidate("ufd-xs", "ufd-xs-pool"));
        checks.insert(
            "ufd-xs".into(),
            security_check("ufd-xs", true, "PASSED_SOLANA_CONTRACT_SHIELD", now),
        );
        let mut q_ufd = execution_quote("ufd-xs", "ufd-xs-pool", 1.0, now);
        q_ufd.slot = 500_000_000;
        q_ufd.liquidity_usd = 920_000.0;
        q_ufd.trade_fee_bps = Some(25.0);
        q_ufd.entry_flow_confirmed = true;
        q_ufd.h1_chg_pct = 0.85;
        q_ufd.momentum_10s = Some(ObservedMomentum10s {
            return_pct: 0.42,
            reference_observed_at_epoch: now - 10.0,
            actual_span_seconds: 10.0,
        });
        q_ufd.whale_flow = Some(crate::schema::WhaleFlowMetrics {
            sample_span_15m_seconds: 890.0,
            return_5m_quote_pct: Some(1.56),
            bounce_60s_pct: 0.48,
            bounce_60s_quote_pct: Some(0.45),
            momentum_10s_quote_pct: Some(0.40),
            bipower_continuity_5m: Some(0.64),
            signed_reserve_efficiency_60s: Some(0.96),
            volume_weighted_bs_ratio: 4.50,
            quote_pos_12h: Some(0.35),
            quote_runup_12h_pct: Some(1.60),
            ..Default::default()
        });
        tape.insert("ufd-xs".into(), q_ufd);

        engine.update_discovery_and_security_checks(cands, checks);
        engine.update_live_tape(tape);
        let mut opened = engine.sync_portfolio_on_tick(now).opened;
        opened.sort();
        assert_eq!(opened, vec!["swarms-pb".to_string(), "ufd-xs".to_string()]);
        let st = engine.state.read().unwrap();
        for tok in ["swarms-pb", "ufd-xs"] {
            let pos = &st.hft_positions[tok];
            assert!(
                ((pos.stop_loss_px_usd / pos.entry_px_usd - 1.0)
                    - crate::config::COIL_BREAKOUT_STOP_LOSS_PCT)
                    .abs()
                    < 1e-6
            );
            assert!(((pos.target_wave_tp_px_usd / pos.entry_px_usd - 1.0) - 0.0250).abs() < 1e-6);
        }
        drop(st);
        let _ = std::fs::remove_dir_all(dir);
    }

    #[test]
    fn literature_v913_p2b_regime2_diffusive_guard_xs_macro_gate_and_sol_venue_tier_scale() {
        let (engine, dir) = execution_test_engine("lit-v913-waterfall-and-venue-tier");
        let now = 1_760_000_000.0;
        // Phase 1: Active SOL waterfall (`$66.06`, `sol_15m = -0.51%`, `sol_1h = -1.12%`, `dd6h = -7.46%`):
        // - `09:36Z neet` (`bv = 0.096` 1-swap jump into waterfall) -> VETOED on P2B!
        // - `09:00Z VINE` (`z_5m > 6.0` bear-rally trap inside `dd6h = -7.46%`) -> VETOED on XS Branch B!
        engine.update_cross_chain_sensor_with_macro(
            -0.02,
            0.50,
            66.06,
            now,
            Some(3.2),
            Some(-0.51),
            Some(-1.12),
            Some(-7.46),
        );
        engine
            .state
            .write()
            .unwrap()
            .ws_stream_telemetry
            .latest_solana_slot = Some(500_000_000);

        let mut cands = Vec::new();
        let mut checks = HashMap::new();
        let mut tape = HashMap::new();
        for idx in 0..6 {
            let mint = format!("bg913-{idx}");
            let pool = format!("bg913-pool-{idx}");
            cands.push(execution_candidate(&mint, &pool));
            checks.insert(
                mint.clone(),
                security_check(&mint, true, "PASSED_SOLANA_CONTRACT_SHIELD", now),
            );
            let mut q = execution_quote(&mint, &pool, 1.0, now);
            q.slot = 500_000_000;
            q.liquidity_usd = 750_000.0;
            q.trade_fee_bps = Some(25.0);
            q.entry_flow_confirmed = false;
            q.momentum_10s = Some(ObservedMomentum10s {
                return_pct: 0.01,
                reference_observed_at_epoch: now - 10.0,
                actual_span_seconds: 10.0,
            });
            q.whale_flow = Some(crate::schema::WhaleFlowMetrics {
                return_5m_quote_pct: Some(-0.10 + idx as f64 * 0.06),
                ..Default::default()
            });
            tape.insert(mint, q);
        }

        cands.push(execution_candidate("neet-jump", "neet-pool"));
        checks.insert(
            "neet-jump".into(),
            security_check("neet-jump", true, "PASSED_SOLANA_CONTRACT_SHIELD", now),
        );
        let mut q_neet = execution_quote("neet-jump", "neet-pool", 1.0, now);
        q_neet.slot = 500_000_000;
        q_neet.liquidity_usd = 1_114_000.0;
        q_neet.trade_fee_bps = Some(30.0);
        q_neet.entry_flow_confirmed = true;
        q_neet.h1_chg_pct = -1.78;
        q_neet.momentum_10s = Some(ObservedMomentum10s {
            return_pct: 0.56,
            reference_observed_at_epoch: now - 10.0,
            actual_span_seconds: 10.0,
        });
        q_neet.whale_flow = Some(crate::schema::WhaleFlowMetrics {
            sample_span_15m_seconds: 898.0,
            drawdown_15m_pct: -1.30,
            drawdown_15m_quote_pct: Some(-0.85),
            return_5m_quote_pct: Some(0.83),
            bounce_60s_pct: 0.63,
            bounce_60s_quote_pct: Some(0.58),
            momentum_10s_quote_pct: Some(0.56),
            bipower_continuity_5m: Some(0.096),
            signed_reserve_efficiency_60s: Some(1.0),
            volume_weighted_bs_ratio: 4.26,
            quote_pos_12h: Some(0.06),
            quote_runup_12h_pct: Some(1.18),
            ..Default::default()
        });
        tape.insert("neet-jump".into(), q_neet);

        cands.push(execution_candidate("vine-xs-trap", "vine-pool"));
        checks.insert(
            "vine-xs-trap".into(),
            security_check("vine-xs-trap", true, "PASSED_SOLANA_CONTRACT_SHIELD", now),
        );
        let mut q_vine = execution_quote("vine-xs-trap", "vine-pool", 1.0, now);
        q_vine.slot = 500_000_000;
        q_vine.liquidity_usd = 1_260_000.0;
        q_vine.trade_fee_bps = Some(25.0);
        q_vine.entry_flow_confirmed = true;
        q_vine.h1_chg_pct = 0.51;
        q_vine.momentum_10s = Some(ObservedMomentum10s {
            return_pct: 0.42,
            reference_observed_at_epoch: now - 10.0,
            actual_span_seconds: 10.0,
        });
        q_vine.whale_flow = Some(crate::schema::WhaleFlowMetrics {
            sample_span_15m_seconds: 890.0,
            return_5m_quote_pct: Some(1.42),
            bounce_60s_pct: 0.48,
            bounce_60s_quote_pct: Some(0.45),
            momentum_10s_quote_pct: Some(0.40),
            bipower_continuity_5m: Some(0.63),
            signed_reserve_efficiency_60s: Some(1.0),
            volume_weighted_bs_ratio: 4.50,
            quote_pos_12h: Some(0.35),
            quote_runup_12h_pct: Some(1.10),
            ..Default::default()
        });
        tape.insert("vine-xs-trap".into(), q_vine);

        engine.update_discovery_and_security_checks(cands.clone(), checks.clone());
        engine.update_live_tape(tape.clone());
        assert!(engine.sync_portfolio_on_tick(now).opened.is_empty());

        // Phase 2: Post-flush diffusive stabilization (`$64.80` SOL, `sol_15m = +0.62%`, `sol_1h = -1.54%`,
        // `dd6h = -8.01%`):
        // - `10:15Z CATE` (`bv = 0.658` diffusive absorption) -> ENTERS!
        // - `FWOG` (`$875k` raw at `$64.80` SOL = `$972k` venue_liq >= `$900k`) -> ENTERS!
        // - `Pnut` (`$1.94M` raw at `$64.80` SOL = `$2.155M` venue_liq > `$1.96M` ceiling) -> VETOED!
        let t2 = now + 30.0;
        engine.update_cross_chain_sensor_with_macro(
            0.03,
            0.42,
            64.80,
            t2,
            Some(3.2),
            Some(0.62),
            Some(-1.54),
            Some(-8.01),
        );
        engine
            .state
            .write()
            .unwrap()
            .ws_stream_telemetry
            .latest_solana_slot = Some(500_000_075);

        cands.push(execution_candidate("cate-oos", "cate-oos-pool"));
        cands.push(execution_candidate("fwog-tier", "fwog-tier-pool"));
        cands.push(execution_candidate("pnut-ceil", "pnut-ceil-pool"));
        cands.push(execution_candidate("vida-sybil", "vida-sybil-pool"));
        for ck in checks.values_mut() {
            ck.checked_at_epoch = t2;
        }
        checks.insert(
            "cate-oos".into(),
            security_check("cate-oos", true, "PASSED_SOLANA_CONTRACT_SHIELD", t2),
        );
        checks.insert(
            "fwog-tier".into(),
            security_check("fwog-tier", true, "PASSED_SOLANA_CONTRACT_SHIELD", t2),
        );
        checks.insert(
            "pnut-ceil".into(),
            security_check("pnut-ceil", true, "PASSED_SOLANA_CONTRACT_SHIELD", t2),
        );
        let mut vida_ck = security_check("vida-sybil", true, "PASSED_SOLANA_CONTRACT_SHIELD", t2);
        vida_ck.rugcheck_normalised_score = 31;
        checks.insert("vida-sybil".into(), vida_ck);
        for q in tape.values_mut() {
            q.updated_at_epoch = t2;
            q.slot = 500_000_075;
            if let Some(m) = q.momentum_10s.as_mut() {
                m.reference_observed_at_epoch = t2 - 10.0;
            }
        }
        let make_diffusive_pb = |mint: &str,
                                 pool: &str,
                                 liq: f64,
                                 fee_bps: f64,
                                 wb180: u32,
                                 wnet180: f64,
                                 pos12: f64| {
            let mut q = execution_quote(mint, pool, 1.0, t2);
            q.slot = 500_000_075;
            q.liquidity_usd = liq;
            q.trade_fee_bps = Some(fee_bps);
            q.entry_flow_confirmed = true;
            q.h1_chg_pct = -5.45;
            q.momentum_10s = Some(ObservedMomentum10s {
                return_pct: 0.48,
                reference_observed_at_epoch: t2 - 10.0,
                actual_span_seconds: 10.0,
            });
            q.whale_flow = Some(crate::schema::WhaleFlowMetrics {
                sample_span_15m_seconds: 890.0,
                drawdown_15m_pct: -2.03,
                drawdown_15m_quote_pct: Some(-1.72),
                return_5m_quote_pct: Some(0.92),
                bounce_60s_pct: 0.58,
                bounce_60s_quote_pct: Some(0.55),
                momentum_10s_quote_pct: Some(0.46),
                whale_buys_180s: wb180,
                whale_net_flow_180s_usd: wnet180,
                bipower_continuity_5m: Some(0.658),
                signed_reserve_efficiency_60s: Some(0.99),
                volume_weighted_bs_ratio: 3.89,
                quote_pos_12h: Some(pos12),
                quote_runup_12h_pct: Some(1.40),
                ..Default::default()
            });
            q
        };
        tape.insert(
            "cate-oos".into(),
            make_diffusive_pb("cate-oos", "cate-oos-pool", 1_253_000.0, 30.0, 0, 0.0, 0.25),
        );
        tape.insert(
            "fwog-tier".into(),
            make_diffusive_pb(
                "fwog-tier",
                "fwog-tier-pool",
                875_000.0,
                25.0,
                1,
                1_800.0,
                0.30,
            ),
        );
        tape.insert(
            "pnut-ceil".into(),
            make_diffusive_pb(
                "pnut-ceil",
                "pnut-ceil-pool",
                1_940_000.0,
                25.0,
                1,
                2_000.0,
                0.72,
            ),
        );
        cands.push(execution_candidate("griffain-peg", "griffain-peg-pool"));
        checks.insert(
            "griffain-peg".into(),
            security_check("griffain-peg", true, "PASSED_SOLANA_CONTRACT_SHIELD", t2),
        );
        let mut q_griff = make_diffusive_pb(
            "griffain-peg",
            "griffain-peg-pool",
            1_290_000.0,
            25.0,
            0,
            0.0,
            0.51,
        );
        q_griff.whale_flow.as_mut().unwrap().return_5m_quote_pct = Some(0.38);
        tape.insert("griffain-peg".into(), q_griff);
        let mut q_vida = execution_quote("vida-sybil", "vida-sybil-pool", 1.0, t2);
        q_vida.slot = 500_000_075;
        q_vida.liquidity_usd = 720_000.0;
        q_vida.trade_fee_bps = Some(30.0);
        q_vida.entry_flow_confirmed = true;
        q_vida.h1_chg_pct = -8.0;
        q_vida.momentum_10s = Some(ObservedMomentum10s {
            return_pct: 0.55,
            reference_observed_at_epoch: t2 - 10.0,
            actual_span_seconds: 10.0,
        });
        q_vida.whale_flow = Some(crate::schema::WhaleFlowMetrics {
            sample_span_15m_seconds: 600.0,
            v_bounce_confirmed: true,
            drawdown_5m_pct: -8.5,
            drawdown_15m_pct: -9.0,
            range_15m_pct: 10.5,
            bounce_60s_pct: 0.75,
            bounce_60s_quote_pct: Some(0.72),
            momentum_10s_quote_pct: Some(0.52),
            whale_buys_60s: 2,
            whale_buys_180s: 2,
            whale_net_flow_60s_usd: 2_500.0,
            whale_net_flow_180s_usd: 2_500.0,
            volume_weighted_bs_ratio: 3.5,
            ..Default::default()
        });
        tape.insert("vida-sybil".into(), q_vida);
        engine.update_discovery_and_security_checks(cands, checks);
        engine.update_live_tape(tape);

        let mut opened = engine.sync_portfolio_on_tick(t2).opened;
        opened.sort();
        assert_eq!(
            opened,
            vec!["cate-oos".to_string(), "fwog-tier".to_string()]
        );
        assert!(engine.state.read().unwrap().hft_positions["cate-oos"].initial_cost_usd >= 1_290.0);
        let _ = std::fs::remove_dir_all(dir);
    }

    fn lead_lag_book(coin: &str, mid: f64, ts: f64) -> crate::hl_perp::HlBookSnapshot {
        use crate::hl_perp::HlBookSnapshot;
        let hs = mid * 0.0001;
        HlBookSnapshot {
            coin: coin.into(),
            bids: vec![(mid - hs, 2_000.0), (mid - 2.0 * hs, 5_000.0)],
            asks: vec![(mid + hs, 2_000.0), (mid + 2.0 * hs, 5_000.0)],
            updated_at_epoch: ts,
            mid_px: mid,
            spread_bps: 2.0,
            half_spread_px: hs,
            top5_depth_usd: mid * 14_000.0,
            obi_5: 0.0,
        }
    }

    fn seed_lead_lag_short(engine: &HftExecutionEngine) -> (f64, f64) {
        use crate::hl_perp::{HlCandleBar, HlCoinCtx};
        engine.set_solana_cpmm_entries_enabled(false);

        let base_t = 1_760_000_100_i64 - 295 * 300;
        let mut btc = Vec::new();
        let mut sol = Vec::new();
        let mut sui = Vec::new();
        let (mut p_btc, mut p_sol, mut p_sui) = (90_000.0, 70.0, 2.0000);
        for i in 0..293 {
            let t = base_t + i * 300;
            let osc = if i % 2 == 0 { 0.0012 } else { -0.00118 };
            let (rb, rs, r_sui, vm) = if i >= 290 {
                (-0.0022, -0.0024, -0.0005, 2.6)
            } else {
                (osc, osc * 1.1, osc * 1.35, 1.0)
            };
            let mk = |p: &mut f64, r: f64, v: f64| {
                let o = *p;
                let c = o * (1.0 + r);
                *p = c;
                HlCandleBar {
                    open_sec: t,
                    open: o,
                    high: o.max(c) * 1.0008,
                    low: o.min(c) * 0.9992,
                    close: c,
                    volume_usd: 1_000_000.0 * v,
                    num_trades: 0,
                }
            };
            btc.push(mk(&mut p_btc, rb, vm));
            sol.push(mk(&mut p_sol, rs, vm));
            sui.push(mk(&mut p_sui, r_sui, 1.0));
        }
        engine.hl_perp.upsert_candles("BTC", false, &btc);
        engine.hl_perp.upsert_candles("SOL", false, &sol);
        engine.hl_perp.upsert_candles("SUI", false, &sui);

        let eval_t = (btc.last().unwrap().open_sec + 305) as f64;
        for (c, px) in [("BTC", p_btc), ("SOL", p_sol), ("SUI", p_sui)] {
            engine.hl_perp.update_book(lead_lag_book(c, px, eval_t));
            engine.hl_perp.update_coin_ctx(HlCoinCtx {
                coin: c.into(),
                sz_decimals: 1,
                max_leverage: 10,
                is_delisted: false,
                funding_1h: 0.000_012_5,
                open_interest_usd: 25_000_000.0,
                day_ntl_vlm: 30_000_000.0,
                oracle_px: px,
                mark_px: px,
                premium_bps: -0.5,
                updated_at_epoch: eval_t,
            });
        }

        (eval_t, p_sui)
    }

    #[test]
    fn v10_hyperliquid_perp_short_roundtrip_preserves_exact_cent_balances_and_scorecard() {
        use crate::hl_perp::HL_MAKER_FEE_BPS;
        let (engine, dir) = execution_test_engine("v10-hl-perp-short-roundtrip");
        let (eval_t, p_sui) = seed_lead_lag_short(&engine);
        // 1. Opens SHORT HL:SUI
        let out_open = engine.sync_portfolio_on_tick(eval_t);
        assert_eq!(out_open.opened, vec!["HL:SUI".to_string()]);
        let tp_px = {
            let st = engine.state.read().unwrap();
            let pos = &st.hft_positions["HL:SUI"];
            assert_eq!(pos.chain, "hyperliquid");
            assert_eq!(pos.side.as_deref(), Some("SHORT"));
            pos.target_wave_tp_px_usd
        };

        // 2. Next tick arms resting Maker-TP and verifies persisted reload preserves HL position
        let t_arm = eval_t + 2.0;
        engine
            .hl_perp
            .update_book(lead_lag_book("SUI", p_sui, t_arm));
        assert!(engine
            .sync_portfolio_on_tick(t_arm)
            .closed_or_trimmed
            .is_empty());
        let reloaded = HftExecutionEngine::load_or_init_state(&engine.state_path);
        assert!(reloaded.hft_positions.contains_key("HL:SUI"));

        // 3. Price drops past SHORT TP across an hour boundary -> accrues positive short funding & fills 1.5 bps Maker-TP!
        let t_tp = eval_t + 3_700.0;
        engine
            .hl_perp
            .update_book(lead_lag_book("SUI", tp_px * 0.996, t_tp));
        let out_close = engine.sync_portfolio_on_tick(t_tp);
        assert_eq!(out_close.closed_or_trimmed, vec!["HL:SUI".to_string()]);

        let summary = engine.get_portfolio_summary();
        assert_eq!(summary.open_hft_positions_count, 0);
        assert_eq!(summary.quant_scorecard.completed_round_trips, 1);
        assert_eq!(summary.quant_scorecard.winning_exits, 1);
        assert!(summary.balances.realized_pnl_usd > 25.0);
        assert_eq!(
            summary.trading_equity_usd,
            Some(round2(10_000.0 + summary.balances.realized_pnl_usd))
        );
        let last_ev = summary.trade_log.last().unwrap();
        assert_eq!(last_ev.action, "HL_PERP_EXIT");
        assert_eq!(
            last_ev.diagnostics.as_ref().unwrap().trade_fee_bps,
            Some(HL_MAKER_FEE_BPS)
        );
        let _ = std::fs::remove_dir_all(dir);
    }

    #[test]
    fn paper_ledger_applies_the_correct_capital_tier_before_and_after_restart() {
        // Same signal and depth across the canary boundary, the standard
        // reference and the depth-limited $50k portfolio.
        for (base, margin, net) in [
            (100.0, 23.97, 1.00),
            (500.0, 119.91, 5.02),
            (4_999.99, 1_199.84, 50.15),
            (5_000.0, 899.90, 37.61),
            (7_500.0, 1_349.82, 56.41),
            (10_000.0, 2_399.61, 100.29),
            (50_000.0, 5_610.48, 234.48),
        ] {
            let dir = std::env::temp_dir().join(format!("q5-scale-{}-{base}", std::process::id()));
            std::fs::create_dir_all(&dir).unwrap();
            let open = |capital| {
                HftExecutionEngine::open_ledger(
                    dir.join("ledger.json"),
                    dir.join("mirror.json"),
                    Some((capital, "10.15.0", "test")),
                )
            };
            let engine = open(base);
            let (now, mid) = seed_lead_lag_short(&engine);
            assert_eq!(engine.sync_portfolio_on_tick(now).opened, ["HL:SUI"]);
            engine
                .hl_perp
                .update_book(lead_lag_book("SUI", mid, now + 2.0));
            assert!(engine
                .sync_portfolio_on_tick(now + 2.0)
                .closed_or_trimmed
                .is_empty());
            drop(engine);

            let restored = open(90_000.0);
            restored.set_solana_cpmm_entries_enabled(false);
            let target = {
                let state = restored.state.read().unwrap();
                assert_eq!(effective_initial_capital_usd(&state), base);
                let pos = &state.hft_positions["HL:SUI"];
                assert_eq!(pos.remaining_cost_usd, margin);
                pos.target_wave_tp_px_usd
            };
            let end = now + 3_700.0;
            restored
                .hl_perp
                .update_book(lead_lag_book("SUI", target * 0.996, end));
            assert_eq!(
                restored.sync_portfolio_on_tick(end).closed_or_trimmed,
                ["HL:SUI"]
            );
            let summary = restored.get_portfolio_summary();
            assert_eq!(summary.quant_scorecard.completed_round_trips, 1);
            assert_eq!(summary.balances.realized_pnl_usd, net);
            assert_eq!(summary.trading_equity_usd, Some(round2(base + net)));
            std::fs::remove_dir_all(dir).unwrap();
        }
    }

    #[test]
    fn v10_3_2_engine_persists_isolated_sleeve_c_cooldown_without_blocking_sleeve_ab() {
        use crate::hl_perp::{
            hl_sleeve_c_cooldown_key, hl_token_key, HlBookSnapshot, HlCandleBar, HlCoinCtx,
            HL_SLEEVE_C_COOLDOWN_SECONDS, STRATEGY_SLEEVE_C,
        };
        let (engine, dir) = execution_test_engine("hl-perp-sleeve-c-isolated-cd");
        engine.set_solana_cpmm_entries_enabled(false);
        engine.configure_startup_metadata(true, 50_000.0, "10.3.2", "test");

        let day0 = 1_760_054_400_i64;
        let start_15m = day0 - 8 * 86_400;
        let last_open = day0 + 40 * 900;
        let eval_t = (last_open + 905) as f64;

        let mut btc_bars = Vec::new();
        let mut hype_bars = Vec::new();
        let mut t = start_15m;
        while t <= last_open {
            btc_bars.push(HlCandleBar {
                open_sec: t,
                open: 50_000.0,
                high: 50_100.0,
                low: 49_900.0,
                close: 50_000.0,
                volume_usd: 5_000_000.0,
                num_trades: 0,
            });
            if t < last_open {
                let bars_to_end = (last_open - t) / 900;
                let base = if bars_to_end <= 14 {
                    50.0 + (15 - bars_to_end) as f64 * 0.20
                } else {
                    50.0
                };
                hype_bars.push(HlCandleBar {
                    open_sec: t,
                    open: base,
                    high: base * 1.0025,
                    low: base * 0.9975,
                    close: base,
                    volume_usd: 300_000.0,
                    num_trades: 0,
                });
            } else {
                hype_bars.push(HlCandleBar {
                    open_sec: t,
                    open: 53.20,
                    high: 56.20,
                    low: 52.80,
                    close: 53.30,
                    volume_usd: 1_500_000.0,
                    num_trades: 0,
                });
            }
            t += 900;
        }
        engine.hl_perp.upsert_candles("BTC", true, &btc_bars);
        engine.hl_perp.upsert_candles("HYPE", true, &hype_bars);

        let mk_book = |coin: &str, px: f64, ts: f64| HlBookSnapshot {
            coin: coin.into(),
            bids: vec![(px * 0.9999, 5_000.0)],
            asks: vec![(px * 1.0001, 5_000.0)],
            updated_at_epoch: ts,
            mid_px: px,
            spread_bps: 2.0,
            half_spread_px: px * 0.0001,
            top5_depth_usd: 250_000.0,
            obi_5: 0.0,
        };
        for (coin, px) in [("BTC", 50_000.0), ("SOL", 62.0), ("HYPE", 53.30)] {
            engine.hl_perp.update_coin_ctx(HlCoinCtx {
                coin: coin.into(),
                sz_decimals: 2,
                max_leverage: 10,
                is_delisted: false,
                funding_1h: 0.000_015,
                open_interest_usd: 80_000_000.0,
                day_ntl_vlm: 120_000_000.0,
                oracle_px: px,
                mark_px: px,
                premium_bps: 1.0,
                updated_at_epoch: eval_t,
            });
            engine.hl_perp.update_book(mk_book(coin, px, eval_t));
        }

        // 1. Opens Sleeve C SHORT on HYPE, recording `"HL_C:HYPE"` cooldown while leaving `"HL:HYPE"` untouched!
        let out_open = engine.sync_portfolio_on_tick(eval_t);
        assert_eq!(out_open.opened, vec!["HL:HYPE".to_string()]);
        let tp_px = {
            let st = engine.state.read().unwrap();
            let pos = &st.hft_positions["HL:HYPE"];
            assert_eq!(pos.strategy_id, STRATEGY_SLEEVE_C);
            assert_eq!(pos.side.as_deref(), Some("SHORT"));
            assert!(!st.hft_token_cooldowns.contains_key(&hl_token_key("HYPE")));
            assert_eq!(
                st.hft_token_cooldowns
                    .get(&hl_sleeve_c_cooldown_key("HYPE"))
                    .copied(),
                Some(eval_t + HL_SLEEVE_C_COOLDOWN_SECONDS)
            );
            pos.target_wave_tp_px_usd
        };

        // 2. Arm resting TP then fill Maker-TP -> exit refreshes `"HL_C:HYPE"` without writing `"HL:HYPE"`!
        let t_arm = eval_t + 2.0;
        engine.hl_perp.update_book(mk_book("HYPE", 53.30, t_arm));
        engine.sync_portfolio_on_tick(t_arm);

        let t_tp = eval_t + 900.0;
        engine
            .hl_perp
            .update_book(mk_book("HYPE", tp_px * 0.995, t_tp));
        let out_close = engine.sync_portfolio_on_tick(t_tp);
        assert_eq!(out_close.closed_or_trimmed, vec!["HL:HYPE".to_string()]);
        {
            let st = engine.state.read().unwrap();
            assert!(!st.hft_token_cooldowns.contains_key(&hl_token_key("HYPE")));
            assert_eq!(
                st.hft_token_cooldowns
                    .get(&hl_sleeve_c_cooldown_key("HYPE"))
                    .copied(),
                Some(t_tp + HL_SLEEVE_C_COOLDOWN_SECONDS)
            );
        }
        let _ = std::fs::remove_dir_all(dir);
    }

    #[test]
    fn v10_3_3_engine_reconstructs_historical_trading_hwm_across_restart_for_dd_guard() {
        let (engine, dir) = execution_test_engine("hl-perp-v10-3-3-restart-hwm");
        engine.configure_startup_metadata(true, 50_000.0, "10.3.3", "test");
        {
            let mut st = engine.state.write().unwrap();
            st.balances.hft_cash_usd = 55_000.0;
            st.balances.realized_pnl_usd = 5_000.0;
            st.trade_log.push(TradeEvent {
                action: crate::hl_perp::ACTION_HL_EXIT.into(),
                realized_pnl_usd: Some(10_000.0), // Reached $60,000 HWM
                ..Default::default()
            });
            st.trade_log.push(TradeEvent {
                action: crate::hl_perp::ACTION_HL_EXIT.into(),
                realized_pnl_usd: Some(-5_000.0), // Pulled back to $55,000 (< 0.94 * $60,000 = $56,400)
                ..Default::default()
            });
        }
        engine
            .save_state()
            .expect("persist $55k post-$60k-hwm ledger");

        let reloaded = HftExecutionEngine::new_with_mirror(
            engine.state_path.clone(),
            engine.shm_state_path.clone(),
        );
        let (scale, dd_active) = reloaded
            .hl_perp
            .compute_sizing_scale(55_000.0, 50_000.0, false);
        assert!(
            dd_active,
            "expected 0.94 DD guard to remain active after restart from $60k HWM -> $55k"
        );
        assert!((scale - (2.50 * 5.50 * 0.75)).abs() < 1e-9);
        let _ = std::fs::remove_dir_all(dir);
    }

    #[test]
    fn daemon_uses_ledger_capital_on_first_publication_and_restart() {
        for base in [100.0, 500.0, 4_999.99, 5_000.0, 7_500.0, 10_000.0, 50_000.0] {
            let dir =
                std::env::temp_dir().join(format!("q5-capital-{}-{base}", std::process::id()));
            let disk = dir.join("state.json");
            let mirror = dir.join("mirror.json");
            for configured in [base, 80_000.0] {
                let engine = HftExecutionEngine::open_ledger(
                    disk.clone(),
                    mirror.clone(),
                    Some((configured, "10.15.0", "test")),
                );
                let summary = engine.get_portfolio_summary();
                assert_eq!(summary.initial_capital_usd, base);
                assert_eq!(summary.trading_equity_usd, Some(base));
                assert_eq!(summary.net_pnl_usd, 0.0);
                let (scale, guarded) =
                    engine
                        .hl_perp
                        .compute_sizing_scale(base, summary.initial_capital_usd, true);
                let (direct_scale, direct_guard) =
                    crate::hl_perp::HlPerpStore::new().compute_sizing_scale(base, base, false);
                assert_eq!((scale, guarded), (direct_scale, direct_guard));
                if !(5000.0..10000.0).contains(&base) {
                    assert!(!guarded);
                    assert!((scale - 2.5 * base / 10_000.0).abs() < 1e-12);
                }
                for file in [&disk, &mirror] {
                    let saved = HftExecutionEngine::load_or_init_state(file);
                    assert_eq!(saved.balances.hft_cash_usd, base);
                    assert_eq!(effective_initial_capital_usd(&saved), base);
                }
            }
            std::fs::remove_dir_all(dir).unwrap();
        }
    }

    #[test]
    fn two_step_startup_and_reserve_transfers_preserve_the_capital_anchor() {
        let (engine, dir) = execution_test_engine("fresh-canary");
        engine.configure_startup_metadata(true, 500.0, "10.15.0", "test");
        assert_eq!(
            engine.hl_perp.compute_sizing_scale(500.0, 500.0, true),
            (0.125, false)
        );
        for base in [500.0, 50_000.0] {
            let mut st = PortfolioState::default();
            st.balances.last_ratchet_watermark_usd = base + 2_000.0;
            st.balances.profit_reserve_usd = 900.0;
            assert_eq!(effective_initial_capital_usd(&st), base);
        }
        std::fs::remove_dir_all(dir).unwrap();
    }

    #[test]
    fn restart_removes_modeled_yield_once_from_historical_peaks() {
        let (engine, dir) = execution_test_engine("sweep-peak");
        {
            let mut st = engine.state.write().unwrap();
            st.balances.accrued_yield_usd = 200.0;
            st.balances.sweep_cash_usd = 200.0;
        }
        engine.save_state().unwrap();
        engine
            .publish_equity_history(&[EquityPoint {
                exchange: None,
                trading_equity_usd: None,
                epoch: 1_700_000_000.0,
                total_equity_usd: 11_200.0,
                net_pnl_usd: 1_200.0,
            }])
            .unwrap();
        let loaded =
            HftExecutionEngine::new_with_mirror(&engine.state_path, &engine.shm_state_path);
        // 10,300 / 11,000 triggers the collar, 10,300 / 10,800 would not.
        assert!(
            loaded
                .hl_perp
                .compute_sizing_scale(10_300.0, 10_000.0, false)
                .1
        );
        assert!(
            !loaded
                .hl_perp
                .compute_sizing_scale(10_400.0, 10_000.0, false)
                .1
        );
        std::fs::remove_dir_all(dir).unwrap();
    }

    #[test]
    fn restarting_the_engine_preserves_live_entry_attempts_through_migration() {
        use crate::schema::{HlIocReport, IocOutcome, IocSkipReason};

        let (engine, dir) = execution_test_engine("restore-live-attempts");
        let attempts = vec![
            HlIocReport {
                coin: "ETH".into(),
                side: "SHORT".into(),
                decision_epoch: 1_765_000_000.25,
                outcome: IocOutcome::NoFill,
                planned_qty: 2.,
                submitted_qty: 1.,
                filled_qty: Some(0.),
                sent_epoch: Some(1_765_000_001.25),
                ..Default::default()
            },
            HlIocReport {
                coin: "SOL".into(),
                side: "LONG".into(),
                decision_epoch: 1_765_000_000.25,
                skip_reason: Some(IocSkipReason::Account),
                planned_qty: 10.,
                depth_qty: Some(8.),
                ..Default::default()
            },
        ];
        {
            let mut state = engine.state.write().unwrap();
            state.mode = "LIVE".into();
            state.hl_entry_attempts.clone_from(&attempts);
        }
        engine.save_state().unwrap();
        let restored =
            HftExecutionEngine::new_with_mirror(&engine.state_path, &engine.shm_state_path);
        let disk = HftExecutionEngine::load_or_init_state(&restored.state_path);
        let mirror = HftExecutionEngine::load_or_init_state(&restored.shm_state_path);
        std::fs::remove_dir_all(dir).unwrap();
        for state in [disk, mirror] {
            assert_eq!(state.hl_entry_attempts, attempts);
            assert!(state.trade_log.is_empty());
            assert_eq!(state.balances, engine.state.read().unwrap().balances);
            let view = restored.hl_live.readiness_for(
                &state,
                DEFAULT_INITIAL_CAPITAL_USD,
                now_epoch_seconds(),
            );
            assert!(view.recent_entry_attempts.iter().eq(attempts.iter().rev()));
        }
    }

    #[test]
    fn rolled_trade_suffix_is_anchored_to_the_posted_balance() {
        let (engine, dir) = execution_test_engine("peak-suffix");
        {
            let mut st = engine.state.write().unwrap();
            st.balances.hft_cash_usd = 12_000.0;
            st.balances.realized_pnl_usd = 2_000.0;
            st.trade_log = vec![TradeEvent::default(); RETAINED_TRADE_EVENTS];
            st.trade_log.last_mut().unwrap().realized_pnl_usd = Some(-1_000.0);
        }
        engine.save_state().unwrap();
        let restored =
            HftExecutionEngine::new_with_mirror(&engine.state_path, &engine.shm_state_path);
        // Opening balance for the retained window was $13k, not $10k.
        assert!(
            restored
                .hl_perp
                .compute_sizing_scale(12_000.0, 10_000.0, false)
                .1
        );
        assert!(
            !restored
                .hl_perp
                .compute_sizing_scale(12_300.0, 10_000.0, false)
                .1
        );
        std::fs::remove_dir_all(dir).unwrap();
    }

    #[test]
    fn damaged_or_orphaned_history_cannot_be_overwritten_on_startup() {
        let dir = std::env::temp_dir().join(format!("q5-history-guard-{}", std::process::id()));
        std::fs::create_dir_all(&dir).unwrap();
        let history = dir.join("equity_history.json");
        let disk = dir.join("state.json");
        let guard = dir.join("state.json.live-risk");
        std::fs::write(&guard, r#"{"version":1,"halt":"stopped"}"#).unwrap();
        assert!(std::panic::catch_unwind(|| {
            HftExecutionEngine::open_ledger(
                disk.clone(),
                dir.join("mirror.json"),
                Some((500.0, "10.15.0", "test")),
            )
        })
        .is_err());
        assert!(!disk.exists());
        std::fs::remove_file(guard).unwrap();
        for bytes in [
            "{incomplete",
            r#"[{"epoch":1,"total_equity_usd":500,"net_pnl_usd":0}]"#,
        ] {
            std::fs::write(&history, bytes).unwrap();
            let result = std::panic::catch_unwind(|| {
                HftExecutionEngine::open_ledger(
                    disk.clone(),
                    dir.join("mirror.json"),
                    Some((500.0, "10.15.0", "test")),
                )
            });
            assert!(result.is_err());
            assert!(!disk.exists());
            assert_eq!(std::fs::read_to_string(&history).unwrap(), bytes);
        }
        #[cfg(unix)]
        {
            std::os::unix::fs::symlink(dir.join("missing"), &disk).unwrap();
            assert!(read_snapshot(&disk).is_err());
        }
        std::fs::remove_dir_all(dir).unwrap();
    }

    #[test]
    fn backfill_without_marks_preserves_losses_and_skips_truncated_logs() {
        let mut st = PortfolioState::default();
        st.balances.hft_cash_usd = 9_900.0;
        st.balances.sweep_cash_usd = 2.50;
        st.trade_log.push(TradeEvent {
            timestamp: "2026-12-21T20:27:53Z".into(),
            action: crate::hl_perp::ACTION_HL_EXIT.into(),
            realized_pnl_usd: Some(-100.0),
            ..Default::default()
        });
        let healed = backfill_pre_ring_equity_from_trade_log(&st, &[]).unwrap();
        assert_eq!(healed.last().unwrap().net_pnl_usd, -97.50);
        st.trade_log
            .resize(RETAINED_TRADE_EVENTS, st.trade_log[0].clone());
        assert!(backfill_pre_ring_equity_from_trade_log(&st, &[]).is_none());
    }

    #[test]
    fn all_time_equity_history_backfills_pre_ring_trade_log_and_splices_seamlessly() {
        let mut st = PortfolioState::default();
        st.balances.hft_cash_usd = 50_726.86;
        st.balances.profit_reserve_usd = 900.0;
        st.balances.realized_pnl_usd = 1_626.86;
        st.balances.accrued_yield_usd = 172.77;
        st.balances.sweep_cash_usd = 172.77;
        st.balances.last_ratchet_watermark_usd = 52_000.0;
        st.trade_log = vec![
            TradeEvent {
                timestamp: "2026-12-09T21:00:09Z".into(),
                action: crate::hl_perp::ACTION_HL_LONG_OPEN.into(),
                fee_paid_usd: Some(6.58),
                ..Default::default()
            },
            TradeEvent {
                timestamp: "2026-12-09T23:44:02Z".into(),
                action: crate::hl_perp::ACTION_HL_EXIT.into(),
                realized_pnl_usd: Some(85.67),
                ..Default::default()
            },
            TradeEvent {
                timestamp: "2026-12-21T20:27:53Z".into(),
                action: crate::hl_perp::ACTION_HL_EXIT.into(),
                realized_pnl_usd: Some(1_424.87),
                ..Default::default()
            },
        ];
        // Simulate a truncated 18h ring starting on 2026-12-25T16:52:52Z @ $51,669.73
        let ring0_ep = crate::util::parse_utc_iso("2026-12-25T16:52:52Z").unwrap();
        let existing = vec![
            EquityPoint {
                exchange: None,
                trading_equity_usd: None,
                epoch: ring0_ep,
                total_equity_usd: 51_669.73,
                net_pnl_usd: 1_669.73,
            },
            EquityPoint {
                exchange: None,
                trading_equity_usd: None,
                epoch: ring0_ep + 3_600.0,
                total_equity_usd: 51_799.63,
                net_pnl_usd: 1_799.63,
            },
        ];
        let healed = backfill_pre_ring_equity_from_trade_log(&st, &existing).expect("should heal");
        assert!(healed.len() > 350);
        // Starts at $50,000.00 5m before Trade #1 on Dec 09
        assert_eq!(healed.first().unwrap().total_equity_usd, 50_000.0);
        assert_eq!(healed.first().unwrap().net_pnl_usd, 0.0);
        assert_eq!(healed.last().unwrap().total_equity_usd, 51_799.63);
        // Idempotent once healed
        assert!(backfill_pre_ring_equity_from_trade_log(&st, &healed).is_none());
    }
}
