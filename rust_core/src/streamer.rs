//! Pure-Rust Multi-Chain WebSocket Push Streamer & On-Chain Solana Vault Oracle (`streamer.rs`):
//!   1. Hyperliquid `SOL` `l2Book` WebSocket stream (`wss://api.hyperliquid.xyz/ws`, `TCP_NODELAY`)
//!      updating `sol_perp_l2_obi` and `sol_perp_3s_impulse_pct` via `crate::hft_engine::evaluate_sol_l2_sensor`.
//!   2. Helius Frankfurt Solana WebSocket stream (`wss://mainnet.helius-rpc.com/?api-key=...` with failover
//!      to `wss://solana-rpc.publicnode.com`, `TCP_NODELAY`) subscribing to `slotSubscribe` and `logsSubscribe`
//!      (`commitment: "processed"`) on tracked Cabal wallets and discovered pools, immediately triggering
//!      `SolanaOnChainOracle` + `HftExecutionEngine::sync_portfolio_on_tick`.
//!   3. Background 15-second Solana pool discovery & security pre-caching loop so the WebSocket push path
//!      has zero discovery/security latency.

use crate::engine::{DiscoveredTokenCandidate, HftExecutionEngine};
use crate::schema::GLOBAL_TICK_TELEMETRY;
use crate::util::parse_f64;
use crate::util::{format_utc_iso, load_dotenv_map, now_epoch_seconds};
use serde_json::{json, Value};
use std::collections::HashMap;
use std::net::TcpStream;
use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};
use std::sync::{Arc, Mutex, RwLock};
use std::time::{Duration, Instant};
use tungstenite::stream::MaybeTlsStream;
use tungstenite::{connect, Message, WebSocket};

const DEFAULT_HL_WS_URL: &str = "wss://api.hyperliquid.xyz/ws";
const DEFAULT_SOLANA_PUBLICNODE_WS_URL: &str = "wss://solana-rpc.publicnode.com";
const DEFAULT_SOLANA_FALLBACK_WS_URL: &str = "wss://api.mainnet-beta.solana.com";

const TRACKED_SOLANA_CABAL_AND_POOLS: &[&str] = &[
    "Jd97uyw9wb6PxV2jawAjS7aU6XUMHbcfn4En8xRP7Mg", // Top Cabal Rotator #1
    "F7p3dFrjRTbtRp8FRF6qHLomXbKRBzpvBLjtQcfcgmNe", // Top Cabal Rotator #2
    "MriyaNN8TMp6qRWjfr723PK7xgQK7yCt7Kg2v2PQu7X", // Top Cabal Rotator #3
    "7iVCXQn4u6tiTEfNVqbWSEsRdEi69E9oYsSMiepuECwi", // Top Cabal Rotator #4
    "HJa61kEfSAwRt3DW9p15mLh6U5MaQgZGbE51ngg7bYtT", // Anakin Pool
    "xg71xrhn7MEj5akrZGteuYeiTLbBzyNCpBn69bRYd5a", // GTA6 Pool
    "3UydvHKHxDm77yPPDsKsvd73Kt8uQ48N4PNjuWN42HDJ", // uni Pool
    "H4sb6cH4bJ4G9vJG3cDA2h3gYAMgCfuzXu8h56RhkVnC", // PEAK Pool
];

pub use crate::oracle::{
    CachedPoolMetadata, SolanaOnChainOracle, DEFAULT_SOLANA_PUBLICNODE_RPC_URL, SPL_TOKEN_PROGRAM,
    TOKEN_2022_PROGRAM, USDC_MINT, WSOL_MINT,
};

pub struct MultiChainPushStreamer {
    pub engine: Arc<HftExecutionEngine>,
    pub oracle: Arc<SolanaOnChainOracle>,
    pub discovery: Arc<crate::discovery::AutoDiscoveryEngine>,
    pub security_shield: Arc<crate::discovery::ContractSecurityShield>,
    pub hl_ws_url: String,
    pub solana_ws_endpoints: Vec<String>,
    pub active_solana_ws_url: RwLock<String>,
    pub l2_updates_received: AtomicU64,
    pub solana_slot_events: AtomicU64,
    pub latest_solana_slot: AtomicU64,
    pub last_cabal_slot: AtomicU64,
    pub sol_mid_usd: RwLock<f64>,
    pub sol_px_history: Mutex<Vec<(f64, f64)>>,
    pub started_at: Instant,
    pending_accounts: Mutex<HashMap<u64, String>>,
    account_subscriptions: Mutex<HashMap<u64, String>>,
    last_open_refresh: Mutex<Option<Instant>>,
    pub stop_flag: Arc<AtomicBool>,
}

