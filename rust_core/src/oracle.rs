//! Processed-Commitment Solana On-Chain Pool Vault Oracle (`oracle.rs`):
//!   - Pure-Rust `b58encode` & `b58decode_32` for 32-byte Solana public keys.
//!   - `BoundedFifoCache`: 512-entry FIFO cache where updating an existing key does not extend lifetime.
//!   - `SolanaOnChainOracle`: Calls Helius Frankfurt `getMultipleAccounts` (`commitment: "processed"`)
//!     via `ureq` and decodes `PumpSwap (301B)`, `Raydium CPMM (637B)`, and `Orca Whirlpool (653B)`
//!     via `crate::solana_oracle::{decode_pool, token, price}`, maintaining the 5-minute rolling
//!     reserve & swap delta tape.

use crate::engine::{
    load_dotenv_map, now_epoch_seconds, DiscoveredTokenCandidate, PoolTapeObservation,
};
use base64::engine::general_purpose::STANDARD as BASE64_STD;
use base64::Engine;
use serde_json::{json, Value};
use std::collections::{HashMap, VecDeque};
use std::hash::Hash;
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::{Mutex, RwLock};
use std::time::{Duration, Instant};

pub const B58_ALPHABET: &[u8; 58] = b"123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz";

pub const WSOL_MINT: &str = "So11111111111111111111111111111111111111112";
pub const USDC_MINT: &str = "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v";
pub const SPL_TOKEN_PROGRAM: &str = "TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA";
pub const TOKEN_2022_PROGRAM: &str = "TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb";

