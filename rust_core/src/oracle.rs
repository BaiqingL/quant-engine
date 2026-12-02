//! Processed-Commitment Solana On-Chain Pool Vault Oracle (`oracle.rs`):
//!   - Pure-Rust `b58encode` for Solana public keys.
//!   - `BoundedFifoCache`: 512-entry FIFO cache where updating an existing key does not extend lifetime.
//!   - `SolanaOnChainOracle`: Calls Helius Frankfurt `getMultipleAccounts` (`commitment: "processed"`)
//!     via `ureq` and decodes `PumpSwap (301B)`, `Raydium CPMM (637B)`, and `Orca Whirlpool (653B)`
//!     via `crate::solana_oracle::{decode_pool, token, price}`, maintaining the 5-minute rolling
//!     reserve & swap delta tape.

use crate::engine::{DiscoveredTokenCandidate, ObservedMomentum10s, PoolTapeObservation};
use crate::util::{load_dotenv_map, now_epoch_seconds};
use base64::engine::general_purpose::STANDARD as BASE64_STD;
use base64::Engine;
use serde::Serialize;
use serde_json::{json, Value};
use std::collections::{HashMap, HashSet, VecDeque};
use std::hash::Hash;
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::{Mutex, RwLock};
use std::time::{Duration, Instant};

const B58_ALPHABET: &[u8; 58] = b"123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz";

pub const WSOL_MINT: &str = "So11111111111111111111111111111111111111112";
pub const USDC_MINT: &str = "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v";
pub const SPL_TOKEN_PROGRAM: &str = "TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA";
pub const TOKEN_2022_PROGRAM: &str = "TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb";

pub const PUMPSWAP_PROGRAM: &str = "pAMMBay6oceH9fJKBRHGP5D4bD4sWpmSwMn52FMfXEA";
pub const PUMPSWAP_GLOBAL_CONFIG: &str = "ADyA8hdefvWN2dbGGWFotbzWxrAvLW83WG6QCVXvJKqw";
pub const PUMP_FEES_PROGRAM: &str = "pfeeUxB6jkeY1Hxd7CsFCAjcbHA9rWtchMGdZ6VojVZ";
pub const PUMPSWAP_FEE_CONFIG: &str = "5PHirr8joyTMp9JMm6nW7hNDVyEYdkzDqazxPD7RaTjx";
pub const RAYDIUM_CPMM_PROGRAM: &str = "CPMMoo8L3F4NbTegBCKVNunggL7H1ZpdTHKxQB5qKP1C";
pub const RAYDIUM_AMM_V4_PROGRAM: &str = "675kPX9MHTjS2zt1qfr1NYHuzeLXfQM9H24wFSUt1Mp8";
const ORCA_WHIRLPOOL_PROGRAM: &str = "whirLbMiicVdio4qvUfM5KAg6Ct8VwpYzGff3uctyCc";
pub const DEFAULT_SOLANA_PUBLICNODE_RPC_URL: &str = "https://solana-rpc.publicnode.com";

/// Encodes arbitrary bytes into Bitcoin/Solana Base58 (`123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz`).
pub fn b58encode(raw_bytes: &[u8]) -> String {
    if raw_bytes.is_empty() {
        return String::new();
    }
    let leading_zeros = raw_bytes.iter().take_while(|&&b| b == 0).count();
    let mut digits: Vec<u8> = Vec::with_capacity(raw_bytes.len() * 138 / 100 + 1);
    for &byte in &raw_bytes[leading_zeros..] {
        let mut carry = byte as u32;
        for d in digits.iter_mut() {
            carry += (*d as u32) << 8;
            *d = (carry % 58) as u8;
            carry /= 58;
        }
        while carry > 0 {
            digits.push((carry % 58) as u8);
            carry /= 58;
        }
    }
    let mut out = String::with_capacity(leading_zeros + digits.len());
    for _ in 0..leading_zeros {
        out.push('1');
    }
    for &d in digits.iter().rev() {
        out.push(B58_ALPHABET[d as usize] as char);
    }
    out
}

/// Decodes a Base58 string into raw bytes.
#[cfg(test)]
fn b58decode(input: &str) -> Result<Vec<u8>, String> {
    let bytes = input.trim().as_bytes();
    if bytes.is_empty() {
        return Ok(Vec::new());
    }
    let leading_ones = bytes.iter().take_while(|&&b| b == b'1').count();
    let mut b256: Vec<u8> = Vec::with_capacity(bytes.len() * 733 / 1000 + 1);
    for &ch in &bytes[leading_ones..] {
        let val = match B58_ALPHABET.iter().position(|&c| c == ch) {
            Some(idx) => idx as u32,
            None => return Err(format!("invalid base58 character: {:?}", ch as char)),
        };
        let mut carry = val;
        for byte in b256.iter_mut() {
            carry += (*byte as u32) * 58;
            *byte = (carry & 0xFF) as u8;
            carry >>= 8;
        }
        while carry > 0 {
            b256.push((carry & 0xFF) as u8);
            carry >>= 8;
        }
    }
    let mut out = Vec::with_capacity(leading_ones + b256.len());
    out.resize(leading_ones, 0u8);
    for &b in b256.iter().rev() {
        out.push(b);
    }
    Ok(out)
}

/// Decodes a Base58-encoded 32-byte Solana public key into `[u8; 32]`.
#[cfg(test)]
fn b58decode_32(input: &str) -> Result<[u8; 32], String> {
    let decoded = b58decode(input)?;
    if decoded.len() != 32 {
        return Err(format!(
            "expected 32-byte Solana pubkey, got {} bytes",
            decoded.len()
        ));
    }
    let mut out = [0u8; 32];
    out.copy_from_slice(&decoded);
    Ok(out)
}

/// Bounded FIFO cache (`maxsize = 512` by default). Updating an existing key does NOT extend its lifetime.
#[derive(Clone, Debug)]
pub struct BoundedFifoCache<K, V> {
    maxsize: usize,
    order: VecDeque<K>,
    map: HashMap<K, V>,
}

impl<K: Eq + Hash + Clone, V> BoundedFifoCache<K, V> {
    pub fn new(maxsize: usize) -> Self {
        let cap = maxsize.max(1);
        Self {
            maxsize: cap,
            order: VecDeque::with_capacity(cap + 1),
            map: HashMap::with_capacity(cap + 1),
        }
    }

    pub fn insert(&mut self, key: K, value: V) {
        if !self.map.contains_key(&key) {
            self.order.push_back(key.clone());
        }
        self.map.insert(key, value);
        while self.map.len() > self.maxsize {
            if let Some(oldest) = self.order.pop_front() {
                self.map.remove(&oldest);
            } else {
                break;
            }
        }
    }

    pub fn get(&self, key: &K) -> Option<&V> {
        self.map.get(key)
    }

    pub fn contains_key(&self, key: &K) -> bool {
        self.map.contains_key(key)
    }

    pub fn remove(&mut self, key: &K) -> Option<V> {
        let removed = self.map.remove(key);
        if removed.is_some() {
            self.order.retain(|k| k != key);
        }
        removed
    }

    #[cfg(test)]
    fn len(&self) -> usize {
        self.map.len()
    }
}

impl<K: Eq + Hash + Clone, V> Default for BoundedFifoCache<K, V> {
    fn default() -> Self {
        Self::new(512)
    }
}

#[derive(Clone, Debug, PartialEq, Eq)]
pub struct CachedPoolMetadata {
    pub kind: i32, // 1 = PumpSwap (301B), 2 = Raydium CPMM (637B), 3 = Orca Whirlpool (653B)
    pub keys: [String; 4],
    pub decimals: [i32; 2],
    pub pool_raw: Vec<u8>,
}

#[derive(Clone, Copy, Debug)]
pub struct PoolSwapFlow {
    pub time: f64,
    pub side: i32,
    pub notional_usd: f64,
    pub reserve_pct: f64,
    pub slot: u64,
}

#[derive(Clone, Debug)]
pub struct CachedFeeInputs {
    pub verified_at_epoch: f64,
    pub global_config_raw: Option<Vec<u8>>,
    pub fee_config_raw: Vec<u8>,
    pub base_mint_raw: Option<(Vec<u8>, i32)>,
}

#[derive(Clone, Debug, Default)]
pub struct RollingPoolRecord {
    /// USD prices timestamped by the older reserve/FX observation, not receipt.
    pub samples: Vec<(f64, f64)>,
    /// 5s-downsampled 15-minute (`900.0s`) price series for multi-horizon compression & capitulation.
    pub samples_15m: Vec<(f64, f64)>,
    /// Pool-native quote-per-token reserve price (`price_usd / quote_usd`, e.g. SOL/token on WSOL pools),
    /// free of SOL/USD FX jitter and timestamped by pool/vault observation time.
    pub quote_samples: Vec<(f64, f64)>,
    /// 5s-downsampled 15-minute (`900.0s`) pool-native quote-per-token reserve price series.
    pub quote_samples_15m: Vec<(f64, f64)>,
    pub events: Vec<(f64, i32)>,
    pub swap_flows: Vec<PoolSwapFlow>,
    pub quote_ui: f64,
    pub token_ui: f64,
    pub time: f64,
    pub slot: u64,
}

impl RollingPoolRecord {
    fn remember_price(&mut self, observed_at: f64, price: f64) -> bool {
        if !observed_at.is_finite()
            || observed_at <= 0.0
            || !price.is_finite()
            || price <= 0.0
            || self
                .samples
                .last()
                .is_some_and(|point| observed_at < point.0)
        {
            return false;
        }
        self.samples
            .retain(|point| (0.0..=300.0).contains(&(observed_at - point.0)));
        if let Some(point) = self
            .samples
            .last_mut()
            .filter(|point| point.0 == observed_at)
        {
            // A newer reserve slot can retain the same oldest FX timestamp.
            // It is one price observation time, not additional elapsed history.
            point.1 = price;
        } else {
            self.samples.push((observed_at, price));
        }
        self.samples_15m
            .retain(|point| (0.0..=900.0).contains(&(observed_at - point.0)));
        if let Some(last_15m) = self.samples_15m.last_mut() {
            if observed_at - last_15m.0 < 5.0 {
                // Keep min/max extrema accurate within the current 5s bucket by updating latest,
                // or pushing when a 5s step has elapsed.
                if observed_at == last_15m.0 {
                    last_15m.1 = price;
                } else if (price / last_15m.1 - 1.0).abs() >= 0.0025 {
                    self.samples_15m.push((observed_at, price));
                }
            } else {
                self.samples_15m.push((observed_at, price));
            }
        } else {
            self.samples_15m.push((observed_at, price));
        }
        true
    }

    fn momentum_10s(&self, observed_at: f64, price: f64) -> Option<ObservedMomentum10s> {
        let target = observed_at - ObservedMomentum10s::LOOKBACK_SECONDS;
        let &(reference_at, reference_price) = self
            .samples
            .iter()
            .rev()
            .find(|(stamp, _)| *stamp <= target)?;
        if !reference_price.is_finite() || reference_price <= 0.0 {
            return None;
        }
        let measured = ObservedMomentum10s {
            return_pct: (price / reference_price - 1.0) * 100.0,
            reference_observed_at_epoch: reference_at,
            actual_span_seconds: observed_at - reference_at,
        };
        measured.validated_return_pct(observed_at).map(|_| measured)
    }

    fn remember_quote_price(&mut self, observed_at: f64, quote_price: f64) -> bool {
        if !observed_at.is_finite()
            || observed_at <= 0.0
            || !quote_price.is_finite()
            || quote_price <= 0.0
            || self
                .quote_samples
                .last()
                .is_some_and(|point| observed_at < point.0)
        {
            return false;
        }
        self.quote_samples
            .retain(|point| (0.0..=300.0).contains(&(observed_at - point.0)));
        if let Some(point) = self
            .quote_samples
            .last_mut()
            .filter(|point| point.0 == observed_at)
        {
            point.1 = quote_price;
        } else {
            self.quote_samples.push((observed_at, quote_price));
        }
        self.quote_samples_15m
            .retain(|point| (0.0..=900.0).contains(&(observed_at - point.0)));
        if let Some(last_15m) = self.quote_samples_15m.last_mut() {
            if observed_at - last_15m.0 < 5.0 {
                if observed_at == last_15m.0 {
                    last_15m.1 = quote_price;
                } else if (quote_price / last_15m.1 - 1.0).abs() >= 0.0025 {
                    self.quote_samples_15m.push((observed_at, quote_price));
                }
            } else {
                self.quote_samples_15m.push((observed_at, quote_price));
            }
        } else {
            self.quote_samples_15m.push((observed_at, quote_price));
        }
        true
    }

    fn quote_momentum_10s(&self, observed_at: f64, quote_price: f64) -> Option<f64> {
        let target = observed_at - ObservedMomentum10s::LOOKBACK_SECONDS;
        let &(reference_at, reference_price) = self
            .quote_samples
            .iter()
            .rev()
            .find(|(stamp, _)| *stamp <= target)?;
        if !reference_price.is_finite() || reference_price <= 0.0 {
            return None;
        }
        let span = observed_at - reference_at;
        let ret = (quote_price / reference_price - 1.0) * 100.0;
        // Pool-native quote reserve ratio (`quote_ui / token_ui`) is a piecewise-constant step
        // process that stays identically unchanged between swaps, so a quiet pool's nearest prior
        // observation up to 20s ago reflects the exact t-10s reserve state.
        (ret.is_finite() && (ObservedMomentum10s::LOOKBACK_SECONDS..=20.0).contains(&span))
            .then_some(ret)
    }
}

#[derive(Clone, Debug)]
pub struct CachedRawAccount {
    pub owner: String,
    pub raw: Vec<u8>,
    pub slot: u64,
    pub write_version: u64,
    pub txn_signature: Vec<u8>,
    pub observed_at_epoch: f64,
}

/// USD conversion is an independent market observation, not a timeless scalar.
/// WSOL quotes inherit its age; USDC quotes do not depend on the SOL feed.
#[derive(Clone, Copy, Debug)]
pub struct QuoteConversion {
    pub price_usd: f64,
    pub observed_at_epoch: f64,
}

const RPC_AUTH_COOLDOWN: Duration = Duration::from_secs(300);

#[derive(Clone, Default)]
struct RpcEndpointState {
    validated: bool,
    auth_cooldown_until: Option<Instant>,
    probe_in_flight: bool,
}

struct RpcRoutingState {
    endpoints: BoundedFifoCache<String, RpcEndpointState>,
    preferred: Option<String>,
}

/// Fixed categories and numeric protocol fields only; never response messages,
/// provider URLs, headers, or credentials.
#[derive(Clone, Debug, Serialize)]
pub struct RpcFailureDiagnostic {
    pub endpoint_index: usize,
    pub category: &'static str,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub http_status: Option<u16>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub rpc_error_code: Option<i64>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub returned_slot: Option<u64>,
}

/// Endpoint indexes refer to the configured fallback list. Total timing includes
/// failed attempts; accepted-attempt timing does not. Failures remain visible
/// even when a later endpoint supplies a validated snapshot.
#[derive(Clone, Debug, Serialize)]
pub struct RpcSnapshotTiming {
    pub account_count: usize,
    pub minimum_context_slot: u64,
    pub attempted_endpoints: usize,
    pub skipped_endpoints: usize,
    pub total_elapsed_ms: f64,
    pub successful_attempt_ms: Option<f64>,
    pub successful_endpoint_index: Option<usize>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub last_failure: Option<RpcFailureDiagnostic>,
}

pub type QuoteRing12hMap = HashMap<(String, String), VecDeque<(f64, f64)>>;
pub type PersistedQuoteRing = Vec<(String, String, Vec<(f64, f64)>)>;

/// Processed-Commitment Solana On-Chain Pool Vault Oracle (`SolanaOnChainOracle`).
pub struct SolanaOnChainOracle {
    pub rpc_url: String,
    pub agent: ureq::Agent,
    pub pool_meta_cache: RwLock<BoundedFifoCache<String, CachedPoolMetadata>>,
    pub fee_inputs_cache: RwLock<BoundedFifoCache<String, CachedFeeInputs>>,
    pub mint_decimals_cache: RwLock<BoundedFifoCache<String, i32>>,
    pub account_raw_cache: RwLock<BoundedFifoCache<String, CachedRawAccount>>,
    pub rolling_tape: Mutex<HashMap<(String, String), RollingPoolRecord>>,
    pub quote_ring_12h: Mutex<QuoteRing12hMap>,
    pub last_errors: RwLock<BoundedFifoCache<String, String>>,
    pub last_rtt_ms: AtomicU64, // scaled by 100 (e.g. 431 = 4.31ms)
    rpc_routing: Mutex<RpcRoutingState>,
    pub last_snapshot_timing: RwLock<Option<RpcSnapshotTiming>>,
}

/// Named inputs for `record_pool_observation`.
#[derive(Clone, Copy, Debug)]
pub struct PoolObservationInput<'a> {
    pub cand: &'a DiscoveredTokenCandidate,
    pub meta: &'a CachedPoolMetadata,
    pub pool_raw: &'a [u8],
    pub global_config_raw: Option<&'a [u8]>,
    pub fee_config_raw: Option<&'a [u8]>,
    pub base_mint_raw: Option<(&'a [u8], i32)>,
    pub v0_raw: &'a [u8],
    pub v0_owner: i32,
    pub v1_raw: &'a [u8],
    pub v1_owner: i32,
    pub sol_price_usd: f64,
    pub sol_price_observed_at_epoch: f64,
    pub slot: u64,
    pub cabal_slots_delta: i32,
    pub now: f64,
    pub received_at_epoch: f64,
}

/// A pool's complete coherent snapshot group and its frozen pre-request
/// watermark. Keeping the watermark (rather than only +1) also rejects the
/// unrepresentable strictly-newer-than-u64::MAX boundary.
struct RpcPoolRequirement {
    keys: Vec<String>,
    observed_slot: Option<u64>,
}

impl RpcPoolRequirement {
    fn minimum_slot(&self) -> u64 {
        self.observed_slot
            .map(|slot| slot.saturating_add(1))
            .unwrap_or(0)
    }
}

impl SolanaOnChainOracle {
    pub fn new(rpc_url: Option<String>) -> Self {
        let env_map = load_dotenv_map();
        let helius_key = std::env::var("HELIUS_API_KEY")
            .ok()
            .or_else(|| env_map.get("HELIUS_API_KEY").cloned())
            .unwrap_or_default()
            .trim()
            .to_string();
        let resolved_rpc = rpc_url
            .or_else(|| std::env::var("HELIUS_FRANKFURT_RPC_URL").ok())
            .or_else(|| env_map.get("HELIUS_FRANKFURT_RPC_URL").cloned())
            .or_else(|| std::env::var("SOLANA_RPC_URL").ok())
            .or_else(|| env_map.get("SOLANA_RPC_URL").cloned())
            .unwrap_or_else(|| {
                if !helius_key.is_empty() {
                    format!("https://mainnet.helius-rpc.com/?api-key={helius_key}")
                } else {
                    DEFAULT_SOLANA_PUBLICNODE_RPC_URL.to_string()
                }
            });
        let agent = ureq::AgentBuilder::new()
            .timeout(Duration::from_millis(3500))
            .build();

        let mut mint_decimals = BoundedFifoCache::new(2048);
        mint_decimals.insert(WSOL_MINT.to_string(), 9);
        mint_decimals.insert(USDC_MINT.to_string(), 6);
        Self {
            mint_decimals_cache: RwLock::new(mint_decimals),
            account_raw_cache: RwLock::new(BoundedFifoCache::new(2048)),
            rpc_url: resolved_rpc,
            agent,
            pool_meta_cache: RwLock::new(BoundedFifoCache::new(512)),
            fee_inputs_cache: RwLock::new(BoundedFifoCache::new(512)),
            rolling_tape: Mutex::new(HashMap::new()),
            quote_ring_12h: Mutex::new(HashMap::new()),
            last_errors: RwLock::new(BoundedFifoCache::new(512)),
            last_rtt_ms: AtomicU64::new(431),
            rpc_routing: Mutex::new(RpcRoutingState {
                endpoints: BoundedFifoCache::new(8),
                preferred: None,
            }),
            last_snapshot_timing: RwLock::new(None),
        }
    }

    /// Loads persisted 12-hour 1-minute native pool-quote anchors from `quote_ring_12h.json`
    /// (`Vec<(token_address, pool_address, Vec<(epoch, native_quote_price)>)>`) so `quote_pos_12h`
    /// and `quote_runup_12h_pct` stay warm across daemon restarts with zero network latency.
    pub fn load_quote_ring_12h_from_path(&self, path: &std::path::Path, now: f64) {
        if !now.is_finite() || now <= 0.0 {
            return;
        }
        let Ok(raw) = std::fs::read(path) else {
            return;
        };
        let Ok(rows) = serde_json::from_slice::<PersistedQuoteRing>(&raw) else {
            return;
        };
        let Ok(mut ring_map) = self.quote_ring_12h.lock() else {
            return;
        };
        for (tok, pool, pts) in rows.into_iter().take(512) {
            if tok.is_empty() || pool.is_empty() {
                continue;
            }
            let mut valid: Vec<(f64, f64)> = pts
                .into_iter()
                .filter(|&(t, q)| {
                    t.is_finite()
                        && t > 0.0
                        && (-60.0..=43_200.0).contains(&(now - t))
                        && q.is_finite()
                        && q > 0.0
                })
                .collect();
            if valid.is_empty() {
                continue;
            }
            valid.sort_by(|a, b| a.0.total_cmp(&b.0));
            valid.dedup_by(|b, a| (b.0 - a.0).abs() < 30.0);
            if valid.len() > 720 {
                let drop_n = valid.len() - 720;
                valid.drain(0..drop_n);
            }
            ring_map.insert((tok, pool), VecDeque::from(valid));
        }
    }

    /// Atomically persists the bounded 12-hour 1-minute native pool-quote ring buffer to disk.
    pub fn save_quote_ring_12h_to_path(&self, path: &std::path::Path, now: f64) {
        if !now.is_finite() || now <= 0.0 {
            return;
        }
        let snapshot: PersistedQuoteRing = {
            let Ok(ring_map) = self.quote_ring_12h.lock() else {
                return;
            };
            ring_map
                .iter()
                .filter_map(|((tok, pool), dq)| {
                    let pts: Vec<(f64, f64)> = dq
                        .iter()
                        .copied()
                        .filter(|&(t, q)| (-60.0..=43_200.0).contains(&(now - t)) && q > 0.0)
                        .collect();
                    (!pts.is_empty()).then(|| (tok.clone(), pool.clone(), pts))
                })
                .collect()
        };
        if snapshot.is_empty() {
            return;
        }
        if let Some(parent) = path.parent() {
            if !parent.as_os_str().is_empty() {
                let _ = std::fs::create_dir_all(parent);
            }
        }
        if let Ok(bytes) = serde_json::to_vec(&snapshot) {
            let _ = crate::io_uring_writer::write_path_atomic(path, &bytes);
        }
    }