impl MultiChainPushStreamer {
    pub fn new(engine: Arc<HftExecutionEngine>) -> Self {
        let env_map = load_dotenv_map();
        let hl_ws_url = std::env::var("HL_WS_URL")
            .ok()
            .or_else(|| env_map.get("HL_WS_URL").cloned())
            .unwrap_or_else(|| DEFAULT_HL_WS_URL.to_string());
        let helius_key = std::env::var("HELIUS_API_KEY")
            .ok()
            .or_else(|| env_map.get("HELIUS_API_KEY").cloned())
            .unwrap_or_default()
            .trim()
            .to_string();
        let primary_sol_ws = std::env::var("HELIUS_FRANKFURT_WS_URL")
            .ok()
            .or_else(|| env_map.get("HELIUS_FRANKFURT_WS_URL").cloned())
            .unwrap_or_else(|| {
                if !helius_key.is_empty() {
                    format!("wss://mainnet.helius-rpc.com/?api-key={helius_key}")
                } else {
                    std::env::var("SOLANA_WS_URL")
                        .ok()
                        .or_else(|| env_map.get("SOLANA_WS_URL").cloned())
                        .unwrap_or_else(|| DEFAULT_SOLANA_PUBLICNODE_WS_URL.to_string())
                }
            });
        let solana_ws_endpoints = vec![
            primary_sol_ws.clone(),
            DEFAULT_SOLANA_PUBLICNODE_WS_URL.to_string(),
            DEFAULT_SOLANA_FALLBACK_WS_URL.to_string(),
        ];
        let oracle = Arc::new(SolanaOnChainOracle::new(None));
        let security_shield = Arc::new(crate::discovery::ContractSecurityShield::new(Some(
            oracle.rpc_url.clone(),
        )));
        let initial_sol_mid = engine
            .state
            .read()
            .ok()
            .and_then(|s| s.cross_chain_sensor.sol_mid_px_usd)
            .filter(|px| px.is_finite() && *px > 0.0)
            .unwrap_or(0.0);

        Self {
            engine,
            oracle,
            discovery: Arc::new(crate::discovery::AutoDiscoveryEngine::new(None)),
            security_shield,
            hl_ws_url,
            solana_ws_endpoints,
            active_solana_ws_url: RwLock::new(primary_sol_ws),
            l2_updates_received: AtomicU64::new(0),
            solana_slot_events: AtomicU64::new(0),
            latest_solana_slot: AtomicU64::new(0),
            last_cabal_slot: AtomicU64::new(0),
            sol_mid_usd: RwLock::new(initial_sol_mid),
            sol_px_history: Mutex::new(Vec::new()),
            started_at: Instant::now(),
            pending_accounts: Mutex::new(HashMap::new()),
            account_subscriptions: Mutex::new(HashMap::new()),
            last_open_refresh: Mutex::new(None),
            stop_flag: Arc::new(AtomicBool::new(false)),
        }
    }

    fn set_tcp_nodelay(ws: &mut WebSocket<MaybeTlsStream<TcpStream>>) {
        let tcp = match ws.get_mut() {
            MaybeTlsStream::Plain(tcp) => tcp,
            MaybeTlsStream::NativeTls(tls) => tls.get_mut(),
            _ => return,
        };
        let _ = tcp.set_nodelay(true);
        #[cfg(target_os = "linux")]
        {
            use std::os::fd::AsRawFd;
            for (level, option, value) in [
                (libc::SOL_SOCKET, libc::SO_BUSY_POLL, 50i32),
                (libc::IPPROTO_TCP, libc::TCP_QUICKACK, 1i32),
            ] {
                // SAFETY: value points to a live i32 with the supplied size; fd is borrowed.
                unsafe {
                    libc::setsockopt(
                        tcp.as_raw_fd(),
                        level,
                        option,
                        &value as *const i32 as *const libc::c_void,
                        std::mem::size_of_val(&value) as libc::socklen_t,
                    );
                }
            }
        }
    }

