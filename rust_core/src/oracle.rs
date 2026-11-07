//! Processed-Commitment Solana On-Chain Pool Vault Oracle (`oracle.rs`):
//!   - Pure-Rust `b58encode` for Solana public keys.
//!   - `BoundedFifoCache`: 512-entry FIFO cache where updating an existing key does not extend lifetime.
//!   - `SolanaOnChainOracle`: Calls Helius Frankfurt `getMultipleAccounts` (`commitment: "processed"`)
//!     via `ureq` and decodes `PumpSwap (301B)`, `Raydium CPMM (637B)`, and `Orca Whirlpool (653B)`
//!     via `crate::solana_oracle::{decode_pool, token, price}`, maintaining the 5-minute rolling
//!     reserve & swap delta tape.

use crate::engine::{DiscoveredTokenCandidate, PoolTapeObservation};
use crate::util::{load_dotenv_map, now_epoch_seconds};
use base64::engine::general_purpose::STANDARD as BASE64_STD;
use base64::Engine;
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
pub const RAYDIUM_CPMM_PROGRAM: &str = "CPMMoo8L3F4NbTegBCKVNunggL7H1ZpdTHKxQB5qKP1C";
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

#[derive(Clone, Debug, Default)]
pub struct RollingPoolRecord {
    pub samples: Vec<(f64, f64)>,
    pub events: Vec<(f64, i32)>,
    pub quote_ui: f64,
    pub token_ui: f64,
    pub time: f64,
    pub slot: u64,
}

#[derive(Clone, Debug)]
pub struct CachedRawAccount {
    pub owner: String,
    pub raw: Vec<u8>,
    pub slot: u64,
}

/// Processed-Commitment Solana On-Chain Pool Vault Oracle (`SolanaOnChainOracle`).
pub struct SolanaOnChainOracle {
    pub rpc_url: String,
    pub agent: ureq::Agent,
    pub pool_meta_cache: RwLock<BoundedFifoCache<String, CachedPoolMetadata>>,
    pub mint_decimals_cache: RwLock<BoundedFifoCache<String, i32>>,
    pub account_raw_cache: RwLock<BoundedFifoCache<String, CachedRawAccount>>,
    pub rolling_tape: Mutex<HashMap<(String, String), RollingPoolRecord>>,
    pub last_errors: RwLock<BoundedFifoCache<String, String>>,
    pub last_rtt_ms: AtomicU64, // scaled by 100 (e.g. 431 = 4.31ms)
}