    #[inline]
    fn pool_kind_from_owner(owner: &str) -> Option<i32> {
        match owner {
            PUMPSWAP_PROGRAM => Some(1),
            RAYDIUM_CPMM_PROGRAM => Some(2),
            ORCA_WHIRLPOOL_PROGRAM => Some(3),
            RAYDIUM_AMM_V4_PROGRAM => Some(4),
            _ => None,
        }
    }

    #[inline]
    fn token_owner_code(owner: &str) -> i32 {
        match owner {
            SPL_TOKEN_PROGRAM => 1,
            TOKEN_2022_PROGRAM => 2,
            _ => 0,
        }
    }

    pub fn decode_account_base64(account: &Value) -> Result<(String, Vec<u8>), String> {
        if account.is_null()
            || account
                .get("executable")
                .and_then(Value::as_bool)
                .unwrap_or(false)
        {
            return Err("missing or executable account".to_string());
        }
        let owner = account
            .get("owner")
            .and_then(Value::as_str)
            .ok_or_else(|| "missing account owner".to_string())?
            .to_string();
        let data = account
            .get("data")
            .and_then(Value::as_array)
            .ok_or_else(|| "missing data array".to_string())?;
        if data.len() != 2 || data[1].as_str() != Some("base64") {
            return Err("expected base64 account data".to_string());
        }
        let b64_str = data[0]
            .as_str()
            .ok_or_else(|| "invalid base64 string".to_string())?;
        let raw = BASE64_STD
            .decode(b64_str.trim())
            .map_err(|e| format!("base64 decode error: {e}"))?;
        Ok((owner, raw))
    }

    /// Read-only diagnostics use the same configured routing and complete
    /// snapshot validation. A caller-supplied watermark does not create a quote
    /// or alter the pool/account history used by trading.
    pub fn diagnostic_rpc_snapshot(
        &self,
        pubkeys: &[String],
        min_slot: u64,
    ) -> Result<(u64, Vec<Value>, f64), String> {
        self.rpc_snapshot(pubkeys, min_slot)
    }

    fn rpc_snapshot(
        &self,
        pubkeys: &[String],
        min_slot: u64,
    ) -> Result<(u64, Vec<Value>, f64), String> {
        let mut endpoints: Vec<&str> = vec![self.rpc_url.as_str()];
        if self.rpc_url.starts_with("https://") {
            for fallback in [
                DEFAULT_SOLANA_PUBLICNODE_RPC_URL,
                "https://api.mainnet-beta.solana.com",
            ] {
                if !endpoints.contains(&fallback) {
                    endpoints.push(fallback);
                }
            }
        }
        self.rpc_snapshot_from_endpoints(pubkeys, min_slot, &endpoints)
    }

    fn begin_rpc_attempt(&self, url: &str) -> bool {
        let mut routing = self.rpc_routing.lock().expect("RPC routing lock");
        let key = url.to_string();
        let mut state = routing.endpoints.get(&key).cloned().unwrap_or_default();
        if state
            .auth_cooldown_until
            .is_some_and(|until| Instant::now() < until)
            || (!state.validated && state.probe_in_flight)
        {
            return false;
        }
        // Only unknown or recovering endpoints need a single-flight probe.
        // Already validated healthy endpoints retain normal worker concurrency.
        if !state.validated {
            state.probe_in_flight = true;
        }
        routing.endpoints.insert(key, state);
        true
    }

    fn finish_rpc_attempt(&self, url: &str, accepted: bool, authorization_denied: bool) {
        let mut routing = self.rpc_routing.lock().expect("RPC routing lock");
        let key = url.to_string();
        let mut state = routing.endpoints.get(&key).cloned().unwrap_or_default();
        state.probe_in_flight = false;
        let now = Instant::now();
        if authorization_denied {
            state.validated = false;
            state.auth_cooldown_until = Some(now + RPC_AUTH_COOLDOWN);
            if routing.preferred.as_deref() == Some(url) {
                routing.preferred = None;
            }
        } else if accepted && state.auth_cooldown_until.is_none_or(|until| until <= now) {
            // An older in-flight success must not clear a newer explicit denial.
            state.validated = true;
            state.auth_cooldown_until = None;
            routing.preferred = Some(key.clone());
        }
        // Transport, malformed responses and slot errors retain their previous
        // retry semantics; only explicit HTTP401/403 receive this cooldown.
        routing.endpoints.insert(key, state);
    }

    fn rpc_snapshot_from_endpoints(
        &self,
        pubkeys: &[String],
        min_slot: u64,
        endpoints: &[&str],
    ) -> Result<(u64, Vec<Value>, f64), String> {
        if pubkeys.is_empty() || pubkeys.len() > 100 {
            return Err("snapshot requires 1..=100 accounts".to_string());
        }
        let snapshot_started = Instant::now();
        let mut timing = RpcSnapshotTiming {
            account_count: pubkeys.len(),
            minimum_context_slot: min_slot,
            attempted_endpoints: 0,
            skipped_endpoints: 0,
            total_elapsed_ms: 0.0,
            successful_attempt_ms: None,
            successful_endpoint_index: None,
            last_failure: None,
        };
        let mut opts = json!({
            "encoding": "base64",
            "commitment": "processed"
        });
        if min_slot > 0 {
            opts["minContextSlot"] = json!(min_slot);
        }
        let payload = json!({
            "jsonrpc": "2.0",
            "id": 1,
            "method": "getMultipleAccounts",
            "params": [pubkeys, opts]
        });
        let payload_str = payload.to_string();
        let preferred = self
            .rpc_routing
            .lock()
            .expect("RPC routing lock")
            .preferred
            .clone();
        let mut order: Vec<usize> = (0..endpoints.len()).collect();
        if let Some(index) = preferred
            .as_deref()
            .and_then(|url| endpoints.iter().position(|entry| *entry == url))
        {
            order.remove(index);
            order.insert(0, index);
        }
        let mut last_err = "RPC endpoints cooling down or probing".to_string();
        for index in order {
            let url = endpoints[index];
            if !self.begin_rpc_attempt(url) {
                timing.skipped_endpoints += 1;
                continue;
            }
            timing.attempted_endpoints += 1;
            let request_started_at = now_epoch_seconds();
            let t0 = Instant::now();
            let mut authorization_denied = false;
            let mut failure = RpcFailureDiagnostic {
                endpoint_index: index,
                category: "transport",
                http_status: None,
                rpc_error_code: None,
                returned_slot: None,
            };
            // Routing locks never span HTTP or JSON parsing. Only a complete,
            // validated RPC response can become the preferred endpoint.
            let result = (|| {
                let response = self
                    .agent
                    .post(url)
                    .set("Content-Type", "application/json")
                    .send_string(&payload_str)
                    .map_err(|error| match error {
                        ureq::Error::Status(status, _) => {
                            authorization_denied = matches!(status, 401 | 403);
                            failure.category = "http_status";
                            failure.http_status = Some(status);
                            format!("HTTP {status}")
                        }
                        ureq::Error::Transport(error) => format!("transport {:?}", error.kind()),
                    })?;
                let resp = response.into_json::<Value>().map_err(|_| {
                    failure.category = "invalid_json";
                    "invalid RPC JSON".to_string()
                })?;
                if let Some(error) = resp.get("error") {
                    failure.category = "rpc_error";
                    failure.rpc_error_code = error.get("code").and_then(Value::as_i64);
                    // Agave's MinContextSlotNotReached exposes only a numeric
                    // bank context here. Never retain arbitrary provider data.
                    if failure.rpc_error_code == Some(-32016) {
                        failure.returned_slot = error
                            .get("data")
                            .and_then(|data| data.get("contextSlot"))
                            .and_then(Value::as_u64);
                    }
                    return Err("RPC snapshot returned error".to_string());
                }
                let result = resp.get("result").ok_or_else(|| {
                    failure.category = "missing_result";
                    "missing RPC result".to_string()
                })?;
                let slot = result
                    .get("context")
                    .and_then(|c| c.get("slot"))
                    .and_then(Value::as_u64)
                    .ok_or_else(|| {
                        failure.category = "missing_context_slot";
                        "missing RPC slot".to_string()
                    })?;
                if slot < min_slot {
                    failure.category = "context_slot_regressed";
                    failure.returned_slot = Some(slot);
                    return Err("RPC slot regressed".to_string());
                }
                let values = result
                    .get("value")
                    .and_then(Value::as_array)
                    .cloned()
                    .ok_or_else(|| {
                        failure.category = "missing_account_values";
                        "missing RPC account values".to_string()
                    })?;
                if values.len() != pubkeys.len() {
                    failure.category = "account_count_mismatch";
                    return Err("RPC account count mismatch".to_string());
                }
                Ok((slot, values))
            })();
            self.finish_rpc_attempt(url, result.is_ok(), authorization_denied);
            match result {
                Ok((slot, values)) => {
                    let attempt_ms = t0.elapsed().as_secs_f64() * 1000.0;
                    let rtt_hundredths = (attempt_ms * 100.0).round() as u64;
                    if rtt_hundredths > 0 {
                        self.last_rtt_ms.store(rtt_hundredths, Ordering::Relaxed);
                    }
                    timing.total_elapsed_ms = snapshot_started.elapsed().as_secs_f64() * 1000.0;
                    timing.successful_attempt_ms = Some(attempt_ms);
                    timing.successful_endpoint_index = Some(index);
                    *self.last_snapshot_timing.write().expect("RPC timing lock") = Some(timing);
                    return Ok((slot, values, request_started_at));
                }
                Err(error) => {
                    timing.last_failure = Some(failure);
                    last_err = error;
                }
            }
        }
        timing.total_elapsed_ms = snapshot_started.elapsed().as_secs_f64() * 1000.0;
        *self.last_snapshot_timing.write().expect("RPC timing lock") = Some(timing);
        Err(last_err)
    }

    fn discover_pool_vault_metadata(&self, items: &[DiscoveredTokenCandidate]) {
        for chunk in items.chunks(24) {
            let pool_keys: Vec<String> = chunk.iter().map(|c| c.pool_address.clone()).collect();
            let (_, accounts, _) = match self.rpc_snapshot(&pool_keys, 0) {
                Ok(res) => res,
                Err(_) => continue,
            };
            let mut decoded_candidates = Vec::new();
            for (cand, acc) in chunk.iter().zip(accounts.iter()) {
                let (owner, raw) = match Self::decode_account_base64(acc) {
                    Ok(v) => v,
                    Err(e) => {
                        if let Ok(mut errs) = self.last_errors.write() {
                            errs.insert(cand.pool_address.clone(), e);
                        }
                        continue;
                    }
                };
                let kind = match Self::pool_kind_from_owner(&owner) {
                    Some(k) => k,
                    None => {
                        if let Ok(mut errs) = self.last_errors.write() {
                            errs.insert(
                                cand.pool_address.clone(),
                                "unsupported pool owner (including V4/ZeroFi)".to_string(),
                            );
                        }
                        continue;
                    }
                };
                let pool_c = crate::solana_oracle::decode_pool(&raw, kind);
                if pool_c.status != 0 {
                    if let Ok(mut errs) = self.last_errors.write() {
                        errs.insert(
                            cand.pool_address.clone(),
                            "invalid pool account layout".to_string(),
                        );
                    }
                    continue;
                }
                let keys = [
                    b58encode(&pool_c.keys[0]),
                    b58encode(&pool_c.keys[1]),
                    b58encode(&pool_c.keys[2]),
                    b58encode(&pool_c.keys[3]),
                ];
                if cand.token_address != keys[0] && cand.token_address != keys[1] {
                    if let Ok(mut errs) = self.last_errors.write() {
                        errs.insert(
                            cand.pool_address.clone(),
                            "requested token is not a pool mint".to_string(),
                        );
                    }
                    continue;
                }
                decoded_candidates.push((cand.pool_address.clone(), kind, keys, raw));
            }
            if decoded_candidates.is_empty() {
                continue;
            }
            let mut seen = HashSet::new();
            let mint_pubkeys: Vec<String> = {
                let cache = self.mint_decimals_cache.read().expect("mint cache lock");
                decoded_candidates
                    .iter()
                    .flat_map(|(_, _, keys, _)| [keys[0].clone(), keys[1].clone()])
                    .filter(|key| !cache.contains_key(key) && seen.insert(key.clone()))
                    .collect()
            };
            if !mint_pubkeys.is_empty() {
                let Ok((_, accounts, _)) = self.rpc_snapshot(&mint_pubkeys, 0) else {
                    continue;
                };
                let mut cache = self.mint_decimals_cache.write().expect("mint cache lock");
                for (key, account) in mint_pubkeys.iter().zip(&accounts) {
                    let Ok((owner, raw)) = Self::decode_account_base64(account) else {
                        continue;
                    };
                    let token =
                        crate::solana_oracle::token(&raw, Self::token_owner_code(&owner), false);
                    if token.status == 0 {
                        cache.insert(key.clone(), token.decimals);
                    }
                }
            }
            let mints = self.mint_decimals_cache.read().expect("mint cache lock");
            let mut cache = self.pool_meta_cache.write().expect("pool cache lock");
            for (pool_addr, kind, keys, pool_raw) in decoded_candidates {
                if let (Some(&d0), Some(&d1)) = (mints.get(&keys[0]), mints.get(&keys[1])) {
                    cache.insert(
                        pool_addr,
                        CachedPoolMetadata {
                            kind,
                            keys,
                            decimals: [d0, d1],
                            pool_raw,
                        },
                    );
                }
            }
        }
    }

    ///Evaluates a single pool + vault observation against the 5-minute (`300.0s`) rolling reserve & swap delta tape.
    fn record_pool_observation(
        &self,
        input: PoolObservationInput<'_>,
    ) -> Result<PoolTapeObservation, String> {
        self.record_pool_observation_guarded(input, None)
    }