    /// Processes a Hyperliquid `l2Book` frame for `SOL`, updates `sol_perp_l2_obi` and
    /// `sol_perp_3s_impulse_pct` via `evaluate_sol_l2_sensor`, and triggers `sync_portfolio_on_tick`.
    fn handle_hyperliquid_l2_msg(&self, raw_json: &str, now_epoch: f64) -> bool {
        let Ok(msg) = serde_json::from_str::<Value>(raw_json) else {
            return false;
        };
        if msg.get("channel").and_then(Value::as_str) != Some("l2Book") {
            return false;
        }
        let Some(data) = msg.get("data") else {
            return false;
        };
        if data.get("coin").and_then(Value::as_str) != Some("SOL") {
            return false;
        }
        let Some(levels) = data.get("levels").and_then(Value::as_array) else {
            return false;
        };
        if levels.len() < 2 {
            return false;
        }
        let (Some(bids_arr), Some(asks_arr)) = (levels[0].as_array(), levels[1].as_array()) else {
            return false;
        };

        let mut bp = Vec::with_capacity(5);
        let mut bs = Vec::with_capacity(5);
        for b in bids_arr.iter().take(5) {
            let px = parse_f64(b.get("px"));
            let sz = parse_f64(b.get("sz"));
            if px > 0.0 && sz > 0.0 {
                bp.push(px);
                bs.push(sz);
            }
        }
        let mut ap = Vec::with_capacity(5);
        let mut az = Vec::with_capacity(5);
        for a in asks_arr.iter().take(5) {
            let px = parse_f64(a.get("px"));
            let sz = parse_f64(a.get("sz"));
            if px > 0.0 && sz > 0.0 {
                ap.push(px);
                az.push(sz);
            }
        }
        if bp.is_empty() || ap.is_empty() || bp.len() != bs.len() || ap.len() != az.len() {
            return false;
        }

        let observed_ms = data
            .get("time")
            .and_then(Value::as_f64)
            .unwrap_or(now_epoch * 1000.0);
        let observed_epoch = observed_ms / 1000.0;
        let sensor = crate::hft_engine::evaluate_sol_l2_sensor(&bp, &bs, &ap, &az);
        if sensor.mid <= 0.0 {
            return false;
        }

        self.l2_updates_received.fetch_add(1, Ordering::Relaxed);
        if let Ok(mut mid_guard) = self.sol_mid_usd.write() {
            *mid_guard = sensor.mid;
        }

        let mut impulse_3s = 0.0;
        if (-2.0..=5.0).contains(&(now_epoch - observed_epoch)) {
            let mut hist = self.sol_px_history.lock().expect("sol_px_history lock");
            if hist.last().map(|x| observed_epoch > x.0).unwrap_or(true) {
                hist.push((observed_epoch, sensor.mid));
            }
            hist.retain(|x| observed_epoch - x.0 <= 8.0);
            if let Some(prior) = hist.iter().rev().find(|x| x.0 <= observed_epoch - 3.0) {
                if prior.1 > 0.0 {
                    impulse_3s = ((sensor.mid / prior.1 - 1.0) * 100.0 * 1000.0).round() / 1000.0;
                }
            }
        }

        // Mirror `/dev/shm/q5_live_l2_books.json`
        if std::path::Path::new("/dev/shm").is_dir() {
            let shm_payload = json!({
                "updated_at_epoch": now_epoch,
                "mids": { "SOL": sensor.mid },
                "books": { "SOL": data }
            });
            if let Ok(raw) = serde_json::to_vec(&shm_payload) {
                let shm_path = "/dev/shm/q5_live_l2_books.json";
                let _ = crate::io_uring_writer::write_path_atomic(shm_path, &raw);
            }
        }

        self.engine
            .update_cross_chain_sensor(impulse_3s, sensor.obi_5, sensor.mid, observed_epoch);
        self.refresh_ws_telemetry(now_epoch);
        self.engine.sync_portfolio_on_tick(now_epoch);
        true
    }

