//! Market data workers for the Hyperliquid perpetuals desk and SOL risk sensor.
//! Retains the Solana vault and discovery adapters for legacy portfolios.

use crate::engine::{DiscoveredTokenCandidate, HftExecutionEngine};
use crate::schema::GLOBAL_TICK_TELEMETRY;
use crate::util::parse_f64;
use crate::util::{format_utc_iso, load_dotenv_map, now_epoch_seconds};
use serde_json::{json, Value};
use std::collections::HashMap;
use std::io::{Read, Write};
use std::net::TcpStream;
use std::process::{Command, Stdio};
use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};
use std::sync::mpsc::{sync_channel, RecvTimeoutError, SyncSender};
use std::sync::{Arc, Mutex, OnceLock, RwLock};
use std::time::{Duration, Instant};
use tungstenite::stream::MaybeTlsStream;
use tungstenite::{connect, Message, WebSocket};

// Three requests per worker for CS18. Publish a complete pass on one
// clock at a time so the 15m update still precedes the 5m update.
const HL_CANDLE_WORKERS: usize = 6;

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

const DEFAULT_YELLOWSTONE_GRPC_URL: &str =
    "https://solana-yellowstone-grpc.publicnode.com:443/geyser.Geyser/Subscribe";

fn proto_varint(out: &mut Vec<u8>, mut value: u64) {
    while value >= 128 {
        out.push((value as u8 & 0x7f) | 0x80);
        value >>= 7;
    }
    out.push(value as u8);
}

fn proto_bytes(out: &mut Vec<u8>, field: u64, bytes: &[u8]) {
    proto_varint(out, (field << 3) | 2);
    proto_varint(out, bytes.len() as u64);
    out.extend_from_slice(bytes);
}

/// Encode the subscription and its uncompressed, big-endian gRPC frame header.
pub fn encode_yellowstone_subscribe_request(tracked_accounts: &[String]) -> Vec<u8> {
    let mut body = Vec::new();
    let mut entry = Vec::new();
    if !tracked_accounts.is_empty() {
        let mut vault_filter = Vec::new();
        for key in tracked_accounts {
            proto_bytes(&mut vault_filter, 2, key.as_bytes());
        }
        vault_filter.extend_from_slice(&[0x28, 1]);
        proto_bytes(&mut entry, 1, b"vaults");
        proto_bytes(&mut entry, 2, &vault_filter);
        proto_bytes(&mut body, 1, &entry);
        entry.clear();
    }
    let mut dex_filter = Vec::new();
    for owner in [
        crate::oracle::PUMPSWAP_PROGRAM,
        crate::oracle::RAYDIUM_CPMM_PROGRAM,
    ] {
        proto_bytes(&mut dex_filter, 3, owner.as_bytes());
    }
    dex_filter.extend_from_slice(&[0x28, 1]);
    proto_bytes(&mut entry, 1, b"dex");
    proto_bytes(&mut entry, 2, &dex_filter);
    proto_bytes(&mut body, 1, &entry);
    entry.clear();
    proto_bytes(&mut entry, 1, b"s");
    proto_bytes(&mut entry, 2, &[0x08, 1]);
    proto_bytes(&mut body, 2, &entry);
    body.extend_from_slice(&[0x30, 0]);
    let mut frame = vec![0];
    frame.extend_from_slice(
        &u32::try_from(body.len())
            .expect("gRPC request too large")
            .to_be_bytes(),
    );
    frame.extend_from_slice(&body);
    frame
}

#[derive(Debug, PartialEq)]
pub enum YellowstoneUpdate {
    Account {
        pubkey: String,
        owner: String,
        data: Vec<u8>,
        slot: u64,
        write_version: u64,
        txn_signature: Option<Vec<u8>>,
        created_at_epoch: Option<f64>,
    },
    Slot {
        slot: u64,
    },
}

enum ProtoValue<'a> {
    Varint(u64),
    Bytes(&'a [u8]),
    Fixed,
}

fn take_proto<'a>(input: &mut &'a [u8], len: usize) -> Option<&'a [u8]> {
    let value = input.get(..len)?;
    *input = &input[len..];
    Some(value)
}

fn read_proto_varint(input: &mut &[u8]) -> Option<u64> {
    let mut value = 0u64;
    for shift in (0..70).step_by(7) {
        let byte = take_proto(input, 1)?[0];
        if shift == 63 && byte > 1 {
            return None;
        }
        value |= u64::from(byte & 0x7f) << shift;
        if byte & 0x80 == 0 {
            return Some(value);
        }
    }
    None
}

fn proto_field<'a>(input: &mut &'a [u8]) -> Option<(u64, ProtoValue<'a>)> {
    let tag = read_proto_varint(input)?;
    let field = tag >> 3;
    if field == 0 || field > 0x1fff_ffff {
        return None;
    }
    let value = match tag & 7 {
        0 => ProtoValue::Varint(read_proto_varint(input)?),
        1 => {
            take_proto(input, 8)?;
            ProtoValue::Fixed
        }
        2 => {
            let len = usize::try_from(read_proto_varint(input)?).ok()?;
            ProtoValue::Bytes(take_proto(input, len)?)
        }
        5 => {
            take_proto(input, 4)?;
            ProtoValue::Fixed
        }
        _ => return None,
    };
    Some((field, value))
}

/// Decode an uncompressed SubscribeUpdate payload (without the gRPC header).
/// Unknown fields are skipped; truncated and invalid wire data is rejected.
pub fn decode_yellowstone_frame(mut payload: &[u8]) -> Option<YellowstoneUpdate> {
    let mut update = None;
    let mut created_at_epoch = None;
    while !payload.is_empty() {
        match proto_field(&mut payload)? {
            (2, ProtoValue::Bytes(mut account)) => {
                let mut info = None;
                let mut slot = 0;
                while !account.is_empty() {
                    match proto_field(&mut account)? {
                        (1, ProtoValue::Bytes(bytes)) => info = Some(bytes),
                        (2, ProtoValue::Varint(value)) => slot = value,
                        _ => {}
                    }
                }
                let mut info = info?;
                let (mut pubkey, mut owner, mut data) = (None, None, &[][..]);
                let mut write_version = 0;
                let mut txn_signature = None;
                while !info.is_empty() {
                    match proto_field(&mut info)? {
                        (1, ProtoValue::Bytes(bytes)) => pubkey = Some(bytes),
                        (3, ProtoValue::Bytes(bytes)) => owner = Some(bytes),
                        (6, ProtoValue::Bytes(bytes)) => data = bytes,
                        (7, ProtoValue::Varint(value)) => write_version = value,
                        (8, ProtoValue::Bytes(bytes)) => {
                            if bytes.len() != 64 {
                                return None;
                            }
                            txn_signature = Some(bytes.to_vec());
                        }
                        _ => {}
                    }
                }
                let (pubkey, owner) = (pubkey?, owner?);
                if pubkey.len() != 32 || owner.len() != 32 {
                    return None;
                }
                update = Some(YellowstoneUpdate::Account {
                    pubkey: crate::oracle::b58encode(pubkey),
                    owner: crate::oracle::b58encode(owner),
                    data: data.to_vec(),
                    slot,
                    write_version,
                    txn_signature,
                    created_at_epoch: None,
                });
            }
            (3, ProtoValue::Bytes(mut bytes)) => {
                let mut slot = 0;
                while !bytes.is_empty() {
                    if let (1, ProtoValue::Varint(value)) = proto_field(&mut bytes)? {
                        slot = value;
                    }
                }
                update = Some(YellowstoneUpdate::Slot { slot });
            }
            (11, ProtoValue::Bytes(mut bytes)) => {
                let (mut seconds, mut nanos) = (0_u64, 0_u64);
                while !bytes.is_empty() {
                    match proto_field(&mut bytes)? {
                        (1, ProtoValue::Varint(value)) => seconds = value,
                        (2, ProtoValue::Varint(value)) => nanos = value,
                        _ => {}
                    }
                }
                if seconds > i64::MAX as u64 || nanos >= 1_000_000_000 {
                    return None;
                }
                created_at_epoch = Some(seconds as f64 + nanos as f64 / 1e9);
            }
            _ => {}
        }
    }
    if let Some(YellowstoneUpdate::Account {
        created_at_epoch: epoch,
        ..
    }) = &mut update
    {
        *epoch = created_at_epoch;
    }
    update
}

pub struct MultiChainPushStreamer {
    pub engine: Arc<HftExecutionEngine>,
    pub oracle: Arc<SolanaOnChainOracle>,
    pub discovery: Arc<crate::discovery::AutoDiscoveryEngine>,
    pub security_shield: Arc<crate::discovery::ContractSecurityShield>,
    pub hl_ws_url: String,
    pub yellowstone_grpc_url: String,
    pub yellowstone_grpc_token: String,
    pub solana_ws_endpoints: Vec<String>,
    pub active_solana_ws_url: RwLock<String>,
    pub l2_updates_received: AtomicU64,
    last_hl_held_sync_ms: AtomicU64,
    live_ticks: OnceLock<SyncSender<()>>,
    last_ws_telemetry_ms: AtomicU64,
    pub solana_slot_events: AtomicU64,
    pub latest_solana_slot: AtomicU64,
    pub last_cabal_slot: AtomicU64,
    pub sol_px_history: Mutex<Vec<(f64, f64)>>,
    pub sol_macro_history: Mutex<Vec<(f64, f64, f64)>>,
    pub started_at: Instant,
    pending_accounts: Mutex<HashMap<u64, String>>,
    account_subscriptions: Mutex<HashMap<u64, String>>,
    geyser_hot_pools: Mutex<HashMap<String, (String, u32)>>,
    geyser_qualified_pools: Mutex<HashMap<String, (String, Instant)>>,
    geyser_ineligible_pools: Mutex<crate::oracle::BoundedFifoCache<String, Instant>>,
    last_open_refresh: Mutex<Option<Instant>>,
    quote_ring_path: std::path::PathBuf,
    last_quote_ring_save: Mutex<Option<Instant>>,
    pub stop_flag: Arc<AtomicBool>,
}

impl MultiChainPushStreamer {
    pub fn new(engine: Arc<HftExecutionEngine>) -> Self {
        let env_map = load_dotenv_map();
        let hl_ws_url = crate::hl_network::configured().socket.clone();
        let yellowstone_grpc_url = std::env::var("YELLOWSTONE_GRPC_URL")
            .ok()
            .or_else(|| env_map.get("YELLOWSTONE_GRPC_URL").cloned())
            .unwrap_or_else(|| DEFAULT_YELLOWSTONE_GRPC_URL.to_string());
        let yellowstone_grpc_token = ["YELLOWSTONE_GRPC_TOKEN", "PUBLICNODE_GRPC_TOKEN"]
            .iter()
            .filter_map(|key| std::env::var(key).ok())
            .chain(
                ["YELLOWSTONE_GRPC_TOKEN", "PUBLICNODE_GRPC_TOKEN"]
                    .iter()
                    .filter_map(|key| env_map.get(*key).cloned()),
            )
            .map(|value| value.trim().to_string())
            .find(|value| !value.is_empty())
            .unwrap_or_default();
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
        let quote_ring_path = engine
            .state_path
            .parent()
            .filter(|p| !p.as_os_str().is_empty())
            .unwrap_or_else(|| std::path::Path::new("data"))
            .join("quote_ring_12h.json");
        oracle.load_quote_ring_12h_from_path(&quote_ring_path, now_epoch_seconds());
        let security_shield = Arc::new(crate::discovery::ContractSecurityShield::new(Some(
            oracle.rpc_url.clone(),
        )));
        Self {
            engine,
            oracle,
            discovery: Arc::new(crate::discovery::AutoDiscoveryEngine::new(None)),
            security_shield,
            hl_ws_url,
            yellowstone_grpc_url,
            yellowstone_grpc_token,
            solana_ws_endpoints,
            active_solana_ws_url: RwLock::new(primary_sol_ws),
            l2_updates_received: AtomicU64::new(0),
            last_hl_held_sync_ms: AtomicU64::new(0),
            live_ticks: OnceLock::new(),
            last_ws_telemetry_ms: AtomicU64::new(0),
            solana_slot_events: AtomicU64::new(0),
            latest_solana_slot: AtomicU64::new(0),
            last_cabal_slot: AtomicU64::new(0),
            sol_px_history: Mutex::new(Vec::new()),
            sol_macro_history: Mutex::new(Vec::new()),
            started_at: Instant::now(),
            pending_accounts: Mutex::new(HashMap::new()),
            account_subscriptions: Mutex::new(HashMap::new()),
            geyser_hot_pools: Mutex::new(HashMap::new()),
            geyser_qualified_pools: Mutex::new(HashMap::new()),
            geyser_ineligible_pools: Mutex::new(crate::oracle::BoundedFifoCache::new(2048)),
            last_open_refresh: Mutex::new(None),
            quote_ring_path,
            last_quote_ring_save: Mutex::new(None),
            stop_flag: Arc::new(AtomicBool::new(false)),
        }
    }