    fn record_pool_observation_guarded(
        &self,
        input: PoolObservationInput<'_>,
        rpc_requirement: Option<&RpcPoolRequirement>,
    ) -> Result<PoolTapeObservation, String> {
        let PoolObservationInput {
            cand,
            meta,
            pool_raw,
            global_config_raw,
            fee_config_raw,
            base_mint_raw,
            v0_raw,
            v0_owner,
            v1_raw,
            v1_owner,
            sol_price_usd,
            sol_price_observed_at_epoch,
            slot,
            cabal_slots_delta,
            now,
            received_at_epoch,
        } = input;
        if rpc_requirement
            .is_some_and(|requirement| requirement.observed_slot.is_some_and(|seen| slot <= seen))
        {
            return Err("RPC snapshot below pool slot requirement".into());
        }
        if !now.is_finite()
            || !received_at_epoch.is_finite()
            || now <= 0.0
            || !(-0.5..=crate::config::MAX_TAPE_STALENESS_SECONDS)
                .contains(&(received_at_epoch - now))
        {
            return Err("stale or invalid pool observation time".into());
        }
        let actual_pool = crate::solana_oracle::decode_pool(pool_raw, meta.kind);
        if actual_pool.status != 0 {
            return Err("invalid pool layout".to_string());
        }
        let actual_keys = [
            b58encode(&actual_pool.keys[0]),
            b58encode(&actual_pool.keys[1]),
            b58encode(&actual_pool.keys[2]),
            b58encode(&actual_pool.keys[3]),
        ];
        if actual_keys != meta.keys
            || (meta.kind == 2 && pool_raw.get(8..40) != meta.pool_raw.get(8..40))
        {
            if let Ok(mut cache) = self.pool_meta_cache.write() {
                cache.remove(&cand.pool_address);
            }
            return Err("pool metadata changed".to_string());
        }

        let v0 = crate::solana_oracle::token(v0_raw, v0_owner, true);
        let v1 = crate::solana_oracle::token(v1_raw, v1_owner, true);
        if v0.status != 0 || v1.status != 0 {
            return Err("invalid token vault account".to_string());
        }
        if b58encode(&v0.mint) != meta.keys[0] || b58encode(&v1.mint) != meta.keys[1] {
            return Err("vault mint mismatch".to_string());
        }

        let token_index = if cand.token_address == meta.keys[0] {
            0
        } else if cand.token_address == meta.keys[1] {
            1
        } else {
            return Err("requested token is not a pool mint".to_string());
        };
        let quote_mint = &meta.keys[1 - (token_index as usize)];
        let quote_observed_at = if quote_mint == WSOL_MINT {
            if !sol_price_observed_at_epoch.is_finite()
                || sol_price_observed_at_epoch <= 0.0
                || !(-0.5..=crate::config::MAX_TAPE_STALENESS_SECONDS)
                    .contains(&(received_at_epoch - sol_price_observed_at_epoch))
            {
                return Err("stale or invalid SOL/USD conversion".into());
            }
            now.min(sol_price_observed_at_epoch)
        } else {
            now
        };
        let quote_usd = if quote_mint == WSOL_MINT {
            sol_price_usd
        } else if quote_mint == USDC_MINT {
            1.0
        } else {
            0.0
        };
        if quote_usd <= 0.0 || !quote_usd.is_finite() {
            return Err("unsupported quote mint or non-positive quote price".to_string());
        }

        let price_c = crate::solana_oracle::price(
            pool_raw,
            meta.kind,
            [v0.amount, v1.amount],
            meta.decimals,
            token_index,
            quote_usd,
            now,
        );
        if price_c.status != 0 {
            return Err("invalid pool price calculation".to_string());
        }

        // Lock order is always rolling -> account cache when both are held.
        // RPC checks and mutation are atomic against both other RPC commits
        // and newly received partial pushes. Push observations retain their
        // transaction-based same-slot semantics.
        let mut rolling = self.rolling_tape.lock().expect("rolling_tape lock");
        let key = (cand.pool_address.clone(), cand.token_address.clone());
        let rpc_cache =
            rpc_requirement.map(|_| self.account_raw_cache.read().expect("account cache lock"));
        if let Some(requirement) = rpc_requirement {
            if rolling.get(&key).is_some_and(|rec| slot <= rec.slot) {
                return Err("RPC snapshot not newer than current pool observation".into());
            }
            let cache = rpc_cache.as_ref().expect("RPC cache guard");
            if requirement
                .keys
                .iter()
                .any(|key| cache.get(key).is_some_and(|account| account.slot >= slot))
            {
                return Err("RPC snapshot overtaken by account updates".into());
            }
        }
        rolling.retain(|_, rec| now - rec.time <= 960.0);
        let ring_key = key.clone();
        let rec = rolling.entry(key).or_insert_with(|| RollingPoolRecord {
            samples: Vec::new(),
            samples_15m: Vec::new(),
            quote_samples: Vec::new(),
            quote_samples_15m: Vec::new(),
            events: Vec::new(),
            swap_flows: Vec::new(),
            quote_ui: price_c.quote_amount,
            token_ui: price_c.token_amount,
            time: now,
            slot,
        });
        if slot < rec.slot || now < rec.time {
            return Err("stale snapshot".into());
        }
        let pre_quote_usd = (rec.quote_ui * quote_usd).max(1.0);
        let dq = price_c.quote_amount - rec.quote_ui;
        let dt = price_c.token_amount - rec.token_ui;
        rec.events.retain(|e| (0.0..=300.0).contains(&(now - e.0)));
        rec.swap_flows
            .retain(|f| (0.0..=300.0).contains(&(now - f.time)));
        if dq * dt < 0.0 && (dq * quote_usd).abs() >= 5.0 {
            let side = if dq > 0.0 { 1 } else { -1 };
            let swap_usd = (dq * quote_usd).abs();
            let reserve_pct = (swap_usd / pre_quote_usd) * 100.0;
            rec.events.push((now, side));
            rec.swap_flows.push(PoolSwapFlow {
                time: now,
                side,
                notional_usd: swap_usd,
                reserve_pct,
                slot,
            });
        }
        let native_quote_price = price_c.price / quote_usd;
        let price_time_valid = rec.remember_price(quote_observed_at, price_c.price);
        let quote_price_valid = rec.remember_quote_price(now, native_quote_price);
        rec.quote_ui = price_c.quote_amount;
        rec.token_ui = price_c.token_amount;
        rec.time = now;
        rec.slot = slot;
        drop(rpc_cache);

        let (quote_pos_12h, quote_runup_12h_pct) = if now.is_finite()
            && now > 0.0
            && native_quote_price.is_finite()
            && native_quote_price > 0.0
        {
            let mut ring_map = self
                .quote_ring_12h
                .lock()
                .expect("quote_ring_12h lock poisoned");
            ring_map.retain(|_, dq| {
                dq.back()
                    .is_some_and(|&(t, _)| (-60.0..=43_200.0).contains(&(now - t)))
            });
            if !ring_map.contains_key(&ring_key) && ring_map.len() >= 512 {
                if let Some(oldest_k) = ring_map
                    .iter()
                    .min_by(|a, b| {
                        let ta = a.1.back().map_or(0.0, |x| x.0);
                        let tb = b.1.back().map_or(0.0, |x| x.0);
                        ta.total_cmp(&tb)
                    })
                    .map(|(k, _)| k.clone())
                {
                    ring_map.remove(&oldest_k);
                }
            }
            let dq = ring_map.entry(ring_key).or_default();
            while dq.front().is_some_and(|&(t, _)| now - t > 43_200.0) || dq.len() > 720 {
                dq.pop_front();
            }
            match dq.back_mut() {
                None => dq.push_back((now, native_quote_price)),
                Some(back) if now - back.0 >= 60.0 => dq.push_back((now, native_quote_price)),
                Some(back) if (now - back.0).abs() <= 1e-9 => back.1 = native_quote_price,
                Some(_) => {}
            }
            let span_12h = dq.front().map_or(0.0, |&(t0, _)| (now - t0).max(0.0));
            if span_12h >= 3_600.0 {
                let mut q_lo = native_quote_price;
                let mut q_hi = native_quote_price;
                for &(_, q_hist) in dq.iter() {
                    if q_hist.is_finite() && q_hist > 0.0 {
                        q_lo = q_lo.min(q_hist);
                        q_hi = q_hi.max(q_hist);
                    }
                }
                let pos12 = if q_hi > q_lo {
                    Some(((native_quote_price - q_lo) / (q_hi - q_lo)).clamp(0.0, 1.0))
                } else {
                    Some(0.5)
                };
                let run12 = (q_lo > 0.0).then(|| (native_quote_price / q_lo - 1.0) * 100.0);
                (pos12, run12)
            } else {
                (None, None)
            }
        } else {
            (None, None)
        };

        let momentum_10s = price_time_valid
            .then(|| rec.momentum_10s(quote_observed_at, price_c.price))
            .flatten();
        let momentum_10s_quote_pct = quote_price_valid
            .then(|| rec.quote_momentum_10s(now, native_quote_price))
            .flatten();
        let b5 = cand.buys_5m as f64;
        let s5 = cand.sells_5m as f64;
        let dex_bs5 = if b5 > 0.0 || s5 > 0.0 {
            ((b5 + 1.0) / (s5 + 1.0) * 100.0).round() / 100.0
        } else {
            1.0
        };
        // Deterministic 0..=2 slot MEV round-trip sandwich / wash cancellation (Capponi, Jia & Yu
        // 2025 RFS; Adams, Chan, Markovich & Wan 2024): strip opposite-side +/-6% symmetric legs
        // executing within <=2 slots and <=1.6s so Jito back-runs cannot falsely trigger whale-sell
        // lockouts or invert `last_event_is_buy`.
        let n_swaps = rec.swap_flows.len();
        let mut matched_mev = vec![false; n_swaps];
        for j in 0..n_swaps {
            let fj = &rec.swap_flows[j];
            if fj.slot == 0 || fj.notional_usd < 50.0 || !(0.0..=300.0).contains(&(now - fj.time)) {
                continue;
            }
            let mut best_i: Option<(usize, f64)> = None;
            for i in (0..j).rev() {
                let fi = &rec.swap_flows[i];
                if fj.slot.saturating_sub(fi.slot) > 2 || fj.time - fi.time > 1.6 {
                    break;
                }
                if matched_mev[i] || fi.slot == 0 || fi.notional_usd < 50.0 || fi.side == fj.side {
                    continue;
                }
                let max_v = fi.notional_usd.max(fj.notional_usd);
                let rel_diff = (fi.notional_usd - fj.notional_usd).abs() / max_v;
                if rel_diff <= 0.06 && best_i.is_none_or(|(_, best_d)| rel_diff < best_d) {
                    best_i = Some((i, rel_diff));
                }
            }
            if let Some((i, _)) = best_i {
                matched_mev[i] = true;
                matched_mev[j] = true;
            }
        }
        let events_aligned = rec.events.len() == n_swaps;
        // Exponential event-flow proxy, plus volume-weighted whale flow metrics.
        let (mut hawkes_buy, mut hawkes_sell) = (0.0, 0.0);
        for (idx, &(time, side)) in rec.events.iter().enumerate() {
            if events_aligned && matched_mev[idx] {
                continue;
            }
            let w = (-(now - time) / 60.0).exp();
            if side > 0 {
                hawkes_buy += w;
            } else {
                hawkes_sell += w;
            }
        }
        let (mut vw_buy, mut vw_sell) = (0.0, 0.0);
        let mut latest_whale_buy_usd = 0.0f64;
        let mut latest_whale_buy_reserve_pct = 0.0f64;
        let mut whale_net_flow_60s_usd = 0.0f64;
        let mut whale_net_reserve_pct_60s = 0.0f64;
        let mut whale_buys_60s = 0u32;
        let mut whale_sells_60s = 0u32;
        let mut whale_net_flow_180s_usd = 0.0f64;
        let mut whale_buys_180s = 0u32;
        let mut whale_sells_180s = 0u32;
        let mut gross_buy_60s_usd = 0.0f64;
        let mut gross_sell_60s_usd = 0.0f64;
        for (idx, flow) in rec.swap_flows.iter().enumerate() {
            if matched_mev[idx] {
                continue;
            }
            let age = now - flow.time;
            if !(0.0..=300.0).contains(&age) {
                continue;
            }
            if age <= 60.0 {
                if flow.side > 0 {
                    gross_buy_60s_usd += flow.notional_usd;
                } else {
                    gross_sell_60s_usd += flow.notional_usd;
                }
            }
            let size_w = (flow.notional_usd / 250.0).sqrt().clamp(0.35, 6.0);
            let decay_w = size_w * (-age / 45.0).exp();
            if flow.side > 0 {
                vw_buy += decay_w;
            } else {
                vw_sell += decay_w;
            }
            let is_whale_swap = flow.notional_usd >= 1_000.0 || flow.reserve_pct >= 0.50;
            if age <= 180.0 && is_whale_swap {
                if flow.side > 0 {
                    whale_buys_180s = whale_buys_180s.saturating_add(1);
                    whale_net_flow_180s_usd += flow.notional_usd;
                } else {
                    whale_sells_180s = whale_sells_180s.saturating_add(1);
                    whale_net_flow_180s_usd -= flow.notional_usd;
                }
            }
            if age <= 60.0 && is_whale_swap {
                if flow.side > 0 {
                    whale_buys_60s = whale_buys_60s.saturating_add(1);
                    whale_net_flow_60s_usd += flow.notional_usd;
                    whale_net_reserve_pct_60s += flow.reserve_pct;
                } else {
                    whale_sells_60s = whale_sells_60s.saturating_add(1);
                    whale_net_flow_60s_usd -= flow.notional_usd;
                    whale_net_reserve_pct_60s -= flow.reserve_pct;
                }
            }
            if age <= 12.0
                && flow.side > 0
                && is_whale_swap
                && flow.notional_usd >= latest_whale_buy_usd
            {
                latest_whale_buy_usd = flow.notional_usd;
                latest_whale_buy_reserve_pct = flow.reserve_pct;
            }
        }
        let is_unindexed = !cand.discovery_source.has_indexed_market_data();
        let hawkes_ratio = (hawkes_buy + 1.0) / (hawkes_sell + 1.0);
        let vw_hawkes_ratio = if rec.swap_flows.is_empty() {
            hawkes_ratio
        } else {
            (vw_buy + 1.0) / (vw_sell + 1.0)
        };
        let w_chain = if is_unindexed {
            1.0
        } else {
            (rec.events.len() as f64 * 0.15).min(0.60)
        };
        let bs5 = dex_bs5 * (1.0 - w_chain) + vw_hawkes_ratio * w_chain;
        let short_drift_pct = momentum_10s.map(|measured| measured.return_pct);
        let peak_60s = rec
            .samples
            .iter()
            .filter(|(time, _)| (0.0..=60.0).contains(&(quote_observed_at - time)))
            .map(|(_, price)| *price)
            .fold(price_c.price, f64::max);
        let peak_60s_dd_pct = (price_c.price / peak_60s - 1.0) * 100.0;
        let sample_span_secs = rec
            .samples
            .first()
            .map(|(t, _)| (quote_observed_at - *t).max(0.0))
            .unwrap_or(0.0);
        let geyser_flow_confirmed = !is_unindexed
            || (rec.events.len() >= 3
                && sample_span_secs >= 12.0
                && hawkes_buy >= hawkes_sell * 1.8);
        let micro_reversal =
            short_drift_pct.is_some_and(|change| change < -0.45) || peak_60s_dd_pct < -1.20;
        let last_event_is_buy = if events_aligned {
            rec.events
                .iter()
                .enumerate()
                .rev()
                .find(|&(idx, _)| !matched_mev[idx])
                .is_none_or(|(_, &(_, side))| side > 0)
        } else {
            rec.events.last().is_none_or(|&(_, side)| side > 0)
        };
        let near_recent_high =
            short_drift_pct.is_some_and(|change| change >= 0.0) && peak_60s_dd_pct >= -0.35;
        let volume_flow_positive = if rec.swap_flows.is_empty() {
            hawkes_buy > hawkes_sell
        } else {
            hawkes_buy > hawkes_sell && vw_buy > vw_sell
        };
        let entry_flow_confirmed = !micro_reversal
            && volume_flow_positive
            && last_event_is_buy
            && near_recent_high
            && geyser_flow_confirmed;
        let peak_300s = rec
            .samples
            .iter()
            .filter(|(time, _)| (0.0..=300.0).contains(&(quote_observed_at - time)))
            .map(|(_, price)| *price)
            .fold(price_c.price, f64::max);
        let low_60s = rec
            .samples
            .iter()
            .filter(|(time, _)| (0.0..=60.0).contains(&(quote_observed_at - time)))
            .map(|(_, price)| *price)
            .fold(price_c.price, f64::min);
        let peak_900s = rec
            .samples_15m
            .iter()
            .filter(|(time, _)| (0.0..=900.0).contains(&(quote_observed_at - time)))
            .map(|(_, price)| *price)
            .fold(peak_300s, f64::max);
        let low_900s = rec
            .samples_15m
            .iter()
            .filter(|(time, _)| (0.0..=900.0).contains(&(quote_observed_at - time)))
            .map(|(_, price)| *price)
            .fold(low_60s, f64::min)
            .max(1e-18);
        let sample_span_15m_seconds = rec
            .samples_15m
            .first()
            .map(|(t, _)| (quote_observed_at - *t).max(sample_span_secs))
            .unwrap_or(sample_span_secs);
        let drawdown_5m_pct = (price_c.price / peak_300s - 1.0) * 100.0;
        let drawdown_15m_pct = (price_c.price / peak_900s - 1.0) * 100.0;
        let range_15m_pct = (peak_900s / low_900s - 1.0) * 100.0;
        let bounce_60s_pct = (price_c.price / low_60s - 1.0) * 100.0;
        // Pre-breakout [quote_observed_at - 900s, quote_observed_at - 60s] USD coil range
        // (Christensen, Oomen & Reno 2022 JoE): excludes the active [t-60s, t] breakout candle so
        // a valid whale breakout never inflates its own 15m coil width and self-disqualifies.
        let pre_coil_range_15m_pct = if sample_span_15m_seconds >= 540.0 {
            let mut u_hi = 0.0f64;
            let mut u_lo = f64::INFINITY;
            for &(t, p) in &rec.samples_15m {
                let age = quote_observed_at - t;
                if (60.0..=900.0).contains(&age) && p > 0.0 {
                    u_hi = u_hi.max(p);
                    u_lo = u_lo.min(p);
                }
            }
            (u_lo.is_finite() && u_lo > 0.0 && u_hi >= u_lo).then(|| (u_hi / u_lo - 1.0) * 100.0)
        } else {
            None
        };
        let quote_span_secs = rec
            .quote_samples
            .first()
            .map(|(t, _)| (now - *t).max(0.0))
            .unwrap_or(0.0);
        let (
            bounce_60s_quote_pct,
            drawdown_15m_quote_pct,
            range_15m_quote_pct,
            pre_coil_range_15m_quote_pct,
            pre_coil_range_5m_quote_pct,
            return_5m_quote_pct,
            bipower_continuity_5m,
        ) = if quote_span_secs >= 10.0 && native_quote_price.is_finite() && native_quote_price > 0.0
        {
            let q_low_60s = rec
                .quote_samples
                .iter()
                .filter(|(time, _)| (0.0..=60.0).contains(&(now - time)))
                .map(|(_, p)| *p)
                .fold(native_quote_price, f64::min)
                .max(1e-18);
            let q_peak_300s = rec
                .quote_samples
                .iter()
                .filter(|(time, _)| (0.0..=300.0).contains(&(now - time)))
                .map(|(_, p)| *p)
                .fold(native_quote_price, f64::max);
            let q_peak_900s = rec
                .quote_samples_15m
                .iter()
                .filter(|(time, _)| (0.0..=900.0).contains(&(now - time)))
                .map(|(_, p)| *p)
                .fold(q_peak_300s, f64::max);
            let q_low_900s = rec
                .quote_samples_15m
                .iter()
                .filter(|(time, _)| (0.0..=900.0).contains(&(now - time)))
                .map(|(_, p)| *p)
                .fold(q_low_60s, f64::min)
                .max(1e-18);
            let q_span_15m = rec
                .quote_samples_15m
                .first()
                .map(|(t, _)| (now - *t).max(quote_span_secs))
                .unwrap_or(quote_span_secs);
            let pre_q_rng = if q_span_15m >= 540.0 {
                let mut q_hi = 0.0f64;
                let mut q_lo = f64::INFINITY;
                for &(t, p) in &rec.quote_samples_15m {
                    let age = now - t;
                    if (60.0..=900.0).contains(&age) && p > 0.0 {
                        q_hi = q_hi.max(p);
                        q_lo = q_lo.min(p);
                    }
                }
                (q_lo.is_finite() && q_lo > 0.0 && q_hi >= q_lo)
                    .then(|| (q_hi / q_lo - 1.0) * 100.0)
            } else {
                None
            };
            let pre_q_5m_rng = if q_span_15m >= 240.0 {
                let mut q5_hi = 0.0f64;
                let mut q5_lo = f64::INFINITY;
                for &(t, p) in &rec.quote_samples_15m {
                    let age = now - t;
                    if (60.0..=300.0).contains(&age) && p > 0.0 {
                        q5_hi = q5_hi.max(p);
                        q5_lo = q5_lo.min(p);
                    }
                }
                (q5_lo.is_finite() && q5_lo > 0.0 && q5_hi >= q5_lo)
                    .then(|| (q5_hi / q5_lo - 1.0) * 100.0)
            } else {
                None
            };
            let r5m_q = if q_span_15m >= 240.0 {
                rec.quote_samples_15m
                    .iter()
                    .rev()
                    .find(|(t, _)| now - *t >= 285.0)
                    .or_else(|| rec.quote_samples_15m.first())
                    .filter(|(_, p)| *p > 0.0)
                    .map(|(_, p)| (native_quote_price / *p - 1.0) * 100.0)
            } else {
                None
            };
            // Zero-return-invariant 5m Non-Jump Continuity (Kolokolov & Reno 2024 JBES; Corsi,
            // Pirino & Reno 2010 JoE): evaluate `(1 - max(u^2)/sum(u^2)) * |sum(u)|/sum(|u|)` over
            // non-trivial (>=2 bps) quote-reserve revisions. Completely invariant to quiet 5s
            // intervals (`u = 0`), while rejecting both 1-swap jumps and 2-swap consecutive split
            // spikes (where `nz_cnt <= 2` or `1 - J_max <= 0.50`).
            let mut anchor_p: Option<f64> = None;
            let mut sum_u = 0.0f64;
            let mut sum_abs_u = 0.0f64;
            let mut sum_u2 = 0.0f64;
            let mut max_u2 = 0.0f64;
            let mut nz_cnt = 0usize;
            for &(t, p) in &rec.quote_samples_15m {
                if (0.0..=300.0).contains(&(now - t)) && p > 0.0 {
                    if let Some(p0) = anchor_p {
                        let u = (p / p0).ln();
                        if u.abs() >= 2e-4 {
                            let u2 = u * u;
                            sum_u += u;
                            sum_abs_u += u.abs();
                            sum_u2 += u2;
                            max_u2 = max_u2.max(u2);
                            nz_cnt += 1;
                            anchor_p = Some(p);
                        }
                    } else {
                        anchor_p = Some(p);
                    }
                }
            }
            if let Some(p0) = anchor_p {
                let u_last = (native_quote_price / p0).ln();
                if u_last.abs() >= 2e-4 {
                    let u2 = u_last * u_last;
                    sum_u += u_last;
                    sum_abs_u += u_last.abs();
                    sum_u2 += u2;
                    max_u2 = max_u2.max(u2);
                    nz_cnt += 1;
                }
            }
            let cont_5m = if nz_cnt >= 3 && sum_u2 > 1e-10 && sum_abs_u > 1e-10 {
                let j_comp = (1.0 - max_u2 / sum_u2).clamp(0.0, 1.0);
                let er = (sum_u.abs() / sum_abs_u).clamp(0.0, 1.0);
                Some((j_comp * er).clamp(0.0, 1.0))
            } else if nz_cnt >= 1 {
                Some(0.0)
            } else if q_span_15m >= 240.0 {
                Some(0.5)
            } else {
                None
            };
            (
                Some((native_quote_price / q_low_60s - 1.0) * 100.0),
                Some((native_quote_price / q_peak_900s - 1.0) * 100.0),
                Some((q_peak_900s / q_low_900s - 1.0) * 100.0),
                pre_q_rng,
                pre_q_5m_rng,
                r5m_q,
                cont_5m,
            )
        } else {
            (None, None, None, None, None, None, None)
        };
        let gross_60s_usd = gross_buy_60s_usd + gross_sell_60s_usd;
        let signed_reserve_efficiency_60s = (gross_60s_usd > 0.0)
            .then(|| ((gross_buy_60s_usd - gross_sell_60s_usd) / gross_60s_usd).clamp(-1.0, 1.0));
        let v_bounce_confirmed = sample_span_secs >= 120.0
            && (crate::config::VBOUNCE_MIN_5M_DRAWDOWN_PCT
                ..=crate::config::VBOUNCE_MAX_5M_DRAWDOWN_PCT)
                .contains(&drawdown_5m_pct)
            && (crate::config::VBOUNCE_MIN_60S_REBOUND_PCT
                ..=crate::config::VBOUNCE_MAX_60S_REBOUND_PCT)
                .contains(&bounce_60s_pct)
            && short_drift_pct.is_some_and(|m10| (0.35..=1.60).contains(&m10))
            && whale_sells_60s == 0
            && whale_net_flow_60s_usd >= 0.0;

        let single_whale_sweep = (latest_whale_buy_usd >= crate::config::WHALE_SINGLE_BUY_MIN_USD
            || latest_whale_buy_reserve_pct >= crate::config::WHALE_SINGLE_BUY_MIN_RESERVE_PCT)
            && whale_sells_60s == 0
            && whale_net_flow_60s_usd >= 1_000.0;
        let repeated_whale_accumulation = whale_buys_60s
            >= crate::config::WHALE_ACCUMULATION_MIN_BUYS_60S
            && whale_net_reserve_pct_60s >= crate::config::WHALE_ACCUMULATION_MIN_RESERVE_PCT_60S
            && whale_net_flow_60s_usd >= 1_500.0;
        let whale_flow = (!rec.swap_flows.is_empty() || sample_span_secs >= 10.0).then_some(
            crate::schema::WhaleFlowMetrics {
                latest_whale_buy_usd,
                latest_whale_buy_reserve_pct,
                whale_net_flow_60s_usd,
                whale_net_reserve_pct_60s,
                whale_buys_60s,
                whale_sells_60s,
                whale_net_flow_180s_usd,
                whale_buys_180s,
                whale_sells_180s,
                volume_weighted_bs_ratio: vw_hawkes_ratio,
                whale_chase_confirmed: entry_flow_confirmed
                    && (single_whale_sweep || repeated_whale_accumulation),
                drawdown_5m_pct,
                drawdown_15m_pct,
                range_15m_pct,
                sample_span_15m_seconds,
                bounce_60s_pct,
                momentum_10s_quote_pct,
                bounce_60s_quote_pct,
                drawdown_15m_quote_pct,
                range_15m_quote_pct,
                pre_coil_range_15m_pct,
                pre_coil_range_15m_quote_pct,
                pre_coil_range_5m_quote_pct,
                return_5m_quote_pct,
                bipower_continuity_5m,
                signed_reserve_efficiency_60s,
                h6_chg_pct: cand
                    .discovery_source
                    .has_indexed_market_data()
                    .then_some(cand.price_change_6h_pct)
                    .flatten(),
                quote_pos_12h,
                quote_runup_12h_pct,
                v_bounce_confirmed,
            },
        );
        // Compatibility display only; the explicit optional measurement and
        // flow flag are authoritative for entries. No old multi-minute drift
        // may inflate the ten-second return, and missing history remains None.
        let m5_chg = if micro_reversal {
            short_drift_pct
                .unwrap_or(peak_60s_dd_pct)
                .min(peak_60s_dd_pct)
        } else if entry_flow_confirmed {
            short_drift_pct.expect("confirmed flow requires observed momentum")
        } else {
            // Indexed momentum cannot confirm a swap on a newly observed pool.
            // Wait for on-chain buy flow even when discovery reports a breakout.
            0.0
        };

        let trade_fee_bps = if meta.kind == 2 {
            fee_config_raw.and_then(|raw| crate::solana_oracle::cpmm_trade_fee_bps(pool_raw, raw))
        } else if meta.kind == 4 {
            crate::solana_oracle::raydium_v4_trade_fee_bps(pool_raw)
        } else if meta.kind == 1 {
            match (global_config_raw, fee_config_raw, base_mint_raw) {
                (Some(gc), Some(fc), Some((mint_raw, mint_owner))) => {
                    crate::solana_oracle::pumpswap_trade_fee_bps(
                        pool_raw,
                        gc,
                        fc,
                        mint_raw,
                        mint_owner,
                        [v0.amount, v1.amount],
                        token_index,
                        quote_mint == USDC_MINT,
                    )
                }
                _ => None,
            }
        } else {
            // Whirlpool tick execution is not represented by this model.
            // Unknown fees cannot authorize a fill.
            None
        };
        let quote_vault_amount = if token_index == 0 {
            v1.amount
        } else {
            v0.amount
        };
        Ok(PoolTapeObservation {
            trade_fee_bps,
            updated_at_epoch: quote_observed_at,
            token_address: cand.token_address.clone(),
            pool_address: cand.pool_address.clone(),
            price_usd: price_c.price,
            liquidity_usd: price_c.liquidity,
            m5_chg_pct: m5_chg,
            momentum_10s,
            entry_flow_confirmed,
            whale_flow,
            h1_chg_pct: cand.price_change_1h_pct,
            m5_buys: b5,
            m5_sells: s5,
            m5_bs_ratio: bs5,
            h1_bs_ratio: bs5,
            slot,
            cabal_slots_delta,
            source: "PROCESSED_POOL_OBSERVATION".to_string(),
            execution_liquidity_supported: meta.kind != 3
                && (meta.kind != 1
                    || crate::solana_oracle::pump_execution_liquidity_supported(
                        pool_raw,
                        quote_vault_amount,
                    )),
        })
    }

    /// Keep only ordered, transaction-identified Geyser writes in this cache.
    /// RPC snapshots are decoded independently; equal slots do not make separate
    /// account responses or writes from different transactions atomic.
    #[allow(clippy::too_many_arguments)]
    fn cache_versioned_account(
        &self,
        key: &str,
        owner: &str,
        raw: &[u8],
        slot: u64,
        write_version: u64,
        txn_signature: &[u8],
        now: f64,
    ) -> bool {
        if slot == 0 || txn_signature.len() != 64 || !now.is_finite() || now <= 0.0 {
            return false;
        }
        let mut cache = self.account_raw_cache.write().expect("account cache lock");
        let key = key.to_string();
        if cache.get(&key).is_some_and(|prev| {
            prev.slot > slot || (prev.slot == slot && prev.write_version >= write_version)
        }) {
            return false;
        }
        cache.insert(
            key,
            CachedRawAccount {
                owner: owner.to_string(),
                raw: raw.to_vec(),
                slot,
                write_version,
                txn_signature: txn_signature.to_vec(),
                observed_at_epoch: now,
            },
        );
        true
    }