    /// Processes a Helius Frankfurt / Solana `slotNotification` or `logsNotification` frame,
    /// immediately refreshing `SolanaOnChainOracle` and triggering `HftExecutionEngine::sync_portfolio_on_tick`.
    fn handle_solana_ws_msg(&self, raw_json: &str, now_epoch: f64) -> bool {
        let Ok(msg) = serde_json::from_str::<Value>(raw_json) else {
            return false;
        };
        if let Some(id) = msg.get("id").and_then(Value::as_u64) {
            if let Some(key) = self
                .pending_accounts
                .lock()
                .expect("pending lock")
                .remove(&id)
            {
                if let Some(subscription) = msg.get("result").and_then(Value::as_u64) {
                    self.account_subscriptions
                        .lock()
                        .expect("subscriptions lock")
                        .insert(subscription, key);
                    return true;
                }
            }
            return false;
        }
        let Some(method) = msg.get("method").and_then(Value::as_str) else {
            return false;
        };
        match method {
            "accountNotification" => {
                self.solana_slot_events.fetch_add(1, Ordering::Relaxed);
                let Some(id) = msg.pointer("/params/subscription").and_then(Value::as_u64) else {
                    return false;
                };
                let key = self
                    .account_subscriptions
                    .lock()
                    .expect("subscriptions lock")
                    .get(&id)
                    .cloned();
                let Some(key) = key else { return false };
                let sol_px = self.sol_mid_usd.read().map(|v| *v).unwrap_or(0.0);
                if sol_px <= 0.0 {
                    return false;
                }
                if let Some(slot) = msg
                    .pointer("/params/result/context/slot")
                    .and_then(Value::as_u64)
                {
                    self.latest_solana_slot.store(slot, Ordering::Relaxed);
                    self.last_cabal_slot.store(slot, Ordering::Relaxed);
                }
                let observations = self.oracle.ingest_ws_account_notification(
                    &key,
                    &msg["params"]["result"],
                    &self.oracle_items(false),
                    sol_px,
                    self.cabal_slots_delta(),
                    now_epoch,
                );
                if !observations.is_empty() {
                    self.engine.update_live_tape(observations);
                    self.refresh_ws_telemetry(now_epoch);
                    self.engine.sync_portfolio_on_tick(now_epoch);
                }
                true
            }
            "logsNotification" => {
                self.solana_slot_events.fetch_add(1, Ordering::Relaxed);
                if let Some(slot) = msg
                    .get("params")
                    .and_then(|p| p.get("result"))
                    .and_then(|r| r.get("context"))
                    .and_then(|c| c.get("slot"))
                    .and_then(Value::as_u64)
                {
                    self.latest_solana_slot.store(slot, Ordering::Relaxed);
                    self.last_cabal_slot.store(slot, Ordering::Relaxed);
                }
                self.refresh_oracle_and_sync(now_epoch);
                true
            }
            "slotNotification" => {
                self.solana_slot_events.fetch_add(1, Ordering::Relaxed);
                if let Some(slot) = msg
                    .get("params")
                    .and_then(|p| p.get("result"))
                    .and_then(|r| r.get("slot"))
                    .and_then(Value::as_u64)
                {
                    self.latest_solana_slot.store(slot, Ordering::Relaxed);
                }
                let sol_px = self.sol_mid_usd.read().map(|v| *v).unwrap_or(0.0);
                let refresh = if sol_px > 0.0 {
                    let mut last = self.last_open_refresh.lock().expect("refresh lock");
                    if last.is_none_or(|time| time.elapsed() >= Duration::from_millis(400)) {
                        *last = Some(Instant::now());
                        true
                    } else {
                        false
                    }
                } else {
                    false
                };
                if refresh {
                    let observations = self.oracle.fetch_live_onchain_tape(
                        &self.oracle_items(true),
                        sol_px,
                        self.cabal_slots_delta(),
                    );
                    if !observations.is_empty() {
                        self.engine.update_live_tape(observations);
                    }
                }
                self.refresh_ws_telemetry(now_epoch);
                self.engine.sync_portfolio_on_tick(now_epoch);
                true
            }
            _ => false,
        }
    }

    fn oracle_items(&self, open_only: bool) -> Vec<DiscoveredTokenCandidate> {
        let mut items: Vec<DiscoveredTokenCandidate> = self
            .engine
            .candidates
            .read()
            .map(|c| {
                if open_only {
                    Vec::new()
                } else {
                    c.iter().take(40).cloned().collect()
                }
            })
            .unwrap_or_default();
        if let Ok(st) = self.engine.state.read() {
            for pos in st.hft_positions.values() {
                if !items.iter().any(|i| {
                    i.token_address == pos.token_address && i.pool_address == pos.pool_address
                }) {
                    items.push(DiscoveredTokenCandidate {
                        chain: "solana".to_string(),
                        pool_address: pos.pool_address.clone(),
                        token_address: pos.token_address.clone(),
                        symbol: pos.symbol.clone(),
                        price_usd: pos.current_px_usd,
                        liquidity_usd: pos.liquidity_usd,
                        price_change_5m_pct: 1.5,
                        price_change_1h_pct: 3.0,
                        buys_5m: 25,
                        sells_5m: 10,
                    });
                }
            }
        }
        items
    }