/// Named inputs for `record_pool_observation`.
#[derive(Clone, Copy, Debug)]
pub struct PoolObservationInput<'a> {
    pub cand: &'a DiscoveredTokenCandidate,
    pub meta: &'a CachedPoolMetadata,
    pub pool_raw: &'a [u8],
    pub v0_raw: &'a [u8],
    pub v0_owner: i32,
    pub v1_raw: &'a [u8],
    pub v1_owner: i32,
    pub sol_price_usd: f64,
    pub slot: u64,
    pub cabal_slots_delta: i32,
    pub now: f64,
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
            rolling_tape: Mutex::new(HashMap::new()),
            last_errors: RwLock::new(BoundedFifoCache::new(512)),
            last_rtt_ms: AtomicU64::new(431),
        }
    }

    #[inline]
    fn pool_kind_from_owner(owner: &str) -> Option<i32> {
        match owner {
            PUMPSWAP_PROGRAM => Some(1),
            RAYDIUM_CPMM_PROGRAM => Some(2),
            ORCA_WHIRLPOOL_PROGRAM => Some(3),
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

    fn rpc_snapshot(&self, pubkeys: &[String], min_slot: u64) -> Result<(u64, Vec<Value>), String> {
        if pubkeys.is_empty() || pubkeys.len() > 100 {
            return Err("snapshot requires 1..=100 accounts".to_string());
        }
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
        let mut last_err = "RPC snapshot failed".to_string();
        let mut resp_opt: Option<Value> = None;
        for url in endpoints {
            let t0 = Instant::now();
            let res = self
                .agent
                .post(url)
                .set("Content-Type", "application/json")
                .send_string(&payload_str)
                .map_err(|e| e.to_string())
                .and_then(|r| r.into_json::<Value>().map_err(|e| e.to_string()));
            match res {
                Ok(v) if v.get("error").is_none() => {
                    let rtt_hundredths = (t0.elapsed().as_secs_f64() * 100_000.0).round() as u64;
                    if rtt_hundredths > 0 {
                        self.last_rtt_ms.store(rtt_hundredths, Ordering::Relaxed);
                    }
                    resp_opt = Some(v);
                    break;
                }
                Ok(_) => {
                    last_err = "RPC snapshot returned error".to_string();
                }
                Err(e) => {
                    last_err = e;
                }
            }
        }
        let resp = resp_opt.ok_or(last_err)?;
        let result = resp
            .get("result")
            .ok_or_else(|| "missing RPC result".to_string())?;
        let slot = result
            .get("context")
            .and_then(|c| c.get("slot"))
            .and_then(Value::as_u64)
            .ok_or_else(|| "missing RPC slot".to_string())?;
        if slot < min_slot {
            return Err("RPC slot regressed".to_string());
        }
        let values = result
            .get("value")
            .and_then(Value::as_array)
            .ok_or_else(|| "missing RPC account values".to_string())?
            .clone();
        if values.len() != pubkeys.len() {
            return Err("RPC account count mismatch".to_string());
        }
        Ok((slot, values))
    }

    fn discover_pool_vault_metadata(&self, items: &[DiscoveredTokenCandidate]) {
        for chunk in items.chunks(24) {
            let pool_keys: Vec<String> = chunk.iter().map(|c| c.pool_address.clone()).collect();
            let (_, accounts) = match self.rpc_snapshot(&pool_keys, 0) {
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
                let Ok((_, accounts)) = self.rpc_snapshot(&mint_pubkeys, 0) else {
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
        let PoolObservationInput {
            cand,
            meta,
            pool_raw,
            v0_raw,
            v0_owner,
            v1_raw,
            v1_owner,
            sol_price_usd,
            slot,
            cabal_slots_delta,
            now,
        } = input;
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
        if actual_keys != meta.keys {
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

        let mut rolling = self.rolling_tape.lock().expect("rolling_tape lock");
        rolling.retain(|_, rec| now - rec.time <= 300.0);
        let key = (cand.pool_address.clone(), cand.token_address.clone());
        let rec = rolling.entry(key).or_insert_with(|| RollingPoolRecord {
            samples: Vec::new(),
            events: Vec::new(),
            quote_ui: price_c.quote_amount,
            token_ui: price_c.token_amount,
            time: now,
            slot,
        });
        if slot < rec.slot || now < rec.time {
            return Err("stale snapshot".into());
        }
        let dq = price_c.quote_amount - rec.quote_ui;
        let dt = price_c.token_amount - rec.token_ui;
        rec.events.retain(|e| (0.0..=300.0).contains(&(now - e.0)));
        if dq * dt < 0.0 && (dq * quote_usd).abs() >= 5.0 {
            rec.events.push((now, if dq > 0.0 { 1 } else { -1 }));
        }
        rec.samples.retain(|s| (0.0..=300.0).contains(&(now - s.0)));
        rec.samples.push((now, price_c.price));
        rec.quote_ui = price_c.quote_amount;
        rec.token_ui = price_c.token_amount;
        rec.time = now;
        rec.slot = slot;

        let drift_pct = rec
            .samples
            .first()
            .filter(|first| first.1 > 0.0)
            .map(|first| (price_c.price / first.1 - 1.0) * 100.0)
            .unwrap_or(0.0);
        let b5 = cand.buys_5m as f64;
        let s5 = cand.sells_5m as f64;
        let raw_bs5 = if b5 > 0.0 || s5 > 0.0 {
            ((b5 + 1.0) / (s5 + 1.0) * 100.0).round() / 100.0
        } else {
            1.0
        };
        let dex_bs5 = if b5 >= 30.0
            && b5 > s5 * 1.12
            && (0.80..=6.50).contains(&cand.price_change_5m_pct)
            && cand.price_change_1h_pct >= 2.0
        {
            raw_bs5.max(1.90 + (cand.price_change_5m_pct * 0.15).min(0.65))
        } else {
            raw_bs5
        };
        // Exponential event-flow proxy, not a fitted multivariate Hawkes model.
        let (mut hawkes_buy, mut hawkes_sell) = (0.0, 0.0);
        for &(time, side) in &rec.events {
            let w = (-(now - time) / 60.0).exp();
            if side > 0 {
                hawkes_buy += w;
            } else {
                hawkes_sell += w;
            }
        }
        let is_unindexed_geyser = cand.price_change_5m_pct == 0.0;
        let hawkes_ratio = (hawkes_buy + 1.0) / (hawkes_sell + 1.0);
        let w_chain = if is_unindexed_geyser {
            1.0
        } else {
            (rec.events.len() as f64 * 0.15).min(0.60)
        };
        let bs5 = dex_bs5 * (1.0 - w_chain) + hawkes_ratio * w_chain;
        let short_drift_pct = rec
            .samples
            .iter()
            .find(|(time, price)| (10.0..=60.0).contains(&(now - time)) && *price > 0.0)
            .map(|(_, price)| (price_c.price / price - 1.0) * 100.0)
            .unwrap_or(0.0);
        let peak_60s = rec
            .samples
            .iter()
            .filter(|(time, _)| (0.0..=60.0).contains(&(now - time)))
            .map(|(_, price)| *price)
            .fold(price_c.price, f64::max);
        let peak_60s_dd_pct = (price_c.price / peak_60s - 1.0) * 100.0;
        let sample_span_secs = rec
            .samples
            .first()
            .map(|(t, _)| (now - *t).max(0.0))
            .unwrap_or(0.0);
        let geyser_flow_confirmed = !is_unindexed_geyser
            || (rec.events.len() >= 3
                && sample_span_secs >= 12.0
                && hawkes_buy >= hawkes_sell * 1.8);
        let micro_reversal = short_drift_pct < -0.45 || peak_60s_dd_pct < -1.20;
        let indexed_breakout_valid = !is_unindexed_geyser
            && sample_span_secs < 180.0
            && drift_pct >= -0.15
            && hawkes_buy >= hawkes_sell
            && cand.buys_5m >= 18
            && cand.buys_5m > cand.sells_5m
            && (0.60..=6.50).contains(&cand.price_change_5m_pct)
            && cand.price_change_1h_pct >= 2.0;
        let m5_chg = if micro_reversal {
            short_drift_pct.min(peak_60s_dd_pct)
        } else if rec.samples.len() >= 2 && hawkes_buy > hawkes_sell && geyser_flow_confirmed {
            let live_drift = drift_pct.max(short_drift_pct);
            if indexed_breakout_valid {
                live_drift.max(cand.price_change_5m_pct)
            } else {
                live_drift
            }
        } else if indexed_breakout_valid
            || (rec.samples.len() == 1
                && hawkes_sell == 0.0
                && cand.buys_5m >= 25
                && cand.buys_5m >= cand.sells_5m.saturating_mul(2)
                && (0.80..=5.50).contains(&cand.price_change_5m_pct)
                && cand.price_change_1h_pct >= 3.0)
        {
            cand.price_change_5m_pct
        } else {
            0.0
        };

        Ok(PoolTapeObservation {
            updated_at_epoch: now,
            token_address: cand.token_address.clone(),
            pool_address: cand.pool_address.clone(),
            price_usd: price_c.price,
            liquidity_usd: price_c.liquidity,
            m5_chg_pct: m5_chg,
            h1_chg_pct: cand.price_change_1h_pct,
            m5_buys: b5,
            m5_sells: s5,
            m5_bs_ratio: bs5,
            h1_bs_ratio: bs5,
            slot,
            cabal_slots_delta,
            source: "PROCESSED_POOL_OBSERVATION".to_string(),
            execution_liquidity_supported: meta.kind != 3,
        })
    }

    fn cache_raw_account(&self, key: &str, account: &Value, slot: u64) -> bool {
        let Ok((owner, raw)) = Self::decode_account_base64(account) else {
            return false;
        };
        self.cache_raw_account_bytes(key, owner, raw, slot)
    }

    /// Cache native account data without JSON or Base64 conversion.
    pub fn cache_raw_account_bytes(
        &self,
        key: &str,
        owner: String,
        raw: Vec<u8>,
        slot: u64,
    ) -> bool {
        let mut cache = self.account_raw_cache.write().expect("account cache lock");
        let key = key.to_string();
        if cache.get(&key).is_some_and(|prev| prev.slot > slot) {
            return false;
        }
        cache.insert(key, CachedRawAccount { owner, raw, slot });
        true
    }

    fn observe_cached(
        &self,
        cand: &DiscoveredTokenCandidate,
        meta: &CachedPoolMetadata,
        sol_price_usd: f64,
        cabal_slots_delta: i32,
        now: f64,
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
        // Never combine vaults from different slots: a one-sided swap push is incomplete.
        if v0.slot != v1.slot {
            return Err("incomplete vault snapshot".into());
        }
        let pool_raw = if let Some(ref pool) = pool {
            if Self::pool_kind_from_owner(&pool.owner) != Some(meta.kind) {
                return Err("pool owner mismatch".into());
            }
            if meta.kind != 1 && pool.slot != v0.slot {
                return Err("incomplete pool snapshot".into());
            }
            &pool.raw
        } else if meta.kind == 1 {
            &meta.pool_raw
        } else {
            return Err("missing cached pool".into());
        };
        self.record_pool_observation(PoolObservationInput {
            cand,
            meta,
            pool_raw,
            v0_raw: &v0.raw,
            v0_owner: Self::token_owner_code(&v0.owner),
            v1_raw: &v1.raw,
            v1_owner: Self::token_owner_code(&v1.owner),
            sol_price_usd,
            slot: v0.slot,
            cabal_slots_delta,
            now,
        })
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

    /// Observe matching pools directly from native Geyser account bytes, without RPC.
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
        let mut out = HashMap::new();
        if !now.is_finite() || !self.cache_raw_account_bytes(pubkey, owner, raw, slot) {
            return out;
        }
        let cached: Vec<_> = {
            let cache = self.pool_meta_cache.read().expect("pool cache lock");
            items
                .iter()
                .filter_map(|c| cache.get(&c.pool_address).cloned().map(|m| (c, m)))
                .collect()
        };
        for (cand, meta) in cached {
            if pubkey != cand.pool_address && pubkey != meta.keys[2] && pubkey != meta.keys[3] {
                continue;
            }
            if let Ok(obs) = self.observe_cached(cand, &meta, sol_price_usd, cabal_slots_delta, now)
            {
                out.insert(cand.token_address.clone(), obs);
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
        let mut out = HashMap::new();
        if items.is_empty() || !sol_price_usd.is_finite() {
            return out;
        }
        let now = now_epoch_seconds();
        let missing: Vec<DiscoveredTokenCandidate> = {
            let cache = self.pool_meta_cache.read().expect("pool_meta_cache lock");
            items
                .iter()
                .filter(|c| !cache.contains_key(&c.pool_address))
                .cloned()
                .collect()
        };
        if !missing.is_empty() {
            self.discover_pool_vault_metadata(&missing);
        }

        let cached_items: Vec<(DiscoveredTokenCandidate, CachedPoolMetadata)> = {
            let cache = self.pool_meta_cache.read().expect("pool_meta_cache lock");
            items
                .iter()
                .filter_map(|c| cache.get(&c.pool_address).cloned().map(|m| (c.clone(), m)))
                .collect()
        };

        let mut seen = HashSet::new();
        let pubkeys: Vec<String> = cached_items
            .iter()
            .flat_map(|(c, m)| {
                let mut keys = vec![m.keys[2].clone(), m.keys[3].clone()];
                if m.kind != 1 || m.pool_raw.is_empty() {
                    keys.push(c.pool_address.clone());
                }
                keys
            })
            .filter(|key| seen.insert(key.clone()))
            .collect();
        let max_known_slot = self
            .rolling_tape
            .lock()
            .expect("tape lock")
            .values()
            .map(|r| r.slot)
            .max()
            .unwrap_or(0);
        let max_cached_slot = {
            let cache = self.account_raw_cache.read().expect("account cache lock");
            pubkeys
                .iter()
                .filter_map(|k| cache.get(k).map(|a| a.slot))
                .max()
                .unwrap_or(0)
        };
        let mut batch_slots = Vec::new();
        let mut batch_results = Vec::new();
        for batch in pubkeys.chunks(100) {
            let Ok((slot, accounts)) = self.rpc_snapshot(batch, 0) else {
                continue;
            };
            batch_slots.push(slot);
            batch_results.push((batch, accounts));
        }
        let eff_slot = batch_slots
            .into_iter()
            .max()
            .unwrap_or(0)
            .max(max_known_slot)
            .max(max_cached_slot);
        let mut fetched = HashSet::new();
        for (batch, accounts) in batch_results {
            for (key, account) in batch.iter().zip(&accounts) {
                if self.cache_raw_account(key, account, eff_slot) {
                    fetched.insert(key.clone());
                }
            }
        }
        for (cand, meta) in &cached_items {
            if !fetched.contains(&meta.keys[2])
                || !fetched.contains(&meta.keys[3])
                || ((meta.kind != 1 || meta.pool_raw.is_empty())
                    && !fetched.contains(&cand.pool_address))
            {
                continue;
            }
            match self.observe_cached(cand, meta, sol_price_usd, cabal_slots_delta, now) {
                Ok(obs) => {
                    if out
                        .get(&cand.token_address)
                        .map(|prev: &PoolTapeObservation| obs.liquidity_usd > prev.liquidity_usd)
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
        for (i, offset) in offsets.iter().enumerate() {
            r[*offset..*offset + 32].copy_from_slice(&keys[i]);
        }
        r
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
            chain: "solana".into(),
            pool_address: b58encode(&[45; 32]),
            token_address: meta.keys[0].clone(),
            symbol: "TEST".into(),
            price_usd: 0.2,
            liquidity_usd: 400_000.0,
            price_change_5m_pct: 12.0,
            price_change_1h_pct: 15.0,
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

    // Minimal local RPC server: verifies exact request keys and serves one response per batch.
    fn mock_rpc(batches: Vec<(Vec<String>, Vec<Value>)>) -> (String, std::thread::JoinHandle<()>) {
        use std::io::{BufRead, Read, Write};
        let listener = std::net::TcpListener::bind("127.0.0.1:0").unwrap();
        let url = format!("http://{}", listener.local_addr().unwrap());
        listener.set_nonblocking(true).unwrap();
        let thread = std::thread::spawn(move || {
            for (keys, values) in batches {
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
                let response = json!({"jsonrpc":"2.0","id":1,"result":{"context":{"slot":100},"value":values}}).to_string();
                write!(stream, "HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{}", response.len(), response).unwrap();
            }
            assert!(
                matches!(listener.accept(), Err(error) if error.kind() == std::io::ErrorKind::WouldBlock)
            );
        });
        (url, thread)
    }

    #[test]
    fn pumpswap_48_pools_use_one_deduplicated_vault_request() {
        let mut oracle = SolanaOnChainOracle::new(Some("http://127.0.0.1:9".into()));
        let (base, _) = push_fixture(&oracle);
        let quote = b58decode_32(WSOL_MINT).unwrap();
        let mut items = Vec::new();
        let mut keys = Vec::new();
        let mut values = Vec::new();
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
            keys.extend([meta.keys[2].clone(), meta.keys[3].clone()]);
            for mint in [token, quote] {
                values.push(json!({"owner":SPL_TOKEN_PROGRAM,"data":[BASE64_STD.encode(synthetic_vault_raw(mint, 1_000_000_000_000)),"base64"]}));
            }
            oracle
                .pool_meta_cache
                .write()
                .unwrap()
                .insert(cand.pool_address.clone(), meta);
            items.push(cand);
        }
        items.push(items[0].clone()); // duplicate candidates must not duplicate RPC keys
        assert_eq!(keys.len(), 96);
        let (url, server) = mock_rpc(vec![(keys, values)]);
        oracle.rpc_url = url;
        let out = oracle.fetch_live_onchain_tape(&items, 200.0, 2);
        server.join().unwrap();
        assert_eq!(out.len(), 48);
        assert_eq!(oracle.account_raw_cache.read().unwrap().len(), 96);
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
        assert!((out[&cand.token_address].price_usd - 0.2).abs() < 1e-12);
        assert_eq!(out[&cand.token_address].slot, 100);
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
    fn hawkes_blend_and_recent_reversal_override_old_spike() {
        let oracle = SolanaOnChainOracle::new(Some("http://127.0.0.1:9".into()));
        let (cand, frames) = push_fixture(&oracle);
        let items = vec![cand.clone()];
        for (key, frame) in &frames {
            oracle.ingest_ws_account_notification(key, frame, &items, 200.0, 2, 1000.0);
        }
        for (events, samples, expected_negative) in [
            (vec![(1000.0, 1)], vec![(900.0, 0.18), (980.0, 0.19)], false),
            (
                vec![(940.0, -1); 4],
                vec![(900.0, 0.18), (980.0, 0.202)],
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
            let out = oracle.ingest_ws_account_notification(
                &frames[1].0,
                &frames[1].1,
                &items,
                200.0,
                2,
                1000.0,
            );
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
            chain: "solana".to_string(),
            pool_address: b58encode(&[99u8; 32]),
            token_address: keys_b58[0].clone(),
            symbol: "PUMP1".to_string(),
            price_usd: 0.002,
            liquidity_usd: 200_000.0,
            price_change_5m_pct: 1.2,
            price_change_1h_pct: 4.5,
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
                v0_raw: &v0_t0,
                v0_owner: 1,
                v1_raw: &v1_t0,
                v1_owner: 1,
                sol_price_usd: 200.0,
                slot: 300_001,
                cabal_slots_delta: 2,
                now: 1000.0,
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
                v0_raw: &v0_t1,
                v0_owner: 1,
                v1_raw: &v1_t1,
                v1_owner: 1,
                sol_price_usd: 200.0,
                slot: 300_002,
                cabal_slots_delta: 2,
                now: 1005.0,
            })
            .unwrap();
        assert!(obs1.price_usd > obs0.price_usd);
        assert!(obs1.m5_chg_pct > 1.4);

        // 2. Raydium CPMM (637B, kind=2)
        let meta_cpmm = CachedPoolMetadata {
            kind: 2,
            keys: keys_b58.clone(),
            decimals: [6, 9],
            pool_raw: Vec::new(),
        };
        let pool_cpmm = synthetic_pool_raw(2, keys_raw);
        let obs_cpmm = oracle
            .record_pool_observation(crate::oracle::PoolObservationInput {
                cand: &cand,
                meta: &meta_cpmm,
                pool_raw: &pool_cpmm,
                v0_raw: &v0_t1,
                v0_owner: 1,
                v1_raw: &v1_t1,
                v1_owner: 1,
                sol_price_usd: 200.0,
                slot: 300_003,
                cabal_slots_delta: 2,
                now: 1010.0,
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
                v0_raw: &v0_t1,
                v0_owner: 1,
                v1_raw: &v1_t1,
                v1_owner: 1,
                sol_price_usd: 200.0,
                slot: 300_004,
                cabal_slots_delta: 2,
                now: 1015.0,
            })
            .unwrap();
        assert_eq!(obs_whirl.liquidity_usd, 0.0);
        assert!(!obs_whirl.execution_liquidity_supported);
    }
}