    fn observe_cached(
        &self,
        cand: &DiscoveredTokenCandidate,
        meta: &CachedPoolMetadata,
        conversion: QuoteConversion,
        cabal_slots_delta: i32,
        now: f64,
        received_at_epoch: f64,
    ) -> Result<PoolTapeObservation, String> {
        // Clone under the cache lock; record_pool_observation can invalidate metadata.
        let (pool, v0, v1) = {
            let cache = self.account_raw_cache.read().expect("account cache lock");
            (
                cache.get(&cand.pool_address).cloned(),
                cache.get(&meta.keys[2]).cloned(),
                cache.get(&meta.keys[3]).cloned(),
            )
        };
        let (Some(v0), Some(v1)) = (v0, v1) else {
            return Err("missing cached vault".into());
        };
        // A slot contains many transactions. Pairing only by slot can publish
        // one new reserve with the other reserve from an earlier swap.
        if v0.slot != v1.slot || v0.txn_signature != v1.txn_signature {
            return Err("incomplete transaction vault snapshot".into());
        }
        let mut observed_at = v0.observed_at_epoch.min(v1.observed_at_epoch).min(now);
        let pool_raw = if let Some(ref pool) = pool {
            if Self::pool_kind_from_owner(&pool.owner) != Some(meta.kind) {
                return Err("pool owner mismatch".into());
            }
            if pool.slot != v0.slot || pool.txn_signature != v0.txn_signature {
                return Err("incomplete transaction pool snapshot".into());
            }
            observed_at = observed_at.min(pool.observed_at_epoch);
            &pool.raw
        } else {
            return Err("missing cached pool".into());
        };
        let cached_fee = self
            .fee_inputs_cache
            .read()
            .ok()
            .and_then(|cache| cache.get(&cand.pool_address).cloned())
            .filter(|entry| {
                received_at_epoch.is_finite()
                    && entry.verified_at_epoch.is_finite()
                    && (0.0..=20.0).contains(&(received_at_epoch - entry.verified_at_epoch))
            });
        let mut obs = self.record_pool_observation(PoolObservationInput {
            cand,
            meta,
            pool_raw,
            global_config_raw: cached_fee
                .as_ref()
                .and_then(|f| f.global_config_raw.as_deref()),
            fee_config_raw: cached_fee.as_ref().map(|f| f.fee_config_raw.as_slice()),
            base_mint_raw: cached_fee.as_ref().and_then(|f| {
                f.base_mint_raw
                    .as_ref()
                    .map(|(raw, own)| (raw.as_slice(), *own))
            }),
            v0_raw: &v0.raw,
            v0_owner: Self::token_owner_code(&v0.owner),
            v1_raw: &v1.raw,
            v1_owner: Self::token_owner_code(&v1.owner),
            sol_price_usd: conversion.price_usd,
            sol_price_observed_at_epoch: conversion.observed_at_epoch,
            slot: v0.slot,
            cabal_slots_delta,
            now: observed_at,
            received_at_epoch,
        })?;
        obs.source = "YELLOWSTONE_TRANSACTION".to_string();
        Ok(obs)
    }

    /// Cached metadata only; this subscription planner never performs discovery RPC.
    pub fn get_subscribable_accounts(&self, items: &[DiscoveredTokenCandidate]) -> Vec<String> {
        let cache = self.pool_meta_cache.read().expect("pool cache lock");
        let mut seen = HashSet::new();
        items
            .iter()
            .filter_map(|c| cache.get(&c.pool_address).map(|m| (c, m)))
            .flat_map(|(c, m)| [c.pool_address.clone(), m.keys[2].clone(), m.keys[3].clone()])
            .filter(|key| seen.insert(key.clone()))
            .collect()
    }

    /// Decode an accountSubscribe result entirely in memory (no HTTP fallback).
    pub fn ingest_ws_account_notification(
        &self,
        pubkey: &str,
        result: &Value,
        items: &[DiscoveredTokenCandidate],
        sol_price_usd: f64,
        cabal_slots_delta: i32,
        now: f64,
    ) -> HashMap<String, PoolTapeObservation> {
        let Some(slot) = result.pointer("/context/slot").and_then(Value::as_u64) else {
            return HashMap::new();
        };
        let Ok((owner, raw)) = Self::decode_account_base64(&result["value"]) else {
            return HashMap::new();
        };
        self.ingest_raw_account_update(
            pubkey,
            owner,
            raw,
            slot,
            items,
            sol_price_usd,
            cabal_slots_delta,
            now,
        )
    }

    /// Unversioned notifications cannot establish an atomic reserve pair.
    /// Keep this compatibility path fail-closed; periodic RPC snapshots supply
    /// quotes when the source does not include transaction identity.
    #[allow(clippy::too_many_arguments)]
    pub fn ingest_raw_account_update(
        &self,
        pubkey: &str,
        owner: String,
        raw: Vec<u8>,
        slot: u64,
        items: &[DiscoveredTokenCandidate],
        sol_price_usd: f64,
        cabal_slots_delta: i32,
        now: f64,
    ) -> HashMap<String, PoolTapeObservation> {
        self.ingest_versioned_account_update(
            pubkey,
            &owner,
            &raw,
            slot,
            0,
            None,
            items,
            sol_price_usd,
            cabal_slots_delta,
            now,
        )
    }

    /// Build a pushed quote only from accounts written by the same transaction.
    /// Yellowstone's write_version orders writes within a slot; the signature
    /// joins both vault writes and the mutable pool state.
    #[allow(clippy::too_many_arguments)]
    pub fn ingest_versioned_account_update(
        &self,
        pubkey: &str,
        owner: &str,
        raw: &[u8],
        slot: u64,
        write_version: u64,
        txn_signature: Option<&[u8]>,
        items: &[DiscoveredTokenCandidate],
        sol_price_usd: f64,
        cabal_slots_delta: i32,
        now: f64,
    ) -> HashMap<String, PoolTapeObservation> {
        self.ingest_versioned_account_update_with_conversion(
            pubkey,
            owner,
            raw,
            slot,
            write_version,
            txn_signature,
            items,
            QuoteConversion {
                price_usd: sol_price_usd,
                observed_at_epoch: now,
            },
            cabal_slots_delta,
            now,
            now,
        )
    }

    /// Runtime path: preserve the independently observed conversion timestamp.
    #[allow(clippy::too_many_arguments)]
    pub fn ingest_versioned_account_update_with_conversion(
        &self,
        pubkey: &str,
        owner: &str,
        raw: &[u8],
        slot: u64,
        write_version: u64,
        txn_signature: Option<&[u8]>,
        items: &[DiscoveredTokenCandidate],
        conversion: QuoteConversion,
        cabal_slots_delta: i32,
        now: f64,
        received_at_epoch: f64,
    ) -> HashMap<String, PoolTapeObservation> {
        let mut out = HashMap::new();
        let Some(signature) = txn_signature else {
            return out;
        };
        let cached: Vec<_> = {
            let cache = self.pool_meta_cache.read().expect("pool cache lock");
            items
                .iter()
                .filter_map(|cand| {
                    let meta = cache.get(&cand.pool_address)?;
                    (pubkey == cand.pool_address
                        || pubkey == meta.keys[2]
                        || pubkey == meta.keys[3])
                        .then(|| (cand, meta.clone()))
                })
                .collect()
        };
        // Full-chain discovery sends many unrelated pool accounts. They must not
        // evict the tracked vaults needed to finish a coherent transaction pair.
        if cached.is_empty()
            || !self.cache_versioned_account(
                pubkey,
                owner,
                raw,
                slot,
                write_version,
                signature,
                now,
            )
        {
            return out;
        }
        for (cand, meta) in cached {
            if let Ok(obs) = self.observe_cached(
                cand,
                &meta,
                conversion,
                cabal_slots_delta,
                now,
                received_at_epoch,
            ) {
                // A swap does not write its AMM config. Only a coherent RPC
                // snapshot can establish the current fee schedule in this path.
                // Do not replace an executable RPC quote with fee-unverified push.
                if meta.kind != 2 {
                    out.insert(cand.token_address.clone(), obs);
                }
            }
        }
        out
    }

    pub fn fetch_live_onchain_tape(
        &self,
        items: &[DiscoveredTokenCandidate],
        sol_price_usd: f64,
        cabal_slots_delta: i32,
    ) -> HashMap<String, PoolTapeObservation> {
        self.fetch_live_onchain_tape_with_conversion(
            items,
            QuoteConversion {
                price_usd: sol_price_usd,
                observed_at_epoch: now_epoch_seconds(),
            },
            cabal_slots_delta,
        )
    }

    pub fn fetch_live_onchain_tape_with_conversion(
        &self,
        items: &[DiscoveredTokenCandidate],
        conversion: QuoteConversion,
        cabal_slots_delta: i32,
    ) -> HashMap<String, PoolTapeObservation> {
        self.fetch_live_onchain_tape_with_conversion_provider(
            items,
            || conversion,
            cabal_slots_delta,
        )
    }

    /// Sample the latest conversion after each network response, while retaining
    /// the reserve request start time. Metadata lookup latency must not freeze FX.
    pub fn fetch_live_onchain_tape_with_conversion_provider(
        &self,
        items: &[DiscoveredTokenCandidate],
        conversion_provider: impl Fn() -> QuoteConversion,
        cabal_slots_delta: i32,
    ) -> HashMap<String, PoolTapeObservation> {
        self.hydrate_missing_pool_metadata(items);
        self.fetch_cached_onchain_tape_with_conversion_provider(
            items,
            conversion_provider,
            cabal_slots_delta,
        )
    }

    /// Hydrate missing identities separately from the recurring candidate quote
    /// path. Unsupported or unavailable pools remain uncached and are retried by
    /// the discovery worker on its next cycle, without delaying known markets.
    /// The combined API retains immediate bootstrap for held positions/helpers.
    pub fn hydrate_missing_pool_metadata(&self, items: &[DiscoveredTokenCandidate]) {
        let missing: Vec<DiscoveredTokenCandidate> = {
            let cache = self.pool_meta_cache.read().expect("pool_meta_cache lock");
            let mut seen = HashSet::new();
            items
                .iter()
                .filter(|c| {
                    !cache.contains_key(&c.pool_address)
                        && seen.insert((c.pool_address.clone(), c.token_address.clone()))
                })
                .cloned()
                .collect()
        };
        if !missing.is_empty() {
            self.discover_pool_vault_metadata(&missing);
        }
    }

    /// Snapshot only already hydrated pools. This never performs metadata RPCs;
    /// an unknown candidate cannot hold a known market behind discovery latency.
    /// Every accepted reserve snapshot still includes its actual request age.
    pub fn fetch_cached_onchain_tape_with_conversion_provider(
        &self,
        items: &[DiscoveredTokenCandidate],
        conversion_provider: impl Fn() -> QuoteConversion,
        cabal_slots_delta: i32,
    ) -> HashMap<String, PoolTapeObservation> {
        let mut out = HashMap::new();
        let cached_items: Vec<(DiscoveredTokenCandidate, CachedPoolMetadata)> = {
            let cache = self.pool_meta_cache.read().expect("pool_meta_cache lock");
            let mut seen = HashSet::new();
            items
                .iter()
                .filter(|c| seen.insert((c.pool_address.clone(), c.token_address.clone())))
                .filter_map(|c| cache.get(&c.pool_address).cloned().map(|m| (c.clone(), m)))
                .collect()
        };

        // getMultipleAccounts has one response context and a 100-key limit.
        // Keep every pool's complete reserve/state group inside one response.
        let mut batches: Vec<(Vec<String>, Vec<usize>)> = Vec::new();
        let mut pool_keys = Vec::with_capacity(cached_items.len());
        let mut keys: Vec<String> = Vec::new();
        let mut indices = Vec::new();
        for (index, (cand, meta)) in cached_items.iter().enumerate() {
            let mut required = vec![
                meta.keys[2].clone(),
                meta.keys[3].clone(),
                cand.pool_address.clone(),
            ];
            if meta.kind == 1 {
                let base_idx = if cand.token_address == meta.keys[1] {
                    1
                } else {
                    0
                };
                required.push(meta.keys[base_idx].clone());
                required.push(PUMPSWAP_GLOBAL_CONFIG.to_string());
                required.push(PUMPSWAP_FEE_CONFIG.to_string());
            } else if meta.kind == 2 {
                required.push(b58encode(&meta.pool_raw[8..40]));
            }
            pool_keys.push(required.clone());
            let additional = required.iter().filter(|key| !keys.contains(key)).count();
            if keys.len() + additional > 100 {
                batches.push((std::mem::take(&mut keys), std::mem::take(&mut indices)));
            }
            for key in required {
                if !keys.contains(&key) {
                    keys.push(key);
                }
            }
            indices.push(index);
        }
        if !keys.is_empty() {
            batches.push((keys, indices));
        }
        for (keys, indices) in batches {
            let requirements: Vec<_> = {
                let rolling = self.rolling_tape.lock().expect("rolling_tape lock");
                let cache = self.account_raw_cache.read().expect("account cache lock");
                indices
                    .iter()
                    .map(|&i| {
                        let cand = &cached_items[i].0;
                        let observed_slot = rolling
                            .get(&(cand.pool_address.clone(), cand.token_address.clone()))
                            .map(|r| r.slot)
                            .into_iter()
                            .chain(
                                pool_keys[i]
                                    .iter()
                                    .filter_map(|key| cache.get(key).map(|a| a.slot)),
                            )
                            .max();
                        (
                            i,
                            RpcPoolRequirement {
                                keys: pool_keys[i].clone(),
                                observed_slot,
                            },
                        )
                    })
                    .collect()
            };
            // A hot pool must not force unrelated pools to wait for its bank.
            // Request a context usable by at least one group, then enforce each
            // pool's own strictly-newer watermark before committing its quote.
            let min_slot = requirements
                .iter()
                .map(|(_, r)| r.minimum_slot())
                .min()
                .unwrap_or(0);
            // Include the successful request's latency in quote age. Failed
            // endpoints supplied no accepted reserve data and cannot age it.
            let (slot, accounts, snapshot_started_at) = match self.rpc_snapshot(&keys, min_slot) {
                Ok(snapshot) => snapshot,
                Err(error) => {
                    let mut errors = self.last_errors.write().expect("errors lock");
                    for &i in &indices {
                        errors.insert(cached_items[i].0.pool_address.clone(), error.clone());
                    }
                    continue;
                }
            };
            let conversion = conversion_provider();
            let received_at_epoch = now_epoch_seconds();
            let decoded: HashMap<_, _> = keys
                .iter()
                .zip(&accounts)
                .filter_map(|(key, account)| {
                    Self::decode_account_base64(account)
                        .ok()
                        .map(|value| (key, value))
                })
                .collect();
            for (index, requirement) in requirements {
                let (cand, meta) = &cached_items[index];
                let result = (|| {
                    let (v0_owner, v0_raw) =
                        decoded.get(&meta.keys[2]).ok_or("invalid RPC vault")?;
                    let (v1_owner, v1_raw) =
                        decoded.get(&meta.keys[3]).ok_or("invalid RPC vault")?;
                    let pool_raw = {
                        let (owner, raw) =
                            decoded.get(&cand.pool_address).ok_or("invalid RPC pool")?;
                        if Self::pool_kind_from_owner(owner) != Some(meta.kind) {
                            return Err("pool owner mismatch".to_string());
                        }
                        raw
                    };
                    let (global_config_raw, fee_config_raw, base_mint_raw) = if meta.kind == 2 {
                        let fc = pool_raw
                            .get(8..40)
                            .and_then(|key| decoded.get(&b58encode(key)))
                            .filter(|(owner, _)| owner == RAYDIUM_CPMM_PROGRAM)
                            .map(|(_, raw)| raw.as_slice());
                        (None, fc, None)
                    } else if meta.kind == 1 {
                        let base_idx = if cand.token_address == meta.keys[1] {
                            1
                        } else {
                            0
                        };
                        let gc = decoded
                            .get(&PUMPSWAP_GLOBAL_CONFIG.to_string())
                            .filter(|(owner, _)| owner == PUMPSWAP_PROGRAM)
                            .map(|(_, raw)| raw.as_slice());
                        let fc = decoded
                            .get(&PUMPSWAP_FEE_CONFIG.to_string())
                            .filter(|(owner, _)| owner == PUMP_FEES_PROGRAM)
                            .map(|(_, raw)| raw.as_slice());
                        let bm = decoded
                            .get(&meta.keys[base_idx])
                            .map(|(owner, raw)| (raw.as_slice(), Self::token_owner_code(owner)));
                        (gc, fc, bm)
                    } else {
                        (None, None, None)
                    };
                    let mut obs = self.record_pool_observation_guarded(
                        PoolObservationInput {
                            cand,
                            meta,
                            pool_raw,
                            global_config_raw,
                            fee_config_raw,
                            base_mint_raw,
                            v0_raw,
                            v0_owner: Self::token_owner_code(v0_owner),
                            v1_raw,
                            v1_owner: Self::token_owner_code(v1_owner),
                            sol_price_usd: conversion.price_usd,
                            sol_price_observed_at_epoch: conversion.observed_at_epoch,
                            slot,
                            cabal_slots_delta,
                            now: snapshot_started_at,
                            received_at_epoch,
                        },
                        Some(&requirement),
                    )?;
                    if obs.trade_fee_bps.is_some() {
                        if let Some(fc) = fee_config_raw {
                            if let Ok(mut fee_cache) = self.fee_inputs_cache.write() {
                                fee_cache.insert(
                                    cand.pool_address.clone(),
                                    CachedFeeInputs {
                                        verified_at_epoch: received_at_epoch,
                                        global_config_raw: global_config_raw.map(|b| b.to_vec()),
                                        fee_config_raw: fc.to_vec(),
                                        base_mint_raw: base_mint_raw
                                            .map(|(b, own)| (b.to_vec(), own)),
                                    },
                                );
                            }
                        }
                    } else if let Ok(mut fee_cache) = self.fee_inputs_cache.write() {
                        fee_cache.remove(&cand.pool_address);
                    }
                    obs.source = "SOLANA_RPC_SNAPSHOT".to_string();
                    Ok(obs)
                })();
                match result {
                    Ok(obs) => {
                        if out
                            .get(&cand.token_address)
                            .map(|prev: &PoolTapeObservation| {
                                obs.liquidity_usd > prev.liquidity_usd
                            })
                            .unwrap_or(true)
                        {
                            out.insert(cand.token_address.clone(), obs);
                        }
                        self.last_errors
                            .write()
                            .expect("errors lock")
                            .remove(&cand.pool_address);
                    }
                    Err(error) => {
                        self.last_errors
                            .write()
                            .expect("errors lock")
                            .insert(cand.pool_address.clone(), error);
                    }
                }
            }
        }
        out
    }
}

#[cfg(test)]
pub(crate) mod tests {
    use super::*;

    fn synthetic_pool_raw(kind: i32, keys: [[u8; 32]; 4]) -> Vec<u8> {
        let (len, disc, offsets) = match kind {
            1 => (
                301,
                [241, 154, 109, 4, 17, 177, 109, 188],
                [43, 75, 139, 171],
            ),
            2 => (
                637,
                [247, 237, 227, 245, 215, 195, 222, 70],
                [168, 200, 72, 104],
            ),
            _ => (
                653,
                [63, 149, 209, 12, 225, 128, 99, 9],
                [101, 181, 133, 213],
            ),
        };
        let mut r = vec![0u8; len];
        r[..8].copy_from_slice(&disc);
        if kind == 2 {
            r[8..40].fill(99);
        }
        for (i, offset) in offsets.iter().enumerate() {
            r[*offset..*offset + 32].copy_from_slice(&keys[i]);
        }
        r
    }

    fn synthetic_cpmm_config() -> Vec<u8> {
        let mut raw = vec![0; 236];
        raw[..8].copy_from_slice(&[218, 244, 33, 104, 203, 203, 43, 111]);
        raw[12..20].copy_from_slice(&3000u64.to_le_bytes());
        raw
    }

    pub(crate) fn synthetic_pumpswap_global_config() -> Vec<u8> {
        let mut raw = vec![0; 321];
        raw[..8].copy_from_slice(&[149, 8, 156, 202, 160, 252, 176, 217]);
        raw[40..48].copy_from_slice(&20u64.to_le_bytes());
        raw[48..56].copy_from_slice(&5u64.to_le_bytes());
        raw
    }

    pub(crate) fn synthetic_pumpswap_fee_config() -> Vec<u8> {
        let mut raw = vec![0; 8 + 1 + 32 + 24 + 4 + 40];
        raw[..8].copy_from_slice(&[143, 52, 146, 187, 219, 123, 76, 155]);
        raw[8] = 255;
        raw[41..49].copy_from_slice(&25u64.to_le_bytes());
        raw[49..57].copy_from_slice(&5u64.to_le_bytes());
        raw[65..69].copy_from_slice(&1u32.to_le_bytes());
        raw[85..93].copy_from_slice(&20u64.to_le_bytes());
        raw[93..101].copy_from_slice(&5u64.to_le_bytes());
        raw[101..109].copy_from_slice(&30u64.to_le_bytes());
        raw
    }

    pub(crate) fn synthetic_mint_raw(decimals: u8, supply: u64) -> Vec<u8> {
        let mut raw = vec![0; 82];
        raw[36..44].copy_from_slice(&supply.to_le_bytes());
        raw[44] = decimals;
        raw[45] = 1;
        raw
    }

    fn synthetic_vault_raw(mint: [u8; 32], amount: u64) -> Vec<u8> {
        let mut r = vec![0u8; 165];
        r[..32].copy_from_slice(&mint);
        r[64..72].copy_from_slice(&amount.to_le_bytes());
        r[108] = 1; // Initialized account state
        r
    }

    pub(crate) fn push_fixture(
        oracle: &SolanaOnChainOracle,
    ) -> (DiscoveredTokenCandidate, Vec<(String, Value)>) {
        let (cand, frames) = binary_push_fixture(oracle);
        let frames = frames
            .into_iter()
            .map(|(key, raw)| {
                (
                    b58encode(&key),
                    json!({"context":{"slot":100}, "value":{
                "owner":SPL_TOKEN_PROGRAM, "data":[BASE64_STD.encode(raw),"base64"]}}),
                )
            })
            .collect();
        (cand, frames)
    }

    pub(crate) fn token_program_bytes() -> [u8; 32] {
        b58decode_32(SPL_TOKEN_PROGRAM).unwrap()
    }

    pub(crate) fn pumpswap_program_bytes() -> [u8; 32] {
        b58decode_32(PUMPSWAP_PROGRAM).unwrap()
    }

    pub(crate) fn binary_pool_update_fixture(
        oracle: &SolanaOnChainOracle,
        cand: &DiscoveredTokenCandidate,
    ) -> ([u8; 32], Vec<u8>) {
        let cache = oracle.pool_meta_cache.read().unwrap();
        (
            b58decode_32(&cand.pool_address).unwrap(),
            cache.get(&cand.pool_address).unwrap().pool_raw.clone(),
        )
    }

    type BinaryAccountFixture = ([u8; 32], Vec<u8>);