    fn cabal_slots_delta(&self) -> i32 {
        let slot = self.latest_solana_slot.load(Ordering::Relaxed);
        let cabal = self.last_cabal_slot.load(Ordering::Relaxed);
        if cabal > 0 && slot >= cabal {
            (slot - cabal).min(i32::MAX as u64) as i32
        } else {
            i32::MAX
        }
    }

    fn refresh_oracle_and_sync(&self, now_epoch: f64) {
        let sol_px = self.sol_mid_usd.read().map(|v| *v).unwrap_or(0.0);
        if sol_px <= 0.0 {
            self.refresh_ws_telemetry(now_epoch);
            self.engine.sync_portfolio_on_tick(now_epoch);
            return;
        }
        let items = self.oracle_items(false);
        *self.last_open_refresh.lock().expect("refresh lock") = Some(Instant::now());
        let cur_slot = self.latest_solana_slot.load(Ordering::Relaxed);
        let cabal_slot = self.last_cabal_slot.load(Ordering::Relaxed);
        let slots_delta = if cur_slot >= cabal_slot && cabal_slot > 0 {
            (cur_slot - cabal_slot).min(i32::MAX as u64) as i32
        } else {
            i32::MAX
        };
        let observations = self
            .oracle
            .fetch_live_onchain_tape(&items, sol_px, slots_delta);
        if !observations.is_empty() {
            self.engine.update_live_tape(observations);
        }
        self.refresh_ws_telemetry(now_epoch);
        self.engine.sync_portfolio_on_tick(now_epoch);
    }

    fn refresh_ws_telemetry(&self, now_epoch: f64) {
        let elapsed = self.started_at.elapsed().as_secs_f64().max(1.0);
        let l2_cnt = self.l2_updates_received.load(Ordering::Relaxed);
        let sol_cnt = self.solana_slot_events.load(Ordering::Relaxed);
        let eps = (((l2_cnt + sol_cnt) as f64 / elapsed) * 10.0).round() / 10.0;
        let active_sol = self
            .active_solana_ws_url
            .read()
            .map(|s| mask_api_key(&s))
            .unwrap_or_else(|_| DEFAULT_SOLANA_PUBLICNODE_WS_URL.to_string());
        let failovers: Vec<String> = self
            .solana_ws_endpoints
            .iter()
            .map(|u| mask_api_key(u))
            .collect();
        let rtt_ms = (self.oracle.last_rtt_ms.load(Ordering::Relaxed) as f64) / 100.0;

        if let Ok(mut st) = self.engine.state.write() {
            st.ws_stream_telemetry.status = Some("CONNECTED_SUBSECOND_PUSH".to_string());
            st.ws_stream_telemetry.endpoints = Some(vec![self.hl_ws_url.clone(), active_sol]);
            st.ws_stream_telemetry.solana_failover_endpoints = Some(failovers);
            st.ws_stream_telemetry.tcp_nodelay_enabled = Some(true);
            st.ws_stream_telemetry.mids_ticks_received = Some(l2_cnt);
            st.ws_stream_telemetry.l2_book_updates_received = Some(l2_cnt);
            st.ws_stream_telemetry.solana_slot_events_pushed = Some(sol_cnt);
            st.ws_stream_telemetry.latest_solana_slot =
                Some(self.latest_solana_slot.load(Ordering::Relaxed));
            st.ws_stream_telemetry.events_per_second = Some(eps);
            st.ws_stream_telemetry.last_tick_utc = Some(format_utc_iso(now_epoch));
            st.ws_stream_telemetry.last_tick_processing_ns =
                Some(GLOBAL_TICK_TELEMETRY.last_tick_processing_ns());
            st.ws_stream_telemetry.io_uring_flush_ns =
                Some(GLOBAL_TICK_TELEMETRY.io_uring_flush_ns());
            st.ws_stream_telemetry.network_rtt_ms = Some(rtt_ms);
        }
    }

    /// Background 15-second Solana pool discovery & security pre-caching loop so the
    /// WebSocket push path has zero discovery/security latency.
    fn run_discovery_and_security_once(&self) {
        let dex_markets = self.discovery.discover_dex_tokens_and_wallets();
        let pools = dex_markets.solana_breakout_tokens;

        let mut verdicts = HashMap::new();
        for cand in pools.iter().take(48) {
            let verdict = self
                .security_shield
                .verify_solana_token(&cand.token_address);
            verdicts.insert(cand.token_address.clone(), verdict.is_safe);
        }

        let open_tokens: Vec<String> = self
            .engine
            .state
            .read()
            .expect("state lock poisoned")
            .hft_positions
            .keys()
            .cloned()
            .collect();
        for token in open_tokens {
            let verdict = self.security_shield.verify_solana_token(&token);
            verdicts.insert(token, verdict.is_safe);
        }

        let safe_pools: Vec<DiscoveredTokenCandidate> = pools
            .into_iter()
            .filter(|c| verdicts.get(&c.token_address).copied().unwrap_or(false))
            .collect();
        self.engine
            .update_discovery_and_security(safe_pools, verdicts);
        self.engine.sync_portfolio_on_tick(now_epoch_seconds());
        self.refresh_oracle_and_sync(now_epoch_seconds());
    }