pub const PUMPSWAP_PROGRAM: &str = "pAMMBay6oceH9fJKBRHGP5D4bD4sWpmSwMn52FMfXEA";
pub const RAYDIUM_CPMM_PROGRAM: &str = "CPMMoo8L3F4NbTegBCKVNunggL7H1ZpdTHKxQB5qKP1C";
pub const ORCA_WHIRLPOOL_PROGRAM: &str = "whirLbMiicVdio4qvUfM5KAg6Ct8VwpYzGff3uctyCc";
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
pub fn b58decode(input: &str) -> Result<Vec<u8>, String> {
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
pub fn b58decode_32(input: &str) -> Result<[u8; 32], String> {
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

    pub fn len(&self) -> usize {
        self.map.len()
    }

    pub fn is_empty(&self) -> bool {
        self.map.is_empty()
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

/// Processed-Commitment Solana On-Chain Pool Vault Oracle (`SolanaOnChainOracle`).
pub struct SolanaOnChainOracle {
    pub rpc_url: String,
    pub agent: ureq::Agent,
    pub pool_meta_cache: RwLock<BoundedFifoCache<String, CachedPoolMetadata>>,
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

        Self {
            rpc_url: resolved_rpc,
            agent,
            pool_meta_cache: RwLock::new(BoundedFifoCache::new(512)),
            rolling_tape: Mutex::new(HashMap::new()),
            last_errors: RwLock::new(BoundedFifoCache::new(512)),
            last_rtt_ms: AtomicU64::new(431),
        }
    }

    #[inline]
    pub fn pool_kind_from_owner(owner: &str) -> Option<i32> {
        match owner {
            PUMPSWAP_PROGRAM => Some(1),
            RAYDIUM_CPMM_PROGRAM => Some(2),
            ORCA_WHIRLPOOL_PROGRAM => Some(3),
            _ => None,
        }
    }

    #[inline]
    pub fn token_owner_code(owner: &str) -> i32 {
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

    pub fn rpc_snapshot(
        &self,
        pubkeys: &[String],
        min_slot: u64,
    ) -> Result<(u64, Vec<Value>), String> {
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
        let t0 = Instant::now();
        let resp: Value = self
            .agent
            .post(&self.rpc_url)
            .set("Content-Type", "application/json")
            .send_string(&payload.to_string())
            .map_err(|e| e.to_string())?
            .into_json()
            .map_err(|e| e.to_string())?;
        let rtt_hundredths = (t0.elapsed().as_secs_f64() * 100_000.0).round() as u64;
        if rtt_hundredths > 0 {
            self.last_rtt_ms.store(rtt_hundredths, Ordering::Relaxed);
        }

        if resp.get("error").is_some() {
            return Err("RPC snapshot returned error".to_string());
        }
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

    pub fn discover_pool_vault_metadata(&self, items: &[DiscoveredTokenCandidate]) {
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
                decoded_candidates.push((cand.pool_address.clone(), kind, keys));
            }
            if decoded_candidates.is_empty() {
                continue;
            }
            let mint_pubkeys: Vec<String> = decoded_candidates
                .iter()
                .flat_map(|(_, _, keys)| [keys[0].clone(), keys[1].clone()])
                .collect();
            let (_, mint_accounts) = match self.rpc_snapshot(&mint_pubkeys, 0) {
                Ok(res) => res,
                Err(_) => continue,
            };
            if let Ok(mut cache) = self.pool_meta_cache.write() {
                for (i, (pool_addr, kind, keys)) in decoded_candidates.into_iter().enumerate() {
                    let m0 = &mint_accounts[2 * i];
                    let m1 = &mint_accounts[2 * i + 1];
                    let Ok((o0, r0)) = Self::decode_account_base64(m0) else {
                        continue;
                    };
                    let Ok((o1, r1)) = Self::decode_account_base64(m1) else {
                        continue;
                    };
                    let t0 = crate::solana_oracle::token(&r0, Self::token_owner_code(&o0), false);
                    let t1 = crate::solana_oracle::token(&r1, Self::token_owner_code(&o1), false);
                    if t0.status == 0 && t1.status == 0 {
                        cache.insert(
                            pool_addr,
                            CachedPoolMetadata {
                                kind,
                                keys,
                                decimals: [t0.decimals, t1.decimals],
                            },
                        );
                    }
                }
            }
        }
    }

    ///Evaluates a single pool + vault observation against the 5-minute (`300.0s`) rolling reserve & swap delta tape.
    pub fn record_pool_observation(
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
        let bs5 = if b5 > 0.0 || s5 > 0.0 {
            ((b5 + 1.0) / (s5 + 1.0) * 100.0).round() / 100.0
        } else {
            1.0
        };
        let m5_chg = if drift_pct.abs() > 0.05 {
            drift_pct
        } else {
            cand.price_change_5m_pct
        };

        Ok(PoolTapeObservation {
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

        for chunk in cached_items.chunks(32) {
            let pubkeys: Vec<String> = chunk
                .iter()
                .flat_map(|(c, m)| [c.pool_address.clone(), m.keys[2].clone(), m.keys[3].clone()])
                .collect();
            let min_slot = {
                let rolling = self.rolling_tape.lock().expect("rolling_tape lock");
                chunk
                    .iter()
                    .filter_map(|(c, _)| {
                        rolling
                            .get(&(c.pool_address.clone(), c.token_address.clone()))
                            .map(|r| r.slot)
                    })
                    .max()
                    .unwrap_or(0)
            };
            let Ok((slot, accounts)) = self.rpc_snapshot(&pubkeys, min_slot) else {
                continue;
            };

            for (i, (cand, meta)) in chunk.iter().enumerate() {
                let Ok((pool_owner, pool_raw)) = Self::decode_account_base64(&accounts[i * 3])
                else {
                    continue;
                };
                if Self::pool_kind_from_owner(&pool_owner) != Some(meta.kind) {
                    continue;
                }
                let Ok((v0_owner, v0_raw)) = Self::decode_account_base64(&accounts[i * 3 + 1])
                else {
                    continue;
                };
                let Ok((v1_owner, v1_raw)) = Self::decode_account_base64(&accounts[i * 3 + 2])
                else {
                    continue;
                };

                match self.record_pool_observation(crate::oracle::PoolObservationInput {
                    cand,
                    meta,
                    pool_raw: &pool_raw,
                    v0_raw: &v0_raw,
                    v0_owner: Self::token_owner_code(&v0_owner),
                    v1_raw: &v1_raw,
                    v1_owner: Self::token_owner_code(&v1_owner),
                    sol_price_usd,
                    slot,
                    cabal_slots_delta,
                    now,
                }) {
                    Ok(obs) => {
                        let replace = out
                            .get(&cand.token_address)
                            .map(|prev: &PoolTapeObservation| {
                                obs.liquidity_usd > prev.liquidity_usd
                            })
                            .unwrap_or(true);
                        if replace {
                            out.insert(cand.token_address.clone(), obs);
                        }
                        if let Ok(mut errs) = self.last_errors.write() {
                            errs.remove(&cand.pool_address);
                        }
                    }
                    Err(err) => {
                        if let Ok(mut errs) = self.last_errors.write() {
                            errs.insert(cand.pool_address.clone(), err);
                        }
                    }
                }
            }
        }
        out
    }
}

#[cfg(test)]
mod tests {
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