    pub(crate) fn binary_push_fixture(
        oracle: &SolanaOnChainOracle,
    ) -> (DiscoveredTokenCandidate, Vec<BinaryAccountFixture>) {
        let mint = [42u8; 32];
        let quote = b58decode_32(WSOL_MINT).unwrap();
        let keys = [mint, quote, [43u8; 32], [44u8; 32]];
        let meta = CachedPoolMetadata {
            kind: 1,
            keys: keys.map(|k| b58encode(&k)),
            decimals: [6, 9],
            pool_raw: synthetic_pool_raw(1, keys),
        };
        let cand = DiscoveredTokenCandidate {
            discovery_source: crate::engine::DiscoverySource::DexScreener,
            chain: "solana".into(),
            pool_address: b58encode(&[45; 32]),
            token_address: meta.keys[0].clone(),
            symbol: "TEST".into(),
            price_usd: 0.2,
            liquidity_usd: 400_000.0,
            price_change_5m_pct: 12.0,
            price_change_1h_pct: 15.0,
            price_change_6h_pct: None,
            buys_5m: 39,
            sells_5m: 9,
        };
        let frames = vec![
            (keys[2], synthetic_vault_raw(mint, 1_000_000_000_000)),
            (keys[3], synthetic_vault_raw(quote, 1_000_000_000_000)),
        ];
        oracle
            .pool_meta_cache
            .write()
            .unwrap()
            .insert(cand.pool_address.clone(), meta);
        (cand, frames)
    }

    fn observe_fixture(
        oracle: &SolanaOnChainOracle,
        cand: &DiscoveredTokenCandidate,
        frames: &[(String, Value)],
        sol_price: f64,
        now: f64,
    ) -> HashMap<String, PoolTapeObservation> {
        observe_fixture_with_fx_time(oracle, cand, frames, sol_price, now, now)
    }

    fn observe_fixture_with_fx_time(
        oracle: &SolanaOnChainOracle,
        cand: &DiscoveredTokenCandidate,
        frames: &[(String, Value)],
        sol_price: f64,
        now: f64,
        fx_observed_at: f64,
    ) -> HashMap<String, PoolTapeObservation> {
        let meta = oracle
            .pool_meta_cache
            .read()
            .unwrap()
            .get(&cand.pool_address)
            .unwrap()
            .clone();
        let (_, v0) = SolanaOnChainOracle::decode_account_base64(&frames[0].1["value"]).unwrap();
        let (_, v1) = SolanaOnChainOracle::decode_account_base64(&frames[1].1["value"]).unwrap();
        let obs = oracle
            .record_pool_observation(PoolObservationInput {
                cand,
                meta: &meta,
                pool_raw: &meta.pool_raw,
                global_config_raw: None,
                fee_config_raw: None,
                base_mint_raw: None,
                v0_raw: &v0,
                v0_owner: 1,
                v1_raw: &v1,
                v1_owner: 1,
                sol_price_usd: sol_price,
                sol_price_observed_at_epoch: fx_observed_at,
                slot: 100,
                cabal_slots_delta: 2,
                now,
                received_at_epoch: now,
            })
            .unwrap();
        HashMap::from([(cand.token_address.clone(), obs)])
    }

    #[test]
    fn same_slot_swaps_are_paired_by_transaction_and_replays_do_not_refresh() {
        let oracle = SolanaOnChainOracle::new(Some("http://127.0.0.1:9".into()));
        let (cand, frames) = binary_push_fixture(&oracle);
        let items = std::slice::from_ref(&cand);
        let push = |index: usize, bytes: &[u8], version, signature: Option<&[u8]>, now| {
            oracle.ingest_versioned_account_update(
                &b58encode(&frames[index].0),
                SPL_TOKEN_PROGRAM,
                bytes,
                100,
                version,
                signature,
                items,
                200.0,
                2,
                now,
            )
        };
        let (_, pool_raw) = binary_pool_update_fixture(&oracle, &cand);
        let push_pool = |version, signature: &[u8], now| {
            oracle.ingest_versioned_account_update(
                &cand.pool_address,
                PUMPSWAP_PROGRAM,
                &pool_raw,
                100,
                version,
                Some(signature),
                items,
                200.0,
                2,
                now,
            )
        };
        assert!(push_pool(1, &[1; 64], 1000.0).is_empty());
        assert!(push(0, &frames[0].1, 1, Some(&[1; 64]), 1000.0).is_empty());
        let initial = push(1, &frames[1].1, 2, Some(&[1; 64]), 1000.1);
        assert_eq!(initial[&cand.token_address].price_usd, 0.2);
        assert_eq!(initial[&cand.token_address].updated_at_epoch, 1000.0);
        let v0 = synthetic_vault_raw([42; 32], 900_000_000_000);
        let v1 = synthetic_vault_raw(b58decode_32(WSOL_MINT).unwrap(), 1_100_000_000_000);
        // Previously this emitted a false half-swap price using transaction 1's quote reserve.
        assert!(push(0, &v0, 3, Some(&[2; 64]), 1001.0).is_empty());
        // Both new vaults still cannot pair with the prior transaction's mutable pool.
        assert!(push(1, &v1, 4, Some(&[2; 64]), 1001.1).is_empty());
        let final_pair = push_pool(2, &[2; 64], 1001.2);
        assert!((final_pair[&cand.token_address].price_usd - 0.24444444444444444).abs() < 1e-12);
        assert_eq!(final_pair[&cand.token_address].updated_at_epoch, 1001.0);
        assert_eq!(
            final_pair[&cand.token_address].source,
            "YELLOWSTONE_TRANSACTION"
        );
        // Replayed writes from an older transaction or a duplicate cannot move the quote or age.
        assert!(push(0, &frames[0].1, 1, Some(&[1; 64]), 1002.0).is_empty());
        assert!(push(1, &v1, 4, Some(&[2; 64]), 1002.0).is_empty());
        assert!(push(0, &frames[0].1, 5, None, 1002.0).is_empty());
        assert!(push(0, &frames[0].1, 5, Some(&[1; 32]), 1002.0).is_empty());
        let rolling = oracle.rolling_tape.lock().unwrap();
        let rec = &rolling[&(cand.pool_address.clone(), cand.token_address.clone())];
        assert_eq!(rec.samples.len(), 2);
        assert_eq!(rec.time, 1001.0);
        assert_eq!(rec.events.len(), 1);
    }

    // Minimal local RPC server: verifies exact request keys and serves one response per batch.
    pub(crate) fn mock_rpc(
        batches: Vec<(Vec<String>, Vec<Value>)>,
    ) -> (String, std::thread::JoinHandle<()>) {
        mock_rpc_contexts(
            batches
                .into_iter()
                .map(|(keys, values)| (keys, values, 100, None))
                .collect(),
        )
    }

    type MockRpcBatch = (Vec<String>, Vec<Value>, u64, Option<u64>);

    fn mock_rpc_contexts(batches: Vec<MockRpcBatch>) -> (String, std::thread::JoinHandle<()>) {
        mock_rpc_contexts_with_delays(batches, Vec::new())
    }

    fn mock_rpc_contexts_with_delays(
        batches: Vec<MockRpcBatch>,
        delays: Vec<Duration>,
    ) -> (String, std::thread::JoinHandle<()>) {
        mock_rpc_contexts_with_statuses(batches, delays, Vec::new())
    }

    fn mock_rpc_contexts_with_statuses(
        batches: Vec<MockRpcBatch>,
        delays: Vec<Duration>,
        statuses: Vec<u16>,
    ) -> (String, std::thread::JoinHandle<()>) {
        mock_rpc_contexts_with_statuses_and_bodies(batches, delays, statuses, Vec::new())
    }

    fn mock_rpc_contexts_with_statuses_and_bodies(
        batches: Vec<MockRpcBatch>,
        delays: Vec<Duration>,
        statuses: Vec<u16>,
        bodies: Vec<String>,
    ) -> (String, std::thread::JoinHandle<()>) {
        use std::io::{BufRead, Read, Write};
        let listener = std::net::TcpListener::bind("127.0.0.1:0").unwrap();
        let url = format!("http://{}", listener.local_addr().unwrap());
        listener.set_nonblocking(true).unwrap();
        let thread = std::thread::spawn(move || {
            for (index, (keys, values, slot, min_slot)) in batches.into_iter().enumerate() {
                let deadline = Instant::now() + Duration::from_secs(5);
                let mut stream = loop {
                    match listener.accept() {
                        Ok((stream, _)) => break stream,
                        Err(error)
                            if error.kind() == std::io::ErrorKind::WouldBlock
                                && Instant::now() < deadline =>
                        {
                            std::thread::sleep(Duration::from_millis(5));
                        }
                        Err(error) => panic!("RPC not received: {error}"),
                    }
                };
                stream
                    .set_read_timeout(Some(Duration::from_secs(3)))
                    .unwrap();
                let mut reader = std::io::BufReader::new(&mut stream);
                let mut length = 0;
                loop {
                    let mut line = String::new();
                    reader.read_line(&mut line).unwrap();
                    assert!(!line.is_empty());
                    if line == "\r\n" {
                        break;
                    }
                    if let Some(value) = line.to_ascii_lowercase().strip_prefix("content-length:") {
                        length = value.trim().parse::<usize>().unwrap();
                    }
                }
                let mut body = vec![0; length];
                reader.read_exact(&mut body).unwrap();
                let request: Value = serde_json::from_slice(&body).unwrap();
                assert_eq!(request["method"], "getMultipleAccounts");
                assert_eq!(request["params"][0], json!(keys));
                if let Some(min_slot) = min_slot {
                    assert_eq!(request["params"][1]["minContextSlot"], min_slot);
                }
                if let Some(delay) = delays.get(index) {
                    std::thread::sleep(*delay);
                }
                let response = bodies.get(index).cloned().unwrap_or_else(|| json!({"jsonrpc":"2.0","id":1,"result":{"context":{"slot":slot},"value":values}}).to_string());
                let status = statuses.get(index).copied().unwrap_or(200);
                write!(stream, "HTTP/1.1 {status} Mock\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{}", response.len(), response).unwrap();
            }
            assert!(
                matches!(listener.accept(), Err(error) if error.kind() == std::io::ErrorKind::WouldBlock)
            );
        });
        (url, thread)
    }

    #[test]
    fn fallback_snapshot_uses_successful_request_start_not_failed_attempt_or_receipt() {
        let oracle = SolanaOnChainOracle::new(Some("http://127.0.0.1:9".into()));
        let keys = vec!["test-account".to_string()];
        let values = vec![json!({"owner":SPL_TOKEN_PROGRAM,"data":["","base64"]})];
        // Reject a slow primary's regressed context, then accept the fallback.
        let (primary, primary_thread) = mock_rpc_contexts_with_delays(
            vec![(keys.clone(), values.clone(), 99, Some(100))],
            vec![Duration::from_millis(100)],
        );
        let (fallback, fallback_thread) = mock_rpc_contexts_with_delays(
            vec![(keys.clone(), values, 100, Some(100))],
            vec![Duration::from_millis(40)],
        );
        let before = now_epoch_seconds();
        let (slot, _, request_started) = oracle
            .rpc_snapshot_from_endpoints(&keys, 100, &[&primary, &fallback])
            .unwrap();
        let received = now_epoch_seconds();
        primary_thread.join().unwrap();
        fallback_thread.join().unwrap();
        assert_eq!(slot, 100);
        assert!(
            request_started - before >= 0.09,
            "failed primary latency must be excluded"
        );
        assert!(
            received - request_started >= 0.035,
            "accepted request latency must remain included"
        );
        let timing = oracle.last_snapshot_timing.read().unwrap().clone().unwrap();
        assert_eq!(timing.attempted_endpoints, 2);
        assert_eq!(timing.successful_endpoint_index, Some(1));
        assert!(timing.total_elapsed_ms - timing.successful_attempt_ms.unwrap() >= 90.0);
    }

    #[test]
    fn authorization_rejection_cools_down_and_validated_fallback_stays_preferred() {
        for status in [401, 403] {
            let oracle = SolanaOnChainOracle::new(Some("http://127.0.0.1:9".into()));
            let keys = vec!["account".to_string()];
            let values = vec![Value::Null];
            let (primary, primary_thread) = mock_rpc_contexts_with_statuses(
                vec![(keys.clone(), values.clone(), 100, Some(100))],
                Vec::new(),
                vec![status],
            );
            let (fallback, fallback_thread) = mock_rpc_contexts(vec![
                (keys.clone(), values.clone(), 100, Some(100)),
                (keys.clone(), values, 101, Some(101)),
            ]);
            let before_request = Instant::now();
            oracle
                .rpc_snapshot_from_endpoints(&keys, 100, &[&primary, &fallback])
                .unwrap();
            let (slot, _, _) = oracle
                .rpc_snapshot_from_endpoints(&keys, 101, &[&primary, &fallback])
                .unwrap();
            assert_eq!(slot, 101);
            let timing = oracle.last_snapshot_timing.read().unwrap().clone().unwrap();
            assert_eq!(timing.attempted_endpoints, 1);
            assert_eq!(timing.successful_endpoint_index, Some(1));
            let routing = oracle.rpc_routing.lock().unwrap();
            let denied = routing.endpoints.get(&primary).unwrap();
            assert!(!denied.validated && !denied.probe_in_flight);
            assert!(
                denied.auth_cooldown_until.unwrap() >= before_request + Duration::from_secs(300)
            );
            assert!(
                denied.auth_cooldown_until.unwrap() <= Instant::now() + Duration::from_secs(300)
            );
            assert_eq!(routing.preferred.as_deref(), Some(fallback.as_str()));
            drop(routing);
            primary_thread.join().unwrap();
            fallback_thread.join().unwrap();
        }
    }

    #[test]
    fn expired_auth_endpoint_is_retried_only_when_preferred_fallback_fails() {
        let oracle = SolanaOnChainOracle::new(Some("http://127.0.0.1:9".into()));
        let keys = vec!["account".to_string()];
        let values = vec![Value::Null];
        let (primary, primary_thread) = mock_rpc_contexts_with_statuses(
            vec![
                (keys.clone(), values.clone(), 100, Some(100)),
                (keys.clone(), values.clone(), 102, Some(102)),
            ],
            Vec::new(),
            vec![403, 200],
        );
        let (fallback, fallback_thread) = mock_rpc_contexts_with_statuses(
            vec![
                (keys.clone(), values.clone(), 100, Some(100)),
                (keys.clone(), values.clone(), 101, Some(101)),
                (keys.clone(), values, 102, Some(102)),
            ],
            Vec::new(),
            vec![200, 200, 500],
        );
        oracle
            .rpc_snapshot_from_endpoints(&keys, 100, &[&primary, &fallback])
            .unwrap();
        {
            let mut routing = oracle.rpc_routing.lock().unwrap();
            let mut state = routing.endpoints.get(&primary).unwrap().clone();
            state.auth_cooldown_until = Some(Instant::now() - Duration::from_secs(1));
            routing.endpoints.insert(primary.clone(), state);
        }
        oracle
            .rpc_snapshot_from_endpoints(&keys, 101, &[&primary, &fallback])
            .unwrap();
        assert_eq!(
            oracle
                .last_snapshot_timing
                .read()
                .unwrap()
                .as_ref()
                .unwrap()
                .attempted_endpoints,
            1
        );
        let (slot, _, _) = oracle
            .rpc_snapshot_from_endpoints(&keys, 102, &[&primary, &fallback])
            .unwrap();
        assert_eq!(slot, 102);
        let routing = oracle.rpc_routing.lock().unwrap();
        assert_eq!(routing.preferred.as_deref(), Some(primary.as_str()));
        assert!(routing
            .endpoints
            .get(&primary)
            .unwrap()
            .auth_cooldown_until
            .is_none());
        assert!(
            routing
                .endpoints
                .get(&fallback)
                .unwrap()
                .auth_cooldown_until
                .is_none(),
            "HTTP500 must not receive an authorization cooldown"
        );
        drop(routing);
        primary_thread.join().unwrap();
        fallback_thread.join().unwrap();
    }

    #[test]
    fn shared_unknown_probe_never_blocks_fallback_and_stale_success_cannot_clear_denial() {
        let oracle = SolanaOnChainOracle::new(Some("http://127.0.0.1:9".into()));
        let keys = vec!["account".to_string()];
        let (fallback, server) =
            mock_rpc_contexts(vec![(keys.clone(), vec![Value::Null], 100, Some(100))]);
        let primary = "http://127.0.0.1:1";
        // Another worker already claimed the first/recovery request. The caller
        // must reach a working fallback without waiting for that worker's HTTP.
        assert!(oracle.begin_rpc_attempt(primary));
        std::thread::scope(|scope| {
            scope
                .spawn(|| {
                    let (slot, _, _) = oracle
                        .rpc_snapshot_from_endpoints(&keys, 100, &[primary, &fallback])
                        .unwrap();
                    assert_eq!(slot, 100);
                })
                .join()
                .unwrap();
        });
        let timing = oracle.last_snapshot_timing.read().unwrap().clone().unwrap();
        assert_eq!(
            (timing.attempted_endpoints, timing.skipped_endpoints),
            (1, 1)
        );
        oracle.finish_rpc_attempt(primary, false, true);
        assert!(!oracle.begin_rpc_attempt(primary));
        // Model an already-validated concurrent request completing after a
        // different worker observed403. Its success cannot bypass the cooldown.
        oracle.finish_rpc_attempt(primary, true, false);
        assert!(!oracle.begin_rpc_attempt(primary));
        assert_eq!(
            oracle.rpc_routing.lock().unwrap().preferred.as_deref(),
            Some(fallback.as_str())
        );
        server.join().unwrap();
    }

    #[test]
    fn non_authorization_failures_release_probe_without_inventing_cooldown() {
        let oracle = SolanaOnChainOracle::new(Some("http://127.0.0.1:9".into()));
        let endpoint = "http://127.0.0.1:1";
        assert!(oracle.begin_rpc_attempt(endpoint));
        assert!(!oracle.begin_rpc_attempt(endpoint));
        oracle.finish_rpc_attempt(endpoint, false, false);
        assert!(oracle.begin_rpc_attempt(endpoint));
        let routing = oracle.rpc_routing.lock().unwrap();
        assert!(routing
            .endpoints
            .get(&endpoint.to_string())
            .unwrap()
            .auth_cooldown_until
            .is_none());
        assert!(routing.preferred.is_none());
    }

    #[test]
    fn expired_authorization_cooldown_admits_only_one_recovery_probe() {
        let oracle = SolanaOnChainOracle::new(Some("http://127.0.0.1:9".into()));
        let endpoint = "http://127.0.0.1:1";
        oracle.finish_rpc_attempt(endpoint, false, true);
        assert!(!oracle.begin_rpc_attempt(endpoint));
        {
            let mut routing = oracle.rpc_routing.lock().unwrap();
            let mut state = routing
                .endpoints
                .get(&endpoint.to_string())
                .unwrap()
                .clone();
            state.auth_cooldown_until = Some(Instant::now() - Duration::from_secs(1));
            routing.endpoints.insert(endpoint.to_string(), state);
        }
        assert!(oracle.begin_rpc_attempt(endpoint));
        assert!(!oracle.begin_rpc_attempt(endpoint));
        oracle.finish_rpc_attempt(endpoint, true, false);
        assert!(oracle.begin_rpc_attempt(endpoint));
        assert!(
            oracle.begin_rpc_attempt(endpoint),
            "validated endpoint permits normal worker concurrency"
        );
    }

    #[test]
    fn rpc_transport_errors_never_persist_credential_urls() {
        let oracle = SolanaOnChainOracle::new(Some("http://127.0.0.1:9".into()));
        let error = oracle
            .rpc_snapshot_from_endpoints(
                &["test-account".into()],
                0,
                &["http://user:supersecret@127.0.0.1:0/?api-key=supersecret"],
            )
            .unwrap_err();
        assert!(error.starts_with("transport "));
        assert!(!error.contains("supersecret"));
        assert!(!error.contains("127.0.0.1"));
        let timing = oracle.last_snapshot_timing.read().unwrap().clone().unwrap();
        assert_eq!(timing.last_failure.as_ref().unwrap().category, "transport");
        let serialized = serde_json::to_string(&timing).unwrap();
        assert!(!serialized.contains("supersecret"));
        assert!(!serialized.contains("127.0.0.1"));
    }

    #[test]
    fn rpc_failure_diagnostics_preserve_rejections_and_never_copy_provider_messages() {
        let secret = "https://private.invalid/?api-key=supersecret";
        let cases = [
            (
                403,
                json!({"message":secret}).to_string(),
                "http_status",
                Some(403),
                None,
                None,
            ),
            (
                429,
                json!({"message":secret}).to_string(),
                "http_status",
                Some(429),
                None,
                None,
            ),
            (
                200,
                json!({"error":{"code":-32016,"message":secret,"data":{"contextSlot":99,"credential":secret}}})
                    .to_string(),
                "rpc_error",
                None,
                Some(-32016),
                Some(99),
            ),
            (
                200,
                json!({"error":{"code":-32016,"message":secret,"data":{"contextSlot":secret}}})
                    .to_string(),
                "rpc_error",
                None,
                Some(-32016),
                None,
            ),
            (
                200,
                json!({"error":{"code":-32005,"message":secret,"data":{"contextSlot":99}}})
                    .to_string(),
                "rpc_error",
                None,
                Some(-32005),
                None,
            ),
            (
                200,
                json!({"error":{"code":secret,"message":secret}}).to_string(),
                "rpc_error",
                None,
                None,
                None,
            ),
            (200, secret.to_string(), "invalid_json", None, None, None),
            (
                200,
                json!({"private":secret}).to_string(),
                "missing_result",
                None,
                None,
                None,
            ),
            (
                200,
                json!({"result":{"context":{"slot":secret}}}).to_string(),
                "missing_context_slot",
                None,
                None,
                None,
            ),
            (
                200,
                json!({"result":{"context":{"slot":99},"value":[null]}}).to_string(),
                "context_slot_regressed",
                None,
                None,
                Some(99),
            ),
            (
                200,
                json!({"result":{"context":{"slot":100}}}).to_string(),
                "missing_account_values",
                None,
                None,
                None,
            ),
            (
                200,
                json!({"result":{"context":{"slot":100},"value":[]}}).to_string(),
                "account_count_mismatch",
                None,
                None,
                None,
            ),
        ];
        for (status, body, category, http_status, rpc_error_code, returned_slot) in cases {
            let (url, server) = mock_rpc_contexts_with_statuses_and_bodies(
                vec![(vec!["account".into()], vec![Value::Null], 100, Some(100))],
                Vec::new(),
                vec![status],
                vec![body],
            );
            let oracle = SolanaOnChainOracle::new(Some(url));
            assert!(oracle
                .diagnostic_rpc_snapshot(&["account".into()], 100)
                .is_err());
            let timing = oracle.last_snapshot_timing.read().unwrap().clone().unwrap();
            assert_eq!(timing.minimum_context_slot, 100);
            assert_eq!(timing.successful_endpoint_index, None);
            let failure = timing.last_failure.as_ref().unwrap();
            assert_eq!(failure.endpoint_index, 0);
            assert_eq!(failure.category, category);
            assert_eq!(failure.http_status, http_status);
            assert_eq!(failure.rpc_error_code, rpc_error_code);
            assert_eq!(failure.returned_slot, returned_slot);
            let serialized = serde_json::to_string(&timing).unwrap();
            assert!(!serialized.contains("supersecret"));
            assert!(!serialized.contains("private.invalid"));
            assert!(oracle.rpc_routing.lock().unwrap().preferred.is_none());
            server.join().unwrap();
        }
    }