    pub fn start_background_threads(self: &Arc<Self>) -> Vec<std::thread::JoinHandle<()>> {
        let mut handles = Vec::with_capacity(3);

        // 1. Hyperliquid SOL l2Book WebSocket thread
        let s_hl = Arc::clone(self);
        handles.push(
            std::thread::Builder::new()
                .name("q5-hl-l2-ws".to_string())
                .spawn(move || s_hl.run_hyperliquid_ws_loop())
                .expect("spawn q5-hl-l2-ws"),
        );

        // 2. Helius Frankfurt Solana WebSocket thread
        let s_sol = Arc::clone(self);
        handles.push(
            std::thread::Builder::new()
                .name("q5-solana-helius-ws".to_string())
                .spawn(move || s_sol.run_solana_ws_loop())
                .expect("spawn q5-solana-helius-ws"),
        );

        // 3. Background 15-second Solana discovery & security pre-caching loop
        let s_disc = Arc::clone(self);
        handles.push(
            std::thread::Builder::new()
                .name("q5-solana-discovery".to_string())
                .spawn(move || {
                    while !s_disc.stop_flag.load(Ordering::Relaxed) {
                        s_disc.run_discovery_and_security_once();
                        for _ in 0..150 {
                            if s_disc.stop_flag.load(Ordering::Relaxed) {
                                break;
                            }
                            std::thread::sleep(Duration::from_millis(100));
                        }
                    }
                })
                .expect("spawn q5-solana-discovery"),
        );

        handles
    }

    fn run_hyperliquid_ws_loop(&self) {
        while !self.stop_flag.load(Ordering::Relaxed) {
            if let Ok((mut ws, _)) = connect(self.hl_ws_url.as_str()) {
                Self::set_tcp_nodelay(&mut ws);
                let sub = json!({
                    "method": "subscribe",
                    "subscription": { "type": "l2Book", "coin": "SOL" }
                });
                let _ = ws.send(Message::Text(sub.to_string()));
                while !self.stop_flag.load(Ordering::Relaxed) {
                    match ws.read() {
                        Ok(Message::Text(txt)) => {
                            self.handle_hyperliquid_l2_msg(&txt, now_epoch_seconds());
                        }
                        Ok(Message::Ping(payload)) => {
                            let _ = ws.send(Message::Pong(payload));
                        }
                        Ok(Message::Close(_)) | Err(_) => break,
                        _ => {}
                    }
                }
            }
            std::thread::sleep(Duration::from_millis(1500));
        }
    }

