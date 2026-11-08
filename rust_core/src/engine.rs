//! Pure-Rust HFT Execution Engine (`engine.rs`):
//!   - Manages `PortfolioState` and `Vec<EquityPoint>`, loading/saving `data/portfolio_state.json`
//!     and `data/equity_history.json` (and mirroring `/dev/shm/q5_portfolio_state.json`).
//!   - `sync_portfolio_on_tick`: Evaluates BOTH open Solana HFT position exits
//!     (`crate::hft_engine::evaluate_hft_scalp_tick`) AND new Slot-0 Jito Frankfurt HFT entries
//!     (`crate::hft_engine::evaluate_hft_slot0_entry`) immediately on every WebSocket push in
//!     measured in-memory Rust processing time.
//!   - Records exact in-memory Rust decision time in `GLOBAL_TICK_TELEMETRY.record_tick_processing_ns(ns)`.
//!   - Accrues modeled 70% Kamino USDC (`8.45% APY`) + 30% JitoSOL (`4.86% APY`) yield on idle
//!     `hft_cash_usd` and skims `$450` at each `+$1,000` watermark step.
//!   - Sends non-blocking Telegram notifications via a bounded single-worker channel.

use crate::config::{
    DEFAULT_BASE_BULLET_USD, DEX_LP_FEE_BPS, HFT_COPY_WAVE_SLIPPAGE_BPS, JITOSOL_APY_PCT,
    JITO_FRANKFURT_TIP_USD, KAMINO_USDC_APY_PCT, LOSS_QUARANTINE_SECONDS, MAX_10S_IMPULSE_PCT,
    MAX_CONCURRENT_SCALPS, MAX_HOLD_SECONDS, MIN_10S_IMPULSE_PCT, MIN_1H_TREND_CHG_PCT,
    MIN_1M_BUY_SELL_RATIO, MIN_5M_BUYS_COUNT, MIN_CASH_RESERVE_USD, MIN_POOL_LIQUIDITY_USD,
    TOKEN_COOLDOWN_SECONDS, WATERMARK_SKIM_USD, WATERMARK_STEP_USD,
};
use crate::config::{MAX_TAPE_STALENESS_SECONDS, SOLANA_BASE_AND_CU_FEE_USD};
use crate::hft_engine::{cpmm_average_price_impact, estimate_net_liquidation_value_usd};
use crate::util::{format_utc_iso, load_dotenv_map, now_epoch_seconds, round1, round2, round4};
use serde::{Deserialize, Serialize};
use std::collections::HashMap;
use std::path::{Path, PathBuf};
use std::sync::mpsc::{sync_channel, SyncSender};
use std::sync::{Arc, Mutex, RwLock};
use std::time::Instant;

use crate::config::DEFAULT_ARCHITECTURE as ARCHITECTURE_NAME;
use crate::config::DEFAULT_JITO_BUNDLE_URL as JITO_BUNDLE_URL;
use crate::config::DEFAULT_TOTAL_CAPITAL_USD as DEFAULT_INITIAL_CAPITAL_USD;