    #[test]
    fn pumpswap_batches_include_mutable_pool_state_and_deduplicate_candidates() {
        let mut oracle = SolanaOnChainOracle::new(Some("http://127.0.0.1:9".into()));
        let (base, _) = push_fixture(&oracle);
        let quote = b58decode_32(WSOL_MINT).unwrap();
        let mint_raw = synthetic_mint_raw(6, 1_000_000_000_000_000);
        let gc_raw = synthetic_pumpswap_global_config();
        let fc_raw = synthetic_pumpswap_fee_config();
        let mut items = Vec::new();
        let mut batch1_keys = Vec::new();
        let mut batch1_vals = Vec::new();
        let mut batch2_keys = Vec::new();
        let mut batch2_vals = Vec::new();
        for index in 0..48u8 {
            let token = [index + 1; 32];
            let raw_keys = [token, quote, [index + 60; 32], [index + 120; 32]];
            let meta = CachedPoolMetadata {
                kind: 1,
                keys: raw_keys.map(|k| b58encode(&k)),
                decimals: [6, 9],
                pool_raw: synthetic_pool_raw(1, raw_keys),
            };
            let mut cand = base.clone();
            cand.token_address = meta.keys[0].clone();
            cand.pool_address = b58encode(&[index + 180; 32]);
            let (b_keys, b_vals) = if index < 24 {
                (&mut batch1_keys, &mut batch1_vals)
            } else {
                (&mut batch2_keys, &mut batch2_vals)
            };
            b_keys.extend([
                meta.keys[2].clone(),
                meta.keys[3].clone(),
                cand.pool_address.clone(),
                cand.token_address.clone(),
            ]);
            for mint in [token, quote] {
                b_vals.push(json!({"owner":SPL_TOKEN_PROGRAM,"data":[BASE64_STD.encode(synthetic_vault_raw(mint, 1_000_000_000_000)),"base64"]}));
            }
            b_vals.push(json!({"owner":PUMPSWAP_PROGRAM,"data":[BASE64_STD.encode(&meta.pool_raw),"base64"]}));
            b_vals.push(
                json!({"owner":SPL_TOKEN_PROGRAM,"data":[BASE64_STD.encode(&mint_raw),"base64"]}),
            );
            if index == 0 || index == 24 {
                b_keys.push(PUMPSWAP_GLOBAL_CONFIG.to_string());
                b_vals.push(
                    json!({"owner":PUMPSWAP_PROGRAM,"data":[BASE64_STD.encode(&gc_raw),"base64"]}),
                );
                b_keys.push(PUMPSWAP_FEE_CONFIG.to_string());
                b_vals.push(
                    json!({"owner":PUMP_FEES_PROGRAM,"data":[BASE64_STD.encode(&fc_raw),"base64"]}),
                );
            }
            oracle
                .pool_meta_cache
                .write()
                .unwrap()
                .insert(cand.pool_address.clone(), meta);
            items.push(cand);
        }
        items.push(items[0].clone()); // duplicate candidates must not duplicate RPC keys
        assert_eq!(batch1_keys.len(), 98);
        assert_eq!(batch2_keys.len(), 98);
        let (url, server) = mock_rpc(vec![(batch1_keys, batch1_vals), (batch2_keys, batch2_vals)]);
        oracle.rpc_url = url;
        let out = oracle.fetch_live_onchain_tape(&items, 200.0, 2);
        server.join().unwrap();
        assert_eq!(out.len(), 48);
        assert_eq!(oracle.account_raw_cache.read().unwrap().len(), 0);
        assert!(out
            .values()
            .all(|obs| obs.source == "SOLANA_RPC_SNAPSHOT" && obs.trade_fee_bps == Some(30.0)));
    }

    #[test]
    fn cpmm_rpc_batches_never_split_pool_accounts_across_contexts() {
        let mut oracle = SolanaOnChainOracle::new(Some("http://127.0.0.1:9".into()));
        let (base, _) = push_fixture(&oracle);
        let quote = b58decode_32(WSOL_MINT).unwrap();
        let mut items = Vec::new();
        let mut keys = Vec::new();
        let mut values = Vec::new();
        for index in 0..34u8 {
            let token = [index + 1; 32];
            let raw_keys = [token, quote, [index + 60; 32], [index + 120; 32]];
            let meta = CachedPoolMetadata {
                kind: 2,
                keys: raw_keys.map(|k| b58encode(&k)),
                decimals: [6, 9],
                pool_raw: synthetic_pool_raw(2, raw_keys),
            };
            let mut cand = base.clone();
            cand.token_address = meta.keys[0].clone();
            cand.pool_address = b58encode(&[index + 180; 32]);
            keys.extend([
                meta.keys[2].clone(),
                meta.keys[3].clone(),
                cand.pool_address.clone(),
            ]);
            for mint in [token, quote] {
                values.push(json!({"owner":SPL_TOKEN_PROGRAM,"data":[BASE64_STD.encode(synthetic_vault_raw(mint, 1_000_000_000_000)),"base64"]}));
            }
            values.push(json!({"owner":RAYDIUM_CPMM_PROGRAM,"data":[BASE64_STD.encode(&meta.pool_raw),"base64"]}));
            if index % 33 == 0 {
                keys.push(b58encode(&[99; 32]));
                values.push(json!({"owner":RAYDIUM_CPMM_PROGRAM,"data":[BASE64_STD.encode(synthetic_cpmm_config()),"base64"]}));
            }
            oracle
                .pool_meta_cache
                .write()
                .unwrap()
                .insert(cand.pool_address.clone(), meta);
            items.push(cand);
        }
        // One shared config per response: 33*3+1 =100 keys, then3+1 =4.
        let (url, server) = mock_rpc_contexts(vec![
            (keys[..100].to_vec(), values[..100].to_vec(), 100, None),
            (keys[100..].to_vec(), values[100..].to_vec(), 101, None),
        ]);
        oracle.rpc_url = url;
        let out = oracle.fetch_live_onchain_tape(&items, 200.0, 2);
        server.join().unwrap();
        assert_eq!(out.len(), 34);
        assert_eq!(out[&items[33].token_address].slot, 101);
        assert!(out
            .values()
            .all(|obs| obs.price_usd == 0.2 && obs.trade_fee_bps == Some(30.0)));
    }

    #[test]
    fn rpc_snapshot_recovers_unequal_write_slots_without_mixing_push_cache() {
        let mut oracle = SolanaOnChainOracle::new(Some("http://127.0.0.1:9".into()));
        let (cand, frames) = binary_push_fixture(&oracle);
        // accountSubscribe only sends changes; last write slots can differ even
        // though a new getMultipleAccounts response reads a coherent bank.
        for (index, slot) in [99, 98].into_iter().enumerate() {
            assert!(oracle
                .ingest_versioned_account_update(
                    &b58encode(&frames[index].0),
                    SPL_TOKEN_PROGRAM,
                    &frames[index].1,
                    slot,
                    1,
                    Some(&[1; 64]),
                    std::slice::from_ref(&cand),
                    200.0,
                    2,
                    1000.0,
                )
                .is_empty());
        }
        let mut keys: Vec<_> = frames.iter().map(|(key, _)| b58encode(key)).collect();
        let mut values: Vec<_> = frames.iter().map(|(_, raw)| json!({"owner":SPL_TOKEN_PROGRAM,"data":[BASE64_STD.encode(raw),"base64"]})).collect();
        let (pool_key, mut pool_raw) = binary_pool_update_fixture(&oracle, &cand);
        // Cached discovery metadata is deliberately older than the RPC pool state.
        pool_raw[245..261].copy_from_slice(&50_000_000_000i128.to_le_bytes());
        keys.extend([
            b58encode(&pool_key),
            cand.token_address.clone(),
            PUMPSWAP_GLOBAL_CONFIG.to_string(),
            PUMPSWAP_FEE_CONFIG.to_string(),
        ]);
        values
            .push(json!({"owner":PUMPSWAP_PROGRAM,"data":[BASE64_STD.encode(pool_raw),"base64"]}));
        values.push(json!({"owner":SPL_TOKEN_PROGRAM,"data":[BASE64_STD.encode(synthetic_mint_raw(6, 1_000_000_000_000_000)),"base64"]}));
        values.push(json!({"owner":PUMPSWAP_PROGRAM,"data":[BASE64_STD.encode(synthetic_pumpswap_global_config()),"base64"]}));
        values.push(json!({"owner":PUMP_FEES_PROGRAM,"data":[BASE64_STD.encode(synthetic_pumpswap_fee_config()),"base64"]}));
        let (url, server) = mock_rpc_contexts(vec![(keys, values, 100, Some(100))]);
        oracle.rpc_url = url;
        let out = oracle.fetch_live_onchain_tape(std::slice::from_ref(&cand), 200.0, 2);
        server.join().unwrap();
        assert_eq!(out[&cand.token_address].price_usd, 0.21);
        assert!(!out[&cand.token_address].execution_liquidity_supported);
        assert_eq!(out[&cand.token_address].source, "SOLANA_RPC_SNAPSHOT");
        let cache = oracle.account_raw_cache.read().unwrap();
        assert_eq!(cache.get(&b58encode(&frames[0].0)).unwrap().slot, 99);
        assert_eq!(cache.get(&b58encode(&frames[1].0)).unwrap().slot, 98);
    }

    fn cpmm_batch_fixture(
        oracle: &SolanaOnChainOracle,
        config_ids: &[u8],
    ) -> (Vec<DiscoveredTokenCandidate>, Vec<String>, Vec<Value>) {
        let quote = b58decode_32(WSOL_MINT).unwrap();
        let mut items = Vec::new();
        let mut keys = Vec::new();
        let mut values = Vec::new();
        for (index, &config_id) in config_ids.iter().enumerate() {
            let index = index as u8;
            let token = [index + 1; 32];
            let raw_keys = [token, quote, [index + 60; 32], [index + 120; 32]];
            let mut pool_raw = synthetic_pool_raw(2, raw_keys);
            pool_raw[8..40].copy_from_slice(&[config_id; 32]);
            let meta = CachedPoolMetadata {
                kind: 2,
                keys: raw_keys.map(|key| b58encode(&key)),
                decimals: [6, 9],
                pool_raw,
            };
            let cand = DiscoveredTokenCandidate {
                discovery_source: crate::engine::DiscoverySource::DexScreener,
                chain: "solana".into(),
                pool_address: b58encode(&[index + 180; 32]),
                token_address: meta.keys[0].clone(),
                symbol: format!("FIXTURE{index}"),
                price_usd: 0.2,
                liquidity_usd: 400_000.0,
                price_change_5m_pct: 0.0,
                price_change_1h_pct: 0.0,
                price_change_6h_pct: None,
                buys_5m: 0,
                sells_5m: 0,
            };
            keys.extend([
                meta.keys[2].clone(),
                meta.keys[3].clone(),
                cand.pool_address.clone(),
            ]);
            for mint in [token, quote] {
                values.push(json!({"owner":SPL_TOKEN_PROGRAM,"data":[BASE64_STD.encode(synthetic_vault_raw(mint, 1_000_000_000_000)),"base64"]}));
            }
            values.push(json!({"owner":RAYDIUM_CPMM_PROGRAM,"data":[BASE64_STD.encode(&meta.pool_raw),"base64"]}));
            let config_key = b58encode(&[config_id; 32]);
            if !keys.contains(&config_key) {
                keys.push(config_key);
                values.push(json!({"owner":RAYDIUM_CPMM_PROGRAM,"data":[BASE64_STD.encode(synthetic_cpmm_config()),"base64"]}));
            }
            oracle
                .pool_meta_cache
                .write()
                .unwrap()
                .insert(cand.pool_address.clone(), meta);
            items.push(cand);
        }
        (items, keys, values)
    }

    #[test]
    fn rpc_batch_keeps_pool_floors_independent_and_shared_config_floors_common() {
        for shared_config_slot in [97, 100] {
            let mut oracle = SolanaOnChainOracle::new(Some("http://127.0.0.1:9".into()));
            let (items, keys, values) = cpmm_batch_fixture(&oracle, &[90, 90, 91, 92]);
            assert_eq!(keys.len(), 15); // Four complete pools, three configs, one RPC.
            let now = now_epoch_seconds();
            {
                let mut rolling = oracle.rolling_tape.lock().unwrap();
                for (cand, slot) in items.iter().zip([95, 95, 110, 80]) {
                    rolling.insert(
                        (cand.pool_address.clone(), cand.token_address.clone()),
                        RollingPoolRecord {
                            samples: Vec::new(),
                            samples_15m: Vec::new(),
                            quote_samples: Vec::new(),
                            quote_samples_15m: Vec::new(),
                            events: Vec::new(),
                            swap_flows: Vec::new(),
                            quote_ui: 1000.0,
                            token_ui: 1_000_000.0,
                            time: now - 1.0,
                            slot,
                        },
                    );
                }
            }
            assert!(oracle.cache_versioned_account(
                &b58encode(&[90; 32]),
                RAYDIUM_CPMM_PROGRAM,
                &synthetic_cpmm_config(),
                shared_config_slot,
                1,
                &[1; 64],
                now,
            ));
            // The quiet independent pool needs81, even when another pool needs111.
            let (url, server) = mock_rpc_contexts(vec![
                (keys.clone(), values.clone(), 100, Some(81)),
                (keys, values, 111, Some(101)),
            ]);
            oracle.rpc_url = url;
            let out = oracle.fetch_cached_onchain_tape_with_conversion_provider(
                &items,
                || QuoteConversion {
                    price_usd: 200.0,
                    observed_at_epoch: now_epoch_seconds(),
                },
                0,
            );
            for cand in &items[..2] {
                assert_eq!(
                    out.contains_key(&cand.token_address),
                    shared_config_slot < 100
                );
            }
            assert!(!out.contains_key(&items[2].token_address));
            assert!(out.contains_key(&items[3].token_address));
            assert!(out.values().all(|obs| obs.slot == 100
                && obs.source == "SOLANA_RPC_SNAPSHOT"
                && obs.trade_fee_bps == Some(30.0)));
            let rolling = oracle.rolling_tape.lock().unwrap();
            let hot = &rolling[&(
                items[2].pool_address.clone(),
                items[2].token_address.clone(),
            )];
            assert_eq!(hot.slot, 110);
            assert_eq!(hot.time, now - 1.0);
            assert!(hot.samples.is_empty());
            drop(rolling);
            // The next normal cycle admits every pool once the bank exceeds
            // their own floors. A rejected hot pool is never permanently cached.
            let recovered = oracle.fetch_cached_onchain_tape_with_conversion_provider(
                &items,
                || QuoteConversion {
                    price_usd: 200.0,
                    observed_at_epoch: now_epoch_seconds(),
                },
                0,
            );
            server.join().unwrap();
            assert_eq!(recovered.len(), items.len());
            assert!(recovered.values().all(|obs| obs.slot == 111));
        }
    }

    #[test]
    fn rpc_pool_checks_new_pushes_and_keeps_frozen_floor_after_cache_eviction() {
        for required_index in 0..4 {
            for evict_frozen_write in [false, true] {
                let mut oracle = SolanaOnChainOracle::new(Some("http://127.0.0.1:9".into()));
                let (items, keys, values) = cpmm_batch_fixture(&oracle, &[90, 91]);
                let watched = keys[required_index].clone();
                if evict_frozen_write {
                    assert!(oracle.cache_versioned_account(
                        &watched,
                        RAYDIUM_CPMM_PROGRAM,
                        &[],
                        100,
                        1,
                        &[1; 64],
                        now_epoch_seconds(),
                    ));
                }
                // The second pool has no watermark, so no batch minimum is sent.
                let (url, server) = mock_rpc_contexts(vec![(keys, values, 100, None)]);
                oracle.rpc_url = url;
                let out = oracle.fetch_cached_onchain_tape_with_conversion_provider(
                    &items,
                    || {
                        // This callback runs after the response, before commit.
                        if evict_frozen_write {
                            oracle.account_raw_cache.write().unwrap().remove(&watched);
                        } else {
                            assert!(oracle.cache_versioned_account(
                                &watched,
                                RAYDIUM_CPMM_PROGRAM,
                                &[],
                                100,
                                1,
                                &[1; 64],
                                now_epoch_seconds(),
                            ));
                        }
                        QuoteConversion {
                            price_usd: 200.0,
                            observed_at_epoch: now_epoch_seconds(),
                        }
                    },
                    0,
                );
                server.join().unwrap();
                assert!(!out.contains_key(&items[0].token_address));
                assert!(out.contains_key(&items[1].token_address));
                assert!(!oracle.rolling_tape.lock().unwrap().contains_key(&(
                    items[0].pool_address.clone(),
                    items[0].token_address.clone(),
                )));
            }
        }
    }

    #[test]
    fn concurrent_rpc_same_slot_can_commit_only_once() {
        use std::sync::mpsc;
        let mut oracle = SolanaOnChainOracle::new(Some("http://127.0.0.1:9".into()));
        let (items, keys, values) = cpmm_batch_fixture(&oracle, &[90]);
        let (url, server) = mock_rpc_contexts(vec![
            (keys.clone(), values.clone(), 100, None),
            (keys, values, 100, None),
        ]);
        oracle.rpc_url = url;
        let (first_response_tx, first_response_rx) = mpsc::channel();
        let (second_response_tx, second_response_rx) = mpsc::channel();
        let (first_committed_tx, first_committed_rx) = mpsc::channel();
        std::thread::scope(|scope| {
            let oracle = &oracle;
            let items = &items;
            let first = scope.spawn(move || {
                let out = oracle.fetch_cached_onchain_tape_with_conversion_provider(
                    items,
                    || {
                        first_response_tx.send(()).unwrap();
                        second_response_rx
                            .recv_timeout(Duration::from_secs(2))
                            .unwrap();
                        QuoteConversion {
                            price_usd: 200.0,
                            observed_at_epoch: now_epoch_seconds(),
                        }
                    },
                    0,
                );
                assert_eq!(out.len(), 1);
                first_committed_tx.send(()).unwrap();
            });
            first_response_rx
                .recv_timeout(Duration::from_secs(2))
                .unwrap();
            let second = scope.spawn(move || {
                let out = oracle.fetch_cached_onchain_tape_with_conversion_provider(
                    items,
                    || {
                        second_response_tx.send(()).unwrap();
                        first_committed_rx
                            .recv_timeout(Duration::from_secs(2))
                            .unwrap();
                        QuoteConversion {
                            price_usd: 200.0,
                            observed_at_epoch: now_epoch_seconds(),
                        }
                    },
                    0,
                );
                assert!(out.is_empty());
            });
            first.join().unwrap();
            second.join().unwrap();
        });
        server.join().unwrap();
        let rolling = oracle.rolling_tape.lock().unwrap();
        let rec = &rolling[&(
            items[0].pool_address.clone(),
            items[0].token_address.clone(),
        )];
        assert_eq!(rec.slot, 100);
        assert_eq!(rec.samples.len(), 1);
    }

    #[test]
    fn live_cpmm_rpc_requires_current_fee_config_and_suppresses_unverified_push() {
        let fixture: Value = serde_json::from_str(include_str!(
            "../tests/fixtures/raydium_float_fee_snapshot.json"
        ))
        .unwrap();
        let accounts = &fixture["accounts"];
        let raw = |name: &str| {
            BASE64_STD
                .decode(accounts[name]["raw_base64"].as_str().unwrap())
                .unwrap()
        };
        let pool_raw = raw("pool");
        let decoded = crate::solana_oracle::decode_pool(&pool_raw, 2);
        let meta = CachedPoolMetadata {
            kind: 2,
            keys: decoded.keys.map(|key| b58encode(&key)),
            decimals: [9, 6],
            pool_raw: pool_raw.clone(),
        };
        let cand = DiscoveredTokenCandidate {
            discovery_source: crate::engine::DiscoverySource::DexScreener,
            chain: "solana".into(),
            pool_address: accounts["pool"]["address"].as_str().unwrap().into(),
            token_address: meta.keys[1].clone(),
            symbol: "FLOAT".into(),
            price_usd: 0.0,
            liquidity_usd: 0.0,
            price_change_5m_pct: 0.0,
            price_change_1h_pct: 0.0,
            price_change_6h_pct: None,
            buys_5m: 0,
            sells_5m: 0,
        };
        for valid_owner in [true, false] {
            let mut oracle = SolanaOnChainOracle::new(Some("http://127.0.0.1:9".into()));
            oracle
                .pool_meta_cache
                .write()
                .unwrap()
                .insert(cand.pool_address.clone(), meta.clone());
            let names = ["vault0", "vault1", "pool", "config"];
            let keys = names
                .iter()
                .map(|name| accounts[name]["address"].as_str().unwrap().to_string())
                .collect();
            let mut values: Vec<Value> = names
                .iter()
                .map(|name| {
                    json!({"owner":accounts[name]["owner"],
                "data":[accounts[name]["raw_base64"],"base64"]})
                })
                .collect();
            if !valid_owner {
                values[3]["owner"] = json!(SPL_TOKEN_PROGRAM);
            }
            let (url, server) = mock_rpc(vec![(keys, values)]);
            oracle.rpc_url = url;
            oracle.last_rtt_ms.store(0, Ordering::Relaxed);
            let provider_calls = std::cell::Cell::new(0);
            let provider_time = std::cell::Cell::new(0.0);
            let out = oracle.fetch_live_onchain_tape_with_conversion_provider(
                std::slice::from_ref(&cand),
                || {
                    // Provider must run after the RPC has returned, not before network work.
                    assert!(oracle.last_rtt_ms.load(Ordering::Relaxed) > 0);
                    provider_calls.set(provider_calls.get() + 1);
                    let now = now_epoch_seconds();
                    provider_time.set(now);
                    QuoteConversion {
                        price_usd: 200.0,
                        observed_at_epoch: now,
                    }
                },
                0,
            );
            server.join().unwrap();
            assert_eq!(provider_calls.get(), 1);
            let obs = &out[&cand.token_address];
            assert_eq!(
                obs.trade_fee_bps,
                if valid_owner { Some(150.0) } else { None }
            );
            assert!(
                obs.updated_at_epoch < provider_time.get(),
                "reserve request start must remain the older timestamp"
            );
            for name in ["pool", "vault0", "vault1"] {
                let pushed = oracle.ingest_versioned_account_update(
                    accounts[name]["address"].as_str().unwrap(),
                    accounts[name]["owner"].as_str().unwrap(),
                    &raw(name),
                    101,
                    1,
                    Some(&[1; 64]),
                    std::slice::from_ref(&cand),
                    200.0,
                    0,
                    now_epoch_seconds(),
                );
                assert!(
                    pushed.is_empty(),
                    "unverified pushed fees must not replace RPC quotes"
                );
            }
        }
    }