    fn run_solana_ws_loop(&self) {
        let mut endpoint_idx = 0usize;
        while !self.stop_flag.load(Ordering::Relaxed) {
            let ws_url = &self.solana_ws_endpoints[endpoint_idx % self.solana_ws_endpoints.len()];
            if let Ok(mut guard) = self.active_solana_ws_url.write() {
                *guard = ws_url.clone();
            }
            if let Ok((mut ws, _)) = connect(ws_url.as_str()) {
                Self::set_tcp_nodelay(&mut ws);
                let _ = ws.send(Message::Text(
                    json!({ "jsonrpc": "2.0", "id": 999, "method": "slotSubscribe" }).to_string(),
                ));
                let mut targets: Vec<String> = TRACKED_SOLANA_CABAL_AND_POOLS
                    .iter()
                    .map(|s| (*s).to_string())
                    .collect();
                if let Ok(cands) = self.engine.candidates.read() {
                    for c in cands.iter().take(8) {
                        if !targets.contains(&c.pool_address) {
                            targets.push(c.pool_address.clone());
                        }
                    }
                }
                for (idx, target) in targets.iter().enumerate() {
                    let sub = json!({
                        "jsonrpc": "2.0",
                        "id": idx + 1,
                        "method": "logsSubscribe",
                        "params": [{ "mentions": [target] }, { "commitment": "processed" }]
                    });
                    let _ = ws.send(Message::Text(sub.to_string()));
                }
                self.pending_accounts.lock().expect("pending lock").clear();
                self.account_subscriptions
                    .lock()
                    .expect("subscriptions lock")
                    .clear();
                let mut subscribed_logs: std::collections::HashSet<String> =
                    targets.into_iter().collect();
                let mut next_id = 10_000u64;
                let mut last_sub_sync: Option<Instant> = None;
                while !self.stop_flag.load(Ordering::Relaxed) {
                    if last_sub_sync.is_none_or(|t| t.elapsed() >= Duration::from_secs(1)) {
                        last_sub_sync = Some(Instant::now());
                        if let Ok(cands) = self.engine.candidates.read() {
                            for c in cands.iter().take(16) {
                                if subscribed_logs.insert(c.pool_address.clone()) {
                                    let sub = json!({
                                        "jsonrpc": "2.0",
                                        "id": next_id,
                                        "method": "logsSubscribe",
                                        "params": [{ "mentions": [c.pool_address] }, { "commitment": "processed" }]
                                    });
                                    let _ = ws.send(Message::Text(sub.to_string()));
                                    next_id += 1;
                                }
                            }
                        }
                        let desired = self
                            .oracle
                            .get_subscribable_accounts(&self.oracle_items(false));
                        let stale: Vec<_> = self
                            .account_subscriptions
                            .lock()
                            .expect("subscriptions lock")
                            .iter()
                            .filter(|(_, key)| !desired.contains(key))
                            .map(|(id, _)| *id)
                            .collect();
                        for id in stale {
                            self.account_subscriptions
                                .lock()
                                .expect("subscriptions lock")
                                .remove(&id);
                            let _ = ws.send(Message::Text(
                                json!({"jsonrpc":"2.0", "id":next_id,
                                "method":"accountUnsubscribe", "params":[id]})
                                .to_string(),
                            ));
                            next_id += 1;
                        }
                        for key in desired {
                            let subscribed = self
                                .account_subscriptions
                                .lock()
                                .expect("subscriptions lock")
                                .values()
                                .any(|v| v == &key);
                            let pending = self
                                .pending_accounts
                                .lock()
                                .expect("pending lock")
                                .values()
                                .any(|v| v == &key);
                            if subscribed || pending {
                                continue;
                            }
                            let request = json!({"jsonrpc":"2.0", "id":next_id, "method":"accountSubscribe",
                                "params":[key, {"encoding":"base64", "commitment":"processed"}]});
                            if ws.send(Message::Text(request.to_string())).is_err() {
                                break;
                            }
                            self.pending_accounts
                                .lock()
                                .expect("pending lock")
                                .insert(next_id, key);
                            next_id += 1;
                        }
                    }
                    match ws.read() {
                        Ok(Message::Text(txt)) => {
                            self.handle_solana_ws_msg(&txt, now_epoch_seconds());
                        }
                        Ok(Message::Ping(payload)) => {
                            let _ = ws.send(Message::Pong(payload));
                        }
                        Ok(Message::Close(_)) | Err(_) => break,
                        _ => {}
                    }
                }
            }
            endpoint_idx = (endpoint_idx + 1) % self.solana_ws_endpoints.len();
            std::thread::sleep(Duration::from_millis(1500));
        }
    }
}