    fn set_tcp_nodelay(ws: &mut WebSocket<MaybeTlsStream<TcpStream>>) {
        let tcp: &TcpStream = match ws.get_mut() {
            MaybeTlsStream::Plain(tcp) => tcp,
            MaybeTlsStream::NativeTls(tls) => tls.get_ref(),
            _ => return,
        };
        let _ = tcp.set_nodelay(true);
        let _ = tcp.set_read_timeout(Some(Duration::from_secs(15)));
        let _ = tcp.set_write_timeout(Some(Duration::from_secs(10)));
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

    /// Trigger immediate portfolio tick evaluation (`<= 20 Hz`, `50 ms` min spacing) whenever a
    /// fresh `l2Book` or `8 Hz` `bbo` quote arrives for an actively held `HL:<COIN>` position.
    fn maybe_sync_held_hl_position(&self, coin_name: &str, now_epoch: f64) {
        let tok_key = crate::hl_perp::hl_token_key(coin_name);
        let is_held = if self.live_ticks.get().is_some() {
            // The writer may be adding this position. Let the worker check
            // again after publication instead of freezing the whole feed.
            self.engine
                .state
                .try_read()
                .map_or(true, |st| st.hft_positions.contains_key(&tok_key))
        } else {
            self.engine
                .state
                .read()
                .is_ok_and(|st| st.hft_positions.contains_key(&tok_key))
        };
        if !is_held {
            return;
        }
        let now_ms = (now_epoch.max(0.0) * 1_000.0).round() as u64;
        let prev_ms = self.last_hl_held_sync_ms.load(Ordering::Relaxed);
        if prev_ms == 0 || now_ms < prev_ms || now_ms >= prev_ms + 50 {
            self.last_hl_held_sync_ms.store(now_ms, Ordering::Relaxed);
            if let Some(tx) = self.live_ticks.get() {
                // The current book lives in HlPerpStore. One pending wakeup
                // covers any number of updates, including simultaneous exits.
                let _ = tx.try_send(());
            } else {
                self.refresh_ws_telemetry(now_epoch);
                self.engine.sync_portfolio_on_tick(now_epoch);
            }
        }
    }

    fn start_live_ticks(self: &Arc<Self>) -> std::thread::JoinHandle<()> {
        let (tx, rx) = sync_channel(1);
        self.live_ticks.set(tx).expect("one live decision worker");
        let streamer = Arc::clone(self);
        std::thread::Builder::new()
            .name("q5-hl-decisions".into())
            .spawn(move || {
                while !streamer.stop_flag.load(Ordering::Relaxed) {
                    match rx.recv_timeout(Duration::from_millis(200)) {
                        Ok(()) => {
                            let engine = &streamer.engine;
                            let held = engine
                                .state
                                .read()
                                .is_ok_and(|st| !st.hft_positions.is_empty());
                            if held && !streamer.stop_flag.load(Ordering::Relaxed) {
                                engine.sync_portfolio_on_tick(now_epoch_seconds());
                            }
                        }
                        Err(RecvTimeoutError::Timeout) => continue,
                        Err(RecvTimeoutError::Disconnected) => break,
                    }
                }
            })
            .expect("spawn live decision worker")
    }

    fn maybe_refresh_ws_telemetry(&self, now_epoch: f64) {
        let now_ms = (now_epoch.max(0.0) * 1_000.0).round() as u64;
        let prev_ms = self.last_ws_telemetry_ms.load(Ordering::Relaxed);
        if prev_ms == 0 || now_ms < prev_ms || now_ms >= prev_ms + 250 {
            self.last_ws_telemetry_ms.store(now_ms, Ordering::Relaxed);
            self.refresh_ws_telemetry(now_epoch);
        }
    }

    fn record_sol_sensor_observation(
        &self,
        mid: f64,
        obi_5: f64,
        observed_epoch: f64,
        now_epoch: f64,
    ) -> bool {
        if !mid.is_finite()
            || mid <= 0.0
            || !obi_5.is_finite()
            || !observed_epoch.is_finite()
            || observed_epoch <= 0.0
            || !(-0.5..=crate::config::MAX_TAPE_STALENESS_SECONDS)
                .contains(&(now_epoch - observed_epoch))
        {
            return false;
        }
        let mut impulse_3s = 0.0;
        let mut impulse_window_seconds = None;
        {
            let mut hist = self.sol_px_history.lock().expect("sol_px_history lock");
            if hist.last().is_some_and(|x| observed_epoch < x.0) {
                return false;
            }
            if hist.last().map(|x| observed_epoch > x.0).unwrap_or(true) {
                hist.push((observed_epoch, mid));
            }
            hist.retain(|x| observed_epoch - x.0 <= 8.0);
            // The fast feed supplies five levels at subsecond cadence. Require
            // an actual reference 3–4 seconds old; a reconnect/gap is unknown,
            // not evidence of a flat three-second return.
            if let Some(prior) = hist
                .iter()
                .rev()
                .find(|x| (3.0..=4.0).contains(&(observed_epoch - x.0)))
            {
                if prior.1 > 0.0 {
                    impulse_3s = ((mid / prior.1 - 1.0) * 100.0 * 1000.0).round() / 1000.0;
                    impulse_window_seconds = Some(observed_epoch - prior.0);
                }
            }
        }

        let (mut sol_15m_chg_pct, mut sol_1h_chg_pct, mut sol_drawdown_6h_pct) = (None, None, None);
        if let Ok(mut macro_hist) = self.sol_macro_history.lock() {
            macro_hist.retain(|x| (0.0..=21_600.0).contains(&(observed_epoch - x.0)));
            if let Some(last) = macro_hist.last_mut() {
                if observed_epoch >= last.0 && observed_epoch - last.0 < 10.0 {
                    last.1 = mid;
                    last.2 = last.2.max(mid);
                } else if observed_epoch > last.0 {
                    macro_hist.push((observed_epoch, mid, mid));
                }
            } else {
                macro_hist.push((observed_epoch, mid, mid));
            }
            let span = macro_hist
                .first()
                .map(|first| (observed_epoch - first.0).max(0.0))
                .unwrap_or(0.0);
            if span >= 600.0 {
                if let Some(&(_, ref_px, _)) = macro_hist
                    .iter()
                    .rev()
                    .find(|(t, _, _)| observed_epoch - *t >= 870.0)
                    .or_else(|| macro_hist.first())
                {
                    if ref_px > 0.0 {
                        sol_15m_chg_pct = Some((mid / ref_px - 1.0) * 100.0);
                    }
                }
            }
            if span >= 1_800.0 {
                if let Some(&(_, ref_1h, _)) = macro_hist
                    .iter()
                    .rev()
                    .find(|(t, _, _)| observed_epoch - *t >= 3_540.0)
                    .or_else(|| macro_hist.first())
                {
                    if ref_1h > 0.0 {
                        sol_1h_chg_pct = Some((mid / ref_1h - 1.0) * 100.0);
                    }
                }
                let peak_6h = macro_hist.iter().map(|(_, _, hi)| *hi).fold(mid, f64::max);
                if peak_6h > 0.0 {
                    sol_drawdown_6h_pct = Some((mid / peak_6h - 1.0) * 100.0);
                }
            }
        }

        self.engine.update_cross_chain_sensor_with_macro(
            impulse_3s,
            obi_5,
            mid,
            observed_epoch,
            impulse_window_seconds,
            sol_15m_chg_pct,
            sol_1h_chg_pct,
            sol_drawdown_6h_pct,
        );
        true
    }

    /// Empty L2 arrays and null BBO sides are explicit withdrawals. A parse
    /// error alone carries no information about the current book.
    fn handle_book_withdrawal(&self, msg: &Value, now_epoch: f64) {
        let data = &msg["data"];
        let missing_side = match msg["channel"].as_str() {
            Some("l2Book") => matches!(
                data["levels"].as_array().map(Vec::as_slice),
                Some([Value::Array(bids), Value::Array(asks)]) if bids.is_empty() || asks.is_empty()
            ),
            Some("bbo") => matches!(
                data["bbo"].as_array().map(Vec::as_slice),
                Some(
                    [Value::Null, Value::Object(_) | Value::Null] | [Value::Object(_), Value::Null]
                )
            ),
            _ => false,
        };
        if !missing_side {
            return;
        }
        let (Some(coin), Some(ms)) = (data["coin"].as_str().map(str::trim), data["time"].as_f64())
        else {
            return;
        };
        let observed = ms / 1_000.0;
        if crate::hl_perp::HL_PERP_UNIVERSE.contains(&coin)
            && observed > 0.0
            && (-0.5..=crate::hl_perp::HL_MAX_BOOK_STALENESS_SECONDS)
                .contains(&(now_epoch - observed))
        {
            self.engine.hl_perp.withdraw_book(coin, observed);
        }
    }

    /// Processes a Hyperliquid `l2Book` or `bbo` frame, keeps `HlPerpStore` books live at `~8 Hz`,
    /// updates `sol_perp_l2_obi` and `sol_perp_3s_impulse_pct` on both `SOL` `l2Book` and `SOL`
    /// `bbo` frames, and triggers `sync_portfolio_on_tick` on held perpetual positions.
    fn handle_hyperliquid_l2_msg(&self, raw_json: &str, now_epoch: f64) -> bool {
        let Ok(msg) = serde_json::from_str::<Value>(raw_json) else {
            return false;
        };
        let channel = msg.get("channel").and_then(Value::as_str);
        if channel == Some("bbo") {
            let Some(bbo) = crate::hl_perp::parse_hl_bbo_message(&msg) else {
                self.handle_book_withdrawal(&msg, now_epoch);
                return false;
            };
            if !(-0.5..=crate::hl_perp::HL_MAX_BOOK_STALENESS_SECONDS)
                .contains(&(now_epoch - bbo.updated_at_epoch))
            {
                return false;
            }
            let coin_name = bbo.coin.clone();
            let bbo_ts = bbo.updated_at_epoch;
            if self.engine.hl_perp.update_bbo(bbo) {
                self.l2_updates_received.fetch_add(1, Ordering::Relaxed);
                if coin_name == "SOL" {
                    let sol_obs = self
                        .engine
                        .hl_perp
                        .books
                        .read()
                        .ok()
                        .and_then(|m| m.get("SOL").map(|bk| (bk.mid_px, bk.obi_5)));
                    if let Some((mid, obi)) = sol_obs {
                        let _ = self.record_sol_sensor_observation(mid, obi, bbo_ts, now_epoch);
                    }
                }
                self.maybe_refresh_ws_telemetry(now_epoch);
                self.maybe_sync_held_hl_position(&coin_name, now_epoch);
                return true;
            }
            return false;
        }
        if channel != Some("l2Book") {
            return false;
        }
        let Some(data) = msg.get("data") else {
            return false;
        };
        let Some(snap) = crate::hl_perp::parse_hl_l2_message(&msg) else {
            self.handle_book_withdrawal(&msg, now_epoch);
            return false;
        };
        let observed_epoch = snap.updated_at_epoch;
        if !(-0.5..=crate::hl_perp::HL_MAX_BOOK_STALENESS_SECONDS)
            .contains(&(now_epoch - observed_epoch))
        {
            return false;
        }
        if snap.coin != "SOL" {
            let coin = snap.coin.clone();
            if !self.engine.hl_perp.try_update_book(snap) {
                return false;
            }
            self.l2_updates_received.fetch_add(1, Ordering::Relaxed);
            self.maybe_refresh_ws_telemetry(now_epoch);
            self.maybe_sync_held_hl_position(&coin, now_epoch);
            return true;
        }
        let (bp, bs): (Vec<_>, Vec<_>) = snap.bids.iter().take(5).copied().unzip();
        let (ap, az): (Vec<_>, Vec<_>) = snap.asks.iter().take(5).copied().unzip();
        if !self.engine.hl_perp.try_update_book(snap)
            || !(-0.5..=crate::config::MAX_TAPE_STALENESS_SECONDS)
                .contains(&(now_epoch - observed_epoch))
        {
            return false;
        }
        let sensor = crate::hft_engine::evaluate_sol_l2_sensor(&bp, &bs, &ap, &az);
        if sensor.mid <= 0.0
            || !self.record_sol_sensor_observation(
                sensor.mid,
                sensor.obi_5,
                observed_epoch,
                now_epoch,
            )
        {
            return false;
        }

        let _cnt = self.l2_updates_received.fetch_add(1, Ordering::Relaxed) + 1;
        // Mirror `/dev/shm/q5_live_l2_books.json` only when Solana CPMM mode is active
        if self.engine.solana_cpmm_entries_enabled() && std::path::Path::new("/dev/shm").is_dir() {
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

        self.refresh_ws_telemetry(now_epoch);
        if self.engine.solana_cpmm_entries_enabled() {
            self.engine.sync_portfolio_on_tick(now_epoch);
        } else {
            self.maybe_sync_held_hl_position("SOL", now_epoch);
        }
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
                let conversion = self.quote_conversion();
                if conversion.price_usd <= 0.0 {
                    return false;
                }
                if let Some(slot) = msg
                    .pointer("/params/result/context/slot")
                    .and_then(Value::as_u64)
                {
                    self.latest_solana_slot.fetch_max(slot, Ordering::Relaxed);
                    self.last_cabal_slot.fetch_max(slot, Ordering::Relaxed);
                }
                let observations = self.oracle.ingest_ws_account_notification(
                    &key,
                    &msg["params"]["result"],
                    &self.oracle_items(false),
                    conversion.price_usd,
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
                    self.latest_solana_slot.fetch_max(slot, Ordering::Relaxed);
                    self.last_cabal_slot.fetch_max(slot, Ordering::Relaxed);
                }
                self.refresh_ws_telemetry(now_epoch);
                self.engine.sync_portfolio_on_tick(now_epoch);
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
                    self.latest_solana_slot.fetch_max(slot, Ordering::Relaxed);
                }
                self.refresh_ws_telemetry(now_epoch);
                self.engine.sync_portfolio_on_tick(now_epoch);
                true
            }
            _ => false,
        }
    }

    pub fn handle_yellowstone_grpc_frame(&self, payload: &[u8], now_epoch: f64) -> bool {
        let Some(update) = decode_yellowstone_frame(payload) else {
            return false;
        };
        self.solana_slot_events.fetch_add(1, Ordering::Relaxed);
        match update {
            YellowstoneUpdate::Slot { slot } => {
                self.latest_solana_slot.fetch_max(slot, Ordering::Relaxed);
                self.refresh_ws_telemetry(now_epoch);
                self.engine.sync_portfolio_on_tick(now_epoch);
            }
            YellowstoneUpdate::Account {
                pubkey,
                owner,
                data,
                slot,
                write_version,
                txn_signature,
                created_at_epoch,
            } => {
                self.latest_solana_slot.fetch_max(slot, Ordering::Relaxed);
                self.last_cabal_slot.fetch_max(slot, Ordering::Relaxed);
                // Full-chain Geyser Pool Auto-Discovery: if this is a PumpSwap (301B) or Raydium CPMM (637B)
                // pool account, decode its mints in 50ns and record active swap hits across all of Solana.
                let kind = if owner == crate::oracle::PUMPSWAP_PROGRAM {
                    1
                } else if owner == crate::oracle::RAYDIUM_CPMM_PROGRAM {
                    2
                } else if owner == crate::oracle::RAYDIUM_AMM_V4_PROGRAM {
                    4
                } else {
                    0
                };
                if kind != 0 {
                    let pool = crate::solana_oracle::decode_pool(&data, kind);
                    if pool.status == 0 {
                        let m0 = crate::oracle::b58encode(&pool.keys[0]);
                        let m1 = crate::oracle::b58encode(&pool.keys[1]);
                        let token_mint = if m1 == WSOL_MINT || m1 == USDC_MINT {
                            Some(m0)
                        } else if m0 == WSOL_MINT || m0 == USDC_MINT {
                            Some(m1)
                        } else {
                            None
                        };
                        if let Some(tok) = token_mint {
                            if let Ok(mut hot) = self.geyser_hot_pools.lock() {
                                if hot.len() < 512 || hot.contains_key(&pubkey) {
                                    let entry = hot.entry(pubkey.clone()).or_insert((tok, 0));
                                    entry.1 = entry.1.saturating_add(1);
                                }
                            }
                        }
                    }
                }
                let conversion = self.quote_conversion();
                // Publisher time prevents queued/replayed frames from looking fresh.
                // Missing source time cannot authorize a paper fill; RPC is the fallback.
                let Some(source_epoch) = created_at_epoch.filter(|time| {
                    time.is_finite()
                        && *time > 0.0
                        && (-0.5..=crate::config::MAX_TAPE_STALENESS_SECONDS)
                            .contains(&(now_epoch - time))
                }) else {
                    return true;
                };
                let observations = self.oracle.ingest_versioned_account_update_with_conversion(
                    &pubkey,
                    &owner,
                    &data,
                    slot,
                    write_version,
                    txn_signature.as_deref(),
                    &self.oracle_items(false),
                    conversion,
                    self.cabal_slots_delta(),
                    source_epoch.min(now_epoch),
                    now_epoch,
                );
                if !observations.is_empty() {
                    self.engine.update_live_tape(observations);
                    self.refresh_ws_telemetry(now_epoch);
                    self.engine.sync_portfolio_on_tick(now_epoch);
                }
            }
        }
        true
    }

    fn run_yellowstone_grpc_loop(&self) {
        while !self.stop_flag.load(Ordering::Relaxed) {
            let tracked = self
                .oracle
                .get_subscribable_accounts(&self.oracle_items(false));
            let max_time_secs = if tracked.is_empty() { 5u64 } else { 45u64 };
            let max_time_str = max_time_secs.to_string();
            let request = encode_yellowstone_subscribe_request(&tracked);
            if let Ok(mut child) = Command::new("curl")
                .args([
                    "-s",
                    "-N",
                    "--http2",
                    "--tcp-nodelay",
                    "--max-time",
                    &max_time_str,
                    "-X",
                    "POST",
                    "-H",
                    "Content-Type: application/grpc",
                    "-H",
                    "te: trailers",
                    "-H",
                    &format!("x-token: {}", self.yellowstone_grpc_token),
                    &self.yellowstone_grpc_url,
                    "--data-binary",
                    "@-",
                ])
                .stdin(Stdio::piped())
                .stdout(Stdio::piped())
                .stderr(Stdio::null())
                .spawn()
            {
                let mut stdin = child.stdin.take().expect("piped stdin");
                let mut stdout = child.stdout.take().expect("piped stdout");
                let finished = AtomicBool::new(false);
                std::thread::scope(|scope| {
                    // Kill the child on shutdown or expiry, including blocked/partial reads.
                    scope.spawn(|| {
                        let started = Instant::now();
                        while !finished.load(Ordering::Relaxed)
                            && !self.stop_flag.load(Ordering::Relaxed)
                            && started.elapsed() < Duration::from_secs(max_time_secs)
                        {
                            std::thread::sleep(Duration::from_millis(100));
                        }
                        let _ = child.kill();
                        let _ = child.wait();
                    });
                    let written = stdin.write_all(&request).is_ok();
                    drop(stdin); // curl reads @- until EOF before sending the request.
                    if written {
                        while !self.stop_flag.load(Ordering::Relaxed) {
                            let mut header = [0u8; 5];
                            if stdout.read_exact(&mut header).is_err() {
                                break;
                            }
                            let len = u32::from_be_bytes(header[1..].try_into().unwrap()) as usize;
                            // Account updates fit well below this cap; reject compression and huge frames.
                            if header[0] != 0 || len > 16 * 1024 * 1024 {
                                break;
                            }
                            let mut payload = vec![0; len];
                            if stdout.read_exact(&mut payload).is_err() {
                                break;
                            }
                            self.handle_yellowstone_grpc_frame(&payload, now_epoch_seconds());
                        }
                    }
                    finished.store(true, Ordering::Relaxed);
                });
            }
            for _ in 0..15 {
                if self.stop_flag.load(Ordering::Relaxed) {
                    break;
                }
                std::thread::sleep(Duration::from_millis(100));
            }
        }
    }

    fn quote_conversion(&self) -> crate::oracle::QuoteConversion {
        let state = self.engine.state.read().expect("state lock poisoned");
        crate::oracle::QuoteConversion {
            price_usd: state.cross_chain_sensor.sol_mid_px_usd.unwrap_or(0.0),
            observed_at_epoch: state.cross_chain_sensor.updated_at_epoch,
        }
    }

    fn oracle_items(&self, open_only: bool) -> Vec<DiscoveredTokenCandidate> {
        let all_cands = self
            .engine
            .candidates
            .read()
            .map(|c| c.clone())
            .unwrap_or_default();
        let mut items: Vec<DiscoveredTokenCandidate> = if open_only {
            Vec::new()
        } else {
            let ineligible_tokens: std::collections::HashSet<String> = self
                .engine
                .live_tape
                .read()
                .map(|tape| {
                    tape.values()
                        .filter(|obs| {
                            !obs.execution_liquidity_supported
                                || obs
                                    .trade_fee_bps
                                    .is_some_and(|f| f > crate::config::MAX_ENTRY_POOL_FEE_BPS)
                        })
                        .map(|obs| obs.token_address.clone())
                        .collect()
                })
                .unwrap_or_default();
            let mut prioritized = all_cands.clone();
            prioritized.sort_by_key(|c| {
                (
                    u8::from(ineligible_tokens.contains(&c.token_address)),
                    u8::from(!(650_000.0..=2_080_000.0).contains(&c.liquidity_usd)),
                )
            });
            prioritized.into_iter().take(64).collect()
        };
        if let Ok(st) = self.engine.state.read() {
            for pos in st.hft_positions.values() {
                if pos.chain != "solana" {
                    continue;
                }
                // The tape is keyed by token: an alternate discovery pool must
                // never crowd out the market of an existing position.
                items.retain(|item| {
                    item.token_address != pos.token_address || item.pool_address == pos.pool_address
                });
                if !items.iter().any(|i| {
                    i.token_address == pos.token_address && i.pool_address == pos.pool_address
                }) {
                    if let Some(existing) = all_cands.iter().find(|c| {
                        c.token_address == pos.token_address && c.pool_address == pos.pool_address
                    }) {
                        items.push(existing.clone());
                    } else {
                        items.push(DiscoveredTokenCandidate {
                            discovery_source: crate::engine::DiscoverySource::Unknown,
                            chain: "solana".to_string(),
                            pool_address: pos.pool_address.clone(),
                            token_address: pos.token_address.clone(),
                            symbol: pos.symbol.clone(),
                            price_usd: pos.current_px_usd,
                            liquidity_usd: pos.liquidity_usd,
                            price_change_5m_pct: 0.0,
                            price_change_1h_pct: 0.0,
                            price_change_6h_pct: None,
                            buys_5m: 0,
                            sells_5m: 0,
                        });
                    }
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

    fn refresh_oracle_and_sync(&self, open_only: bool) {
        let items = self.oracle_items(open_only);
        if items.is_empty() {
            return;
        }
        let observations = if open_only {
            // Held positions must bootstrap after restart or metadata changes
            // without waiting for the next discovery/security cycle.
            *self.last_open_refresh.lock().expect("refresh lock") = Some(Instant::now());
            self.oracle
                .fetch_live_onchain_tape_with_conversion_provider(
                    &items,
                    || self.quote_conversion(),
                    self.cabal_slots_delta(),
                )
        } else {
            self.oracle
                .fetch_cached_onchain_tape_with_conversion_provider(
                    &items,
                    || self.quote_conversion(),
                    self.cabal_slots_delta(),
                )
        };
        if !observations.is_empty() {
            self.engine.update_live_tape(observations);
        }
        let completed_epoch = now_epoch_seconds();
        self.refresh_ws_telemetry(completed_epoch);
        self.engine.sync_portfolio_on_tick(completed_epoch);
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
        let rpc_snapshot_timing = self
            .oracle
            .last_snapshot_timing
            .read()
            .ok()
            .and_then(|timing| {
                timing
                    .as_ref()
                    .and_then(|value| serde_json::to_value(value).ok())
            });

        if let Some(mut st) = self.engine.stream_state() {
            st.ws_stream_telemetry.solana_rpc_snapshot = rpc_snapshot_timing;
            st.ws_stream_telemetry.status = Some("CONNECTED_SUBSECOND_PUSH".to_string());
            let mut endpoints = vec![self.hl_ws_url.clone(), active_sol];
            if !self.yellowstone_grpc_token.is_empty() {
                endpoints.push("grpc://solana-yellowstone-grpc.publicnode.com:443 (Geyser)".into());
            }
            st.ws_stream_telemetry.endpoints = Some(endpoints);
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

    fn merge_geyser_candidates(&self, pools: &mut Vec<DiscoveredTokenCandidate>) {
        // Merge pools identified by full-chain Yellowstone account-write activity,
        // decaying counts gradually across 15s cycles and evicting pools measured < $100k liquidity.
        let shallow_tokens: std::collections::HashSet<String> = self
            .engine
            .live_tape
            .read()
            .map(|tape| {
                tape.values()
                    .filter(|obs| obs.liquidity_usd > 0.0 && obs.liquidity_usd < 100_000.0)
                    .map(|obs| obs.token_address.clone())
                    .collect()
            })
            .unwrap_or_default();
        let mut geyser_list: Vec<(String, String, u32)> = Vec::new();
        if let Ok(mut hot) = self.geyser_hot_pools.lock() {
            hot.retain(|_, (tok, _)| !shallow_tokens.contains(tok));
            geyser_list = hot
                .iter()
                .filter(|(_, (_, hits))| *hits >= 2)
                .map(|(pool, (tok, hits))| (pool.clone(), tok.clone(), *hits))
                .collect();
            hot.retain(|_, (_, hits)| {
                *hits = (*hits * 3) / 4;
                *hits >= 1
            });
        }
        geyser_list.sort_by_key(|a| std::cmp::Reverse(a.2));

        // Batch-enrich active Geyser pool addresses via DexScreener (outside the hot lock!)
        // so full-chain PumpSwap & Raydium pools qualify with verified indexed market data,
        // retaining previously qualified pool seeds across quiet 15m volatility coils.
        if self.discovery.base_url == crate::discovery::GECKOTERMINAL_BASE {
            let now = Instant::now();
            let mut candidate_seeds: Vec<(String, String)> = Vec::new();
            if let Ok(mut qual) = self.geyser_qualified_pools.lock() {
                qual.retain(|_, (tok, ts)| {
                    !shallow_tokens.contains(tok)
                        && now.duration_since(*ts) <= Duration::from_secs(1800)
                });
                for (pool_addr, (tok_addr, _)) in qual.iter() {
                    candidate_seeds.push((pool_addr.clone(), tok_addr.clone()));
                }
            }
            for (pool_addr, tok_addr, _) in &geyser_list {
                if !candidate_seeds.iter().any(|(p, _)| p == pool_addr) {
                    candidate_seeds.push((pool_addr.clone(), tok_addr.clone()));
                }
            }
            let to_enrich: Vec<String> =
                if let Ok(ineligible) = self.geyser_ineligible_pools.lock() {
                    candidate_seeds
                        .iter()
                        .filter(|(pool_addr, tok_addr)| {
                            !pools.iter().any(|p| {
                                p.pool_address == *pool_addr || p.token_address == *tok_addr
                            }) && ineligible.get(pool_addr).is_none_or(|checked_at| {
                                now.duration_since(*checked_at) >= Duration::from_secs(600)
                            })
                        })
                        .take(60)
                        .map(|(pool_addr, _)| pool_addr.clone())
                        .collect()
                } else {
                    Vec::new()
                };
            if !to_enrich.is_empty() {
                if let Some(enriched) = self
                    .discovery
                    .enrich_solana_pool_addresses_checked(&to_enrich)
                {
                    let qualified_pools: std::collections::HashSet<String> =
                        enriched.iter().map(|c| c.pool_address.clone()).collect();
                    if let Ok(mut qual) = self.geyser_qualified_pools.lock() {
                        for cand in &enriched {
                            if qual.len() < 60 || qual.contains_key(&cand.pool_address) {
                                qual.insert(
                                    cand.pool_address.clone(),
                                    (cand.token_address.clone(), now),
                                );
                            }
                        }
                        for queried in &to_enrich {
                            if !qualified_pools.contains(queried) {
                                qual.remove(queried);
                            }
                        }
                    }
                    if let Ok(mut ineligible) = self.geyser_ineligible_pools.lock() {
                        for queried in &to_enrich {
                            if !qualified_pools.contains(queried) {
                                ineligible.insert(queried.clone(), now);
                            }
                        }
                    }
                    for cand in enriched {
                        if let Some(existing) = pools
                            .iter_mut()
                            .find(|p| p.token_address == cand.token_address)
                        {
                            if cand.liquidity_usd > existing.liquidity_usd {
                                *existing = cand;
                            }
                        } else {
                            pools.push(cand);
                        }
                    }
                }
            }
        }

        for (pool_addr, tok_addr, _) in geyser_list.into_iter().take(8) {
            if !pools.iter().any(|p| p.token_address == tok_addr) {
                let short_sym: String = tok_addr.chars().take(6).collect();
                pools.push(DiscoveredTokenCandidate {
                    discovery_source: crate::engine::DiscoverySource::YellowstoneAccountActivity,
                    chain: "solana".to_string(),
                    pool_address: pool_addr,
                    token_address: tok_addr,
                    symbol: short_sym,
                    // Account writes identify an observation candidate. They
                    // do not measure USD depth, five-minute buys/sells or an
                    // hourly trend. Unknown values stay nonqualifying until
                    // real indexed data arrives; the oracle supplies marks.
                    price_usd: 0.0,
                    liquidity_usd: 0.0,
                    price_change_5m_pct: 0.0,
                    price_change_1h_pct: 0.0,
                    price_change_6h_pct: None,
                    buys_5m: 0,
                    sells_5m: 0,
                });
            }
        }
    }

    fn maybe_bootstrap_sol_macro_history(&self) {
        if !crate::hl_network::is_perp_socket(&self.hl_ws_url) {
            return;
        }
        let now_sec = now_epoch_seconds();
        let needs_bootstrap = self
            .sol_macro_history
            .lock()
            .map(|hist| {
                hist.first()
                    .map(|first| now_sec - first.0 < 10_800.0)
                    .unwrap_or(true)
            })
            .unwrap_or(false);
        if !needs_bootstrap {
            return;
        }
        let end_ms = (now_sec * 1000.0) as u64;
        let start_ms = end_ms.saturating_sub(21_600_000);
        let payload = json!({
            "type": "candleSnapshot",
            "req": {
                "coin": "SOL",
                "interval": "1m",
                "startTime": start_ms,
                "endTime": end_ms
            }
        });
        let Ok(resp) = self
            .discovery
            .agent
            .post(&crate::hl_network::configured().info)
            .set("Content-Type", "application/json")
            .send_string(&payload.to_string())
        else {
            return;
        };
        let Ok(Value::Array(candles)) = resp.into_json::<Value>() else {
            return;
        };
        let mut points: Vec<(f64, f64, f64)> = Vec::with_capacity(candles.len());
        for c in &candles {
            let Some(t_ms) = c.get("T").or_else(|| c.get("t")).and_then(Value::as_u64) else {
                continue;
            };
            let t_sec = (t_ms as f64 / 1000.0).min(now_sec);
            let close_px = parse_f64(c.get("c"));
            let high_px = parse_f64(c.get("h")).max(close_px);
            if t_sec.is_finite()
                && t_sec > 0.0
                && close_px.is_finite()
                && close_px > 0.0
                && high_px.is_finite()
            {
                points.push((t_sec, close_px, high_px));
            }
        }
        if points.len() < 30 {
            return;
        }
        if let Ok(mut macro_hist) = self.sol_macro_history.lock() {
            for pt in &macro_hist.clone() {
                points.push(*pt);
            }
            points.sort_by(|a, b| a.0.total_cmp(&b.0));
            points.dedup_by(|a, b| (a.0 - b.0).abs() < 1.0);
            points.retain(|x| (0.0..=21_600.0).contains(&(now_sec - x.0)));
            *macro_hist = points;
        }
    }

    /// Background discovery/security work stays off the WebSocket reader.
    fn run_discovery_and_security_once(&self) {
        self.maybe_bootstrap_sol_macro_history();
        let dex_markets = self.discovery.discover_dex_tokens_and_wallets();
        let mut pools = dex_markets.solana_breakout_tokens;
        self.merge_geyser_candidates(&mut pools);

        let ineligible_tokens: std::collections::HashSet<String> = self
            .engine
            .live_tape
            .read()
            .map(|tape| {
                tape.values()
                    .filter(|obs| {
                        !obs.execution_liquidity_supported
                            || obs
                                .trade_fee_bps
                                .is_some_and(|f| f > crate::config::MAX_ENTRY_POOL_FEE_BPS)
                    })
                    .map(|obs| obs.token_address.clone())
                    .collect()
            })
            .unwrap_or_default();
        // Prioritize eligible `$650k..=$2.08M` DEX-primary pools (tier 0) and `$300k..<$650k`
        // V-bounce/midcap pools (tier 1) ahead of dead `<$300k` microcaps at the front of `.take(64)`.
        pools.sort_by_key(|c| {
            (
                u8::from(ineligible_tokens.contains(&c.token_address)),
                u8::from(!(650_000.0..=2_080_000.0).contains(&c.liquidity_usd)),
                u8::from(!(300_000.0..650_000.0).contains(&c.liquidity_usd)),
            )
        });

        let open_pools: HashMap<String, String> = self
            .engine
            .state
            .read()
            .expect("state lock poisoned")
            .hft_positions
            .iter()
            .map(|(tok, pos)| (tok.clone(), pos.pool_address.clone()))
            .collect();
        let candidate_pools: HashMap<String, String> = pools
            .iter()
            .map(|cand| (cand.token_address.clone(), cand.pool_address.clone()))
            .collect();
        let open_tokens: Vec<String> = open_pools.keys().cloned().collect();
        let open_set: std::collections::HashSet<String> = open_tokens.iter().cloned().collect();
        let now_sec = now_epoch_seconds();
        let mut tokens_to_verify: Vec<String> = open_tokens;
        let mut retained_fresh_verdicts = HashMap::new();
        let mut early_renewal_budget = 10usize;
        let mut uncached_budget = 16usize;
        for cand in pools.iter().take(64) {
            if tokens_to_verify.contains(&cand.token_address)
                || retained_fresh_verdicts.contains_key(&cand.token_address)
            {
                continue;
            }
            let cached_state = self
                .security_shield
                .cache
                .read()
                .ok()
                .and_then(|c| c.get(&cand.token_address).cloned());
            match cached_state {
                Some(existing)
                    if existing.is_safe
                        && (0.0..crate::discovery::SECURITY_CACHE_TTL_SECONDS * 0.5)
                            .contains(&(now_sec - existing.checked_at_epoch)) =>
                {
                    tokens_to_verify.push(cand.token_address.clone());
                }
                Some(existing)
                    if existing.is_safe
                        && (crate::discovery::SECURITY_CACHE_TTL_SECONDS * 0.5..50.0)
                            .contains(&(now_sec - existing.checked_at_epoch)) =>
                {
                    if early_renewal_budget > 0 {
                        early_renewal_budget -= 1;
                        tokens_to_verify.push(cand.token_address.clone());
                    } else {
                        retained_fresh_verdicts.insert(cand.token_address.clone(), existing);
                    }
                }
                Some(existing)
                    if !existing.is_safe
                        && !existing.is_transient_failure()
                        && (0.0..600.0).contains(&(now_sec - existing.checked_at_epoch)) =>
                {
                    // Negative-cache hard RugCheck/authority denials for 10m on non-held pools
                    // so ~35-40 unsafe tokens do not burn RugCheck rate limits every 60s.
                }
                Some(existing)
                    if existing.is_transient_failure()
                        && (0.0..30.0).contains(&(now_sec - existing.checked_at_epoch)) =>
                {
                    retained_fresh_verdicts.insert(cand.token_address.clone(), existing);
                }
                Some(_) => {
                    tokens_to_verify.push(cand.token_address.clone());
                }
                None if uncached_budget > 0 => {
                    uncached_budget -= 1;
                    tokens_to_verify.push(cand.token_address.clone());
                }
                None => {}
            }
        }

        let mut verdicts = retained_fresh_verdicts;
        verdicts.reserve(tokens_to_verify.len());
        for chunk in tokens_to_verify.chunks(3) {
            std::thread::scope(|s| {
                let handles: Vec<_> = chunk
                    .iter()
                    .map(|tok| {
                        let is_open = open_set.contains(tok);
                        let target_pool = open_pools
                            .get(tok)
                            .or_else(|| candidate_pools.get(tok))
                            .map(String::as_str);
                        s.spawn(move || {
                            let v = if is_open {
                                self.security_shield
                                    .reverify_solana_pool_token(tok, target_pool)
                            } else {
                                self.security_shield
                                    .verify_solana_pool_token(tok, target_pool)
                            };
                            // Publish as soon as this check completes. An open
                            // position's hazard must not wait for unrelated RPCs.
                            if self.engine.update_security_check(tok.clone(), v.clone()) {
                                self.engine.sync_portfolio_on_tick(now_epoch_seconds());
                            }
                            (tok.clone(), v)
                        })
                    })
                    .collect();
                for h in handles {
                    if let Ok((tok, verdict)) = h.join() {
                        verdicts.insert(tok, verdict);
                    }
                }
            });
        }

        // Retain safe pools AND pools with transient RugCheck unavailability (excluding any
        // observed contract/RugCheck danger) so oracle 15m coil buffers and dashboard telemetry
        // stay 100% hot across provider outages; `engine.rs` independently requires `is_safe`
        // before authorizing any entry.
        let tracked_pools: Vec<DiscoveredTokenCandidate> = pools
            .into_iter()
            .filter(|c| {
                verdicts
                    .get(&c.token_address)
                    .is_some_and(|v| v.is_safe || v.is_transient_failure())
            })
            .collect();
        self.engine
            .update_discovery_and_security_checks(tracked_pools, verdicts);
        self.engine.sync_portfolio_on_tick(now_epoch_seconds());
        // Metadata hydration belongs to this bounded discovery cycle. The
        // candidate worker independently prices cached markets throughout slow
        // or unsupported lookups; discovery does not duplicate reserve RPCs.
        self.oracle
            .hydrate_missing_pool_metadata(&self.oracle_items(false));
        let should_save_ring = self
            .last_quote_ring_save
            .lock()
            .ok()
            .is_some_and(|mut guard| {
                let due = guard.is_none_or(|t| t.elapsed() >= Duration::from_secs(60));
                if due {
                    *guard = Some(Instant::now());
                }
                due
            });
        if should_save_ring {
            self.oracle
                .save_quote_ring_12h_to_path(&self.quote_ring_path, now_epoch_seconds());
        }
    }

    pub fn start_background_threads(self: &Arc<Self>) -> Vec<std::thread::JoinHandle<()>> {
        let mut handles = Vec::with_capacity(6);
        if self.engine.hl_live.is_live_active() && !self.engine.solana_cpmm_entries_enabled() {
            handles.push(self.start_live_ticks());
        }

        // RPC never runs on a stream reader: a slow request must not queue newer
        // account frames behind it. Open positions get a dedicated fallback worker.
        if self.engine.solana_cpmm_entries_enabled() {
            for (open_only, interval_ms, name) in [
                (true, 400, "q5-open-quote-refresh"),
                (false, 1500, "q5-candidate-quote-refresh"),
            ] {
                let streamer = Arc::clone(self);
                handles.push(
                    std::thread::Builder::new()
                        .name(name.into())
                        .spawn(move || {
                            while !streamer.stop_flag.load(Ordering::Relaxed) {
                                let cycle_started = Instant::now();
                                streamer.refresh_oracle_and_sync(open_only);
                                let delay = quote_refresh_delay(
                                    open_only,
                                    Duration::from_millis(interval_ms),
                                    cycle_started.elapsed(),
                                );
                                let sleep_started = Instant::now();
                                while !streamer.stop_flag.load(Ordering::Relaxed) {
                                    let remaining = delay.saturating_sub(sleep_started.elapsed());
                                    if remaining.is_zero() {
                                        break;
                                    }
                                    // Keep the existing 100ms stop-check granularity,
                                    // including a shorter final partial interval.
                                    std::thread::sleep(remaining.min(Duration::from_millis(100)));
                                }
                            }
                        })
                        .expect("spawn quote refresh"),
                );
            }
        }

        // 1. Hyperliquid Multi-Perp 20-Level l2Book WebSocket thread
        let s_hl = Arc::clone(self);
        handles.push(
            std::thread::Builder::new()
                .name("q5-hl-l2-ws".to_string())
                .spawn(move || s_hl.run_hyperliquid_ws_loop())
                .expect("spawn q5-hl-l2-ws"),
        );

        if crate::hl_network::is_perp_socket(&self.hl_ws_url) {
            let s_hl_ctx = Arc::clone(self);
            handles.push(
                std::thread::Builder::new()
                    .name("q5-hl-ctx-candles".to_string())
                    .spawn(move || s_hl_ctx.run_hyperliquid_ctx_and_candles_loop())
                    .expect("spawn q5-hl-ctx-candles"),
            );
        }

        if !self.engine.solana_cpmm_entries_enabled() {
            return handles;
        }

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

        if !self.yellowstone_grpc_token.is_empty() {
            let streamer = Arc::clone(self);
            handles.push(
                std::thread::Builder::new()
                    .name("q5-yellowstone-grpc".into())
                    .spawn(move || streamer.run_yellowstone_grpc_loop())
                    .expect("spawn q5-yellowstone-grpc"),
            );
        }
        handles
    }

    fn subscription_markets(&self) -> Vec<&'static str> {
        if !crate::hl_network::is_perp_socket(&self.hl_ws_url) {
            return vec!["SOL"];
        }
        // A testnet listing can be much smaller than CS18. Subscribing to
        // one absent symbol can break the stream for every following coin.
        self.engine.hl_perp.feed_markets().unwrap_or_else(|| {
            if crate::hl_network::configured().mainnet {
                // Keep exit quotes flowing during an initial REST outage.
                crate::hl_perp::HL_PERP_UNIVERSE.to_vec()
            } else {
                Vec::new()
            }
        })
    }

    fn subscribe_hl<S: Read + Write>(
        ws: &mut WebSocket<S>,
        socket: &str,
        markets: &[&str],
        stop: &AtomicBool,
    ) -> bool {
        if !crate::hl_network::is_perp_socket(socket) {
            let sub = json!({"method":"subscribe","subscription":{"type":"l2Book","coin":"SOL","fast":true}});
            return ws.send(Message::Text(sub.to_string())).is_ok();
        }
        // Preserve the low-latency SOL sensor's first subscription.
        let ordered = markets
            .iter()
            .filter(|&&c| c == "SOL")
            .chain(markets.iter().filter(|&&c| c != "SOL"));
        for (index, &coin) in ordered.enumerate() {
            if stop.load(Ordering::Relaxed) {
                break;
            }
            if index != 0 {
                std::thread::sleep(Duration::from_millis(5));
            }
            // The default depth stream can be tens of seconds apart even as
            // BBOs arrive. Replacing L1 alone cannot restore consumed levels.
            for subscription in [
                json!({"type":"l2Book", "coin":coin}),
                json!({"type":"l2Book", "coin":coin, "fast":true}),
                json!({"type":"bbo", "coin":coin}),
            ] {
                let sub = json!({"method":"subscribe", "subscription":subscription});
                if ws.send(Message::Text(sub.to_string())).is_err() {
                    return false;
                }
            }
        }
        true
    }

    fn run_hyperliquid_ws_loop(&self) {
        while !self.stop_flag.load(Ordering::Relaxed) {
            let markets = self.subscription_markets();
            if markets.is_empty() {
                std::thread::sleep(Duration::from_millis(250));
                continue;
            }
            if let Ok((mut ws, _)) = connect(self.hl_ws_url.as_str()) {
                Self::set_tcp_nodelay(&mut ws);
                if !Self::subscribe_hl(&mut ws, &self.hl_ws_url, &markets, &self.stop_flag) {
                    std::thread::sleep(Duration::from_millis(1500));
                    continue;
                }
                let mut last_listing_check = Instant::now();
                let mut last_hl_ping = Instant::now();
                while !self.stop_flag.load(Ordering::Relaxed) {
                    if last_listing_check.elapsed() >= Duration::from_secs(5) {
                        if self.subscription_markets() != markets {
                            let _ = ws.close(None);
                            break;
                        }
                        last_listing_check = Instant::now();
                    }
                    if last_hl_ping.elapsed() >= Duration::from_secs(25) {
                        last_hl_ping = Instant::now();
                        if ws
                            .send(Message::Text(r#"{"method":"ping"}"#.to_string()))
                            .is_err()
                        {
                            break;
                        }
                    }
                    match ws.read() {
                        Ok(Message::Text(txt)) => {
                            self.handle_hyperliquid_l2_msg(&txt, now_epoch_seconds());
                        }
                        Ok(Message::Ping(payload)) => {
                            let _ = ws.send(Message::Pong(payload));
                        }
                        Err(tungstenite::Error::Io(ref e))
                            if matches!(
                                e.kind(),
                                std::io::ErrorKind::WouldBlock | std::io::ErrorKind::TimedOut
                            ) =>
                        {
                            last_hl_ping = Instant::now();
                            if ws
                                .send(Message::Text(r#"{"method":"ping"}"#.to_string()))
                                .is_err()
                            {
                                break;
                            }
                        }
                        Ok(Message::Close(_)) | Err(_) => break,
                        _ => {}
                    }
                }
            }
            std::thread::sleep(Duration::from_millis(1500));
        }
    }

    fn run_hyperliquid_ctx_and_candles_loop(&self) {
        let agent = ureq::AgentBuilder::new()
            .max_idle_connections_per_host(HL_CANDLE_WORKERS)
            .timeout_connect(Duration::from_secs(5))
            .timeout_read(Duration::from_secs(10))
            .timeout_write(Duration::from_secs(5))
            .build();

        // Require a complete venue listing before requesting historical
        // candles or marking warmup complete. Open exits remain independent.
        let init_now = loop {
            if self.stop_flag.load(Ordering::Relaxed) {
                return;
            }
            let now = now_epoch_seconds();
            if let Some(ctxs) = crate::hl_perp::fetch_hl_meta_and_ctxs(&agent, now) {
                self.engine.hl_perp.replace_venue_contexts(ctxs);
                break now;
            }
            std::thread::sleep(Duration::from_secs(5));
        };
        let mut universe = self.engine.hl_perp.feed_markets().unwrap_or_default();
        let init_sec = init_now.floor() as i64;
        let end_ms = (init_now * 1_000.0) as u64;
        let start_5m_ms = end_ms.saturating_sub(380 * 300 * 1_000);
        let start_15m_ms = end_ms.saturating_sub(1_490 * 900 * 1_000);
        // Fetch 76h of settled `:00:00Z` `fundingHistory` so `JPA70` (`70h`, `t_cut = tc - 1 - m*3600`)
        // is immediately causal across all `m = 0..68` blocks, while filtering to the trailing 72h
        // slice for `Signal 2B`'s `premium_ring_72h` startup seeding so `premium_zscore` stays bit-identical.
        let start_fund_76h_ms = end_ms.saturating_sub(76 * 3_600 * 1_000);
        let min_fund_72h_sec = init_sec - 72 * 3_600;
        for &coin in &universe {
            if self.stop_flag.load(Ordering::Relaxed) {
                return;
            }
            if let Some((prem_hist, rate_hist)) =
                crate::hl_perp::fetch_hl_funding_history_both(&agent, coin, start_fund_76h_ms)
            {
                self.engine
                    .hl_perp
                    .upsert_settled_funding_history(coin, &prem_hist);
                self.engine
                    .hl_perp
                    .upsert_settled_funding_rate_history(coin, &rate_hist);
                let prem_72h: Vec<(i64, f64)> = prem_hist
                    .into_iter()
                    .filter(|&(sec, _)| sec >= min_fund_72h_sec)
                    .collect();
                self.engine.hl_perp.seed_premium_history(coin, &prem_72h);
            }
            std::thread::sleep(Duration::from_millis(180));
            if let Some(b5) =
                crate::hl_perp::fetch_hl_candles(&agent, coin, "5m", start_5m_ms, end_ms)
            {
                let closed: Vec<_> = b5
                    .into_iter()
                    .filter(|b| b.open_sec + 300 <= init_sec)
                    .collect();
                self.engine.hl_perp.upsert_candles(coin, false, &closed);
            }
            std::thread::sleep(Duration::from_millis(180));
            if let Some(b15) =
                crate::hl_perp::fetch_hl_candles(&agent, coin, "15m", start_15m_ms, end_ms)
            {
                let closed: Vec<_> = b15
                    .into_iter()
                    .filter(|b| b.open_sec + 900 <= init_sec)
                    .collect();
                self.engine.hl_perp.upsert_candles(coin, true, &closed);
            }
            std::thread::sleep(Duration::from_millis(180));
        }
        let post_warmup = now_epoch_seconds();
        let post_sec = post_warmup.floor() as i64;
        // If warmup straddled a 5m or 15m close boundary, top up closed bars before seeding
        // watermarks so `prev_lead_signal_dir` reflects the latest closed bar accurately.
        if post_sec / 300 > init_sec / 300 {
            let top_end_ms = (post_warmup * 1_000.0) as u64;
            let top_5m_ms = top_end_ms.saturating_sub(4 * 300 * 1_000);
            let top_15m_ms = top_end_ms.saturating_sub(3 * 900 * 1_000);
            for &coin in &universe {
                if self.stop_flag.load(Ordering::Relaxed) {
                    return;
                }
                if let Some(b5) =
                    crate::hl_perp::fetch_hl_candles(&agent, coin, "5m", top_5m_ms, top_end_ms)
                {
                    let closed: Vec<_> = b5
                        .into_iter()
                        .filter(|b| b.open_sec + 300 <= post_sec)
                        .collect();
                    self.engine.hl_perp.upsert_candles(coin, false, &closed);
                }
                if post_sec / 900 > init_sec / 900 {
                    if let Some(b15) = crate::hl_perp::fetch_hl_candles(
                        &agent, coin, "15m", top_15m_ms, top_end_ms,
                    ) {
                        let closed: Vec<_> = b15
                            .into_iter()
                            .filter(|b| b.open_sec + 900 <= post_sec)
                            .collect();
                        self.engine.hl_perp.upsert_candles(coin, true, &closed);
                    }
                }
                std::thread::sleep(Duration::from_millis(60));
            }
        }
        let ready_now = now_epoch_seconds();
        self.engine.hl_perp.seed_startup_watermarks(ready_now);
        self.engine.hl_perp.set_warmup_ready(true);

        let mut last_ctx_fetch = Instant::now() - Duration::from_secs(20);
        let mut last_fund_attempt = Instant::now() - Duration::from_secs(60);
        let mut last_synced_fund_hour: i64 = (ready_now.floor() as i64) / 3_600;
        let mut last_synced_5m_slot: i64 = (ready_now.floor() as i64) / 300;
        let mut last_synced_15m_slot: i64 = (ready_now.floor() as i64) / 900;

        while !self.stop_flag.load(Ordering::Relaxed) {
            let now = now_epoch_seconds();
            let now_sec = now.floor() as i64;

            if last_ctx_fetch.elapsed() >= Duration::from_secs(10) {
                last_ctx_fetch = Instant::now();
                if let Some(ctxs) = crate::hl_perp::fetch_hl_meta_and_ctxs(&agent, now) {
                    self.engine.hl_perp.replace_venue_contexts(ctxs);
                    universe = self.engine.hl_perp.feed_markets().unwrap_or_default();
                }
            }

            // Refresh settled hourly `:00:00Z` `fundingHistory` into `settled_funding_72h` after each
            // UTC hour boundary (`sec_into_1h >= 6`, 20s retry until `>= 12` coins publish the new
            // `:00:00Z` row), AND automatically self-heal with a full `76h` backfill whenever any
            // listed market holds `< 72` settled hourly rows. Note `t_cut_0 = tc - 1` only consumes
            // `H:00:00Z` starting at `H:15:00Z`, giving ~14.9 minutes of causal margin.
            let cur_1h_slot = now_sec / 3_600;
            let sec_into_1h = now_sec.rem_euclid(3_600);
            let needs_76h_backfill = self.engine.hl_perp.needs_funding_backfill(&universe, 72);
            if ((cur_1h_slot > last_synced_fund_hour && sec_into_1h >= 6) || needs_76h_backfill)
                && last_fund_attempt.elapsed() >= Duration::from_secs(20)
            {
                last_fund_attempt = Instant::now();
                let fund_now = now_epoch_seconds();
                let fund_now_sec = fund_now.floor() as i64;
                let fund_end_ms = (fund_now * 1_000.0) as u64;
                let lookback_hours = if needs_76h_backfill { 76 } else { 6 };
                let fund_start_ms = fund_end_ms.saturating_sub(lookback_hours * 3_600 * 1_000);
                let target_hour_sec = cur_1h_slot * 3_600;
                let backfill_ring_min_sec = if needs_76h_backfill {
                    Some(fund_now_sec - 72 * 3_600)
                } else {
                    None
                };
                let fresh_hour_coins = self.sync_hl_settled_funding_parallel(
                    &agent,
                    &universe,
                    fund_start_ms,
                    target_hour_sec,
                    backfill_ring_min_sec,
                );
                if self.stop_flag.load(Ordering::Relaxed) {
                    return;
                }
                if cur_1h_slot > last_synced_fund_hour
                    && (fresh_hour_coins >= 12 || sec_into_1h >= 600)
                {
                    last_synced_fund_hour = cur_1h_slot;
                }
            }

            // Preserve the two-second close delay and 15m-before-5m ordering.
            let cur_15m_slot = now_sec / 900;
            let sec_into_15m = now_sec.rem_euclid(900);
            let mut synced_15m_this_pass = false;
            if cur_15m_slot > last_synced_15m_slot && sec_into_15m >= 2 {
                let sync_now = now_epoch_seconds();
                let sync_sec = sync_now.floor() as i64;
                let end_ms = (sync_now * 1_000.0) as u64;
                let start_ms = end_ms.saturating_sub(6 * 900 * 1_000);
                let ok_count = self
                    .sync_hl_candles_parallel(&agent, &universe, true, start_ms, end_ms, sync_sec);
                if self.stop_flag.load(Ordering::Relaxed) {
                    return;
                }
                if ok_count >= 2 {
                    last_synced_15m_slot = cur_15m_slot;
                    synced_15m_this_pass = true;
                }
            }

            let cur_5m_slot = now_sec / 300;
            let sec_into_5m = now_sec.rem_euclid(300);
            let mut synced_5m_this_pass = false;
            if cur_5m_slot > last_synced_5m_slot && sec_into_5m >= 2 {
                let sync_now = now_epoch_seconds();
                let sync_sec = sync_now.floor() as i64;
                let end_ms = (sync_now * 1_000.0) as u64;
                let start_ms = end_ms.saturating_sub(8 * 300 * 1_000);
                let ok_count = self
                    .sync_hl_candles_parallel(&agent, &universe, false, start_ms, end_ms, sync_sec);
                if self.stop_flag.load(Ordering::Relaxed) {
                    return;
                }
                if ok_count >= 2 {
                    last_synced_5m_slot = cur_5m_slot;
                    synced_5m_this_pass = true;
                }
            }

            if synced_5m_this_pass || synced_15m_this_pass {
                let eval_now = now_epoch_seconds();
                self.refresh_ws_telemetry(eval_now);
                self.engine.sync_portfolio_on_tick(eval_now);
            }

            let mut remaining = candle_poll_delay(now_epoch_seconds());
            while !remaining.is_zero() {
                if self.stop_flag.load(Ordering::Relaxed) {
                    return;
                }
                let sleep = remaining.min(Duration::from_millis(100));
                std::thread::sleep(sleep);
                remaining -= sleep;
            }
        }
    }

    fn sync_hl_candles_parallel(
        &self,
        agent: &ureq::Agent,
        universe: &[&'static str],
        is_15m: bool,
        start_ms: u64,
        end_ms: u64,
        cutoff_sec: i64,
    ) -> usize {
        let interval = if is_15m { "15m" } else { "5m" };
        let period_sec = if is_15m { 900_i64 } else { 300_i64 };
        let min_warm_len = if is_15m { 700_usize } else { 300_usize };
        let full_backfill_start_ms = if is_15m {
            end_ms.saturating_sub(1_490 * 900 * 1_000)
        } else {
            end_ms.saturating_sub(380 * 300 * 1_000)
        };
        let underwarmed: std::collections::HashSet<&'static str> = {
            let store_lock = if is_15m {
                &self.engine.hl_perp.bars_15m
            } else {
                &self.engine.hl_perp.bars_5m
            };
            store_lock
                .read()
                .ok()
                .map(|m| {
                    universe
                        .iter()
                        .copied()
                        .filter(|&c| m.get(c).map_or(0, |dq| dq.len()) < min_warm_len)
                        .collect()
                })
                .unwrap_or_default()
        };
        let underwarmed_ref = &underwarmed;
        let chunk_sz = universe.len().div_ceil(HL_CANDLE_WORKERS).max(1);
        std::thread::scope(|s| {
            let mut handles = Vec::with_capacity(HL_CANDLE_WORKERS);
            for chunk in universe.chunks(chunk_sz) {
                handles.push(s.spawn(move || {
                    let mut fetched = Vec::with_capacity(chunk.len());
                    for &coin in chunk {
                        if self.stop_flag.load(Ordering::Relaxed) {
                            break;
                        }
                        let coin_start_ms = if underwarmed_ref.contains(coin) {
                            full_backfill_start_ms
                        } else {
                            start_ms
                        };
                        if let Some(bars) = crate::hl_perp::fetch_hl_candles(
                            agent,
                            coin,
                            interval,
                            coin_start_ms,
                            end_ms,
                        ) {
                            let closed: Vec<_> = bars
                                .into_iter()
                                .filter(|b| b.open_sec + period_sec <= cutoff_sec)
                                .collect();
                            fetched.push((coin, closed));
                        }
                    }
                    fetched
                }));
            }
            let mut all_rows: Vec<(&str, Vec<crate::hl_perp::HlCandleBar>)> =
                Vec::with_capacity(universe.len());
            for h in handles {
                if let Ok(rows) = h.join() {
                    all_rows.extend(rows);
                }
            }
            // An empty or lagging REST reply must not advance the sync clock.
            let ok_count = all_rows
                .iter()
                .filter(|(_, bars)| {
                    bars.last().is_some_and(|bar| {
                        bar.open_sec + period_sec == cutoff_sec.div_euclid(period_sec) * period_sec
                    })
                })
                .count();
            let batch_refs: Vec<(&str, &[crate::hl_perp::HlCandleBar])> = all_rows
                .iter()
                .map(|(coin, bars)| (*coin, bars.as_slice()))
                .collect();
            self.engine
                .hl_perp
                .upsert_candles_batch(is_15m, &batch_refs);
            if self.engine.hl_live.is_live_active() && ok_count >= 2 {
                let close = cutoff_sec.div_euclid(period_sec) * period_sec;
                let lag_ms = (now_epoch_seconds() - close as f64) * 1_000.0;
                eprintln!(
                    "[HlCandles] {interval} close={close} current={ok_count}/{} lag_ms={lag_ms:.0}",
                    universe.len()
                );
            }
            ok_count
        })
    }

    fn sync_hl_settled_funding_parallel(
        &self,
        agent: &ureq::Agent,
        universe: &[&'static str],
        start_ms: u64,
        target_hour_sec: i64,
        backfill_ring_min_sec: Option<i64>,
    ) -> usize {
        let chunk_sz = universe.len().div_ceil(3).max(1);
        std::thread::scope(|s| {
            let mut handles = Vec::with_capacity(3);
            for chunk in universe.chunks(chunk_sz) {
                handles.push(s.spawn(move || {
                    let mut fetched = Vec::with_capacity(chunk.len());
                    for (idx, &coin) in chunk.iter().enumerate() {
                        if self.stop_flag.load(Ordering::Relaxed) {
                            break;
                        }
                        if idx > 0 {
                            std::thread::sleep(Duration::from_millis(120));
                        }
                        if let Some((prem_rows, rate_rows)) =
                            crate::hl_perp::fetch_hl_funding_history_both(agent, coin, start_ms)
                        {
                            fetched.push((coin, prem_rows, rate_rows));
                        }
                    }
                    fetched
                }));
            }
            let mut fresh_hour_coins = 0_usize;
            for h in handles {
                if let Ok(rows_per_coin) = h.join() {
                    for (coin, rows, rate_rows) in rows_per_coin {
                        if rows.iter().any(|&(t, _)| t >= target_hour_sec - 60) {
                            fresh_hour_coins += 1;
                        }
                        self.engine
                            .hl_perp
                            .upsert_settled_funding_history(coin, &rows);
                        self.engine
                            .hl_perp
                            .upsert_settled_funding_rate_history(coin, &rate_rows);
                        if let Some(min_sec) = backfill_ring_min_sec {
                            let prem_72h: Vec<(i64, f64)> = rows
                                .into_iter()
                                .filter(|&(sec, _)| sec >= min_sec)
                                .collect();
                            self.engine
                                .hl_perp
                                .backfill_premium_ring_if_sparse(coin, &prem_72h);
                        }
                    }
                }
            }
            fresh_hour_coins
        })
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

// Both clocks close on a 5m boundary. Shorten only the last polling
// interval before the existing two-second exchange publication allowance.
fn candle_poll_delay(now: f64) -> Duration {
    let elapsed = now.rem_euclid(300.0);
    if (1.0..2.0).contains(&elapsed) {
        Duration::from_secs_f64(2.0 - elapsed)
    } else {
        Duration::from_secs(1)
    }
}

/// Candidate work fits inside its start-to-start period. An overrun starts a
/// new full quiet period after completion instead of attempting catch-up RPCs.
/// Held-position refresh retains its existing completion-to-start delay.
fn quote_refresh_delay(open_only: bool, period: Duration, elapsed: Duration) -> Duration {
    if open_only || elapsed > period {
        period
    } else {
        period - elapsed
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
    fn candle_poll_wakes_at_the_existing_two_second_gate_on_both_clocks() {
        for close in [300., 900., 3600., 86_400., 1_798_903_800.] {
            for (offset, ms) in [
                (-0.25, 1000),
                (0., 1000),
                (1., 1000),
                (1.125, 875),
                (1.875, 125),
                (2., 1000),
                (3., 1000),
            ] {
                assert_eq!(candle_poll_delay(close + offset), Duration::from_millis(ms));
            }
        }
    }

    #[test]
    fn live_book_and_sensor_keep_advancing_while_the_ledger_is_locked() {
        use crate::hl_exchange::simulation::Venue;
        let dir = std::env::temp_dir().join(format!("hl-reader-{}", std::process::id()));
        std::fs::create_dir_all(&dir).unwrap();
        let (venue, exec) = Venue::start(vec![]);
        let mut engine =
            HftExecutionEngine::new_with_mirror(dir.join("ledger"), dir.join("mirror"));
        engine.set_solana_cpmm_entries_enabled(false);
        engine.hl_live = Arc::new(exec);
        let engine = Arc::new(engine);
        let stream = Arc::new(MultiChainPushStreamer::new(Arc::clone(&engine)));
        let worker = stream.start_live_ticks();
        let writer = engine.state.write().unwrap();
        let (tx, rx) = sync_channel(1);
        let reader = Arc::clone(&stream);
        let feeder = std::thread::spawn(move || {
            for (t, mid) in [(100_000, 100.), (103_000, 101.)] {
                let frame = json!({"channel":"l2Book","data":{
                    "coin":"SOL","time":t,
                    "levels":[
                        (1..=5).map(|i|json!({"px":mid-0.01*f64::from(i),"sz":"10"})).collect::<Vec<_>>(),
                        (1..=5).map(|i|json!({"px":mid+0.01*f64::from(i),"sz":"10"})).collect::<Vec<_>>()
                    ]
                }});
                assert!(reader.handle_hyperliquid_l2_msg(&frame.to_string(), f64::from(t) / 1000.));
            }
            let bbo = json!({"channel":"bbo","data":{"coin":"SOL","time":103_100,
                "bbo":[{"px":"101.00","sz":"10"},{"px":"101.02","sz":"10"}]}});
            tx.send(reader.handle_hyperliquid_l2_msg(&bbo.to_string(), 103.1))
                .unwrap();
        });
        let updated = rx.recv_timeout(Duration::from_secs(2));
        stream.stop_flag.store(true, Ordering::Relaxed);
        drop(writer);
        feeder.join().unwrap();
        worker.join().unwrap();
        assert!(updated.unwrap());
        assert_eq!(
            engine.hl_perp.books.read().unwrap()["SOL"].updated_at_epoch,
            103.1
        );
        engine.sync_portfolio_on_tick(103.2);
        let state = engine.state.read().unwrap();
        assert_eq!(state.cross_chain_sensor.updated_at_epoch, 103.1);
        assert_eq!(state.cross_chain_sensor.sol_perp_3s_impulse_pct, 1.01);
        assert!(state.trade_log.is_empty());
        assert!(venue.requests().is_empty());
        std::fs::remove_dir_all(dir).unwrap();
    }

    #[test]
    fn subscriptions_send_only_listed_book_pairs_with_sol_first_when_available() {
        use std::io::Cursor;
        use tungstenite::protocol::Role;

        // Decode the actual client frames without a network connection.
        let subscriptions = |socket: &str, markets: &[&str]| {
            let mut bytes = Cursor::new(Vec::new());
            let mut client = WebSocket::from_raw_socket(&mut bytes, Role::Client, None);
            assert!(MultiChainPushStreamer::subscribe_hl(
                &mut client,
                socket,
                markets,
                &AtomicBool::new(false),
            ));
            client.close(None).unwrap();
            bytes.set_position(0);
            let mut server = WebSocket::from_raw_socket(bytes, Role::Server, None);
            let mut result = Vec::new();
            loop {
                let message = server.read().unwrap();
                if message.is_close() {
                    return result;
                }
                let body: Value = serde_json::from_str(message.to_text().unwrap()).unwrap();
                assert_eq!(body["method"], "subscribe");
                result.push(body["subscription"].clone());
            }
        };
        for (socket, markets, ordered) in [
            (
                "wss://api.hyperliquid-testnet.xyz/ws",
                &["BTC", "SOL", "DOGE", "kPEPE"][..],
                &["SOL", "BTC", "DOGE", "kPEPE"][..],
            ),
            (
                "wss://api.hyperliquid.xyz/ws",
                &["ETH", "DOGE"][..],
                &["ETH", "DOGE"][..],
            ),
        ] {
            let mut expected = Vec::new();
            for coin in ordered {
                expected.push(json!({"type":"l2Book", "coin":coin}));
                expected.push(json!({"type":"l2Book", "coin":coin, "fast":true}));
                expected.push(json!({"type":"bbo", "coin":coin}));
            }
            assert_eq!(subscriptions(socket, markets), expected);
        }
        assert_eq!(
            subscriptions("ws://localhost/ws", &["SOL"]),
            [json!({"type":"l2Book","coin":"SOL","fast":true})]
        );
    }

    #[test]
    fn quote_refresh_delay_respects_boundaries_and_preserves_held_interval() {
        let period = Duration::from_millis(1500);
        for (elapsed, expected) in [
            (Duration::ZERO, period),
            (Duration::from_millis(80), Duration::from_millis(1420)),
            (period - Duration::from_nanos(1), Duration::from_nanos(1)),
            (period, Duration::ZERO),
            (period + Duration::from_nanos(1), period),
            (Duration::from_secs(8), period),
        ] {
            assert_eq!(quote_refresh_delay(false, period, elapsed), expected);
            assert!(elapsed + expected >= period);
        }
        let held_period = Duration::from_millis(400);
        for elapsed in [
            Duration::ZERO,
            Duration::from_millis(80),
            held_period,
            Duration::from_secs(8),
        ] {
            assert_eq!(quote_refresh_delay(true, held_period, elapsed), held_period);
        }
    }

    #[test]
    fn candidate_refresh_cadence_has_no_catch_up_after_slow_cycles() {
        let period = Duration::from_millis(1500);
        let mut starts = vec![Duration::ZERO];
        for elapsed in [80, 80, 1500, 1501, 80, 8000, 80] {
            let elapsed = Duration::from_millis(elapsed);
            starts.push(
                *starts.last().unwrap() + elapsed + quote_refresh_delay(false, period, elapsed),
            );
        }
        assert_eq!(
            starts,
            [0, 1500, 3000, 4500, 7501, 9001, 18501, 20001].map(Duration::from_millis)
        );
        assert!(starts.windows(2).all(|pair| pair[1] - pair[0] >= period));

        // Seven regular 80ms fetches retain a real 10.5s observation separation;
        // transport work does not silently stretch it to 11.06s.
        let elapsed = Duration::from_millis(80);
        assert_eq!(
            (elapsed + quote_refresh_delay(false, period, elapsed)) * 7,
            Duration::from_millis(10500)
        );
    }

    fn account_payload(key: &[u8], owner: &[u8], raw: &[u8], slot: u64) -> Vec<u8> {
        let mut info = Vec::new();
        proto_bytes(&mut info, 1, key);
        proto_bytes(&mut info, 3, owner);
        proto_bytes(&mut info, 6, raw);
        let mut account = Vec::new();
        proto_bytes(&mut account, 1, &info);
        account.push(0x10);
        proto_varint(&mut account, slot);
        let mut payload = Vec::new();
        proto_bytes(&mut payload, 2, &account);
        payload
    }

    fn versioned_account_payload(
        key: &[u8],
        owner: &[u8],
        raw: &[u8],
        slot: u64,
        epoch: u64,
    ) -> Vec<u8> {
        let mut info = Vec::new();
        proto_bytes(&mut info, 1, key);
        proto_bytes(&mut info, 3, owner);
        proto_bytes(&mut info, 6, raw);
        proto_varint(&mut info, 7 << 3);
        proto_varint(&mut info, 1);
        proto_bytes(&mut info, 8, &[7; 64]);
        let mut account = Vec::new();
        proto_bytes(&mut account, 1, &info);
        proto_varint(&mut account, 2 << 3);
        proto_varint(&mut account, slot);
        let mut payload = Vec::new();
        proto_bytes(&mut payload, 2, &account);
        let mut timestamp = vec![8];
        proto_varint(&mut timestamp, epoch);
        proto_bytes(&mut payload, 11, &timestamp);
        payload
    }

    #[test]
    fn yellowstone_request_matches_wire_schema() {
        let key = "a".repeat(32);
        let frame = encode_yellowstone_subscribe_request(&[key.clone(), "b".repeat(32)]);
        let mut vault_filter = vec![0x12, 32];
        vault_filter.extend_from_slice(key.as_bytes());
        vault_filter.extend_from_slice(&[0x12, 32]);
        vault_filter.extend_from_slice("b".repeat(32).as_bytes());
        vault_filter.extend_from_slice(&[0x28, 1]);
        let mut vault_entry = Vec::new();
        proto_bytes(&mut vault_entry, 1, b"vaults");
        proto_bytes(&mut vault_entry, 2, &vault_filter);

        let mut dex_filter = Vec::new();
        for owner in [
            "pAMMBay6oceH9fJKBRHGP5D4bD4sWpmSwMn52FMfXEA",
            "CPMMoo8L3F4NbTegBCKVNunggL7H1ZpdTHKxQB5qKP1C",
        ] {
            dex_filter.extend_from_slice(&[0x1a, owner.len() as u8]);
            dex_filter.extend_from_slice(owner.as_bytes());
        }
        dex_filter.extend_from_slice(&[0x28, 1]);
        let mut dex_entry = Vec::new();
        proto_bytes(&mut dex_entry, 1, b"dex");
        proto_bytes(&mut dex_entry, 2, &dex_filter);

        let mut expected = Vec::new();
        proto_bytes(&mut expected, 1, &vault_entry);
        proto_bytes(&mut expected, 1, &dex_entry);
        expected.extend_from_slice(&[0x12, 7, 0x0a, 1, b's', 0x12, 2, 0x08, 1, 0x30, 0]);
        assert_eq!(frame[0], 0);
        assert_eq!(
            u32::from_be_bytes(frame[1..5].try_into().unwrap()) as usize,
            expected.len()
        );
        assert_eq!(&frame[5..], expected);
        assert!(!encode_yellowstone_subscribe_request(&[]).is_empty());
    }

    #[test]
    fn yellowstone_decodes_accounts_slots_and_unknown_fields() {
        let raw = [0, 255, 128, 1];
        let mut payload = account_payload(&[42; 32], &[43; 32], &raw, u64::MAX);
        // Unknown fixed64, fixed32, varint and length-delimited fields.
        payload.extend_from_slice(&[
            0x79, 0, 0, 0, 0, 0, 0, 0, 0, 0x7d, 0, 0, 0, 0, 0x78, 1, 0x7a, 2, 0, 255,
        ]);
        assert_eq!(
            decode_yellowstone_frame(&payload),
            Some(YellowstoneUpdate::Account {
                pubkey: crate::oracle::b58encode(&[42; 32]),
                owner: crate::oracle::b58encode(&[43; 32]),
                data: raw.to_vec(),
                slot: u64::MAX,
                write_version: 0,
                txn_signature: None,
                created_at_epoch: None,
            })
        );
        assert_eq!(
            decode_yellowstone_frame(&[0x1a, 3, 0x08, 0xac, 2]),
            Some(YellowstoneUpdate::Slot { slot: 300 })
        );
        assert_eq!(
            decode_yellowstone_frame(&[0x1a, 0]),
            Some(YellowstoneUpdate::Slot { slot: 0 })
        );
        assert_eq!(
            decode_yellowstone_frame(&account_payload(&[1; 32], &[2; 32], &[], 0)),
            Some(YellowstoneUpdate::Account {
                pubkey: crate::oracle::b58encode(&[1; 32]),
                owner: crate::oracle::b58encode(&[2; 32]),
                data: vec![],
                slot: 0,
                write_version: 0,
                txn_signature: None,
                created_at_epoch: None,
            })
        );
    }

    #[test]
    fn yellowstone_preserves_transaction_identity_and_source_timestamp() {
        let frame = versioned_account_payload(&[1; 32], &[2; 32], &[3; 8], 456, 1000);
        match decode_yellowstone_frame(&frame).unwrap() {
            YellowstoneUpdate::Account {
                write_version,
                txn_signature,
                created_at_epoch,
                ..
            } => {
                assert_eq!(write_version, 1);
                assert_eq!(txn_signature, Some(vec![7; 64]));
                assert_eq!(created_at_epoch, Some(1000.0));
            }
            _ => panic!("expected account update"),
        }
    }

    #[test]
    fn yellowstone_rejects_invalid_wire_data() {
        for payload in [
            vec![],
            vec![0],
            vec![0x1a, 5, 0x08, 1],
            vec![0x1a, 1, 0x08],
            vec![0x0f],
            vec![
                0x78, 0xff, 0xff, 0xff, 0xff, 0xff, 0xff, 0xff, 0xff, 0xff, 2,
            ],
            account_payload(&[1; 31], &[2; 32], &[], 100),
            account_payload(&[1; 32], &[2; 33], &[], 100),
        ] {
            assert_eq!(decode_yellowstone_frame(&payload), None);
        }
        let payload = account_payload(&[1; 32], &[2; 32], &[255; 165], 300);
        for len in 0..payload.len() {
            assert_eq!(decode_yellowstone_frame(&payload[..len]), None);
        }
    }

    #[test]
    fn yellowstone_binary_vault_push_updates_live_tape() {
        let dir = std::env::temp_dir().join(format!("q5_grpc_push_{}", std::process::id()));
        std::fs::create_dir_all(&dir).unwrap();
        let engine = Arc::new(HftExecutionEngine::new_with_mirror(
            dir.join("state.json"),
            dir.join("mirror.json"),
        ));
        let mut streamer = MultiChainPushStreamer::new(Arc::clone(&engine));
        streamer.oracle = Arc::new(SolanaOnChainOracle::new(Some("http://127.0.0.1:9".into())));
        streamer.yellowstone_grpc_token = "test-token".into();
        let (cand, frames) = crate::oracle::tests::binary_push_fixture(&streamer.oracle);
        let owner = crate::oracle::tests::token_program_bytes();
        engine.candidates.write().unwrap().push(cand.clone());
        streamer
            .engine
            .update_cross_chain_sensor(0.0, 0.0, 200.0, 1000.0);
        streamer.oracle.last_rtt_ms.store(431, Ordering::Relaxed);
        // Queued/replayed frames must not acquire a new receipt timestamp.
        for (key, raw) in &frames {
            for epoch in [990, 1001] {
                assert!(streamer.handle_yellowstone_grpc_frame(
                    &versioned_account_payload(key, &owner, raw, 100, epoch),
                    1000.0,
                ));
            }
            assert!(streamer
                .handle_yellowstone_grpc_frame(&account_payload(key, &owner, raw, 100), 1000.0,));
        }
        assert!(engine.live_tape.read().unwrap().is_empty());
        streamer.solana_slot_events.store(0, Ordering::Relaxed);
        let (pool_key, pool_raw) =
            crate::oracle::tests::binary_pool_update_fixture(&streamer.oracle, &cand);
        assert!(streamer.handle_yellowstone_grpc_frame(
            &versioned_account_payload(
                &pool_key,
                &crate::oracle::tests::pumpswap_program_bytes(),
                &pool_raw,
                100,
                1000
            ),
            1000.0,
        ));
        for (index, (key, raw)) in frames.iter().enumerate() {
            assert!(streamer.handle_yellowstone_grpc_frame(
                &versioned_account_payload(key, &owner, raw, 100, 1000),
                1000.0
            ));
            assert_eq!(
                engine
                    .live_tape
                    .read()
                    .unwrap()
                    .contains_key(&cand.token_address),
                index == 1
            );
        }
        let observation = engine.live_tape.read().unwrap()[&cand.token_address].clone();
        assert_eq!(observation.slot, 100);
        assert!((observation.price_usd - 0.2).abs() < 1e-9);
        assert_eq!(streamer.latest_solana_slot.load(Ordering::Relaxed), 100);
        assert_eq!(streamer.last_cabal_slot.load(Ordering::Relaxed), 100);
        assert_eq!(streamer.solana_slot_events.load(Ordering::Relaxed), 3);
        assert_eq!(streamer.oracle.last_rtt_ms.load(Ordering::Relaxed), 431);
        // Older binary updates cannot replace the complete snapshot.
        assert!(streamer.handle_yellowstone_grpc_frame(
            &account_payload(&frames[0].0, &owner, &frames[0].1, 99),
            1001.0
        ));
        assert_eq!(
            engine.live_tape.read().unwrap()[&cand.token_address].updated_at_epoch,
            1000.0
        );
        assert!(!streamer.handle_yellowstone_grpc_frame(&[0xff], 1001.0));
        let refresh = Instant::now();
        *streamer.last_open_refresh.lock().unwrap() = Some(refresh);
        assert!(streamer.handle_yellowstone_grpc_frame(&[0x1a, 2, 0x08, 101], 1001.0));
        assert_eq!(*streamer.last_open_refresh.lock().unwrap(), Some(refresh));
        assert_eq!(streamer.latest_solana_slot.load(Ordering::Relaxed), 101);
        assert!(engine
            .state
            .read()
            .unwrap()
            .ws_stream_telemetry
            .endpoints
            .as_ref()
            .unwrap()
            .iter()
            .any(|endpoint| endpoint.ends_with("(Geyser)")));
        std::fs::remove_dir_all(dir).unwrap();
    }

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
        streamer
            .engine
            .update_cross_chain_sensor(0.0, 0.0, 200.0, 1000.0);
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
        assert!(!engine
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
    fn cross_provider_slot_watermarks_never_regress() {
        let dir = std::env::temp_dir().join(format!("stream-slot-order-{}", std::process::id()));
        std::fs::create_dir_all(&dir).unwrap();
        let engine = Arc::new(HftExecutionEngine::new_with_mirror(
            dir.join("state.json"),
            dir.join("mirror.json"),
        ));
        let streamer = MultiChainPushStreamer::new(engine);
        streamer.latest_solana_slot.store(200, Ordering::Relaxed);
        streamer.last_cabal_slot.store(200, Ordering::Relaxed);
        streamer
            .engine
            .update_cross_chain_sensor(0.0, 0.0, 180.0, 1000.0);
        *streamer.last_open_refresh.lock().unwrap() = Some(Instant::now());
        let slot = json!({"method":"slotNotification", "params":{"result":{"slot":100}}});
        let logs =
            json!({"method":"logsNotification", "params":{"result":{"context":{"slot":150}}}});
        assert!(streamer.handle_solana_ws_msg(&slot.to_string(), 1000.0));
        assert!(streamer.handle_solana_ws_msg(&logs.to_string(), 1000.0));
        let mut nested = Vec::new();
        proto_varint(&mut nested, 1 << 3);
        proto_varint(&mut nested, 175);
        let mut frame = Vec::new();
        proto_bytes(&mut frame, 3, &nested);
        assert!(streamer.handle_yellowstone_grpc_frame(&frame, 1000.0));
        let frame = account_payload(&[42; 32], &[43; 32], &[], 180);
        assert!(streamer.handle_yellowstone_grpc_frame(&frame, 1000.0));
        assert_eq!(streamer.latest_solana_slot.load(Ordering::Relaxed), 200);
        assert_eq!(streamer.last_cabal_slot.load(Ordering::Relaxed), 200);
        let _ = std::fs::remove_dir_all(dir);
    }

    #[test]
    fn raw_imbalance_is_not_softened_and_missing_impulse_horizon_stays_unknown() {
        let dir = std::env::temp_dir().join(format!("raw-obi-{}", std::process::id()));
        std::fs::create_dir_all(&dir).unwrap();
        let engine = Arc::new(HftExecutionEngine::new_with_mirror(
            dir.join("state.json"),
            dir.join("mirror.json"),
        ));
        let streamer = MultiChainPushStreamer::new(Arc::clone(&engine));
        let mut frame = json!({"channel":"l2Book", "data":{
            "coin":"SOL", "time":1000000,
            "levels":[[{"px":"100", "sz":"1"}], [{"px":"100.1", "sz":"19"}]]
        }});
        assert!(streamer.handle_hyperliquid_l2_msg(&frame.to_string(), 1000.0));
        {
            let state = engine.state.read().unwrap();
            assert!(state.cross_chain_sensor.sol_perp_l2_obi < -0.89);
            assert_eq!(state.cross_chain_sensor.impulse_window_seconds, None);
        }
        frame["data"]["time"] = json!(1003000);
        assert!(streamer.handle_hyperliquid_l2_msg(&frame.to_string(), 1003.0));
        {
            let state = engine.state.read().unwrap();
            assert_eq!(state.cross_chain_sensor.impulse_window_seconds, Some(3.0));
            assert_eq!(state.cross_chain_sensor.sol_perp_3s_impulse_pct, 0.0);
            assert!(state.cross_chain_sensor.sol_perp_l2_obi < -0.89);
        }
        // A fresh frame after a five-second outage is not a three-second return.
        frame["data"]["time"] = json!(1008000);
        assert!(streamer.handle_hyperliquid_l2_msg(&frame.to_string(), 1008.0));
        assert_eq!(
            engine
                .state
                .read()
                .unwrap()
                .cross_chain_sensor
                .impulse_window_seconds,
            None
        );
        let before = engine.state.read().unwrap().cross_chain_sensor.clone();
        frame["data"]["levels"][0]
            .as_array_mut()
            .unwrap()
            .push(json!({"px":"99", "sz":"bad"}));
        assert!(!streamer.handle_hyperliquid_l2_msg(&frame.to_string(), 1008.0));
        assert_eq!(engine.state.read().unwrap().cross_chain_sensor, before);
        let _ = std::fs::remove_dir_all(dir);
    }

    #[test]
    fn geyser_activity_does_not_invent_entry_features_and_indexed_data_can_admit() {
        let dir =
            std::env::temp_dir().join(format!("geyser-entry-features-{}", std::process::id()));
        std::fs::create_dir_all(&dir).unwrap();
        let engine = Arc::new(HftExecutionEngine::new_with_mirror(
            dir.join("state.json"),
            dir.join("mirror.json"),
        ));
        let streamer = MultiChainPushStreamer::new(Arc::clone(&engine));
        streamer
            .geyser_hot_pools
            .lock()
            .unwrap()
            .insert("pool".into(), ("mint".into(), 100));
        let mut candidates = Vec::new();
        streamer.merge_geyser_candidates(&mut candidates);
        let unknown = candidates[0].clone();
        assert_eq!((unknown.price_usd, unknown.liquidity_usd), (0.0, 0.0));
        assert_eq!((unknown.buys_5m, unknown.sells_5m), (0, 0));
        assert_eq!(unknown.price_change_1h_pct, 0.0);
        assert_eq!(
            unknown.discovery_source,
            crate::engine::DiscoverySource::YellowstoneAccountActivity
        );
        let now = 1000.0;
        engine.update_cross_chain_sensor(0.1, 0.1, 200.0, now);
        engine.update_discovery_and_security(candidates, HashMap::from([("mint".into(), true)]));
        // Real reserves can produce a valid mark and short-window buy impulse,
        // but cannot supply the absent five-minute activity and hourly trend.
        let mut quote = crate::engine::PoolTapeObservation {
            updated_at_epoch: now,
            momentum_10s: Some(crate::engine::ObservedMomentum10s {
                return_pct: 2.4,
                reference_observed_at_epoch: now - 10.0,
                actual_span_seconds: 10.0,
            }),
            entry_flow_confirmed: true,
            whale_flow: None,
            token_address: "mint".into(),
            pool_address: "pool".into(),
            price_usd: 1.0,
            liquidity_usd: 500_000.0,
            m5_chg_pct: 2.4,
            h1_chg_pct: unknown.price_change_1h_pct,
            m5_buys: f64::from(unknown.buys_5m),
            m5_sells: f64::from(unknown.sells_5m),
            m5_bs_ratio: 3.15,
            h1_bs_ratio: 2.2,
            slot: 300_000_001,
            cabal_slots_delta: 2,
            source: "SOLANA_RPC_SNAPSHOT".into(),
            execution_liquidity_supported: true,
            trade_fee_bps: Some(25.0),
        };
        engine.update_live_tape(HashMap::from([("mint".into(), quote.clone())]));
        engine.sync_portfolio_on_tick(now);
        assert!(engine.state.read().unwrap().hft_positions.is_empty());
        assert!(engine.state.read().unwrap().trade_log.is_empty());

        let indexed = DiscoveredTokenCandidate {
            discovery_source: crate::engine::DiscoverySource::DexScreener,
            price_usd: 1.0,
            liquidity_usd: 500_000.0,
            buys_5m: 40,
            sells_5m: 12,
            price_change_5m_pct: 2.4,
            price_change_1h_pct: 5.0,
            ..unknown
        };
        let mut candidates = vec![indexed.clone()];
        streamer.merge_geyser_candidates(&mut candidates);
        assert_eq!(candidates, vec![indexed.clone()]);
        engine.update_discovery_and_security(candidates, HashMap::from([("mint".into(), true)]));
        quote.updated_at_epoch = now + 1.0;
        quote
            .momentum_10s
            .as_mut()
            .unwrap()
            .reference_observed_at_epoch += 1.0;
        quote.slot += 1;
        quote.m5_buys = f64::from(indexed.buys_5m);
        quote.m5_sells = f64::from(indexed.sells_5m);
        quote.h1_chg_pct = indexed.price_change_1h_pct;
        engine.update_live_tape(HashMap::from([("mint".into(), quote)]));
        engine.sync_portfolio_on_tick(now + 1.0);
        assert_eq!(engine.state.read().unwrap().hft_positions.len(), 1);
        assert_eq!(engine.state.read().unwrap().trade_log.len(), 1);
        drop(streamer);
        drop(engine);
        std::fs::remove_dir_all(dir).unwrap();
    }

    #[test]
    fn candidate_refresh_skips_unknown_metadata_but_held_refresh_bootstraps() {
        use base64::Engine;
        let base64 = base64::engine::general_purpose::STANDARD;
        for open_only in [false, true] {
            let dir = std::env::temp_dir()
                .join(format!("quote-worker-{}-{open_only}", std::process::id()));
            std::fs::create_dir_all(&dir).unwrap();
            let engine = Arc::new(HftExecutionEngine::new_with_mirror(
                dir.join("state.json"),
                dir.join("mirror.json"),
            ));
            let mut streamer = MultiChainPushStreamer::new(Arc::clone(&engine));
            let mut oracle = SolanaOnChainOracle::new(Some("http://127.0.0.1:9".into()));
            let (known, frames) = crate::oracle::tests::push_fixture(&oracle);
            let mut unknown = known.clone();
            unknown.pool_address = crate::oracle::b58encode(&[70; 32]);
            unknown.token_address = crate::oracle::b58encode(&[71; 32]);
            let meta = oracle
                .pool_meta_cache
                .read()
                .unwrap()
                .get(&known.pool_address)
                .unwrap()
                .clone();
            let pool_value = json!({"owner":crate::oracle::PUMPSWAP_PROGRAM,
                "data":[base64.encode(&meta.pool_raw),"base64"]});
            let mut requests = Vec::new();
            if open_only {
                oracle
                    .pool_meta_cache
                    .write()
                    .unwrap()
                    .remove(&known.pool_address);
                let mut mint = vec![0u8; 82];
                mint[44] = 6;
                mint[45] = 1;
                requests.push((vec![known.pool_address.clone()], vec![pool_value.clone()]));
                requests.push((vec![known.token_address.clone()], vec![json!({
                    "owner":crate::oracle::SPL_TOKEN_PROGRAM,"data":[base64.encode(mint),"base64"]})]));
                let mut state = engine.state.write().unwrap();
                state.balances.hft_cash_usd -= 100.0;
                state.balances.hft_invested_usd = 100.0;
                state.hft_positions.insert(
                    known.token_address.clone(),
                    crate::schema::HftPosition {
                        token_address: known.token_address.clone(),
                        pool_address: known.pool_address.clone(),
                        symbol: known.symbol.clone(),
                        entry_px_usd: 0.2,
                        current_px_usd: 0.2,
                        initial_cost_usd: 100.0,
                        remaining_cost_usd: 100.0,
                        current_value_usd: 100.0,
                        liquidity_usd: 400_000.0,
                        opened_at_epoch: now_epoch_seconds(),
                        ..Default::default()
                    },
                );
            }
            requests.push((
                vec![
                    meta.keys[2].clone(),
                    meta.keys[3].clone(),
                    known.pool_address.clone(),
                    known.token_address.clone(),
                    crate::oracle::PUMPSWAP_GLOBAL_CONFIG.to_string(),
                    crate::oracle::PUMPSWAP_FEE_CONFIG.to_string(),
                ],
                vec![
                    frames[0].1["value"].clone(),
                    frames[1].1["value"].clone(),
                    pool_value,
                    json!({"owner":crate::oracle::SPL_TOKEN_PROGRAM,"data":[base64::engine::general_purpose::STANDARD.encode(crate::oracle::tests::synthetic_mint_raw(6, 1_000_000_000_000_000)),"base64"]}),
                    json!({"owner":crate::oracle::PUMPSWAP_PROGRAM,"data":[base64::engine::general_purpose::STANDARD.encode(crate::oracle::tests::synthetic_pumpswap_global_config()),"base64"]}),
                    json!({"owner":crate::oracle::PUMP_FEES_PROGRAM,"data":[base64::engine::general_purpose::STANDARD.encode(crate::oracle::tests::synthetic_pumpswap_fee_config()),"base64"]}),
                ],
            ));
            let (url, server) = crate::oracle::tests::mock_rpc(requests);
            oracle.rpc_url = url;
            streamer.oracle = Arc::new(oracle);
            *engine.candidates.write().unwrap() = vec![unknown, known.clone()];
            engine.update_cross_chain_sensor(0.0, 0.0, 200.0, now_epoch_seconds());
            streamer.refresh_oracle_and_sync(open_only);
            server.join().unwrap();
            let quote = engine.live_tape.read().unwrap()[&known.token_address].clone();
            assert_eq!(quote.source, "SOLANA_RPC_SNAPSHOT");
            assert_eq!(quote.price_usd, 0.2);
            assert_eq!(
                streamer.last_open_refresh.lock().unwrap().is_some(),
                open_only
            );
            assert_eq!(engine.live_tape.read().unwrap().len(), 1);
            drop(streamer);
            drop(engine);
            std::fs::remove_dir_all(dir).unwrap();
        }
    }

    #[test]
    fn oracle_refresh_prioritizes_the_held_pool_without_fabricated_flow() {
        let dir = std::env::temp_dir().join(format!("held-oracle-items-{}", std::process::id()));
        std::fs::create_dir_all(&dir).unwrap();
        let engine = Arc::new(HftExecutionEngine::new_with_mirror(
            dir.join("state.json"),
            dir.join("mirror.json"),
        ));
        let streamer = MultiChainPushStreamer::new(Arc::clone(&engine));
        engine
            .candidates
            .write()
            .unwrap()
            .push(DiscoveredTokenCandidate {
                discovery_source: crate::engine::DiscoverySource::DexScreener,
                chain: "solana".into(),
                token_address: "mint".into(),
                pool_address: "alternate".into(),
                symbol: "COIN".into(),
                price_usd: 1.0,
                liquidity_usd: 200000.0,
                price_change_5m_pct: 4.0,
                price_change_1h_pct: 5.0,
                price_change_6h_pct: None,
                buys_5m: 30,
                sells_5m: 2,
            });
        engine.state.write().unwrap().hft_positions.insert(
            "mint".into(),
            crate::schema::HftPosition {
                token_address: "mint".into(),
                pool_address: "held".into(),
                symbol: "COIN".into(),
                entry_px_usd: 1.0,
                initial_cost_usd: 100.0,
                remaining_cost_usd: 100.0,
                current_px_usd: 1.0,
                liquidity_usd: 200000.0,
                ..Default::default()
            },
        );
        for open_only in [false, true] {
            let items = streamer.oracle_items(open_only);
            assert_eq!(items.len(), 1);
            assert_eq!(items[0].pool_address, "held");
            assert_eq!(items[0].buys_5m, 0);
            assert_eq!(items[0].price_change_5m_pct, 0.0);
        }
        let _ = std::fs::remove_dir_all(dir);
    }

    #[test]
    fn a_withdrawn_book_side_expires_the_quote_until_new_depth_arrives() {
        let dir = std::env::temp_dir().join(format!("hl_empty_side_{}", std::process::id()));
        std::fs::create_dir_all(&dir).unwrap();
        let engine = Arc::new(HftExecutionEngine::new_with_mirror(
            dir.join("state.json"),
            dir.join("mirror.json"),
        ));
        let streamer = MultiChainPushStreamer::new(Arc::clone(&engine));
        let has_book = || engine.hl_perp.books.read().unwrap().contains_key("HYPE");
        let send = |msg: &Value| streamer.handle_hyperliquid_l2_msg(&msg.to_string(), 101.0);
        let bid = json!({"px":"68.307","sz":"4.02"});
        let ask = json!({"px":"69.000","sz":"3"});
        let depth = |time| {
            json!({"channel":"l2Book","data":{"coin":"HYPE","time":time,
            "levels":[[bid],[ask]]}})
        };
        let bbo =
            |time| json!({"channel":"bbo","data":{"coin":"HYPE","time":time,"bbo":[bid,ask]}});
        let mut gap = depth(100_900);
        gap["data"]["levels"][1] = json!([]);
        let mut withdrawn = bbo(101_000);
        withdrawn["data"]["bbo"][0] = Value::Null;
        for (mut msg, time_ms) in [(gap, 100_000), (withdrawn, 101_000)] {
            assert!(send(&depth(time_ms - 500)));
            for time in [time_ms - 600, 103_000] {
                msg["data"]["time"] = json!(time);
                assert!(!send(&msg));
                assert!(
                    has_book(),
                    "older or future updates cannot withdraw fresh depth"
                );
            }
            msg["data"]["time"] = json!(time_ms);
            assert!(!send(&msg));
            assert!(
                !has_book(),
                "explicitly missing side must retire the cached quote"
            );
            assert!(!send(&depth(time_ms - 10)));
            assert!(!send(&depth(time_ms)));
            assert!(!send(&bbo(time_ms + 100)));
            assert!(!has_book());
            assert!(send(&depth(time_ms + 200)));
            assert!(has_book());
        }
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
        let mut missing_time = hl_frame_t0.clone();
        missing_time["data"].as_object_mut().unwrap().remove("time");
        assert!(!streamer.handle_hyperliquid_l2_msg(&missing_time.to_string(), 1_760_000_000.0));
        assert!(streamer.sol_px_history.lock().unwrap().is_empty());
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

    #[test]
    fn bbo_ws_frame_immediately_triggers_held_hl_maker_tp_without_modulo_delay() {
        let tmp_dir = std::env::temp_dir().join(format!("hl-bbo-maker-tp-{}", std::process::id()));
        let _ = std::fs::create_dir_all(&tmp_dir);
        let engine = Arc::new(HftExecutionEngine::new_with_mirror(
            tmp_dir.join("state.json"),
            tmp_dir.join("mirror.json"),
        ));
        engine.set_solana_cpmm_entries_enabled(false);
        let streamer = MultiChainPushStreamer::new(Arc::clone(&engine));

        let t0 = 1_796_662_100.0;
        engine.hl_perp.update_coin_ctx(crate::hl_perp::HlCoinCtx {
            coin: "ETH".into(),
            sz_decimals: 3,
            max_leverage: 10,
            is_delisted: false,
            funding_1h: 0.0,
            open_interest_usd: 50_000_000.0,
            day_ntl_vlm: 200_000_000.0,
            oracle_px: 2_000.0,
            mark_px: 2_000.0,
            premium_bps: 0.0,
            updated_at_epoch: t0,
        });
        let l2_t0 = json!({
            "channel": "l2Book",
            "data": {
                "coin": "ETH",
                "time": 1_796_662_100_000u64,
                "levels": [
                    [
                        {"px": "1999.90", "sz": "25.0"},
                        {"px": "1999.80", "sz": "30.0"},
                        {"px": "1999.70", "sz": "40.0"},
                        {"px": "1999.60", "sz": "50.0"},
                        {"px": "1999.50", "sz": "60.0"}
                    ],
                    [
                        {"px": "2000.10", "sz": "25.0"},
                        {"px": "2000.20", "sz": "30.0"},
                        {"px": "2000.30", "sz": "40.0"},
                        {"px": "2000.40", "sz": "50.0"},
                        {"px": "2000.50", "sz": "60.0"}
                    ]
                ]
            }
        })
        .to_string();
        assert!(streamer.handle_hyperliquid_l2_msg(&l2_t0, t0));

        // Open a live 1.0x HL:ETH Long with resting Maker-TP armed at $2,050.00
        let pos = crate::schema::HftPosition {
            token_address: "HL:ETH".into(),
            symbol: "ETH".into(),
            pool_address: "HL_PERP:ETH".into(),
            chain: "hyperliquid".into(),
            side: Some("LONG".into()),
            size_coins: Some(0.900),
            strategy_id: crate::hl_perp::STRATEGY_SLEEVE_B.into(),
            entry_px_usd: 2_000.10,
            current_px_usd: 1_999.90,
            initial_cost_usd: 1_800.09,
            remaining_cost_usd: 1_800.09,
            current_value_usd: 1_799.10,
            unrealized_pnl_usd: -0.99,
            gain_pct: -0.01,
            peak_gain_pct: 0.0,
            peak_px_usd: 2_000.10,
            stop_loss_px_usd: 1_956.00,
            target_wave_tp_px_usd: 2_050.00,
            resting_tp_px_usd: Some(2_050.00),
            dynamic_band_px_usd: Some(1_990.00),
            oracle_px_usd: Some(2_000.00),
            last_funding_hour: Some((t0 as i64) / 3600),
            cum_funding_pnl_usd: Some(0.0),
            max_hold_seconds: 86_400.0,
            opened_at_epoch: t0,
            hold_seconds: 0.0,
            fees_paid_usd: 0.81,
            liquidity_usd: 100_000.0,
            quote_stale: false,
            quote_age_seconds: Some(0.0),
            ..Default::default()
        };
        {
            let mut st = engine.state.write().unwrap();
            st.balances.hft_cash_usd -= 1_800.90;
            st.balances.hft_invested_usd = 1_800.09;
            st.hft_positions.insert("HL:ETH".into(), pos);
        }

        // Send a single 125ms `bbo` frame (`cnt = 2`, NOT a multiple of 4!) crossing Maker-TP
        let bbo_wick = json!({
            "channel": "bbo",
            "data": {
                "coin": "ETH",
                "time": 1_796_662_100_125u64,
                "bbo": [
                    {"px": "2050.30", "sz": "12.0", "n": 8},
                    {"px": "2050.50", "sz": "10.0", "n": 6}
                ]
            }
        })
        .to_string();
        assert!(streamer.handle_hyperliquid_l2_msg(&bbo_wick, t0 + 0.125));
        assert_ne!(
            streamer.l2_updates_received.load(Ordering::Relaxed) % 4,
            0,
            "fill must not depend on cnt % 4 == 0"
        );
        let st = engine.state.read().unwrap();
        assert!(
            !st.hft_positions.contains_key("HL:ETH"),
            "125ms bbo wick must immediately trigger resting Maker-TP exit"
        );
        let _ = std::fs::remove_dir_all(&tmp_dir);
    }

    #[test]
    fn sol_bbo_frames_keep_sensor_and_dashboard_telemetry_fresh_between_disk_flushes() {
        let tmp_dir = std::env::temp_dir().join(format!(
            "q5_sol_bbo_sensor_{}_{}",
            std::process::id(),
            now_epoch_seconds().to_bits()
        ));
        let _ = std::fs::create_dir_all(&tmp_dir);
        let engine = Arc::new(HftExecutionEngine::new_with_mirror(
            tmp_dir.join("portfolio_state.json"),
            tmp_dir.join("mirror.json"),
        ));
        engine.set_solana_cpmm_entries_enabled(false);
        let streamer = MultiChainPushStreamer::new(Arc::clone(&engine));
        let t0 = crate::util::now_epoch_seconds() - 3.5;
        let t0_ms = (t0 * 1_000.0).round() as u64;
        let l2_sol = json!({
            "channel": "l2Book",
            "data": {
                "coin": "SOL",
                "time": t0_ms,
                "levels": [
                    [{"px": "60.00", "sz": "100.0"}, {"px": "59.99", "sz": "200.0"}],
                    [{"px": "60.02", "sz": "100.0"}, {"px": "60.03", "sz": "200.0"}]
                ]
            }
        })
        .to_string();
        assert!(streamer.handle_hyperliquid_l2_msg(&l2_sol, t0));

        // 3.5s later, ONLY a SOL `bbo` frame arrives (no `l2Book`, no disk flush!)
        let t1 = t0 + 3.5;
        let t1_ms = (t1 * 1_000.0).round() as u64;
        let bbo_sol = json!({
            "channel": "bbo",
            "data": {
                "coin": "SOL",
                "time": t1_ms,
                "bbo": [
                    {"px": "60.30", "sz": "150.0", "n": 5},
                    {"px": "60.32", "sz": "100.0", "n": 4}
                ]
            }
        })
        .to_string();
        assert!(streamer.handle_hyperliquid_l2_msg(&bbo_sol, t1));

        let summary = engine.get_portfolio_summary();
        assert!(
            (summary.cross_chain_sensor.updated_at_epoch - (t1_ms as f64 / 1000.0)).abs() < 1e-3
        );
        assert!(summary.cross_chain_sensor.impulse_window_seconds.is_some());
        let hl_tel = summary.hl_telemetry.expect("hl_telemetry populated");
        assert_eq!(hl_tel.total_universe_count, 18);
        assert!(hl_tel.fresh_books_count >= 1);
        let _ = std::fs::remove_dir_all(&tmp_dir);
    }
}