    #[test]
    fn live_pumpswap_rpc_verifies_dynamic_fee_and_rejects_bad_config_owner() {
        let fixture: Value = serde_json::from_str(include_str!(
            "../tests/fixtures/pumpswap_gato_fee_snapshot.json"
        ))
        .unwrap();
        let accounts = &fixture["accounts"];
        let pool_raw = BASE64_STD
            .decode(accounts["pool"]["raw_base64"].as_str().unwrap())
            .unwrap();
        let decoded = crate::solana_oracle::decode_pool(&pool_raw, 1);
        let meta = CachedPoolMetadata {
            kind: 1,
            keys: decoded.keys.map(|key| b58encode(&key)),
            decimals: [6, 9],
            pool_raw,
        };
        let cand = DiscoveredTokenCandidate {
            discovery_source: crate::engine::DiscoverySource::DexScreener,
            chain: "solana".into(),
            pool_address: accounts["pool"]["address"].as_str().unwrap().into(),
            token_address: meta.keys[0].clone(),
            symbol: "GATO".into(),
            price_usd: 0.0,
            liquidity_usd: 0.0,
            price_change_5m_pct: 0.0,
            price_change_1h_pct: 0.0,
            price_change_6h_pct: None,
            buys_5m: 0,
            sells_5m: 0,
        };
        for (overboosted, valid_fee_owner) in [(false, true), (true, true), (false, false)] {
            let mut oracle = SolanaOnChainOracle::new(Some("http://127.0.0.1:9".into()));
            let mut case_meta = meta.clone();
            let mut pool_bytes = case_meta.pool_raw.clone();
            if overboosted {
                // Exceed the 3% graduation boost allowance (>97% real backing required).
                pool_bytes[245..261].copy_from_slice(&500_000_000_000i128.to_le_bytes());
                case_meta.pool_raw = pool_bytes.clone();
            }
            oracle
                .pool_meta_cache
                .write()
                .unwrap()
                .insert(cand.pool_address.clone(), case_meta);
            let names = [
                "vault0",
                "vault1",
                "pool",
                "base_mint",
                "global_config",
                "fee_config",
            ];
            let keys = names
                .iter()
                .map(|name| accounts[name]["address"].as_str().unwrap().to_string())
                .collect();
            let mut values: Vec<Value> = names
                .iter()
                .map(|name| {
                    let b64 = if *name == "pool" {
                        BASE64_STD.encode(&pool_bytes)
                    } else {
                        accounts[name]["raw_base64"].as_str().unwrap().to_string()
                    };
                    json!({
                        "owner": accounts[name]["owner"],
                        "data": [b64, "base64"]
                    })
                })
                .collect();
            if !valid_fee_owner {
                values[5]["owner"] = json!(SPL_TOKEN_PROGRAM);
            }
            let (url, server) = mock_rpc(vec![(keys, values)]);
            oracle.rpc_url = url;
            let out = oracle.fetch_live_onchain_tape(std::slice::from_ref(&cand), 200.0, 0);
            server.join().unwrap();
            let obs = &out[&cand.token_address];
            assert_eq!(obs.execution_liquidity_supported, !overboosted);
            let expected_fee = if !valid_fee_owner {
                None
            } else if overboosted {
                Some(48.0)
            } else {
                Some(55.0)
            };
            assert_eq!(obs.trade_fee_bps, expected_fee);

            if !overboosted && valid_fee_owner {
                // Subsequent Slot-0 Yellowstone Geyser swap reuses verified fee inputs immediately!
                let v0_raw = BASE64_STD
                    .decode(accounts["vault0"]["raw_base64"].as_str().unwrap())
                    .unwrap();
                let mut v1_raw = BASE64_STD
                    .decode(accounts["vault1"]["raw_base64"].as_str().unwrap())
                    .unwrap();
                let q_prev = u64::from_le_bytes(v1_raw[64..72].try_into().unwrap());
                // Simulate a +20 SOL ($4,000) whale buy in slot + 1
                v1_raw[64..72].copy_from_slice(&(q_prev + 20_000_000_000).to_le_bytes());
                let mut v0_after = v0_raw.clone();
                let b_prev = u64::from_le_bytes(v0_after[64..72].try_into().unwrap());
                v0_after[64..72].copy_from_slice(&(b_prev * 98 / 100).to_le_bytes());
                let now_push = now_epoch_seconds();
                let slot_push = fixture["slot"].as_u64().unwrap() + 1;
                for (addr, own, bytes, wv) in [
                    (
                        accounts["pool"]["address"].as_str().unwrap(),
                        PUMPSWAP_PROGRAM,
                        pool_bytes.as_slice(),
                        1u64,
                    ),
                    (
                        accounts["vault0"]["address"].as_str().unwrap(),
                        accounts["vault0"]["owner"].as_str().unwrap(),
                        v0_after.as_slice(),
                        2u64,
                    ),
                    (
                        accounts["vault1"]["address"].as_str().unwrap(),
                        accounts["vault1"]["owner"].as_str().unwrap(),
                        v1_raw.as_slice(),
                        3u64,
                    ),
                ] {
                    let pushed = oracle.ingest_versioned_account_update(
                        addr,
                        own,
                        bytes,
                        slot_push,
                        wv,
                        Some(&[9; 64]),
                        std::slice::from_ref(&cand),
                        200.0,
                        0,
                        now_push,
                    );
                    if wv == 3 {
                        let geyser_obs = &pushed[&cand.token_address];
                        assert_eq!(geyser_obs.source, "YELLOWSTONE_TRANSACTION");
                        assert!(geyser_obs.trade_fee_bps.is_some());
                        let wf = geyser_obs.whale_flow.expect("whale flow metrics");
                        assert!(wf.latest_whale_buy_usd >= 3_900.0);
                        assert_eq!(wf.whale_buys_60s, 1);
                    }
                }
            }
        }
    }

    #[test]
    fn discovery_fetches_only_uncached_mint() {
        let mut oracle = SolanaOnChainOracle::new(Some("http://127.0.0.1:9".into()));
        let (cand, _) = push_fixture(&oracle);
        let meta = oracle
            .pool_meta_cache
            .write()
            .unwrap()
            .remove(&cand.pool_address)
            .unwrap();
        let mut mint = vec![0u8; 82];
        mint[44] = 6;
        mint[45] = 1;
        let (url, server) = mock_rpc(vec![
            (
                vec![cand.pool_address.clone()],
                vec![json!({"owner":PUMPSWAP_PROGRAM,
                "data":[BASE64_STD.encode(&meta.pool_raw),"base64"]})],
            ),
            (
                vec![cand.token_address.clone()],
                vec![json!({"owner":SPL_TOKEN_PROGRAM,
                "data":[BASE64_STD.encode(mint),"base64"]})],
            ),
        ]);
        oracle.rpc_url = url;
        oracle.discover_pool_vault_metadata(std::slice::from_ref(&cand));
        server.join().unwrap();
        assert_eq!(
            oracle
                .pool_meta_cache
                .read()
                .unwrap()
                .get(&cand.pool_address),
            Some(&meta)
        );
    }

    #[test]
    fn cached_refresh_publishes_while_unknown_metadata_is_still_pending() {
        use std::io::{BufRead, Read, Write};
        use std::sync::mpsc;

        fn request(stream: &mut std::net::TcpStream) -> Value {
            stream
                .set_read_timeout(Some(Duration::from_secs(3)))
                .unwrap();
            let mut reader = std::io::BufReader::new(stream);
            let mut length = 0;
            loop {
                let mut line = String::new();
                reader.read_line(&mut line).unwrap();
                assert!(!line.is_empty());
                if line == "\r\n" {
                    break;
                }
                if let Some(value) = line.to_ascii_lowercase().strip_prefix("content-length:") {
                    length = value.trim().parse().unwrap();
                }
            }
            let mut body = vec![0; length];
            reader.read_exact(&mut body).unwrap();
            serde_json::from_slice(&body).unwrap()
        }

        fn reply(stream: &mut std::net::TcpStream, values: Vec<Value>) {
            let body = json!({"jsonrpc":"2.0","id":1,"result":{
                "context":{"slot":100},"value":values}})
            .to_string();
            write!(stream, "HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{}", body.len(), body).unwrap();
        }

        fn accept(listener: &std::net::TcpListener) -> std::net::TcpStream {
            let deadline = Instant::now() + Duration::from_secs(3);
            loop {
                match listener.accept() {
                    Ok((stream, _)) => return stream,
                    Err(error)
                        if error.kind() == std::io::ErrorKind::WouldBlock
                            && Instant::now() < deadline =>
                    {
                        std::thread::sleep(Duration::from_millis(5));
                    }
                    Err(error) => panic!("expected bounded RPC request: {error}"),
                }
            }
        }

        let listener = std::net::TcpListener::bind("127.0.0.1:0").unwrap();
        listener.set_nonblocking(true).unwrap();
        let oracle =
            SolanaOnChainOracle::new(Some(format!("http://{}", listener.local_addr().unwrap())));
        let (known, frames) = push_fixture(&oracle);
        // Existing cached market metadata was previously supplied by this
        // healthy endpoint. Only a first/recovery probe is single-flight.
        oracle.finish_rpc_attempt(&oracle.rpc_url, true, false);
        let mut unknown = known.clone();
        unknown.pool_address = b58encode(&[70; 32]);
        unknown.token_address = b58encode(&[71; 32]);
        let metadata_key = unknown.pool_address.clone();
        let meta = oracle
            .pool_meta_cache
            .read()
            .unwrap()
            .get(&known.pool_address)
            .unwrap()
            .clone();
        let reserve_keys = vec![
            meta.keys[2].clone(),
            meta.keys[3].clone(),
            known.pool_address.clone(),
            known.token_address.clone(),
            PUMPSWAP_GLOBAL_CONFIG.to_string(),
            PUMPSWAP_FEE_CONFIG.to_string(),
        ];
        let reserve_values = vec![
            frames[0].1["value"].clone(),
            frames[1].1["value"].clone(),
            json!({"owner":PUMPSWAP_PROGRAM,"data":[BASE64_STD.encode(&meta.pool_raw),"base64"]}),
            json!({"owner":SPL_TOKEN_PROGRAM,"data":[BASE64_STD.encode(synthetic_mint_raw(6, 1_000_000_000_000_000)),"base64"]}),
            json!({"owner":PUMPSWAP_PROGRAM,"data":[BASE64_STD.encode(synthetic_pumpswap_global_config()),"base64"]}),
            json!({"owner":PUMP_FEES_PROGRAM,"data":[BASE64_STD.encode(synthetic_pumpswap_fee_config()),"base64"]}),
        ];
        let (started_tx, started_rx) = mpsc::channel();
        let (release_tx, release_rx) = mpsc::channel();
        std::thread::scope(|scope| {
            let server = scope.spawn(move || {
                let mut metadata_stream = accept(&listener);
                assert_eq!(
                    request(&mut metadata_stream)["params"][0],
                    json!([metadata_key])
                );
                started_tx.send(()).unwrap();
                // Hold the metadata response until the independent cached
                // reserve request has completed and its quote was published.
                let mut reserve_stream = accept(&listener);
                assert_eq!(
                    request(&mut reserve_stream)["params"][0],
                    json!(reserve_keys)
                );
                reply(&mut reserve_stream, reserve_values);
                release_rx.recv_timeout(Duration::from_secs(3)).unwrap();
                reply(
                    &mut metadata_stream,
                    vec![json!({"owner":"unsupported","data":["AA==","base64"]})],
                );
            });
            let hydration = scope
                .spawn(|| oracle.hydrate_missing_pool_metadata(std::slice::from_ref(&unknown)));
            started_rx.recv_timeout(Duration::from_secs(3)).unwrap();
            let out = oracle.fetch_cached_onchain_tape_with_conversion_provider(
                &[unknown.clone(), known.clone()],
                || QuoteConversion {
                    price_usd: 200.0,
                    observed_at_epoch: now_epoch_seconds(),
                },
                0,
            );
            // Release before assertions so a test failure cannot strand a worker.
            release_tx.send(()).unwrap();
            hydration.join().unwrap();
            server.join().unwrap();
            assert_eq!(out.len(), 1);
            assert_eq!(out[&known.token_address].source, "SOLANA_RPC_SNAPSHOT");
            assert_eq!(out[&known.token_address].price_usd, 0.2);
            assert!(now_epoch_seconds() - out[&known.token_address].updated_at_epoch < 1.0);
            assert!(!oracle
                .pool_meta_cache
                .read()
                .unwrap()
                .contains_key(&unknown.pool_address));
        });
    }

    #[test]
    fn metadata_hydration_retries_unknown_next_cycle_without_duplicate_or_reserve_requests() {
        let mut oracle = SolanaOnChainOracle::new(Some("http://127.0.0.1:9".into()));
        let (cand, _) = push_fixture(&oracle);
        let meta = oracle
            .pool_meta_cache
            .write()
            .unwrap()
            .remove(&cand.pool_address)
            .unwrap();
        let mut mint = vec![0u8; 82];
        mint[44] = 6;
        mint[45] = 1;
        let (url, server) = mock_rpc(vec![
            (
                vec![cand.pool_address.clone()],
                vec![json!({"owner":"unsupported","data":["AA==","base64"]})],
            ),
            (
                vec![cand.pool_address.clone()],
                vec![json!({"owner":PUMPSWAP_PROGRAM,
                "data":[BASE64_STD.encode(&meta.pool_raw),"base64"]})],
            ),
            (
                vec![cand.token_address.clone()],
                vec![json!({"owner":SPL_TOKEN_PROGRAM,
                "data":[BASE64_STD.encode(mint),"base64"]})],
            ),
        ]);
        oracle.rpc_url = url;
        let items = [cand.clone(), cand.clone()];
        oracle.hydrate_missing_pool_metadata(&items);
        assert!(!oracle
            .pool_meta_cache
            .read()
            .unwrap()
            .contains_key(&cand.pool_address));
        let out = oracle.fetch_cached_onchain_tape_with_conversion_provider(
            &items,
            || panic!("uncached candidates must not request reserves or FX"),
            0,
        );
        assert!(out.is_empty());
        oracle.hydrate_missing_pool_metadata(&items);
        assert_eq!(
            oracle
                .pool_meta_cache
                .read()
                .unwrap()
                .get(&cand.pool_address),
            Some(&meta)
        );
        // A cached identity causes no metadata or reserve request here.
        oracle.hydrate_missing_pool_metadata(&items);
        server.join().unwrap();
    }

    #[test]
    fn conversion_provider_refreshes_after_slow_metadata_without_renewing_pool_age() {
        let mut oracle = SolanaOnChainOracle::new(Some("http://127.0.0.1:9".into()));
        let (cand, frames) = push_fixture(&oracle);
        let meta = oracle
            .pool_meta_cache
            .write()
            .unwrap()
            .remove(&cand.pool_address)
            .unwrap();
        let mut mint = vec![0; 82];
        mint[44] = 6;
        mint[45] = 1;
        let pool_value =
            json!({"owner":PUMPSWAP_PROGRAM,"data":[BASE64_STD.encode(&meta.pool_raw),"base64"]});
        let (url, server) = mock_rpc_contexts_with_delays(
            vec![
                (
                    vec![cand.pool_address.clone()],
                    vec![pool_value.clone()],
                    100,
                    None,
                ),
                (
                    vec![cand.token_address.clone()],
                    vec![
                        json!({"owner":SPL_TOKEN_PROGRAM,"data":[BASE64_STD.encode(mint),"base64"]}),
                    ],
                    100,
                    None,
                ),
                (
                    vec![
                        meta.keys[2].clone(),
                        meta.keys[3].clone(),
                        cand.pool_address.clone(),
                        cand.token_address.clone(),
                        PUMPSWAP_GLOBAL_CONFIG.to_string(),
                        PUMPSWAP_FEE_CONFIG.to_string(),
                    ],
                    vec![
                        frames[0].1["value"].clone(),
                        frames[1].1["value"].clone(),
                        pool_value,
                        json!({"owner":SPL_TOKEN_PROGRAM,"data":[BASE64_STD.encode(synthetic_mint_raw(6, 1_000_000_000_000_000)),"base64"]}),
                        json!({"owner":PUMPSWAP_PROGRAM,"data":[BASE64_STD.encode(synthetic_pumpswap_global_config()),"base64"]}),
                        json!({"owner":PUMP_FEES_PROGRAM,"data":[BASE64_STD.encode(synthetic_pumpswap_fee_config()),"base64"]}),
                    ],
                    100,
                    None,
                ),
            ],
            vec![Duration::from_millis(1800), Duration::from_millis(1800)],
        );
        oracle.rpc_url = url;
        let before_metadata = now_epoch_seconds();
        let conversion_time = std::cell::Cell::new(0.0);
        let out = oracle.fetch_live_onchain_tape_with_conversion_provider(
            std::slice::from_ref(&cand),
            || {
                let time = now_epoch_seconds();
                conversion_time.set(time);
                QuoteConversion {
                    price_usd: 200.0,
                    observed_at_epoch: time,
                }
            },
            0,
        );
        server.join().unwrap();
        assert!(
            conversion_time.get() - before_metadata > crate::config::MAX_TAPE_STALENESS_SECONDS
        );
        let obs = &out[&cand.token_address];
        assert_eq!(obs.price_usd, 0.2);
        assert!(obs.updated_at_epoch > before_metadata + 3.5);
        assert!(obs.updated_at_epoch < conversion_time.get());
        assert!(now_epoch_seconds() - obs.updated_at_epoch < 1.0);
    }

    #[test]
    fn ws_push_decodes_without_http_and_rejects_stale_or_malformed_frames() {
        let oracle = SolanaOnChainOracle::new(Some("http://127.0.0.1:9".into()));
        let (cand, frames) = push_fixture(&oracle);
        let items = vec![cand.clone(), cand.clone()];
        assert_eq!(oracle.get_subscribable_accounts(&items).len(), 3);
        assert_eq!(
            oracle
                .mint_decimals_cache
                .read()
                .unwrap()
                .get(&WSOL_MINT.to_string()),
            Some(&9)
        );
        assert_eq!(
            oracle
                .mint_decimals_cache
                .read()
                .unwrap()
                .get(&USDC_MINT.to_string()),
            Some(&6)
        );
        assert!(oracle
            .ingest_ws_account_notification(&frames[0].0, &frames[0].1, &items, 200.0, 2, 1000.0)
            .is_empty());
        let out = oracle.ingest_ws_account_notification(
            &frames[1].0,
            &frames[1].1,
            &items,
            200.0,
            2,
            1000.0,
        );
        assert!(
            out.is_empty(),
            "WS notifications cannot prove transaction coherence"
        );
        assert_eq!(oracle.account_raw_cache.read().unwrap().len(), 0);
        assert_eq!(oracle.last_rtt_ms.load(Ordering::Relaxed), 431);
        let mut stale = frames[0].1.clone();
        stale["context"]["slot"] = json!(99);
        assert!(oracle
            .ingest_ws_account_notification(&frames[0].0, &stale, &items, 200.0, 2, 1001.0)
            .is_empty());
        stale["context"]["slot"] = json!(101);
        stale["value"]["data"][0] = json!("invalid-base64");
        assert!(oracle
            .ingest_ws_account_notification(&frames[0].0, &stale, &items, 200.0, 2, 1001.0)
            .is_empty());
    }

    #[test]
    fn conversion_timestamp_limits_quote_freshness_and_usdc_is_independent() {
        let oracle = SolanaOnChainOracle::new(Some("http://127.0.0.1:9".into()));
        let (cand, frames) = binary_push_fixture(&oracle);
        let meta = oracle
            .pool_meta_cache
            .read()
            .unwrap()
            .get(&cand.pool_address)
            .unwrap()
            .clone();
        let record = |meta: &CachedPoolMetadata, quote_raw: &[u8], conversion: QuoteConversion| {
            oracle.record_pool_observation(PoolObservationInput {
                cand: &cand,
                meta,
                pool_raw: &meta.pool_raw,
                global_config_raw: None,
                fee_config_raw: None,
                base_mint_raw: None,
                v0_raw: &frames[0].1,
                v0_owner: 1,
                v1_raw: quote_raw,
                v1_owner: 1,
                sol_price_usd: conversion.price_usd,
                sol_price_observed_at_epoch: conversion.observed_at_epoch,
                slot: 100,
                cabal_slots_delta: 0,
                now: 1000.0,
                received_at_epoch: 1000.0,
            })
        };
        let conversion = QuoteConversion {
            price_usd: 200.0,
            observed_at_epoch: 997.0,
        };
        let obs = record(&meta, &frames[1].1, conversion).unwrap();
        assert_eq!(obs.updated_at_epoch, 997.0);
        assert_eq!(obs.price_usd, 0.2);
        // Pool event time remains distinct from the older FX observation.
        assert_eq!(
            oracle
                .rolling_tape
                .lock()
                .unwrap()
                .values()
                .next()
                .unwrap()
                .time,
            1000.0
        );
        for timestamp in [996.0, 0.0, f64::NAN, f64::INFINITY, 1001.0] {
            assert!(record(
                &meta,
                &frames[1].1,
                QuoteConversion {
                    price_usd: 200.0,
                    observed_at_epoch: timestamp,
                }
            )
            .is_err());
        }
        let mut usdc_meta = meta.clone();
        usdc_meta.keys[1] = USDC_MINT.to_string();
        usdc_meta.decimals[1] = 6;
        usdc_meta.pool_raw[75..107].copy_from_slice(&b58decode_32(USDC_MINT).unwrap());
        let usdc_vault = synthetic_vault_raw(b58decode_32(USDC_MINT).unwrap(), 200_000_000_000);
        let obs = record(
            &usdc_meta,
            &usdc_vault,
            QuoteConversion {
                price_usd: f64::NAN,
                observed_at_epoch: 0.0,
            },
        )
        .unwrap();
        assert_eq!(obs.updated_at_epoch, 1000.0);
        assert_eq!(obs.price_usd, 0.2);
    }