use crate::schema::{
    CrossChainSensor, EquityPoint, HftPosition, PodMetrics, PortfolioState, PortfolioSummary,
    QuantScorecard, TradeEvent, YieldSweepBreakdown, YieldSweepState, GLOBAL_TICK_TELEMETRY,
};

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
    pub buys_5m: u32,
    pub sells_5m: u32,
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
    pub m5_chg_pct: f64,
    pub h1_chg_pct: f64,
    pub m5_buys: f64,
    pub m5_sells: f64,
    pub m5_bs_ratio: f64,
    pub h1_bs_ratio: f64,
    pub slot: u64,
    pub cabal_slots_delta: i32,
    pub source: String,
    pub execution_liquidity_supported: bool,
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
            "HFT_SLOT0_JITO_BUY" => {
                let bullet = event.bullet_usd.unwrap_or(DEFAULT_BASE_BULLET_USD);
                let px = event.entry_px_usd.unwrap_or(0.0);
                let score = event.impulse_score.unwrap_or(0.0);
                Some(format!(
                    "🚀 <b>[SOLANA JITO SLOT-0 BUY] {sym} — ${bullet:.2}</b>\n\
                     <b>Engine:</b> Solana DEX HFT Engine\n\
                     <b>Entry Price:</b> <code>${px:.6}</code>\n\
                     <b>Impulse Score:</b> <code>{score:.1}</code>\n\
                     <i>{} · {}</i>",
                    event.timestamp, event.mode
                ))
            }
            act if act.contains("WAVE_TP") || act.contains("EXIT") || act.contains("EJECT") => {
                let pnl = event.realized_pnl_usd.unwrap_or(0.0);
                let fee = event.fee_paid_usd.unwrap_or(0.0);
                let emoji = if pnl >= 0.0 { "🟢" } else { "🔴" };
                let sign = if pnl >= 0.0 { "+" } else { "-" };
                Some(format!(
                    "{emoji} <b>[SOLANA HFT EXIT] {sym} — {sign}${:.2} Net PnL</b>\n\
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
    publication_lock: Mutex<()>,
    pub state_path: PathBuf,
    pub equity_history_path: PathBuf,
    pub shm_state_path: PathBuf,
    pub state: RwLock<PortfolioState>,
    pub equity_history: RwLock<Vec<EquityPoint>>,
    pub candidates: RwLock<Vec<DiscoveredTokenCandidate>>,
    pub security_cache: RwLock<HashMap<String, bool>>,
    pub live_tape: RwLock<HashMap<String, PoolTapeObservation>>,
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
        let state_path = state_path.into();
        let parent = state_path
            .parent()
            .map(Path::to_path_buf)
            .unwrap_or_else(|| PathBuf::from("data"));
        let equity_history_path = parent.join("equity_history.json");
        let shm_state_path = mirror_path.into();
        let state = Self::load_or_init_state(&state_path);
        let equity_history = Self::load_equity_history(&equity_history_path);

        let engine = Self {
            publication_lock: Mutex::new(()),
            state_path,
            equity_history_path,
            shm_state_path,
            state: RwLock::new(state),
            equity_history: RwLock::new(equity_history),
            candidates: RwLock::new(Vec::new()),
            security_cache: RwLock::new(HashMap::new()),
            live_tape: RwLock::new(HashMap::new()),
            telegram: Arc::new(TelegramNotifier::new()),
        };
        engine
            .save_state()
            .expect("initial portfolio publication failed");
        engine
    }

    pub fn load_or_init_state(state_path: &Path) -> PortfolioState {
        if let Ok(raw) = std::fs::read_to_string(state_path) {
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
                return parsed;
            }
            panic!("invalid portfolio schema; refusing to reset capital");
        }
        assert!(
            !state_path.exists(),
            "portfolio unreadable; refusing to reset capital"
        );
        PortfolioState::default()
    }

    fn load_equity_history(history_path: &Path) -> Vec<EquityPoint> {
        if let Ok(raw) = std::fs::read_to_string(history_path) {
            if let Ok(points) = serde_json::from_str::<Vec<EquityPoint>>(&raw) {
                return crate::schema::equity_history_points(&points);
            }
        }
        Vec::new()
    }

    pub fn update_cross_chain_sensor(
        &self,
        impulse_3s_pct: f64,
        l2_obi: f64,
        sol_mid_usd: f64,
        observed_epoch: f64,
    ) {
        if !impulse_3s_pct.is_finite()
            || !l2_obi.is_finite()
            || !observed_epoch.is_finite()
            || l2_obi.abs() > 1.0
        {
            return;
        }
        if let Ok(mut st) = self.state.write() {
            st.cross_chain_sensor = CrossChainSensor {
                updated_at_epoch: observed_epoch,
                sol_perp_3s_impulse_pct: impulse_3s_pct,
                sol_perp_l2_obi: l2_obi,
                sol_mid_px_usd: if sol_mid_usd.is_finite() && sol_mid_usd > 0.0 {
                    Some(sol_mid_usd)
                } else {
                    None
                },
                veto_active: Some(impulse_3s_pct <= -0.60 || l2_obi < -0.45),
            };
        }
    }

    pub fn update_discovery_and_security(
        &self,
        candidates: Vec<DiscoveredTokenCandidate>,
        security_verdicts: HashMap<String, bool>,
    ) {
        if let Ok(mut c) = self.candidates.write() {
            *c = candidates;
        }
        if let Ok(mut sc) = self.security_cache.write() {
            *sc = security_verdicts;
        }
    }

    pub fn update_live_tape(&self, observations: HashMap<String, PoolTapeObservation>) {
        if let Ok(mut tape) = self.live_tape.write() {
            for (k, v) in observations {
                if tape.get(&k).is_some_and(|prev| prev.slot > v.slot) {
                    continue;
                }
                tape.insert(k, v);
            }
        }
    }

    /// Evaluates BOTH open Solana HFT position exits (`evaluate_hft_scalp_tick`) AND
    /// new Slot-0 Jito Frankfurt HFT entries (`evaluate_hft_slot0_entry`) plus modeled
    /// Kamino/JitoSOL yield sweep & profit ratchet. Timing excludes lock acquisition,
    /// timestamps, notifications, serialization, network and persistence.
    pub fn sync_portfolio_on_tick(&self, now_epoch: f64) -> TickSyncOutcome {
        let mut state = self.state.write().expect("state lock poisoned");
        let tape = self.live_tape.read().expect("tape lock poisoned");
        let candidates = self.candidates.read().expect("candidates lock poisoned");
        let sec_cache = self.security_cache.read().expect("security lock poisoned");

        // Begin hot-path in-memory decision timer
        let decision_start = Instant::now();
        let idle_before = state.balances.hft_cash_usd.max(0.0);

        let sensor_age = now_epoch - state.cross_chain_sensor.updated_at_epoch;
        let sensor_fresh = (-2.0..=15.0).contains(&sensor_age)
            && state.cross_chain_sensor.sol_perp_3s_impulse_pct.is_finite()
            && state.cross_chain_sensor.sol_perp_l2_obi.is_finite()
            && state.cross_chain_sensor.sol_perp_l2_obi.abs() <= 1.0;
        let sol_impulse = if sensor_fresh {
            state.cross_chain_sensor.sol_perp_3s_impulse_pct
        } else {
            0.0
        };
        let sol_obi = if sensor_fresh {
            state.cross_chain_sensor.sol_perp_l2_obi
        } else {
            0.0
        };

        let mut opened = Vec::new();
        let mut closed_or_trimmed = Vec::new();
        let mut pending_events: Vec<TradeEvent> = Vec::new();

        // ---------------------------------------------------------------------
        // STEP A: Evaluate open Solana HFT positions (`evaluate_hft_scalp_tick`)
        // ---------------------------------------------------------------------
        let open_addrs: Vec<String> = state.hft_positions.keys().cloned().collect();
        for t_addr in open_addrs {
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
            ) = {
                let pos = match state.hft_positions.get_mut(&t_addr) {
                    Some(p) => p,
                    None => continue,
                };
                let mut cur_px = pos.current_px_usd;
                let mut cur_liq = pos.liquidity_usd;
                if let Some(obs) = tape.get(&t_addr) {
                    if obs.pool_address == pos.pool_address || pos.pool_address.is_empty() {
                        if obs.price_usd > 0.0 && obs.price_usd.is_finite() {
                            cur_px = obs.price_usd;
                        }
                        if obs.liquidity_usd > 0.0 && obs.liquidity_usd.is_finite() {
                            cur_liq = obs.liquidity_usd;
                        }
                    }
                }
                let entry_px = pos.entry_px_usd.max(1e-12);
                let peak_px = pos.peak_px_usd.max(entry_px).max(cur_px);
                let hold_secs = (now_epoch - pos.opened_at_epoch).max(0.0);

                let sl_in = if pos.stop_loss_px_usd > 0.0 {
                    pos.stop_loss_px_usd
                } else {
                    entry_px * (1.0 + crate::config::HARD_STOP_LOSS_PCT)
                };
                let liq_in = if cur_liq > 0.0 { cur_liq } else { 150_000.0 };
                let max_hold_in = if pos.max_hold_seconds > 0.0 {
                    pos.max_hold_seconds
                } else {
                    MAX_HOLD_SECONDS
                };

                let res = crate::hft_engine::evaluate_hft_scalp_tick_with_security(
                    crate::hft_engine::HftExitInput {
                        entry_px,
                        target_tp_px: pos.target_wave_tp_px_usd,
                        cur_px,
                        peak_px,
                        cur_sl_px: sl_in,
                        remaining_cost_usd: pos.remaining_cost_usd,
                        pool_liquidity_usd: liq_in,
                        hold_seconds: hold_secs,
                        max_hold_seconds: max_hold_in,
                        wave_tp_triggered: if pos.wave_tp_triggered { 1 } else { 0 },
                        sol_perp_3s_impulse_pct: sol_impulse,
                        sol_perp_l2_obi: sol_obi,
                    },
                    sec_cache.get(&t_addr) == Some(&false),
                );
                if res.action_code == -9 {
                    continue;
                }
                pos.current_px_usd = cur_px;
                pos.liquidity_usd = cur_liq;
                pos.peak_px_usd = peak_px;
                let gain = (cur_px - entry_px) / entry_px;
                pos.gain_pct = round2(gain * 100.0);
                pos.peak_gain_pct = round2(((peak_px - entry_px) / entry_px) * 100.0);
                (pos.current_value_usd, pos.unrealized_pnl_usd) =
                    estimate_net_liquidation_value_usd(
                        pos.remaining_cost_usd,
                        entry_px,
                        cur_px,
                        pos.liquidity_usd,
                    );
                pos.hold_seconds = round1(hold_secs);
                pos.stop_loss_px_usd = res.new_stop_loss_px;

                if res.action_code != 0 && res.fraction_to_sell > 0.0 {
                    let cost_sold = res.cost_sold_usd;
                    let should_remove = cost_sold >= pos.remaining_cost_usd;
                    let fee_u = round2(res.fee_and_jito_usd);
                    let pnl = round2(res.net_realized_pnl_usd);
                    pos.realized_pnl_usd = pos.realized_pnl_usd.map(|prev| round2(prev + pnl));
                    let proceeds = round2((cost_sold + pnl).max(0.0));
                    pos.remaining_cost_usd = round2((pos.remaining_cost_usd - cost_sold).max(0.0));
                    pos.fees_paid_usd = round2(pos.fees_paid_usd + fee_u);
                    (pos.current_value_usd, pos.unrealized_pnl_usd) =
                        estimate_net_liquidation_value_usd(
                            pos.remaining_cost_usd,
                            entry_px,
                            cur_px,
                            pos.liquidity_usd,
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
                if should_remove {
                    state.hft_positions.remove(&t_addr);
                }

                // Apply outcome-based cooldown once, on the completed position's net P&L.
                // Unknown legacy outcomes get the longer cooldown without an invented loss strike.
                if should_remove
                    && (position_net_pnl.is_none_or(|pnl| pnl <= 0.0)
                        || sec_cache.get(&t_addr) == Some(&false))
                {
                    state
                        .hft_token_cooldowns
                        .insert(t_addr.clone(), now_epoch + LOSS_QUARANTINE_SECONDS);
                    if position_net_pnl.is_some() || sec_cache.get(&t_addr) == Some(&false) {
                        let strikes = state.hft_token_strikes.entry(t_addr.clone()).or_insert(0);
                        *strikes = strikes.saturating_add(1);
                        if *strikes >= 2 && !state.tokens_bought_once.contains(&t_addr) {
                            state.tokens_bought_once.push(t_addr.clone());
                        }
                    }
                } else if should_remove {
                    state
                        .hft_token_cooldowns
                        .insert(t_addr.clone(), now_epoch + TOKEN_COOLDOWN_SECONDS);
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
                    ..Default::default()
                });
                closed_or_trimmed.push(t_addr);
            }
        }

        // Prune expired token cooldowns
        state.hft_token_cooldowns.retain(|_, exp| now_epoch <= *exp);

        // ---------------------------------------------------------------------
        // STEP B: Evaluate New Slot-0 Jito Frankfurt HFT Entries (`evaluate_hft_slot0_entry`)
        // ---------------------------------------------------------------------
        if sensor_fresh && state.hft_positions.len() < MAX_CONCURRENT_SCALPS {
            for cand in candidates.iter() {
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
                if !obs.updated_at_epoch.is_finite()
                    || obs.updated_at_epoch <= 0.0
                    || !(-0.5..=MAX_TAPE_STALENESS_SECONDS)
                        .contains(&(now_epoch - obs.updated_at_epoch))
                {
                    continue;
                }
                if obs.source != "PROCESSED_POOL_OBSERVATION"
                    || obs.pool_address != cand.pool_address
                    || !obs.execution_liquidity_supported
                {
                    continue;
                }
                let liq = if obs.liquidity_usd > 0.0 {
                    obs.liquidity_usd
                } else {
                    cand.liquidity_usd
                };
                if liq < MIN_POOL_LIQUIDITY_USD {
                    continue;
                }
                if obs.m5_buys < f64::from(MIN_5M_BUYS_COUNT)
                    || obs.m5_bs_ratio < MIN_1M_BUY_SELL_RATIO
                    || !(MIN_10S_IMPULSE_PCT..=MAX_10S_IMPULSE_PCT).contains(&obs.m5_chg_pct)
                    || obs.h1_chg_pct < MIN_1H_TREND_CHG_PCT
                {
                    continue;
                }
                let is_safe = sec_cache.get(t_addr).copied().unwrap_or(false);
                if !is_safe {
                    continue;
                }

                let decision =
                    crate::hft_engine::evaluate_hft_slot0_entry(crate::hft_engine::HftEntryInput {
                        spot_px_usd: obs.price_usd,
                        pool_liquidity_usd: liq,
                        cabal_slots_delta: obs.cabal_slots_delta,
                        buy_sell_ratio_1m: obs.m5_bs_ratio,
                        price_impulse_10s_pct: obs.m5_chg_pct,
                        sol_perp_3s_impulse_pct: sol_impulse,
                        sol_perp_l2_obi: sol_obi,
                        is_pre_cached_safe: 1,
                        base_hft_bullet_usd: DEFAULT_BASE_BULLET_USD,
                    });
                if decision.action_code != 1 || decision.impulse_score < 65.0 {
                    continue;
                }

                let max_affordable = (((state.balances.hft_cash_usd
                    - MIN_CASH_RESERVE_USD
                    - JITO_FRANKFURT_TIP_USD
                    - SOLANA_BASE_AND_CU_FEE_USD)
                    / (1.0 + DEX_LP_FEE_BPS / 10_000.0))
                    .max(0.0)
                    * 100.0)
                    .floor()
                    / 100.0;
                let mut bullet_u = round2(decision.bullet_usd).min(max_affordable);
                let mut entry_fee_u = round2(
                    bullet_u * (DEX_LP_FEE_BPS / 10_000.0)
                        + JITO_FRANKFURT_TIP_USD
                        + SOLANA_BASE_AND_CU_FEE_USD,
                );
                if round2(bullet_u + entry_fee_u)
                    > round2(state.balances.hft_cash_usd - MIN_CASH_RESERVE_USD)
                {
                    bullet_u = round2((bullet_u - 0.01).max(0.0));
                    entry_fee_u = round2(
                        bullet_u * (DEX_LP_FEE_BPS / 10_000.0)
                            + JITO_FRANKFURT_TIP_USD
                            + SOLANA_BASE_AND_CU_FEE_USD,
                    );
                }
                if bullet_u < 25.0
                    || round2(bullet_u + entry_fee_u)
                        > round2(state.balances.hft_cash_usd - MIN_CASH_RESERVE_USD)
                {
                    continue;
                }

                let entry_amm_impact = cpmm_average_price_impact(bullet_u, liq);
                let eff_entry_px = obs.price_usd
                    * (1.0 + entry_amm_impact + (HFT_COPY_WAVE_SLIPPAGE_BPS / 10_000.0));
                let (current_value_usd, unrealized_pnl_usd) =
                    estimate_net_liquidation_value_usd(bullet_u, eff_entry_px, obs.price_usd, liq);
                state
                    .hft_token_cooldowns
                    .insert(t_addr.clone(), now_epoch + TOKEN_COOLDOWN_SECONDS);

                let pos = HftPosition {
                    execution_mode: "PAPER".to_string(),
                    execution_endpoint: JITO_BUNDLE_URL.to_string(),
                    strategy_id: "SOLANA_JITO_SUBSLOT_HFT_ENGINE".to_string(),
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
                    target_wave_tp_px_usd: decision.target_scalp_tp_px,
                    stop_loss_px_usd: decision.hard_scalp_sl_px,
                    impulse_score: round1(decision.impulse_score),
                    max_hold_seconds: MAX_HOLD_SECONDS,
                    hold_seconds: 0.0,
                    wave_tp_triggered: false,
                    opened_at_epoch: now_epoch,
                    opened_at: String::new(),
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
                    impulse_score: Some(round1(decision.impulse_score)),
                    fee_paid_usd: Some(entry_fee_u),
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
        let accrued = round4(annual_before * dt / (365.0 * 86400.0));
        if accrued > 0.0
            || state.balances.last_yield_accrual_epoch.is_none()
            || (now_epoch - last_epoch) > 7200.0
        {
            state.balances.last_yield_accrual_epoch = Some(now_epoch);
            state.balances.accrued_yield_usd = round4(state.balances.accrued_yield_usd + accrued);
            state.balances.sweep_cash_usd = round4(state.balances.sweep_cash_usd + accrued);
        }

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
        for mut ev in pending_events {
            ev.timestamp = now_iso.clone();
            self.telegram.notify_trade_async(&ev);
            state.trade_log.push(ev);
        }
        if state.trade_log.len() > 300 {
            let drain_n = state.trade_log.len() - 300;
            state.trade_log.drain(0..drain_n);
        }

        drop(sec_cache);
        drop(candidates);
        drop(tape);
        drop(state);

        self.maybe_record_equity_point(now_epoch);
        let flush_ns = self.save_state().unwrap_or_else(|err| {
            eprintln!("portfolio publication failed: {err}");
            0
        });

        TickSyncOutcome {
            opened,
            closed_or_trimmed,
            tick_processing_ns,
            flush_ns,
        }
    }

    fn maybe_record_equity_point(&self, now_epoch: f64) {
        let (equity, net_pnl) = {
            let st = self.state.read().expect("state lock poisoned");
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
            (eq, round2(eq - DEFAULT_INITIAL_CAPITAL_USD))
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
            epoch: now_epoch,
            total_equity_usd: equity,
            net_pnl_usd: net_pnl,
        });
        if hist.len() > 1440 {
            let drop_n = hist.len() - 1440;
            hist.drain(0..drop_n);
        }
        let publish = || -> Result<(), String> {
            let raw = serde_json::to_vec(&*hist).map_err(|err| err.to_string())?;
            if let Some(parent) = self.equity_history_path.parent() {
                std::fs::create_dir_all(parent).map_err(|err| err.to_string())?;
            }
            crate::io_uring_writer::write_path_atomic(&self.equity_history_path, &raw)
                .map_err(|err| format!("atomic write failed ({err})"))?;
            Ok(())
        };
        if let Err(err) = publish() {
            eprintln!("equity history publication failed: {err}");
        }
    }

    fn save_state(&self) -> Result<u64, String> {
        let _publication = self
            .publication_lock
            .lock()
            .expect("publication lock poisoned");
        let raw = {
            let mut st = self.state.write().expect("state lock poisoned");
            st.ws_stream_telemetry.last_tick_processing_ns =
                Some(GLOBAL_TICK_TELEMETRY.last_tick_processing_ns());
            st.ws_stream_telemetry.ema_tick_processing_ns =
                Some(GLOBAL_TICK_TELEMETRY.ema_tick_processing_ns());
            st.ws_stream_telemetry.io_uring_flush_ns =
                Some(GLOBAL_TICK_TELEMETRY.io_uring_flush_ns());
            serde_json::to_vec(&*st).map_err(|e| e.to_string())?
        };
        if let Some(parent) = self.state_path.parent() {
            let _ = std::fs::create_dir_all(parent);
        }
        let flush_ns = crate::io_uring_writer::write_state_pair_atomic(
            &self.state_path,
            &self.shm_state_path,
            &raw,
        )?;
        self.state
            .write()
            .expect("state lock poisoned")
            .ws_stream_telemetry
            .io_uring_flush_ns = Some(flush_ns);
        Ok(flush_ns)
    }

    pub fn get_portfolio_summary(&self) -> PortfolioSummary {
        let mut st = self.state.read().expect("state lock poisoned").clone();
        let hist = self
            .equity_history
            .read()
            .expect("equity history lock poisoned")
            .clone();
        st.refresh_position_marks(now_epoch_seconds());
        build_portfolio_summary(&st, hist)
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
        let hist = Self::load_equity_history(equity_history_path);
        Ok(build_portfolio_summary(&st, hist))
    }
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
    if entry.action != "HFT_SLOT0_JITO_BUY"
        || entry.timestamp != pos.opened_at
        || entry.bullet_usd != Some(pos.initial_cost_usd)
    {
        return None;
    }
    let mut pnl = -entry
        .fee_paid_usd
        .filter(|fee| fee.is_finite() && *fee >= 0.0)?;
    let mut sold = 0.0;
    for event in events.into_iter().skip(1) {
        if event.action != "HFT_WAVE_TP_60PCT_AT_8_5PCT" {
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
        if event.action == "HFT_SLOT0_JITO_BUY" {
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
        let partial = event.action == "HFT_WAVE_TP_60PCT_AT_8_5PCT";
        if !partial
            && !matches!(
                event.action.as_str(),
                "HFT_SCALP_EXIT" | "WS_HFT_CROSS_CHAIN_SOL_DUMP_EJECT"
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
            partial || event.reason.as_deref() == Some("Wave take-profit (full close)");
        if !partial {
            let (_, mut trade) = open.remove(i);
            trade.net_pnl_usd = round2(trade.net_pnl_usd);
            completed.push(trade);
        }
    }
    completed
}

fn build_portfolio_summary(
    state: &PortfolioState,
    equity_history: Vec<EquityPoint>,
) -> PortfolioSummary {
    let positions: Vec<HftPosition> = state.hft_positions.values().cloned().collect();
    let upnl = round2(positions.iter().map(|p| p.unrealized_pnl_usd).sum());
    let b = &state.balances;
    let total_equity = round2(
        b.hft_cash_usd + b.hft_invested_usd + upnl + b.sweep_cash_usd + b.profit_reserve_usd,
    );
    let completed = completed_hft_trades(&state.trade_log);
    let pods = compute_all_pod_metrics(state, &positions, upnl, &completed);
    let total_fees = round2(pods.iter().map(|p| p.fees_paid_usd).sum());
    let net_pnl = round2(total_equity - DEFAULT_INITIAL_CAPITAL_USD);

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
        scorecard.fee_drag_pct = (total_fees / gross_pnl_before_fees * 100.0).round();
    }
    let mut peak = DEFAULT_INITIAL_CAPITAL_USD;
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
        total_fees_paid_usd: total_fees,
        gross_pnl_before_fees_usd: gross_pnl_before_fees,
        initial_capital_usd: DEFAULT_INITIAL_CAPITAL_USD,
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
    pods.push(PodMetrics {
        pod_id: "HFT_ENGINE".to_string(),
        short_name: "Solana DEX HFT Engine".to_string(),
        engine_tag: "HFT".to_string(),
        market: "Solana DEX Pools + Jito Frankfurt".to_string(),
        allocated_capital_usd: DEFAULT_INITIAL_CAPITAL_USD,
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
        roi_pct: round2(100.0 * hft_net / DEFAULT_INITIAL_CAPITAL_USD),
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
                pos.current_px_usd = 0.99;
                drop(state);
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
            chain: "solana".to_string(),
            pool_address: "Pool111111111111111111111111111111111111111".to_string(),
            token_address: "Mint111111111111111111111111111111111111111".to_string(),
            symbol: "BONK2".to_string(),
            price_usd: 1.0,
            liquidity_usd: 220_000.0,
            price_change_5m_pct: 2.4,
            price_change_1h_pct: 5.0,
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
        engine
            .live_tape
            .write()
            .unwrap()
            .get_mut(&cand.token_address)
            .unwrap()
            .updated_at_epoch = now + 1.0 - 3.5;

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
            1.0 + cpmm_average_price_impact(initial.initial_cost_usd, 220_000.0) + 0.0018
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
                updated_at_epoch: now,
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
}