fn mask_api_key(url: &str) -> String {
    if let Some((prefix, _)) = url.split_once("?api-key=") {
        format!("{prefix}?api-key=***")
    } else {
        url.to_string()
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn account_confirmation_and_notification_update_live_tape() {
        let dir = std::env::temp_dir().join(format!("q5_account_push_{}", std::process::id()));
        std::fs::create_dir_all(&dir).unwrap();
        let engine = Arc::new(HftExecutionEngine::new_with_mirror(
            dir.join("state.json"),
            dir.join("mirror.json"),
        ));
        let mut streamer = MultiChainPushStreamer::new(Arc::clone(&engine));
        streamer.oracle = Arc::new(SolanaOnChainOracle::new(Some("http://127.0.0.1:9".into())));
        let (cand, frames) = crate::oracle::tests::push_fixture(&streamer.oracle);
        engine.candidates.write().unwrap().push(cand.clone());
        // Before SOL mid is seeded, account notifications must not price WSOL pools using a fake fallback.
        streamer
            .pending_accounts
            .lock()
            .unwrap()
            .insert(9_999, frames[0].0.clone());
        assert!(
            streamer.handle_solana_ws_msg(&json!({"id":9_999,"result":10_099}).to_string(), 1000.0)
        );
        assert!(!streamer.handle_solana_ws_msg(
            &json!({"method":"accountNotification",
            "params":{"subscription":10_099,"result":frames[0].1}})
            .to_string(),
            1000.0
        ));
        *streamer.sol_mid_usd.write().unwrap() = 200.0;
        for (index, (key, frame)) in frames.iter().enumerate() {
            let id = 10_000 + index as u64;
            streamer
                .pending_accounts
                .lock()
                .unwrap()
                .insert(id, key.clone());
            assert!(streamer
                .handle_solana_ws_msg(&json!({"id":id,"result":id+100}).to_string(), 1000.0));
            assert!(streamer.handle_solana_ws_msg(
                &json!({"method":"accountNotification",
                "params":{"subscription":id+100,"result":frame}})
                .to_string(),
                1000.0
            ));
        }
        assert!(engine
            .live_tape
            .read()
            .unwrap()
            .contains_key(&cand.token_address));
        assert_eq!(streamer.oracle.last_rtt_ms.load(Ordering::Relaxed), 431);
        assert!(!streamer.handle_solana_ws_msg(
            &json!({"method":"accountNotification",
            "params":{"subscription":999999,"result":frames[0].1}})
            .to_string(),
            1000.0
        ));
        std::fs::remove_dir_all(dir).unwrap();
    }

    #[test]
    fn hyperliquid_l2_and_solana_slot_push_update_sensor_and_engine() {
        let tmp_dir = std::env::temp_dir().join(format!("q5_streamer_test_{}", std::process::id()));
        let _ = std::fs::create_dir_all(&tmp_dir);
        let state_path = tmp_dir.join("portfolio_state.json");
        let engine = Arc::new(HftExecutionEngine::new_with_mirror(
            &state_path,
            tmp_dir.join("mirror.json"),
        ));
        let streamer = MultiChainPushStreamer::new(Arc::clone(&engine));

        let hl_frame_t0 = json!({
            "channel": "l2Book",
            "data": {
                "coin": "SOL",
                "time": 1_760_000_000_000u64,
                "levels": [
                    [
                        {"px": "180.00", "sz": "100.0"},
                        {"px": "179.95", "sz": "120.0"},
                        {"px": "179.90", "sz": "140.0"},
                        {"px": "179.85", "sz": "150.0"},
                        {"px": "179.80", "sz": "160.0"}
                    ],
                    [
                        {"px": "180.05", "sz": "20.0"},
                        {"px": "180.10", "sz": "25.0"},
                        {"px": "180.15", "sz": "30.0"},
                        {"px": "180.20", "sz": "35.0"},
                        {"px": "180.25", "sz": "40.0"}
                    ]
                ]
            }
        });
        assert!(streamer.handle_hyperliquid_l2_msg(&hl_frame_t0.to_string(), 1_760_000_000.0));

        let hl_frame_t3 = json!({
            "channel": "l2Book",
            "data": {
                "coin": "SOL",
                "time": 1_760_000_003_500u64,
                "levels": [
                    [
                        {"px": "181.80", "sz": "120.0"},
                        {"px": "181.75", "sz": "120.0"},
                        {"px": "181.70", "sz": "140.0"},
                        {"px": "181.65", "sz": "150.0"},
                        {"px": "181.60", "sz": "160.0"}
                    ],
                    [
                        {"px": "181.85", "sz": "20.0"},
                        {"px": "181.90", "sz": "25.0"},
                        {"px": "181.95", "sz": "30.0"},
                        {"px": "182.00", "sz": "35.0"},
                        {"px": "182.05", "sz": "40.0"}
                    ]
                ]
            }
        });
        assert!(streamer.handle_hyperliquid_l2_msg(&hl_frame_t3.to_string(), 1_760_000_003.5));

        let summary = engine.get_portfolio_summary();
        assert!(summary.cross_chain_sensor.sol_perp_l2_obi > 0.5);
        assert!(summary.cross_chain_sensor.sol_perp_3s_impulse_pct > 0.8);

        let slot_msg = json!({
            "jsonrpc": "2.0",
            "method": "slotNotification",
            "params": { "result": { "slot": 321_654_987u64 } }
        });
        assert!(streamer.handle_solana_ws_msg(&slot_msg.to_string(), 1_760_000_004.0));
        assert_eq!(
            streamer.latest_solana_slot.load(Ordering::Relaxed),
            321_654_987
        );

        let _ = std::fs::remove_dir_all(&tmp_dir);
    }
}