    #[test]
    fn delayed_source_frames_accept_current_fx_without_refreshing_reserve_age() {
        let oracle = SolanaOnChainOracle::new(Some("http://127.0.0.1:9".into()));
        let (cand, frames) = binary_push_fixture(&oracle);
        let (pool_key, pool_raw) = binary_pool_update_fixture(&oracle, &cand);
        let inputs = [
            (pool_key, &pool_raw, PUMPSWAP_PROGRAM),
            (frames[0].0, &frames[0].1, SPL_TOKEN_PROGRAM),
            (frames[1].0, &frames[1].1, SPL_TOKEN_PROGRAM),
        ];
        let mut out = HashMap::new();
        for (key, raw, owner) in inputs {
            out = oracle.ingest_versioned_account_update_with_conversion(
                &b58encode(&key),
                owner,
                raw,
                100,
                1,
                Some(&[1; 64]),
                std::slice::from_ref(&cand),
                QuoteConversion {
                    price_usd: 200.0,
                    observed_at_epoch: 1001.5,
                },
                0,
                1000.0,
                1002.0,
            );
        }
        assert_eq!(out[&cand.token_address].updated_at_epoch, 1000.0);
        assert_eq!(out[&cand.token_address].price_usd, 0.2);
    }

    #[test]
    fn boosted_pump_price_is_visible_but_execution_is_unsupported() {
        let oracle = SolanaOnChainOracle::new(Some("http://127.0.0.1:9".into()));
        let (cand, frames) = push_fixture(&oracle);
        for (virtual_quote, fees, supported) in [
            (50_000_000_000i128, 0u64, false),
            (-10_000_000_000, 50_000_000_000, false),
            (17_580_000_000, 0, true),
            (-30_000_000_000, 30_000_000_000, true),
        ] {
            {
                let mut cache = oracle.pool_meta_cache.write().unwrap();
                let mut meta = cache.get(&cand.pool_address).unwrap().clone();
                meta.pool_raw[245..261].copy_from_slice(&virtual_quote.to_le_bytes());
                meta.pool_raw[271..279].copy_from_slice(&fees.to_le_bytes());
                cache.insert(cand.pool_address.clone(), meta);
            }
            let out = observe_fixture(&oracle, &cand, &frames, 200.0, 1000.0);
            let obs = &out[&cand.token_address];
            assert_eq!(obs.execution_liquidity_supported, supported);
            let expected_price = 0.2 * (1.0 + virtual_quote as f64 / 1_000_000_000_000.0);
            assert!((obs.price_usd - expected_price).abs() < 1e-12);
            assert_eq!(
                obs.liquidity_usd,
                400_000.0 * (1.0 - fees as f64 / 1_000_000_000_000.0)
            );
        }
    }

    #[test]
    fn irrelevant_geyser_discovery_does_not_evict_tracked_pool_accounts() {
        let oracle = SolanaOnChainOracle::new(Some("http://127.0.0.1:9".into()));
        let (cand, frames) = binary_push_fixture(&oracle);
        let (key, pool_raw) = binary_pool_update_fixture(&oracle, &cand);
        for (key, raw, owner) in [
            (key, &pool_raw, PUMPSWAP_PROGRAM),
            (frames[0].0, &frames[0].1, SPL_TOKEN_PROGRAM),
            (frames[1].0, &frames[1].1, SPL_TOKEN_PROGRAM),
        ] {
            oracle.ingest_versioned_account_update(
                &b58encode(&key),
                owner,
                raw,
                100,
                1,
                Some(&[1; 64]),
                std::slice::from_ref(&cand),
                200.0,
                0,
                1000.0,
            );
        }
        for n in 0..2100 {
            assert!(oracle
                .ingest_versioned_account_update(
                    &format!("untracked-pool-{n}"),
                    PUMPSWAP_PROGRAM,
                    &pool_raw,
                    100,
                    1,
                    Some(&[1; 64]),
                    std::slice::from_ref(&cand),
                    200.0,
                    0,
                    1000.0
                )
                .is_empty());
        }
        let cache = oracle.account_raw_cache.read().unwrap();
        assert_eq!(cache.len(), 3);
        assert!(cache.get(&cand.pool_address).is_some());
        assert!(cache.get(&b58encode(&frames[0].0)).is_some());
    }

    #[test]
    fn ten_second_drift_uses_latest_sample_at_or_before_lookback() {
        let oracle = SolanaOnChainOracle::new(Some("http://127.0.0.1:9".into()));
        let (cand, frames) = push_fixture(&oracle);
        observe_fixture(&oracle, &cand, &frames, 200.0, 1060.0);
        {
            let mut tape = oracle.rolling_tape.lock().unwrap();
            let rec = tape
                .get_mut(&(cand.pool_address.clone(), cand.token_address.clone()))
                .unwrap();
            // Overall drift is negative; recovery over 60s is 100%, but over 10s is 5.26%.
            rec.samples = vec![(900.0, 0.4), (1000.0, 0.1), (1050.0, 0.19), (1055.0, 0.199)];
            rec.events = vec![(1055.0, 1)];
        }
        let out = observe_fixture(&oracle, &cand, &frames, 200.0, 1060.0);
        assert!((out[&cand.token_address].m5_chg_pct - (0.2 / 0.19 - 1.0) * 100.0).abs() < 1e-12);
        let measured = out[&cand.token_address].momentum_10s.unwrap();
        assert_eq!(measured.reference_observed_at_epoch, 1050.0);
        assert_eq!(measured.actual_span_seconds, 10.0);
    }

    #[test]
    fn momentum_requires_a_real_ten_to_eleven_second_reference() {
        for (span, known) in [
            (0.0, false),
            (9.999, false),
            (10.0, true),
            (11.0, true),
            (11.001, false),
            (50.0, false),
            (299.0, false),
        ] {
            let mut rec = RollingPoolRecord::default();
            assert!(rec.remember_price(1000.0 - span, 1.0));
            assert!(rec.remember_price(1000.0, 1.01));
            assert_eq!(
                rec.momentum_10s(1000.0, 1.01).is_some(),
                known,
                "span={span}"
            );
        }
        let mut rec = RollingPoolRecord::default();
        rec.remember_price(989.5, 1.0);
        rec.remember_price(991.0, 1.5); // Too recent; do not look forward from the target.
        rec.remember_price(1000.0, 1.01);
        let measured = rec.momentum_10s(1000.0, 1.01).unwrap();
        assert_eq!(measured.actual_span_seconds, 10.5);
        assert_eq!(measured.reference_observed_at_epoch, 989.5);
        assert!((measured.return_pct - 1.0).abs() < 1e-12);
        let before = rec.samples.clone();
        for (stamp, price) in [
            (999.0, 1.0),
            (f64::NAN, 1.0),
            (1000.0, f64::NAN),
            (1000.0, 0.0),
            (1000.0, f64::INFINITY),
        ] {
            assert!(!rec.remember_price(stamp, price));
            assert_eq!(rec.samples, before);
        }
        rec.remember_price(1000.0, 1.02);
        assert_eq!(
            rec.samples.len(),
            before.len(),
            "same timestamp must not create history"
        );
        assert_eq!(rec.samples.last().unwrap().1, 1.02);
    }

    #[test]
    fn old_spike_cannot_inflate_flat_ten_second_momentum() {
        let oracle = SolanaOnChainOracle::new(Some("http://127.0.0.1:9".into()));
        let (cand, frames) = push_fixture(&oracle);
        observe_fixture(&oracle, &cand, &frames, 200.0, 1000.0);
        {
            let mut tape = oracle.rolling_tape.lock().unwrap();
            let rec = tape
                .get_mut(&(cand.pool_address.clone(), cand.token_address.clone()))
                .unwrap();
            rec.samples = vec![(710.0, 0.198), (990.0, 0.2), (995.0, 0.2)];
            rec.events = vec![(999.0, 1)];
        }
        let out = observe_fixture(&oracle, &cand, &frames, 200.0, 1000.0);
        let quote = &out[&cand.token_address];
        assert!(quote.entry_flow_confirmed);
        assert_eq!(quote.entry_impulse_10s_pct(), Some(0.0));
        assert_eq!(quote.m5_chg_pct, 0.0);
        assert!((quote.price_usd / 0.198 - 1.0) * 100.0 > crate::config::MIN_10S_IMPULSE_PCT);
    }

    #[test]
    fn regular_sampling_cadence_does_not_manufacture_a_ten_second_reference() {
        for (interval, expected_span) in [(1.5, Some(10.5)), (1.58, None)] {
            let mut rec = RollingPoolRecord::default();
            for step in 0..=20 {
                rec.remember_price(1000.0 - (20 - step) as f64 * interval, 1.0);
            }
            // At 1.58s cadence the nearest past reference is 11.06s old; the
            // 9.48s observation is too recent. This intentionally stays unknown
            // rather than stretching the convention or interpolating a price.
            assert_eq!(
                rec.momentum_10s(1000.0, 1.0)
                    .map(|value| value.actual_span_seconds),
                expected_span
            );
        }
    }

    #[test]
    fn indexed_zero_change_does_not_change_source_or_flow_policy() {
        for source in [
            crate::engine::DiscoverySource::DexScreener,
            crate::engine::DiscoverySource::GeckoTerminal,
            crate::engine::DiscoverySource::YellowstoneAccountActivity,
            crate::engine::DiscoverySource::Unknown,
        ] {
            let oracle = SolanaOnChainOracle::new(Some("http://127.0.0.1:9".into()));
            let (mut cand, frames) = push_fixture(&oracle);
            cand.discovery_source = source;
            cand.price_change_5m_pct = 0.0;
            observe_fixture(&oracle, &cand, &frames, 200.0, 1000.0);
            {
                let mut tape = oracle.rolling_tape.lock().unwrap();
                let rec = tape
                    .get_mut(&(cand.pool_address.clone(), cand.token_address.clone()))
                    .unwrap();
                rec.samples = vec![(980.0, 0.198), (990.0, 0.198), (995.0, 0.199)];
                rec.events = vec![(999.0, 1)];
            }
            let out = observe_fixture(&oracle, &cand, &frames, 200.0, 1000.0);
            let quote = &out[&cand.token_address];
            assert!(quote.momentum_10s.unwrap().return_pct > 1.0);
            assert_eq!(quote.entry_flow_confirmed, source.has_indexed_market_data());
            if !source.has_indexed_market_data() {
                assert!(quote.entry_impulse_10s_pct().is_none());
                oracle
                    .rolling_tape
                    .lock()
                    .unwrap()
                    .get_mut(&(cand.pool_address.clone(), cand.token_address.clone()))
                    .unwrap()
                    .events = vec![(996.0, 1), (998.0, 1), (999.0, 1)];
                let out = observe_fixture(&oracle, &cand, &frames, 200.0, 1000.0);
                assert!(
                    out[&cand.token_address].entry_flow_confirmed,
                    "the original three-event/twelve-second confirmation remains supported"
                );
            }
        }
    }

    #[test]
    fn momentum_clock_tracks_oldest_quote_component_and_never_relabels_regression() {
        let oracle = SolanaOnChainOracle::new(Some("http://127.0.0.1:9".into()));
        let (cand, frames) = push_fixture(&oracle);
        observe_fixture_with_fx_time(&oracle, &cand, &frames, 200.0, 1000.0, 999.0);
        let out = observe_fixture_with_fx_time(&oracle, &cand, &frames, 202.0, 1012.0, 1010.0);
        let quote = &out[&cand.token_address];
        assert_eq!(quote.updated_at_epoch, 1010.0);
        let measured = quote.momentum_10s.unwrap();
        assert_eq!(measured.reference_observed_at_epoch, 999.0);
        assert_eq!(measured.actual_span_seconds, 11.0);
        assert!(
            !quote.entry_flow_confirmed,
            "FX movement alone is not token buy flow"
        );
        observe_fixture_with_fx_time(&oracle, &cand, &frames, 202.0, 1012.1, 1010.0);
        let out = observe_fixture_with_fx_time(&oracle, &cand, &frames, 202.0, 1012.2, 1009.5);
        assert!(out[&cand.token_address].momentum_10s.is_none());
        assert!(!out[&cand.token_address].entry_flow_confirmed);
        let tape = oracle.rolling_tape.lock().unwrap();
        let rec = &tape[&(cand.pool_address.clone(), cand.token_address.clone())];
        assert_eq!(rec.samples.len(), 2);
        assert_eq!(rec.samples.last().unwrap().0, 1010.0);
    }

    #[test]
    fn indexed_breakout_requires_observed_buy_flow() {
        let oracle = SolanaOnChainOracle::new(Some("http://127.0.0.1:9".into()));
        let (mut cand, frames) = push_fixture(&oracle);
        cand.price_change_5m_pct = 2.0;
        let out = observe_fixture(&oracle, &cand, &frames, 200.0, 1000.0);
        assert_eq!(
            out[&cand.token_address].m5_chg_pct, 0.0,
            "first sample has no swap evidence"
        );
        // SOL/USD repricing alone is not token buy flow, even with indexed momentum.
        let out = observe_fixture(&oracle, &cand, &frames, 202.0, 1010.0);
        assert_eq!(out[&cand.token_address].m5_chg_pct, 0.0);
        // Once actual buy flow is observed, an otherwise valid breakout is eligible.
        oracle
            .rolling_tape
            .lock()
            .unwrap()
            .get_mut(&(cand.pool_address.clone(), cand.token_address.clone()))
            .unwrap()
            .events
            .push((1010.0, 1));
        let out = observe_fixture(&oracle, &cand, &frames, 202.0, 1010.0);
        assert!(out[&cand.token_address].m5_chg_pct > 0.9);
    }

    #[test]
    fn hawkes_blend_and_recent_reversal_override_old_spike() {
        let oracle = SolanaOnChainOracle::new(Some("http://127.0.0.1:9".into()));
        let (cand, frames) = push_fixture(&oracle);
        observe_fixture(&oracle, &cand, &frames, 200.0, 1000.0);
        for (events, samples, expected_negative) in [
            (vec![(1000.0, 1)], vec![(900.0, 0.18), (990.0, 0.19)], false),
            (
                vec![(940.0, -1); 4],
                vec![(900.0, 0.18), (990.0, 0.202)],
                true,
            ),
            (vec![], vec![(900.0, 0.18), (995.0, 0.204)], true),
        ] {
            {
                let mut tape = oracle.rolling_tape.lock().unwrap();
                let rec = tape
                    .get_mut(&(cand.pool_address.clone(), cand.token_address.clone()))
                    .unwrap();
                rec.events = events.clone();
                rec.samples = samples;
            }
            let out = observe_fixture(&oracle, &cand, &frames, 200.0, 1000.0);
            let obs = &out[&cand.token_address];
            let buy: f64 = events
                .iter()
                .filter(|(_, side)| *side > 0)
                .map(|(t, _)| (-(1000.0 - t) / 60.0).exp())
                .sum();
            let sell: f64 = events
                .iter()
                .filter(|(_, side)| *side < 0)
                .map(|(t, _)| (-(1000.0 - t) / 60.0).exp())
                .sum();
            let w = (events.len() as f64 * 0.15).min(0.60);
            assert!(
                (obs.m5_bs_ratio - (4.0 * (1.0 - w) + (buy + 1.0) / (sell + 1.0) * w)).abs()
                    < 1e-12
            );
            assert_eq!(obs.m5_chg_pct < 0.0, expected_negative);
        }
    }

    #[test]
    fn b58encode_and_b58decode_32_roundtrip() {
        let zero_key = [0u8; 32];
        let enc_zero = b58encode(&zero_key);
        assert_eq!(enc_zero, "11111111111111111111111111111111");
        assert_eq!(b58decode_32(&enc_zero).unwrap(), zero_key);

        for pubkey in [
            WSOL_MINT,
            USDC_MINT,
            SPL_TOKEN_PROGRAM,
            TOKEN_2022_PROGRAM,
            PUMPSWAP_PROGRAM,
            RAYDIUM_CPMM_PROGRAM,
            ORCA_WHIRLPOOL_PROGRAM,
        ] {
            let bytes = b58decode_32(pubkey).expect("valid 32B pubkey");
            let reencoded = b58encode(&bytes);
            assert_eq!(reencoded, pubkey);
        }

        for seed in 1u8..=16 {
            let mut key = [0u8; 32];
            for (i, b) in key.iter_mut().enumerate() {
                *b = seed.wrapping_mul((i as u8).wrapping_add(3));
            }
            if seed % 4 == 0 {
                key[0] = 0;
                key[1] = 0;
            }
            let s = b58encode(&key);
            assert_eq!(b58decode_32(&s).unwrap(), key);
        }

        assert!(b58decode_32("invalid_char_0OIl").is_err());
        assert!(b58decode_32("11111").is_err());
    }

    #[test]
    fn bounded_fifo_cache_enforces_512_limit_without_extending_lifetime() {
        let mut cache = BoundedFifoCache::new(512);
        for i in 0..1024 {
            cache.insert(i.to_string(), i);
        }
        assert_eq!(cache.len(), 512);
        assert!(!cache.contains_key(&"511".to_string()));
        assert_eq!(cache.get(&"512".to_string()), Some(&512));
        // Updating existing key "512" must not extend its FIFO lifetime
        cache.insert("512".to_string(), 9999);
        cache.insert("1024".to_string(), 1024);
        assert!(!cache.contains_key(&"512".to_string()));
    }

    #[test]
    fn oracle_decodes_pumpswap_cpmm_whirlpool_and_tracks_5m_swap_tape() {
        let oracle = SolanaOnChainOracle::new(Some("http://127.0.0.1:9".to_string()));
        let token_mint = [7u8; 32];
        let wsol_mint = b58decode_32(WSOL_MINT).unwrap();
        let vault0 = [11u8; 32];
        let vault1 = [12u8; 32];
        let keys_raw = [token_mint, wsol_mint, vault0, vault1];
        let keys_b58 = [
            b58encode(&token_mint),
            WSOL_MINT.to_string(),
            b58encode(&vault0),
            b58encode(&vault1),
        ];

        let cand = DiscoveredTokenCandidate {
            discovery_source: crate::engine::DiscoverySource::DexScreener,
            chain: "solana".to_string(),
            pool_address: b58encode(&[99u8; 32]),
            token_address: keys_b58[0].clone(),
            symbol: "PUMP1".to_string(),
            price_usd: 0.002,
            liquidity_usd: 200_000.0,
            price_change_5m_pct: 1.2,
            price_change_1h_pct: 4.5,
            price_change_6h_pct: None,
            buys_5m: 35,
            sells_5m: 10,
        };

        // 1. PumpSwap (301B, kind=1) with 5-minute swap reserve delta
        let meta_pump = CachedPoolMetadata {
            kind: 1,
            keys: keys_b58.clone(),
            decimals: [6, 9],
            pool_raw: Vec::new(),
        };
        let pool_pump = synthetic_pool_raw(1, keys_raw);
        let v0_t0 = synthetic_vault_raw(token_mint, 1_000_000_000_000); // 1,000,000 tokens
        let v1_t0 = synthetic_vault_raw(wsol_mint, 1_000_000_000_000); // 1,000 SOL @ $200 = $200k quote
        let obs0 = oracle
            .record_pool_observation(crate::oracle::PoolObservationInput {
                cand: &cand,
                meta: &meta_pump,
                pool_raw: &pool_pump,
                global_config_raw: None,
                fee_config_raw: None,
                base_mint_raw: None,
                v0_raw: &v0_t0,
                v0_owner: 1,
                v1_raw: &v1_t0,
                v1_owner: 1,
                sol_price_usd: 200.0,
                slot: 300_001,
                cabal_slots_delta: 2,
                sol_price_observed_at_epoch: 1000.0,
                now: 1000.0,
                received_at_epoch: 1000.0,
            })
            .unwrap();
        assert_eq!(obs0.price_usd, 0.2);
        assert_eq!(obs0.liquidity_usd, 400_000.0);
        assert!(obs0.execution_liquidity_supported);

        // Simulate a buy swap (+10 SOL into vault1, -4,950 tokens out of vault0)
        let v0_t1 = synthetic_vault_raw(token_mint, 995_050_000_000);
        let v1_t1 = synthetic_vault_raw(wsol_mint, 1_010_000_000_000);
        let obs1 = oracle
            .record_pool_observation(crate::oracle::PoolObservationInput {
                cand: &cand,
                meta: &meta_pump,
                pool_raw: &pool_pump,
                global_config_raw: None,
                fee_config_raw: None,
                base_mint_raw: None,
                v0_raw: &v0_t1,
                v0_owner: 1,
                v1_raw: &v1_t1,
                v1_owner: 1,
                sol_price_usd: 200.0,
                slot: 300_002,
                cabal_slots_delta: 2,
                sol_price_observed_at_epoch: 1005.0,
                now: 1005.0,
                received_at_epoch: 1005.0,
            })
            .unwrap();
        assert!(obs1.price_usd > obs0.price_usd);
        assert!(
            obs1.momentum_10s.is_none(),
            "five seconds is not a ten-second history"
        );
        assert!(obs1.entry_impulse_10s_pct().is_none());

        // 2. Raydium CPMM (637B, kind=2)
        let meta_cpmm = CachedPoolMetadata {
            kind: 2,
            keys: keys_b58.clone(),
            decimals: [6, 9],
            pool_raw: synthetic_pool_raw(2, keys_raw),
        };
        let pool_cpmm = synthetic_pool_raw(2, keys_raw);
        let obs_cpmm = oracle
            .record_pool_observation(crate::oracle::PoolObservationInput {
                cand: &cand,
                meta: &meta_cpmm,
                pool_raw: &pool_cpmm,
                global_config_raw: None,
                fee_config_raw: None,
                base_mint_raw: None,
                v0_raw: &v0_t1,
                v0_owner: 1,
                v1_raw: &v1_t1,
                v1_owner: 1,
                sol_price_usd: 200.0,
                slot: 300_003,
                cabal_slots_delta: 2,
                sol_price_observed_at_epoch: 1010.0,
                now: 1010.0,
                received_at_epoch: 1010.0,
            })
            .unwrap();
        assert!(obs_cpmm.execution_liquidity_supported);
        assert!(obs_cpmm.liquidity_usd > 400_000.0);

        // 3. Orca Whirlpool (653B, kind=3): CLMM liquidity_usd = 0.0 & execution_liquidity_supported = false
        let meta_whirl = CachedPoolMetadata {
            kind: 3,
            keys: keys_b58,
            decimals: [6, 9],
            pool_raw: Vec::new(),
        };
        let mut pool_whirl = synthetic_pool_raw(3, keys_raw);
        pool_whirl[65..81].copy_from_slice(&(1u128 << 64).to_le_bytes());
        let obs_whirl = oracle
            .record_pool_observation(crate::oracle::PoolObservationInput {
                cand: &cand,
                meta: &meta_whirl,
                pool_raw: &pool_whirl,
                global_config_raw: None,
                fee_config_raw: None,
                base_mint_raw: None,
                v0_raw: &v0_t1,
                v0_owner: 1,
                v1_raw: &v1_t1,
                v1_owner: 1,
                sol_price_usd: 200.0,
                slot: 300_004,
                cabal_slots_delta: 2,
                sol_price_observed_at_epoch: 1015.0,
                now: 1015.0,
                received_at_epoch: 1015.0,
            })
            .unwrap();
        assert_eq!(obs_whirl.liquidity_usd, 0.0);
        assert!(!obs_whirl.execution_liquidity_supported);
    }
}
