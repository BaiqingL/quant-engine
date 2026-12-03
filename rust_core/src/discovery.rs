//! Bounded, concurrent Solana DEX pool discovery & SPL/Token-2022 + RugCheck contract security shield (`discovery.rs`).
//!
//! - `AutoDiscoveryEngine`: Concurrently polls GeckoTerminal's 5m/1h/6h (pages 1 & 2) + `h6_tx_count_desc`
//!   Solana pools plus DexScreener searches and bounded Raydium CPMM enrichment.
//! - `ContractSecurityShield`: Concurrently verifies SPL/Token-2022 `mintAuthority == None`,
//!   `freezeAuthority == None`, and RugCheck summary with a bounded 512-entry FIFO cache.

use crate::config::AppConfig;
use crate::engine::DiscoveredTokenCandidate;
use crate::oracle::{
    b58encode, BoundedFifoCache, DEFAULT_SOLANA_PUBLICNODE_RPC_URL, RAYDIUM_AMM_V4_PROGRAM,
    RAYDIUM_CPMM_PROGRAM, SPL_TOKEN_PROGRAM, TOKEN_2022_PROGRAM, USDC_MINT, WSOL_MINT,
};
use crate::util::load_dotenv_map;
use crate::util::{now_epoch_seconds, parse_f64};
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use sha2::{Digest, Sha256};
use std::collections::HashMap;
use std::io::Read;
use std::sync::atomic::{AtomicUsize, Ordering};
use std::sync::{Mutex, RwLock};
use std::time::{Duration, Instant};

pub const GECKOTERMINAL_BASE: &str = "https://api.geckoterminal.com/api/v2";
const RAYDIUM_POOL_LIST: &str = "https://api-v3.raydium.io/pools/info/list";
const USDT_MINT: &str = "Es9vMFrzaCERmJfrF4H2FYD4KCoNkY11McCe8BenwNYB";
const MAX_RAYDIUM_ENRICHMENT_POOLS: usize = 30;
const MAX_PRODUCTION_RAYDIUM_ENRICHMENT_POOLS: usize = 60;
const GECKO_PAGE_CACHE_TTL: Duration = Duration::from_secs(420);
const MAX_DISCOVERY_PAGE_BYTES: u64 = 2 * 1024 * 1024;
const RUGCHECK_SUMMARY_URL_TEMPLATE: &str =
    "https://api.rugcheck.xyz/v1/tokens/{mint}/report/summary";
/// Bounds local reuse, not the age of RugCheck's own cached upstream report.
/// Open positions bypass this cache on every discovery cycle.
pub const SECURITY_CACHE_TTL_SECONDS: f64 = 60.0;

#[derive(Clone, Debug, Serialize, Deserialize, PartialEq)]
pub struct DexMarketsDiscovery {
    pub solana_breakout_tokens: Vec<DiscoveredTokenCandidate>,
}

/// Bounded evidence from the token-summary request already used for verification.
/// Local clocks identify receipt. RugCheck's cached summary has no source report time.
#[derive(Clone, Debug, Serialize, Deserialize, PartialEq)]
pub struct RugCheckProvenance {
    pub source: String,
    pub scope: String,
    pub source_reported_at_epoch: Option<f64>,
    pub request_started_at_epoch: f64,
    pub response_received_at_epoch: Option<f64>,
    pub http_status: Option<u16>,
    pub body_bytes: usize,
    pub body_sha256: Option<String>,
    /// `complete`, `prefix`, or `none`. Prefix bytes can include the limit sentinel.
    pub body_hash_scope: String,
    pub failure_category: Option<String>,
    pub lp_input_kind: String,
    /// The exact finite f64 accepted by the existing parser, before display rounding.
    pub accepted_lp_locked_pct: Option<f64>,
}

#[derive(Clone, Debug, Serialize, Deserialize, PartialEq)]
pub struct TokenSecurityVerdict {
    pub chain: String,
    pub token_address: String,
    pub is_safe: bool,
    pub mint_authority: Option<String>,
    pub freeze_authority: Option<String>,
    pub rugcheck_normalised_score: i64,
    pub lp_locked_pct: f64,
    pub verdict: String,
    /// Local verification completion time; missing legacy timestamps cannot authorize reuse.
    #[serde(default)]
    pub checked_at_epoch: f64,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub rugcheck_provenance: Option<RugCheckProvenance>,
}

impl TokenSecurityVerdict {
    /// Only transport/availability failures may retain an already-open position.
    /// Any observed danger or malformed verification data remains a hard failure.
    pub fn is_transient_failure(&self) -> bool {
        !self.is_safe
            && self.verdict.split("; ").all(|reason| {
                reason.starts_with("RPC_VERIFY_WARNING (")
                    || reason == "RUGCHECK_UNAVAILABLE"
                    || reason.starts_with("RUGCHECK_UNAVAILABLE (")
            })
    }

    pub fn is_fresh_at(&self, now_epoch: f64) -> bool {
        let age = now_epoch - self.checked_at_epoch;
        self.checked_at_epoch.is_finite()
            && self.checked_at_epoch > 0.0
            && now_epoch.is_finite()
            && (0.0..SECURITY_CACHE_TTL_SECONDS).contains(&age)
    }
}

/// Concurrent Solana DEX pool discovery engine (`AutoDiscoveryEngine`).
pub struct AutoDiscoveryEngine {
    pub config: AppConfig,
    pub agent: ureq::Agent,
    pub base_url: String,
    gecko_page_cache: Mutex<HashMap<String, (Instant, Vec<Value>)>>,
    raydium_seed_cache: Mutex<HashMap<String, (Instant, RaydiumPoolIdentity)>>,
    gecko_cursor: AtomicUsize,
}

#[derive(Clone, Debug)]
struct RaydiumPoolIdentity {
    pool_address: String,
    token_address: String,
    quote_address: String,
    liquidity_usd: f64,
    volume_24h_usd: f64,
}

#[inline]
fn parse_optional_f64(val: Option<&Value>) -> Option<f64> {
    match val? {
        Value::Number(n) => n.as_f64().filter(|v| v.is_finite()),
        Value::String(s) => s.trim().parse::<f64>().ok().filter(|v| v.is_finite()),
        _ => None,
    }
}

impl AutoDiscoveryEngine {
    pub fn new(config: Option<AppConfig>) -> Self {
        let agent = ureq::AgentBuilder::new()
            .timeout(Duration::from_secs(6))
            .build();
        Self {
            config: config.unwrap_or_default(),
            agent,
            base_url: GECKOTERMINAL_BASE.to_string(),
            gecko_page_cache: Mutex::new(HashMap::new()),
            raydium_seed_cache: Mutex::new(HashMap::new()),
            gecko_cursor: AtomicUsize::new(0),
        }
    }

    fn build_solana_pool_urls(&self) -> Vec<String> {
        let root = format!("{}/networks/solana", self.base_url.trim_end_matches('/'));
        let mut urls = Vec::with_capacity(7);
        for window in ["5m", "1h", "6h"] {
            for page in [1, 2] {
                urls.push(format!(
                    "{root}/trending_pools?include=base_token&duration={window}&page={page}"
                ));
            }
        }
        urls.push(format!(
            "{root}/pools?include=base_token&sort=h6_tx_count_desc"
        ));
        urls
    }

    fn build_discovery_urls(&self) -> Vec<String> {
        let mut urls = Vec::with_capacity(12);
        if self.base_url == GECKOTERMINAL_BASE {
            for query in [
                "pumpswap",
                "raydium",
                "So11111111111111111111111111111111111111112",
            ] {
                urls.push(format!(
                    "https://api.dexscreener.com/latest/dex/search?q={query}"
                ));
            }
        }
        // Keep all three DexScreener searches in the same concurrent worker batch.
        urls.extend(self.build_solana_pool_urls());
        if self.base_url == GECKOTERMINAL_BASE {
            for sort in ["liquidity", "volume24h"] {
                urls.push(format!(
                    "{RAYDIUM_POOL_LIST}?poolType=standard&poolSortField={sort}&sortType=desc&pageSize=100&page=1"
                ));
            }
        }
        urls
    }

    fn fetch_page(&self, url: &str) -> Vec<Value> {
        self.fetch_page_checked(url).unwrap_or_default()
    }

    fn fetch_page_checked(&self, url: &str) -> Option<Vec<Value>> {
        let first = self
            .agent
            .get(url)
            .set("Accept", "application/json")
            .set("User-Agent", "DeFiCopyTrader/2.0")
            .call();
        let resp = match first {
            Ok(resp) => resp,
            Err(ureq::Error::Transport(_)) if self.base_url == GECKOTERMINAL_BASE => {
                // Cloudflare closes idle HTTP/1.1 keep-alive sockets around ~15s;
                // retry once on a fresh TCP/TLS connection.
                self.agent
                    .get(url)
                    .set("Accept", "application/json")
                    .set("User-Agent", "DeFiCopyTrader/2.0")
                    .call()
                    .ok()?
            }
            Err(_) => return None,
        };
        let mut bytes = Vec::new();
        if resp
            .into_reader()
            .take(MAX_DISCOVERY_PAGE_BYTES + 1)
            .read_to_end(&mut bytes)
            .is_err()
            || bytes.len() as u64 > MAX_DISCOVERY_PAGE_BYTES
        {
            return None;
        }
        let Ok(body) = serde_json::from_slice::<Value>(&bytes) else {
            return None;
        };
        // Raydium's paginated response wraps rows in {success:true,data:{data:[]}}.
        // Its metadata is only a pool-identity seed; fees are verified on chain.
        if body.get("success").is_some() {
            if body.get("success").and_then(Value::as_bool) != Some(true) {
                return None;
            }
            return Some(
                body.pointer("/data/data")
                    .and_then(Value::as_array)
                    .map(|rows| rows.iter().take(100).cloned().collect())
                    .unwrap_or_default(),
            );
        }
        Some(
            body.get("data")
                .or_else(|| body.get("pairs"))
                .and_then(Value::as_array)
                .cloned()
                .unwrap_or_default(),
        )
    }

    fn valid_pool_address(value: &str) -> bool {
        const BASE58: &[u8] = b"123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz";
        (32..=44).contains(&value.len()) && value.bytes().all(|byte| BASE58.contains(&byte))
    }

    #[cfg(test)]
    fn raydium_pool_identities(&self, pages: &[Vec<Value>]) -> Vec<RaydiumPoolIdentity> {
        self.raydium_pool_identities_bounded(pages, MAX_RAYDIUM_ENRICHMENT_POOLS)
    }

    fn raydium_pool_identities_bounded(
        &self,
        pages: &[Vec<Value>],
        limit: usize,
    ) -> Vec<RaydiumPoolIdentity> {
        let mut by_pool: HashMap<String, RaydiumPoolIdentity> = HashMap::new();
        let mut conflicting = std::collections::HashSet::new();
        for row in pages.iter().flatten() {
            if !matches!(
                row.get("programId").and_then(Value::as_str),
                Some(RAYDIUM_CPMM_PROGRAM | RAYDIUM_AMM_V4_PROGRAM)
            ) || row.get("type").and_then(Value::as_str) != Some("Standard")
            {
                continue;
            }
            let Some(pool) = row.get("id").and_then(Value::as_str) else {
                continue;
            };
            let Some(a) = row.pointer("/mintA/address").and_then(Value::as_str) else {
                continue;
            };
            let Some(b) = row.pointer("/mintB/address").and_then(Value::as_str) else {
                continue;
            };
            if ![pool, a, b].iter().all(|v| Self::valid_pool_address(v)) || a == b {
                continue;
            }
            let is_quote = |mint: &str| mint == WSOL_MINT || mint == USDC_MINT;
            let (token, quote) = match (is_quote(a), is_quote(b)) {
                (true, false) => (b, a),
                (false, true) => (a, b),
                _ => continue,
            };
            if token == USDT_MINT {
                continue;
            }
            let liquidity_usd = parse_f64(row.get("tvl"));
            let volume_24h_usd = parse_f64(row.pointer("/day/volume"));
            if !liquidity_usd.is_finite()
                || !(self.config.hft.min_pool_liquidity_usd..=2_500_000.0).contains(&liquidity_usd)
                || !volume_24h_usd.is_finite()
                || volume_24h_usd < 0.0
                || conflicting.contains(pool)
            {
                continue;
            }
            if by_pool.get(pool).is_some_and(|existing| {
                existing.token_address != token || existing.quote_address != quote
            }) {
                by_pool.remove(pool);
                conflicting.insert(pool.to_owned());
                continue;
            }
            by_pool
                .entry(pool.to_owned())
                .or_insert_with(|| RaydiumPoolIdentity {
                    pool_address: pool.to_owned(),
                    token_address: token.to_owned(),
                    quote_address: quote.to_owned(),
                    liquidity_usd,
                    volume_24h_usd,
                });
        }
        let mut identities: Vec<_> = by_pool.into_values().collect();
        let tier_rank = |id: &RaydiumPoolIdentity| -> u8 {
            if limit <= MAX_RAYDIUM_ENRICHMENT_POOLS
                || ((650_000.0..=2_080_000.0).contains(&id.liquidity_usd)
                    && id.volume_24h_usd >= 2_000.0)
            {
                0
            } else if (300_000.0..650_000.0).contains(&id.liquidity_usd)
                && id.volume_24h_usd >= 4_000.0
            {
                1
            } else {
                2
            }
        };
        identities.sort_by(|a, b| {
            tier_rank(a)
                .cmp(&tier_rank(b))
                .then_with(|| b.volume_24h_usd.total_cmp(&a.volume_24h_usd))
                .then_with(|| b.liquidity_usd.total_cmp(&a.liquidity_usd))
                .then_with(|| a.pool_address.cmp(&b.pool_address))
        });
        identities.truncate(limit);
        identities
    }

    fn raydium_enrichment_url(&self, identities: &[RaydiumPoolIdentity]) -> Option<String> {
        if self.base_url != GECKOTERMINAL_BASE || identities.is_empty() {
            return None;
        }
        Some(format!(
            "https://api.dexscreener.com/latest/dex/pairs/solana/{}",
            identities
                .iter()
                .take(MAX_RAYDIUM_ENRICHMENT_POOLS)
                .map(|row| row.pool_address.as_str())
                .collect::<Vec<_>>()
                .join(",")
        ))
    }

    fn verified_raydium_pairs(identities: &[RaydiumPoolIdentity], pairs: Vec<Value>) -> Vec<Value> {
        pairs
            .into_iter()
            .filter(|pair| {
                let Some(identity) = identities.iter().find(|identity| {
                    pair.get("pairAddress").and_then(Value::as_str)
                        == Some(identity.pool_address.as_str())
                }) else {
                    return false;
                };
                pair.get("chainId").and_then(Value::as_str) == Some("solana")
                    && pair.get("dexId").and_then(Value::as_str) == Some("raydium")
                    && pair.pointer("/baseToken/address").and_then(Value::as_str)
                        == Some(identity.token_address.as_str())
                    && pair.pointer("/quoteToken/address").and_then(Value::as_str)
                        == Some(identity.quote_address.as_str())
            })
            .collect()
    }

    /// Parses market observations, keeping the deepest eligible pool per token and ranking breakouts first.
    fn parse_pool_pages(&self, pages: &[Vec<Value>]) -> Vec<DiscoveredTokenCandidate> {
        let mut pools = Vec::new();
        let min_liq = self.config.hft.min_pool_liquidity_usd;

        for page in pages {
            for pool in page {
                if let Some(candidate) = Self::parse_dexscreener_pair(pool) {
                    pools.push(candidate);
                    continue;
                }
                if let Some(dex) = pool.pointer("/relationships/dex/data/id") {
                    if !matches!(dex.as_str(), Some("pumpswap" | "raydium" | "orca")) {
                        continue;
                    }
                }
                let Some(attr) = pool.get("attributes") else {
                    continue;
                };
                let Some(rel) = pool
                    .get("relationships")
                    .and_then(|r| r.get("base_token"))
                    .and_then(|b| b.get("data"))
                    .and_then(|d| d.get("id"))
                    .and_then(Value::as_str)
                else {
                    continue;
                };
                let Some(token_address) = rel.strip_prefix("solana_") else {
                    continue;
                };
                if matches!(token_address, WSOL_MINT | USDC_MINT | USDT_MINT) {
                    continue;
                }
                let address = attr
                    .get("address")
                    .and_then(Value::as_str)
                    .unwrap_or_default()
                    .trim();
                let price = parse_f64(attr.get("base_token_price_usd"));
                let liquidity = parse_f64(attr.get("reserve_in_usd"));
                if address.is_empty()
                    || !price.is_finite()
                    || !liquidity.is_finite()
                    || price <= 0.0
                    || liquidity < min_liq
                    || liquidity > 2_500_000.0
                {
                    continue;
                }
                let name = attr.get("name").and_then(Value::as_str).unwrap_or("");
                let symbol = name.split(" / ").next().unwrap_or(name).to_string();
                let changes = attr.get("price_change_percentage");
                let tx_m5 = attr.get("transactions").and_then(|t| t.get("m5"));
                let buys_5m = tx_m5
                    .and_then(|m| m.get("buys"))
                    .and_then(Value::as_u64)
                    .unwrap_or(0) as u32;
                let sells_5m = tx_m5
                    .and_then(|m| m.get("sells"))
                    .and_then(Value::as_u64)
                    .unwrap_or(0) as u32;

                pools.push(DiscoveredTokenCandidate {
                    discovery_source: crate::engine::DiscoverySource::GeckoTerminal,
                    chain: "solana".to_string(),
                    pool_address: address.to_string(),
                    token_address: token_address.to_string(),
                    symbol,
                    price_usd: price,
                    liquidity_usd: liquidity,
                    price_change_5m_pct: parse_f64(changes.and_then(|c| c.get("m5"))),
                    price_change_1h_pct: parse_f64(changes.and_then(|c| c.get("h1"))),
                    price_change_6h_pct: parse_optional_f64(changes.and_then(|c| c.get("h6"))),
                    buys_5m,
                    sells_5m,
                });
            }
        }

        let mut by_token: HashMap<String, DiscoveredTokenCandidate> = HashMap::new();
        for candidate in pools {
            if candidate.token_address.trim().is_empty()
                || candidate.pool_address.trim().is_empty()
                || !candidate.price_usd.is_finite()
                || candidate.price_usd <= 0.0
                || !candidate.liquidity_usd.is_finite()
                || candidate.liquidity_usd < min_liq
                || candidate.liquidity_usd > 2_500_000.0
            {
                continue;
            }
            let entry = by_token
                .entry(candidate.token_address.clone())
                .or_insert_with(|| candidate.clone());
            if candidate.liquidity_usd > entry.liquidity_usd {
                *entry = candidate;
            }
        }
        let mut pools: Vec<_> = by_token.into_values().collect();
        let is_breakout = |c: &DiscoveredTokenCandidate| {
            c.buys_5m >= 12 && c.buys_5m > c.sells_5m && c.price_change_5m_pct >= 0.40
        };
        pools.sort_by(|a, b| {
            is_breakout(b)
                .cmp(&is_breakout(a))
                .then_with(|| b.buys_5m.cmp(&a.buys_5m))
                .then_with(|| b.liquidity_usd.total_cmp(&a.liquidity_usd))
                .then_with(|| a.token_address.cmp(&b.token_address))
        });
        pools
    }

    fn parse_dexscreener_pair(pair: &Value) -> Option<DiscoveredTokenCandidate> {
        if pair.get("chainId")?.as_str()? != "solana"
            || !matches!(pair.get("dexId")?.as_str()?, "pumpswap" | "raydium")
        {
            return None;
        }
        if pair
            .get("labels")
            .and_then(Value::as_array)
            .is_some_and(|labels| {
                labels
                    .iter()
                    .filter_map(Value::as_str)
                    .any(|label| matches!(label, "CLMM" | "DLMM"))
            })
        {
            return None;
        }
        let token_address = pair.pointer("/baseToken/address")?.as_str()?.to_string();
        if matches!(token_address.as_str(), WSOL_MINT | USDC_MINT | USDT_MINT) {
            return None;
        }
        if let Some(quote_addr) = pair.pointer("/quoteToken/address").and_then(Value::as_str) {
            if quote_addr != WSOL_MINT && quote_addr != USDC_MINT {
                return None;
            }
        }
        Some(DiscoveredTokenCandidate {
            discovery_source: crate::engine::DiscoverySource::DexScreener,
            chain: "solana".to_string(),
            pool_address: pair.get("pairAddress")?.as_str()?.trim().to_string(),
            token_address,
            symbol: pair
                .pointer("/baseToken/symbol")
                .and_then(Value::as_str)
                .unwrap_or_default()
                .to_string(),
            price_usd: parse_f64(pair.get("priceUsd")),
            liquidity_usd: parse_f64(pair.pointer("/liquidity/usd")),
            price_change_5m_pct: parse_f64(pair.pointer("/priceChange/m5")),
            price_change_1h_pct: parse_f64(pair.pointer("/priceChange/h1")),
            price_change_6h_pct: parse_optional_f64(pair.pointer("/priceChange/h6")),
            buys_5m: pair
                .pointer("/txns/m5/buys")
                .and_then(Value::as_u64)
                .unwrap_or(0) as u32,
            sells_5m: pair
                .pointer("/txns/m5/sells")
                .and_then(Value::as_u64)
                .unwrap_or(0) as u32,
        })
    }

    /// Batch-enriches up to 60 Geyser-observed Solana pool addresses via DexScreener
    /// (`30` addresses per `/latest/dex/pairs/solana/...` request), returning verified
    /// WSOL/USDC PumpSwap & Raydium candidates within `$min_liq..=$2.5M`.
    pub fn enrich_solana_pool_addresses(
        &self,
        pool_addresses: &[String],
    ) -> Vec<DiscoveredTokenCandidate> {
        self.enrich_solana_pool_addresses_checked(pool_addresses)
            .unwrap_or_default()
    }

    pub fn enrich_solana_pool_addresses_checked(
        &self,
        pool_addresses: &[String],
    ) -> Option<Vec<DiscoveredTokenCandidate>> {
        if self.base_url != GECKOTERMINAL_BASE || pool_addresses.is_empty() {
            return None;
        }
        let mut unique = Vec::with_capacity(60);
        for addr in pool_addresses {
            let trimmed = addr.trim();
            if Self::valid_pool_address(trimmed)
                && !unique.iter().any(|existing| existing == trimmed)
            {
                unique.push(trimmed.to_owned());
                if unique.len() >= 60 {
                    break;
                }
            }
        }
        if unique.is_empty() {
            return Some(Vec::new());
        }
        let urls: Vec<String> = unique
            .chunks(MAX_RAYDIUM_ENRICHMENT_POOLS)
            .map(|chunk| {
                format!(
                    "https://api.dexscreener.com/latest/dex/pairs/solana/{}",
                    chunk.join(",")
                )
            })
            .collect();
        let mut pages = vec![None; urls.len()];
        std::thread::scope(|s| {
            let handles: Vec<_> = urls
                .iter()
                .map(|url| s.spawn(move || self.fetch_page_checked(url)))
                .collect();
            for (dst, handle) in pages.iter_mut().zip(handles) {
                if let Ok(page) = handle.join() {
                    *dst = page;
                }
            }
        });
        if pages.iter().any(Option::is_none) {
            // Do not allow a failed DexScreener chunk to mark unreturned pools as ineligible.
            let ok_pages: Vec<Vec<Value>> = pages.into_iter().flatten().collect();
            if ok_pages.is_empty() {
                return None;
            }
            return None;
        }
        let ok_pages: Vec<Vec<Value>> = pages.into_iter().flatten().collect();
        Some(self.parse_pool_pages(&ok_pages))
    }

    pub fn discover_dex_tokens_and_wallets(&self) -> DexMarketsDiscovery {
        if self.base_url != GECKOTERMINAL_BASE {
            let urls = self.build_discovery_urls();
            let mut pages = vec![Vec::new(); urls.len()];
            for chunk_start in (0..urls.len()).step_by(4) {
                let end = (chunk_start + 4).min(urls.len());
                let slice_urls = &urls[chunk_start..end];
                let slice_pages = &mut pages[chunk_start..end];
                std::thread::scope(|s| {
                    let mut handles = Vec::with_capacity(slice_urls.len());
                    for url in slice_urls {
                        handles.push(s.spawn(move || self.fetch_page(url)));
                    }
                    for (dst, h) in slice_pages.iter_mut().zip(handles) {
                        if let Ok(page) = h.join() {
                            *dst = page;
                        }
                    }
                });
            }
            return DexMarketsDiscovery {
                solana_breakout_tokens: self.parse_pool_pages(&pages),
            };
        }

        // Production mode: rotate 1 GeckoTerminal trending URL per 15s cycle (4 req/min,
        // avoiding HTTP 429 burst blocks) while serving warm cached GT pages up to 240s,
        // alongside broadened DexScreener search queries and Raydium Standard pages 1-3.
        let mut gecko_urls = self.build_solana_pool_urls();
        let root = format!("{}/networks/solana", self.base_url.trim_end_matches('/'));
        for page in [1, 2] {
            gecko_urls.push(format!(
                "{root}/dexes/pumpswap/pools?include=base_token&page={page}"
            ));
        }
        let scheduled_gecko_url = if gecko_urls.is_empty() {
            None
        } else {
            let idx = self.gecko_cursor.fetch_add(1, Ordering::Relaxed) % gecko_urls.len();
            Some(gecko_urls[idx].clone())
        };

        let mut fetch_urls = Vec::with_capacity(12);
        for query in [
            "pumpswap",
            "raydium",
            "So11111111111111111111111111111111111111112",
            "pump",
            "bonk",
            "solana%20pumpswap",
            "wsol%20raydium",
        ] {
            fetch_urls.push(format!(
                "https://api.dexscreener.com/latest/dex/search?q={query}"
            ));
        }
        if let Some(ref gt_url) = scheduled_gecko_url {
            fetch_urls.push(gt_url.clone());
        }
        fetch_urls.push(format!(
            "{RAYDIUM_POOL_LIST}?poolType=standard&poolSortField=liquidity&sortType=desc&pageSize=100&page=1"
        ));
        for page in [1, 2, 3] {
            fetch_urls.push(format!(
                "{RAYDIUM_POOL_LIST}?poolType=standard&poolSortField=volume24h&sortType=desc&pageSize=100&page={page}"
            ));
        }

        let mut pages = vec![Vec::new(); fetch_urls.len()];
        for chunk_start in (0..fetch_urls.len()).step_by(4) {
            let end = (chunk_start + 4).min(fetch_urls.len());
            let slice_urls = &fetch_urls[chunk_start..end];
            let slice_pages = &mut pages[chunk_start..end];
            std::thread::scope(|s| {
                let mut handles = Vec::with_capacity(slice_urls.len());
                for url in slice_urls {
                    handles.push(s.spawn(move || self.fetch_page(url)));
                }
                for (dst, h) in slice_pages.iter_mut().zip(handles) {
                    if let Ok(page) = h.join() {
                        *dst = page;
                    }
                }
            });
        }

        if let Some(ref gt_url) = scheduled_gecko_url {
            let gt_idx = fetch_urls.iter().position(|u| u == gt_url);
            if let Ok(mut cache) = self.gecko_page_cache.lock() {
                let now = Instant::now();
                cache.retain(|_, (ts, _)| now.duration_since(*ts) <= GECKO_PAGE_CACHE_TTL);
                if let Some(idx) = gt_idx {
                    if !pages[idx].is_empty() {
                        cache.insert(gt_url.clone(), (now, pages[idx].clone()));
                    }
                }
                for (cached_url, (_, cached_rows)) in cache.iter() {
                    if Some(cached_url) != scheduled_gecko_url.as_ref() {
                        pages.push(cached_rows.clone());
                    }
                }
            }
        }

        let fresh_identities =
            self.raydium_pool_identities_bounded(&pages, MAX_PRODUCTION_RAYDIUM_ENRICHMENT_POOLS);
        let identities = if let Ok(mut seed_cache) = self.raydium_seed_cache.lock() {
            let now = Instant::now();
            seed_cache.retain(|_, (ts, _)| now.duration_since(*ts) <= Duration::from_secs(600));
            for id in fresh_identities {
                seed_cache.insert(id.pool_address.clone(), (now, id));
            }
            let mut merged: Vec<RaydiumPoolIdentity> =
                seed_cache.values().map(|(_, id)| id.clone()).collect();
            let tier_rank = |id: &RaydiumPoolIdentity| -> u8 {
                if (650_000.0..=2_080_000.0).contains(&id.liquidity_usd)
                    && id.volume_24h_usd >= 2_000.0
                {
                    0
                } else if (300_000.0..650_000.0).contains(&id.liquidity_usd)
                    && id.volume_24h_usd >= 4_000.0
                {
                    1
                } else {
                    2
                }
            };
            merged.sort_by(|a, b| {
                tier_rank(a)
                    .cmp(&tier_rank(b))
                    .then_with(|| b.volume_24h_usd.total_cmp(&a.volume_24h_usd))
                    .then_with(|| b.liquidity_usd.total_cmp(&a.liquidity_usd))
                    .then_with(|| a.pool_address.cmp(&b.pool_address))
            });
            merged.truncate(MAX_PRODUCTION_RAYDIUM_ENRICHMENT_POOLS);
            merged
        } else {
            fresh_identities
        };
        if !identities.is_empty() {
            let chunks: Vec<&[RaydiumPoolIdentity]> =
                identities.chunks(MAX_RAYDIUM_ENRICHMENT_POOLS).collect();
            let urls: Vec<String> = chunks
                .iter()
                .filter_map(|chunk| self.raydium_enrichment_url(chunk))
                .collect();
            let mut enriched_pages = vec![Vec::new(); urls.len()];
            std::thread::scope(|s| {
                let handles: Vec<_> = urls
                    .iter()
                    .map(|url| s.spawn(move || self.fetch_page(url)))
                    .collect();
                for (dst, handle) in enriched_pages.iter_mut().zip(handles) {
                    if let Ok(pairs) = handle.join() {
                        *dst = pairs;
                    }
                }
            });
            for (chunk, pairs) in chunks.into_iter().zip(enriched_pages) {
                pages.push(Self::verified_raydium_pairs(chunk, pairs));
            }
        }

        DexMarketsDiscovery {
            solana_breakout_tokens: self.parse_pool_pages(&pages),
        }
    }
}

impl Default for AutoDiscoveryEngine {
    fn default() -> Self {
        Self::new(None)
    }
}

/// Solana contract security shield verifying SPL/Token-2022 `mintAuthority == None`,
/// `freezeAuthority == None`, and RugCheck summary with a bounded 512-entry FIFO cache.
pub struct ContractSecurityShield {
    pub rpc_url: String,
    pub rugcheck_url_template: String,
    pub agent: ureq::Agent,
    pub cache: RwLock<BoundedFifoCache<String, TokenSecurityVerdict>>,
}

impl ContractSecurityShield {
    /// Never persist `ureq::Error`'s Display text: it can include credential-bearing RPC URLs.
    fn safe_http_error(error: &ureq::Error) -> String {
        match error {
            ureq::Error::Status(status, _) => format!("HTTP {status}"),
            ureq::Error::Transport(error) => format!("transport {:?}", error.kind()),
        }
    }

    pub fn new(rpc_url: Option<String>) -> Self {
        let env_map = load_dotenv_map();
        let helius_key = std::env::var("HELIUS_API_KEY")
            .ok()
            .or_else(|| env_map.get("HELIUS_API_KEY").cloned())
            .unwrap_or_default()
            .trim()
            .to_string();
        let resolved_rpc = rpc_url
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
            .timeout(Duration::from_secs(6))
            .build();
        Self {
            rpc_url: resolved_rpc,
            rugcheck_url_template: RUGCHECK_SUMMARY_URL_TEMPLATE.to_string(),
            agent,
            cache: RwLock::new(BoundedFifoCache::new(512)),
        }
    }

    /// Decodes binary SPL Token (`Tokenkeg...`) or Token-2022 (`TokenzQd...`) mint layout (82+ bytes)
    /// to extract `mintAuthority` (`COption<Pubkey>` at `0..36`), `freezeAuthority` (`COption<Pubkey>` at `46..82`),
    /// and verify Token-2022 TLV extensions (rejecting unmodeled behavior).
    fn decode_binary_mint_authorities(
        owner: &str,
        raw: &[u8],
    ) -> Result<(Option<String>, Option<String>), String> {
        let owner_code = match owner {
            SPL_TOKEN_PROGRAM => 1,
            TOKEN_2022_PROGRAM => 2,
            _ => return Err("unsupported token program owner".to_string()),
        };
        let tok = crate::solana_oracle::token(raw, owner_code, false);
        if tok.status == -2 {
            return Err("RUGCHECK_DANGER (TransferFeeConfig)".to_string());
        }
        if tok.status == -3 {
            return Err("UNSUPPORTED_TOKEN_EXTENSION".to_string());
        }
        if tok.status != 0 || raw.len() < 82 {
            return Err("invalid SPL/Token-2022 mint layout".to_string());
        }
        fn decode_coption_pubkey(
            raw: &[u8],
            offset: usize,
            label: &str,
        ) -> Result<Option<String>, String> {
            let tag = u32::from_le_bytes([
                raw[offset],
                raw[offset + 1],
                raw[offset + 2],
                raw[offset + 3],
            ]);
            match tag {
                0 => Ok(None),
                1 => Ok(Some(b58encode(&raw[offset + 4..offset + 36]))),
                _ => Err(format!("invalid {label} COption tag")),
            }
        }
        let mint_auth = decode_coption_pubkey(raw, 0, "mintAuthority")?;
        let freeze_auth = decode_coption_pubkey(raw, 46, "freezeAuthority")?;
        Ok((mint_auth, freeze_auth))
    }

    fn rpc_check_mint(
        &self,
        mint_address: &str,
    ) -> (Option<String>, Option<String>, Option<String>) {
        let payload = json!({
            "jsonrpc": "2.0",
            "id": 1,
            "method": "getAccountInfo",
            "params": [mint_address, { "encoding": "base64" }]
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
        let mut last_warning = "RPC_VERIFY_WARNING (unavailable)".to_string();
        for url in endpoints {
            let resp = match self
                .agent
                .post(url)
                .set("Content-Type", "application/json")
                .send_string(&payload_str)
            {
                Ok(r) => r,
                Err(e) => {
                    last_warning = format!("RPC_VERIFY_WARNING ({})", Self::safe_http_error(&e));
                    continue;
                }
            };
            let Ok(val) = resp.into_json::<Value>() else {
                last_warning = "RPC_VERIFY_WARNING (invalid json)".to_string();
                continue;
            };
            match Self::decode_rpc_mint(&val) {
                Ok((mint_auth, freeze_auth)) => return (mint_auth, freeze_auth, None),
                Err(err) => {
                    if err.contains("TransferFeeConfig")
                        || err == "UNSUPPORTED_TOKEN_EXTENSION"
                        || err.contains("mint layout")
                        || err.contains("COption tag")
                        || err.contains("unsupported token program")
                    {
                        return (None, None, Some(format!("RPC_MINT_HARD_FAIL ({err})")));
                    }
                    last_warning = format!("RPC_VERIFY_WARNING ({err})");
                }
            }
        }
        (None, None, Some(last_warning))
    }

    fn decode_rpc_mint(val: &Value) -> Result<(Option<String>, Option<String>), String> {
        if val.get("error").is_some() {
            return Err("RPC returned an error".to_string());
        }
        let account = val
            .get("result")
            .and_then(|r| r.get("value"))
            .ok_or_else(|| "missing mint account".to_string())?;
        let (owner, raw) = crate::oracle::SolanaOnChainOracle::decode_account_base64(account)?;
        Self::decode_binary_mint_authorities(&owner, &raw)
    }

    fn rugcheck_summary(
        &self,
        mint_address: &str,
    ) -> (i64, f64, Vec<String>, Option<RugCheckProvenance>) {
        let mut danger_risks = Vec::new();
        let mut provenance = RugCheckProvenance {
            source: "rugcheck_token_summary".into(),
            scope: "token_mint".into(),
            source_reported_at_epoch: None,
            request_started_at_epoch: now_epoch_seconds(),
            response_received_at_epoch: None,
            http_status: None,
            body_bytes: 0,
            body_sha256: None,
            body_hash_scope: "none".into(),
            failure_category: None,
            lp_input_kind: "not_parsed".into(),
            accepted_lp_locked_pct: None,
        };
        let url = self.rugcheck_url_template.replace("{mint}", mint_address);
        let first_attempt = self
            .agent
            .get(&url)
            .set("Accept", "application/json")
            .call();
        let final_attempt = match first_attempt {
            Err(ureq::Error::Transport(_)) | Err(ureq::Error::Status(400 | 502 | 503 | 504, _))
                if self.rugcheck_url_template == RUGCHECK_SUMMARY_URL_TEMPLATE =>
            {
                std::thread::sleep(Duration::from_millis(50));
                provenance.request_started_at_epoch = now_epoch_seconds();
                let fresh_agent = ureq::AgentBuilder::new()
                    .timeout(Duration::from_secs(5))
                    .build();
                fresh_agent
                    .get(&url)
                    .set("Accept", "application/json")
                    .call()
            }
            other => other,
        };
        let (resp, http_failure) = match final_attempt {
            Ok(resp) => (resp, None),
            Err(ureq::Error::Status(status, resp)) => (resp, Some(format!("HTTP {status}"))),
            Err(error) => {
                provenance.failure_category = Some("transport".into());
                return (
                    1,
                    0.0,
                    vec![format!(
                        "RugCheck verification unavailable ({})",
                        Self::safe_http_error(&error)
                    )],
                    Some(provenance),
                );
            }
        };
        provenance.http_status = Some(resp.status());
        let mut bytes = Vec::new();
        let read_result = resp
            .into_reader()
            .take(MAX_DISCOVERY_PAGE_BYTES + 1)
            .read_to_end(&mut bytes);
        provenance.response_received_at_epoch = Some(now_epoch_seconds());
        provenance.body_bytes = bytes.len();
        provenance.body_sha256 = Some(format!("{:x}", Sha256::digest(&bytes)));
        let oversized = bytes.len() as u64 > MAX_DISCOVERY_PAGE_BYTES;
        provenance.body_hash_scope = if read_result.is_ok() && !oversized {
            "complete"
        } else {
            "prefix"
        }
        .into();
        let read_failure = if oversized {
            Some("body_too_large")
        } else if read_result.is_err() {
            Some("body_read")
        } else {
            None
        };
        if let Some(reason) = http_failure {
            provenance.failure_category = Some("http_status".into());
            return (
                1,
                0.0,
                vec![format!("RugCheck verification unavailable ({reason})")],
                Some(provenance),
            );
        }
        if let Some(reason) = read_failure {
            provenance.failure_category = Some(reason.into());
            return (
                1,
                0.0,
                vec![format!("RugCheck verification unavailable ({reason})")],
                Some(provenance),
            );
        }
        let Ok(rc) = serde_json::from_slice::<Value>(&bytes) else {
            provenance.failure_category = Some("invalid_json".into());
            return (
                1,
                0.0,
                vec!["RugCheck verification unavailable (invalid JSON)".to_string()],
                Some(provenance),
            );
        };
        provenance.lp_input_kind = match rc.get("lpLockedPct") {
            None => "missing",
            Some(Value::Null) => "null",
            Some(Value::Number(_)) => "number",
            Some(Value::String(_)) => "string",
            Some(_) => "other",
        }
        .into();
        provenance.accepted_lp_locked_pct = Self::parse_rugcheck_lp(&rc);
        let (score, lp, risks) = Self::parse_rugcheck_json(&rc, &mut danger_risks);
        if provenance.accepted_lp_locked_pct.is_none() {
            provenance.failure_category = Some("invalid_lp".into());
        } else if !risks.is_empty() {
            provenance.failure_category = Some("summary_risk_or_invalid_data".into());
        }
        (score, lp, risks, Some(provenance))
    }

    fn rugcheck_report_url(&self, mint_address: &str) -> String {
        let base = if self.rugcheck_url_template.contains("/report/summary") {
            self.rugcheck_url_template
                .replace("/report/summary", "/report")
        } else {
            self.rugcheck_url_template.replace("/summary", "/report")
        };
        base.replace("{mint}", mint_address)
    }

    /// Inspects the exact held/candidate pool's `lp.lpLockedPct` in RugCheck's full
    /// token report when `/report/summary` reports `< 25%` LP lock without any danger
    /// risk or elevated score (for example, when dust secondary DLMM pools skew or
    /// transiently replace the primary AMM pool in the summary aggregation).
    fn rugcheck_pool_report(
        &self,
        mint_address: &str,
        pool_address: &str,
    ) -> (i64, f64, Vec<String>, Option<RugCheckProvenance>) {
        let mut danger_risks = Vec::new();
        let mut provenance = RugCheckProvenance {
            source: "rugcheck_pool_report".into(),
            scope: "pool_market".into(),
            source_reported_at_epoch: None,
            request_started_at_epoch: now_epoch_seconds(),
            response_received_at_epoch: None,
            http_status: None,
            body_bytes: 0,
            body_sha256: None,
            body_hash_scope: "none".into(),
            failure_category: None,
            lp_input_kind: "not_parsed".into(),
            accepted_lp_locked_pct: None,
        };
        let url = self.rugcheck_report_url(mint_address);
        let first_attempt = self
            .agent
            .get(&url)
            .set("Accept", "application/json")
            .call();
        let final_attempt = match first_attempt {
            Err(ureq::Error::Transport(_)) | Err(ureq::Error::Status(400 | 502 | 503 | 504, _))
                if self.rugcheck_url_template == RUGCHECK_SUMMARY_URL_TEMPLATE =>
            {
                std::thread::sleep(Duration::from_millis(50));
                provenance.request_started_at_epoch = now_epoch_seconds();
                let fresh_agent = ureq::AgentBuilder::new()
                    .timeout(Duration::from_secs(5))
                    .build();
                fresh_agent
                    .get(&url)
                    .set("Accept", "application/json")
                    .call()
            }
            other => other,
        };
        let (resp, http_failure) = match final_attempt {
            Ok(resp) => (resp, None),
            Err(ureq::Error::Status(status, resp)) => (resp, Some(format!("HTTP {status}"))),
            Err(error) => {
                provenance.failure_category = Some("transport".into());
                return (
                    1,
                    0.0,
                    vec![format!(
                        "RugCheck verification unavailable ({})",
                        Self::safe_http_error(&error)
                    )],
                    Some(provenance),
                );
            }
        };
        provenance.http_status = Some(resp.status());
        let mut bytes = Vec::new();
        let read_result = resp
            .into_reader()
            .take(MAX_DISCOVERY_PAGE_BYTES + 1)
            .read_to_end(&mut bytes);
        provenance.response_received_at_epoch = Some(now_epoch_seconds());
        provenance.body_bytes = bytes.len();
        provenance.body_sha256 = Some(format!("{:x}", Sha256::digest(&bytes)));
        let oversized = bytes.len() as u64 > MAX_DISCOVERY_PAGE_BYTES;
        provenance.body_hash_scope = if read_result.is_ok() && !oversized {
            "complete"
        } else {
            "prefix"
        }
        .into();
        if let Some(reason) = http_failure {
            provenance.failure_category = Some("http_status".into());
            return (
                1,
                0.0,
                vec![format!("RugCheck verification unavailable ({reason})")],
                Some(provenance),
            );
        }
        if oversized || read_result.is_err() {
            let reason = if oversized {
                "body_too_large"
            } else {
                "body_read"
            };
            provenance.failure_category = Some(reason.into());
            return (
                1,
                0.0,
                vec![format!("RugCheck verification unavailable ({reason})")],
                Some(provenance),
            );
        }
        let Ok(rc) = serde_json::from_slice::<Value>(&bytes) else {
            provenance.failure_category = Some("invalid_json".into());
            return (
                1,
                0.0,
                vec!["RugCheck verification unavailable (invalid JSON)".to_string()],
                Some(provenance),
            );
        };
        if rc.get("error").is_some_and(|error| {
            !error.is_null() && error.as_str().is_none_or(|message| !message.is_empty())
        }) {
            danger_risks.push("RugCheck response contains an error".to_string());
        }
        if rc.get("mint").and_then(Value::as_str) != Some(mint_address) {
            danger_risks.push("Invalid RugCheck report mint".to_string());
        }
        if rc.get("rugged") == Some(&Value::Bool(true)) {
            danger_risks.push("Reported danger: Token marked rugged".to_string());
        }
        if !rc.get("risks").is_some_and(Value::is_array) {
            danger_risks.push("Invalid RugCheck response".to_string());
        }
        let score_opt = rc.get("score_normalised").and_then(Value::as_i64);
        if score_opt.is_none_or(|score| !(0..=100).contains(&score)) {
            danger_risks.push("Invalid RugCheck normalized score".to_string());
        }
        let score = score_opt.unwrap_or(1);
        if let Some(risks) = rc.get("risks").and_then(Value::as_array) {
            for r in risks {
                if !r.is_object() {
                    danger_risks.push("Invalid RugCheck risk entry".to_string());
                    continue;
                }
                let lvl = r
                    .get("level")
                    .and_then(Value::as_str)
                    .unwrap_or_default()
                    .to_ascii_lowercase();
                let name = r
                    .get("name")
                    .and_then(Value::as_str)
                    .unwrap_or_default()
                    .to_string();
                if lvl == "danger" || lvl == "critical" {
                    danger_risks.push(format!(
                        "Reported danger: {}",
                        if name.is_empty() {
                            "unspecified danger"
                        } else {
                            &name
                        }
                    ));
                } else if !matches!(lvl.as_str(), "warn" | "warning" | "info") {
                    danger_risks.push("Invalid RugCheck risk severity".to_string());
                }
            }
        }
        let Some(markets) = rc.get("markets").and_then(Value::as_array) else {
            provenance.failure_category = Some("invalid_markets".into());
            danger_risks.push("Invalid RugCheck markets".to_string());
            return (score, 0.0, danger_risks, Some(provenance));
        };
        let Some(pool_market) = markets
            .iter()
            .find(|m| m.get("pubkey").and_then(Value::as_str) == Some(pool_address))
        else {
            if !danger_risks.is_empty() || score > 35 {
                provenance.failure_category = Some("report_risk_or_invalid_data".into());
                return (score, 0.0, danger_risks, Some(provenance));
            }
            provenance.failure_category = Some("pool_market_missing".into());
            return (
                score,
                0.0,
                vec!["RugCheck verification unavailable (pool market omitted)".to_string()],
                Some(provenance),
            );
        };
        let lp_container = pool_market.get("lp").unwrap_or(&Value::Null);
        provenance.lp_input_kind = match lp_container.get("lpLockedPct") {
            None => "missing",
            Some(Value::Null) => "null",
            Some(Value::Number(_)) => "number",
            Some(Value::String(_)) => "string",
            Some(_) => "other",
        }
        .into();
        let lp_opt = Self::parse_rugcheck_lp(lp_container);
        provenance.accepted_lp_locked_pct = lp_opt;
        let Some(lp_locked) = lp_opt else {
            provenance.failure_category = Some("invalid_lp".into());
            danger_risks.push("Invalid RugCheck LP percentage".to_string());
            return (score, 0.0, danger_risks, Some(provenance));
        };
        // Disambiguate secondary Meteora DLMM / CLMM `0%` LP markets (`CATE` `qhJ7kLjr...` = 0%
        // while held primary PumpSwap pool `HMzvs...` = 99.9996% locked): when our exact held
        // `pool_address` has verified `lp_locked >= 25.0%` and the ONLY token-level danger risk
        // is `"Reported danger: Large Amount of LP Unlocked"` (+50 score penalty), clear the
        // secondary-market LP-unlocked artifact while preserving every non-LP danger check.
        let mut eff_score = score;
        if lp_locked >= 25.0
            && !danger_risks.is_empty()
            && danger_risks
                .iter()
                .all(|r| r == "Reported danger: Large Amount of LP Unlocked")
        {
            danger_risks.clear();
            if eff_score > 35 {
                eff_score = (eff_score - 50).max(0);
            }
        }
        if !danger_risks.is_empty() || eff_score > 35 {
            provenance.failure_category = Some("report_risk_or_invalid_data".into());
            return (eff_score, 0.0, danger_risks, Some(provenance));
        }
        (eff_score, lp_locked, danger_risks, Some(provenance))
    }

    fn parse_rugcheck_lp(rc: &Value) -> Option<f64> {
        rc.get("lpLockedPct")
            .and_then(|value| {
                value
                    .as_f64()
                    .or_else(|| value.as_str().and_then(|s| s.parse::<f64>().ok()))
            })
            .filter(|v| v.is_finite() && (0.0..=100.0).contains(v))
    }

    fn parse_rugcheck_json(rc: &Value, danger_risks: &mut Vec<String>) -> (i64, f64, Vec<String>) {
        if rc.get("error").is_some_and(|error| {
            !error.is_null() && error.as_str().is_none_or(|message| !message.is_empty())
        }) {
            danger_risks.push("RugCheck response contains an error".to_string());
        }
        if !rc.get("risks").is_some_and(Value::is_array) {
            danger_risks.push("Invalid RugCheck response".to_string());
        }
        // The schema declares two different scores. The raw sum is unbounded and
        // cannot be substituted for the normalized 0..100 score in our threshold.
        // https://api.rugcheck.xyz/swagger/doc.json (dto.TokenCheckSummary)
        // https://fluxrpc.com/docs/rugcheck/getTokenReportSummary
        let score_opt = rc.get("score_normalised").and_then(Value::as_i64);
        if score_opt.is_none_or(|score| !(0..=100).contains(&score)) {
            danger_risks.push("Invalid RugCheck normalized score".to_string());
        }
        let score = score_opt.unwrap_or(1);
        let lp_opt = Self::parse_rugcheck_lp(rc);
        if lp_opt.is_none() {
            danger_risks.push("Invalid RugCheck LP percentage".to_string());
        }
        // A low risk score and token program ID are not proof that LP was burned.
        // Preserve observed zero/low values until explicit burn evidence is supported.
        let lp_locked = lp_opt.unwrap_or(0.0);
        if let Some(risks) = rc.get("risks").and_then(Value::as_array) {
            for r in risks {
                if !r.is_object() {
                    danger_risks.push("Invalid RugCheck risk entry".to_string());
                    continue;
                }
                let lvl = r
                    .get("level")
                    .and_then(Value::as_str)
                    .unwrap_or_default()
                    .to_ascii_lowercase();
                let name = r
                    .get("name")
                    .and_then(Value::as_str)
                    .unwrap_or_default()
                    .to_string();
                if lvl == "danger" || lvl == "critical" {
                    // Keep provider-reported names distinct from our availability markers.
                    danger_risks.push(format!(
                        "Reported danger: {}",
                        if name.is_empty() {
                            "unspecified danger"
                        } else {
                            &name
                        }
                    ));
                } else if !matches!(lvl.as_str(), "warn" | "warning" | "info") {
                    danger_risks.push("Invalid RugCheck risk severity".to_string());
                }
            }
        }
        (score, lp_locked, danger_risks.clone())
    }

    fn build_verdict(
        mint_address: &str,
        mint_auth: Option<String>,
        freeze_auth: Option<String>,
        rpc_err: Option<String>,
        rugcheck_score: i64,
        lp_locked_pct: f64,
        danger_risks: &[String],
    ) -> TokenSecurityVerdict {
        let mut reasons = Vec::new();
        if let Some(ref m) = mint_auth {
            let short: String = m.chars().take(8).collect();
            reasons.push(format!("ACTIVE_MINT_AUTHORITY ({short}...)"));
        }
        if let Some(ref f) = freeze_auth {
            let short: String = f.chars().take(8).collect();
            reasons.push(format!("ACTIVE_FREEZE_AUTHORITY ({short}...)"));
        }
        if let Some(err) = rpc_err {
            reasons.push(err);
        }
        let report_unavailable = !danger_risks.is_empty()
            && danger_risks.iter().all(|risk| {
                matches!(
                    risk.as_str(),
                    "RugCheck verification unavailable" | "RugCheck worker failed"
                ) || risk.starts_with("RugCheck verification unavailable (")
            });
        if report_unavailable {
            let details: Vec<&str> = danger_risks
                .iter()
                .filter_map(|risk| {
                    risk.strip_prefix("RugCheck verification unavailable (")
                        .and_then(|detail| detail.strip_suffix(')'))
                })
                .collect();
            reasons.push(if details.is_empty() {
                "RUGCHECK_UNAVAILABLE".to_string()
            } else {
                format!("RUGCHECK_UNAVAILABLE ({})", details.join(", "))
            });
        } else if !danger_risks.is_empty() {
            reasons.push(format!("RUGCHECK_DANGER ({})", danger_risks.join(", ")));
        }

        if rugcheck_score > 35 {
            reasons.push(format!("HIGH_RUGCHECK_SCORE ({rugcheck_score})"));
        }
        if !report_unavailable
            && (!lp_locked_pct.is_finite() || !(25.0..=100.0).contains(&lp_locked_pct))
        {
            reasons.push(format!("UNLOCKED_LP ({lp_locked_pct:.1}%)"));
        }
        let hard_fail = !reasons.is_empty();

        TokenSecurityVerdict {
            chain: "solana".to_string(),
            token_address: mint_address.to_string(),
            is_safe: !hard_fail,
            mint_authority: mint_auth,
            freeze_authority: freeze_auth,
            rugcheck_normalised_score: rugcheck_score,
            lp_locked_pct: (lp_locked_pct * 100.0).round() / 100.0,
            verdict: if !hard_fail {
                "PASSED_SOLANA_CONTRACT_SHIELD".to_string()
            } else {
                reasons.join("; ")
            },
            checked_at_epoch: now_epoch_seconds(),
            rugcheck_provenance: None,
        }
    }

    pub fn verify_solana_token(&self, mint_address: &str) -> TokenSecurityVerdict {
        self.verify_solana_pool_token(mint_address, None)
    }

    pub fn verify_solana_pool_token(
        &self,
        mint_address: &str,
        pool_address: Option<&str>,
    ) -> TokenSecurityVerdict {
        let now = now_epoch_seconds();
        if let Ok(cache) = self.cache.read() {
            if let Some(existing) = cache.get(&mint_address.to_string()) {
                // Renew approvals before their admission TTL expires. Waiting
                // until age60 on a completion-driven discovery loop creates a
                // predictable interval where every entry must reject the old
                // check. Half the TTL provides renewal headroom; it does not
                // extend validity or guarantee a slow provider will finish.
                let approval_ready_for_renewal = existing.is_safe
                    && now - existing.checked_at_epoch >= SECURITY_CACHE_TTL_SECONDS * 0.5;
                if existing.is_fresh_at(now)
                    && !approval_ready_for_renewal
                    && (existing.is_safe || !existing.is_transient_failure())
                {
                    return existing.clone();
                }
            }
        }

        self.reverify_solana_pool_token(mint_address, pool_address)
    }

    /// Bypass cached approval to detect changed authorities or RugCheck risks.
    pub fn reverify_solana_token(&self, mint_address: &str) -> TokenSecurityVerdict {
        self.reverify_solana_pool_token(mint_address, None)
    }

    pub fn reverify_solana_pool_token(
        &self,
        mint_address: &str,
        pool_address: Option<&str>,
    ) -> TokenSecurityVerdict {
        // Run Solana RPC getAccountInfo and RugCheck API concurrently in parallel threads
        let (rpc_res, rc_res) = std::thread::scope(|s| {
            let h_rpc = s.spawn(|| self.rpc_check_mint(mint_address));
            let h_rc = s.spawn(|| self.rugcheck_summary(mint_address));
            let rpc_out = h_rpc.join().unwrap_or_else(|_| {
                (
                    None,
                    None,
                    Some("RPC_VERIFY_WARNING (worker failed)".to_string()),
                )
            });
            let rc_out = h_rc
                .join()
                .unwrap_or_else(|_| (1, 0.0, vec!["RugCheck worker failed".to_string()], None));
            (rpc_out, rc_out)
        });

        let (mint_auth, freeze_auth, rpc_err) = rpc_res;
        let (mut rugcheck_score, mut lp_locked_pct, mut danger_risks, mut provenance) = rc_res;
        if let Some(pool) = pool_address.filter(|pool| !pool.is_empty()) {
            let lp_only_summary_alarm = danger_risks
                .iter()
                .all(|r| r == "Reported danger: Large Amount of LP Unlocked")
                && rugcheck_score <= if danger_risks.is_empty() { 35 } else { 85 };
            if mint_auth.is_none()
                && freeze_auth.is_none()
                && rpc_err.is_none()
                && lp_only_summary_alarm
                && lp_locked_pct < 25.0
            {
                (rugcheck_score, lp_locked_pct, danger_risks, provenance) =
                    self.rugcheck_pool_report(mint_address, pool);
            }
        }
        let mut verdict = Self::build_verdict(
            mint_address,
            mint_auth,
            freeze_auth,
            rpc_err,
            rugcheck_score,
            lp_locked_pct,
            &danger_risks,
        );
        verdict.rugcheck_provenance = provenance;

        if let Ok(mut cache) = self.cache.write() {
            cache.insert(mint_address.to_string(), verdict.clone());
        }
        verdict
    }
}

impl Default for ContractSecurityShield {
    fn default() -> Self {
        Self::new(None)
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn verdict_from_report(report: Value) -> TokenSecurityVerdict {
        let (score, lp, risks) =
            ContractSecurityShield::parse_rugcheck_json(&report, &mut Vec::new());
        ContractSecurityShield::build_verdict("mint", None, None, None, score, lp, &risks)
    }

    fn verdict_from_http_summary(
        status: u16,
        body: &[u8],
        declared_length: usize,
    ) -> TokenSecurityVerdict {
        use std::io::Write;
        let listener = std::net::TcpListener::bind("127.0.0.1:0").unwrap();
        let url = format!(
            "http://{}/summary?api-key=private-sentinel",
            listener.local_addr().unwrap()
        );
        let response_body = body.to_vec();
        let server = std::thread::spawn(move || {
            let (mut socket, _) = listener.accept().unwrap();
            socket
                .set_read_timeout(Some(Duration::from_secs(5)))
                .unwrap();
            let mut request = Vec::new();
            while !request.ends_with(b"\r\n\r\n") {
                let mut byte = [0];
                socket.read_exact(&mut byte).unwrap();
                request.push(byte[0]);
                assert!(request.len() < 8192);
            }
            write!(socket, "HTTP/1.1 {status} Fixture\r\nContent-Type: application/json\r\nX-Private: private-sentinel\r\nContent-Length: {declared_length}\r\nConnection: close\r\n\r\n").unwrap();
            // The bounded reader may close an oversized response early.
            let _ = socket.write_all(&response_body);
        });
        let mut shield = ContractSecurityShield::new(Some(url.clone()));
        shield.rugcheck_url_template = url;
        let (score, lp, risks, provenance) = shield.rugcheck_summary("mint");
        server.join().unwrap();
        let mut verdict =
            ContractSecurityShield::build_verdict("mint", None, None, None, score, lp, &risks);
        verdict.rugcheck_provenance = provenance;
        verdict
    }

    #[test]
    fn rugcheck_provenance_preserves_accepted_values_and_excludes_unknown_content() {
        for (value, kind, accepted) in [
            (json!(99.46123456789), "number", 99.46123456789),
            (json!("99.46123456789"), "string", 99.46123456789),
            (json!(0), "number", 0.0),
            (json!("0"), "string", 0.0),
            (json!(0.00001), "number", 0.00001),
        ] {
            let report = json!({"score_normalised": 1, "lpLockedPct": value,
                "risks": [], "unknown": "private-sentinel"});
            let body = serde_json::to_vec(&report).unwrap();
            let verdict = verdict_from_http_summary(200, &body, body.len());
            let expected = verdict_from_report(report);
            assert_eq!(verdict.is_safe, expected.is_safe);
            assert_eq!(verdict.verdict, expected.verdict);
            assert_eq!(verdict.lp_locked_pct, expected.lp_locked_pct);
            let evidence = verdict.rugcheck_provenance.as_ref().unwrap();
            assert_eq!(evidence.source, "rugcheck_token_summary");
            assert_eq!(evidence.scope, "token_mint");
            assert_eq!(evidence.source_reported_at_epoch, None);
            assert!(evidence.request_started_at_epoch > 0.0);
            assert!(
                evidence.response_received_at_epoch.unwrap() >= evidence.request_started_at_epoch
            );
            assert_eq!(evidence.http_status, Some(200));
            assert_eq!(evidence.body_bytes, body.len());
            assert_eq!(
                evidence.body_sha256,
                Some(format!("{:x}", Sha256::digest(&body)))
            );
            assert_eq!(evidence.body_hash_scope, "complete");
            assert_eq!(evidence.failure_category, None);
            assert_eq!(evidence.lp_input_kind, kind);
            assert_eq!(evidence.accepted_lp_locked_pct, Some(accepted));
            let serialized = serde_json::to_string(&evidence).unwrap();
            assert!(serialized.len() < 1024);
            assert!(!serialized.contains("private-sentinel"));
            assert!(!serialized.contains("127.0.0.1"));
        }
    }

    #[test]
    fn rugcheck_provenance_distinguishes_invalid_and_missing_lp_without_changing_denials() {
        for (value, kind) in [
            (None, "missing"),
            (Some(Value::Null), "null"),
            (Some(json!("NaN")), "string"),
            (Some(json!("private-sentinel")), "string"),
            (Some(json!(-1)), "number"),
            (Some(json!(101)), "number"),
            (Some(json!({"value": 100})), "other"),
        ] {
            let mut report = json!({"score_normalised": 1, "risks": []});
            if let Some(value) = value {
                report["lpLockedPct"] = value;
            }
            let body = serde_json::to_vec(&report).unwrap();
            let verdict = verdict_from_http_summary(200, &body, body.len());
            assert!(!verdict.is_safe);
            assert!(!verdict.is_transient_failure());
            assert_eq!(verdict.verdict, verdict_from_report(report).verdict);
            let evidence = verdict.rugcheck_provenance.as_ref().unwrap();
            assert_eq!(evidence.lp_input_kind, kind);
            assert_eq!(evidence.accepted_lp_locked_pct, None);
            assert_eq!(evidence.failure_category.as_deref(), Some("invalid_lp"));
            assert_eq!(evidence.body_hash_scope, "complete");
            assert!(!serde_json::to_string(evidence)
                .unwrap()
                .contains("private-sentinel"));
        }
    }

    #[test]
    fn rugcheck_provenance_marks_partial_oversize_http_and_json_failures() {
        let valid = br#"{"score_normalised":1,"lpLockedPct":100,"risks":[]}"#.to_vec();
        let mut oversized = valid.clone();
        oversized.resize(MAX_DISCOVERY_PAGE_BYTES as usize + 2, b' ');
        for (status, body, declared, category, scope, hashed_length) in [
            (
                200,
                valid.clone(),
                valid.len() + 10,
                "body_read",
                "prefix",
                valid.len(),
            ),
            (
                200,
                oversized.clone(),
                oversized.len(),
                "body_too_large",
                "prefix",
                MAX_DISCOVERY_PAGE_BYTES as usize + 1,
            ),
            (
                429,
                valid.clone(),
                valid.len(),
                "http_status",
                "complete",
                valid.len(),
            ),
            (
                200,
                b"invalid JSON".to_vec(),
                12,
                "invalid_json",
                "complete",
                12,
            ),
        ] {
            let verdict = verdict_from_http_summary(status, &body, declared);
            assert!(!verdict.is_safe);
            assert!(verdict.is_transient_failure());
            let evidence = verdict.rugcheck_provenance.as_ref().unwrap();
            assert_eq!(evidence.failure_category.as_deref(), Some(category));
            assert_eq!(evidence.body_hash_scope, scope);
            assert_eq!(evidence.body_bytes, hashed_length);
            assert_eq!(
                evidence.body_sha256,
                Some(format!("{:x}", Sha256::digest(&body[..hashed_length])))
            );
            assert_eq!(evidence.accepted_lp_locked_pct, None);
            assert_eq!(evidence.lp_input_kind, "not_parsed");
        }
        let mut shield = ContractSecurityShield::new(Some("http://127.0.0.1:0".into()));
        shield.rugcheck_url_template = "http://127.0.0.1:0/?api-key=private-sentinel".into();
        let (_, _, _, provenance) = shield.rugcheck_summary("mint");
        let evidence = provenance.unwrap();
        assert_eq!(evidence.failure_category.as_deref(), Some("transport"));
        assert_eq!(evidence.http_status, None);
        assert_eq!(evidence.body_sha256, None);
        assert_eq!(evidence.body_hash_scope, "none");
        assert!(!serde_json::to_string(&evidence)
            .unwrap()
            .contains("private-sentinel"));
    }

    #[test]
    fn rugcheck_provenance_accepts_the_exact_response_byte_limit() {
        let mut body = br#"{"score_normalised":1,"lpLockedPct":100,"risks":[]}"#.to_vec();
        body.resize(MAX_DISCOVERY_PAGE_BYTES as usize, b' ');
        let verdict = verdict_from_http_summary(200, &body, body.len());
        assert!(verdict.is_safe);
        let evidence = verdict.rugcheck_provenance.unwrap();
        assert_eq!(evidence.body_bytes, body.len());
        assert_eq!(evidence.body_hash_scope, "complete");
        assert_eq!(evidence.failure_category, None);
        assert!(serde_json::to_vec(&evidence).unwrap().len() < 1024);
    }

    #[test]
    fn rugcheck_provenance_is_optional_for_legacy_verdicts() {
        let legacy =
            verdict_from_report(json!({"score_normalised":1,"lpLockedPct":100,"risks":[]}));
        let value = serde_json::to_value(&legacy).unwrap();
        assert!(value.get("rugcheck_provenance").is_none());
        assert_eq!(
            serde_json::from_value::<TokenSecurityVerdict>(value).unwrap(),
            legacy
        );
    }

    #[test]
    fn every_danger_risk_fails_closed() {
        for name in [
            "Large Amount of LP Unlocked",
            "Single holder ownership",
            "Top 10 holders high ownership",
            "High ownership",
            "RugCheck verification unavailable",
            "",
        ] {
            let verdict = verdict_from_report(json!({
                "score_normalised": 1, "lpLockedPct": 85.0,
                "risks": [{"level": "danger", "name": name}]
            }));
            assert!(!verdict.is_safe, "{name}");
            assert!(verdict.verdict.contains("RUGCHECK_DANGER"));
            assert!(!verdict.is_transient_failure());
            if name.is_empty() {
                assert!(verdict.verdict.contains("unspecified danger"));
            }
        }
    }

    #[test]
    fn score_and_lp_lock_boundaries() {
        for (score, lp, safe, reason) in [
            (0, 85.0, true, ""),
            (1, 85.0, true, ""),
            (35, 25.0, true, ""),
            (36, 85.0, false, "HIGH_RUGCHECK_SCORE (36)"),
            (1, 24.9, false, "UNLOCKED_LP (24.9%)"),
            (1, 0.0, false, "UNLOCKED_LP (0.0%)"),
        ] {
            let verdict = verdict_from_report(json!({
                "score_normalised": score, "lpLockedPct": lp, "risks": []
            }));
            assert_eq!(verdict.is_safe, safe);
            assert!(verdict.verdict.contains(reason));
        }
        let verdict = ContractSecurityShield::build_verdict(
            "mint",
            None,
            None,
            Some("unexpected verification error".into()),
            1,
            85.0,
            &[],
        );
        assert!(!verdict.is_safe);
    }

    #[test]
    fn malformed_rugcheck_numbers_cannot_become_safe_defaults() {
        let valid = json!({"score_normalised": 1, "lpLockedPct": 85.0,
            "tokenProgram": SPL_TOKEN_PROGRAM, "risks": []});
        for bad in [
            Value::Null,
            json!("NaN"),
            json!("inf"),
            json!(-1),
            json!({}),
        ] {
            let mut report = valid.clone();
            report["score_normalised"] = bad.clone();
            assert!(!verdict_from_report(report).is_safe, "score: {bad}");
            let mut report = valid.clone();
            report["lpLockedPct"] = bad.clone();
            assert!(!verdict_from_report(report).is_safe, "LP: {bad}");
        }
        for missing in ["score_normalised", "lpLockedPct"] {
            let mut report = valid.clone();
            report.as_object_mut().unwrap().remove(missing);
            let verdict = verdict_from_report(report);
            assert!(!verdict.is_safe);
            assert!(!verdict.is_transient_failure());
        }
        assert!(verdict_from_report(valid).is_safe);
        for lp in [0.0, 0.01, 0.10] {
            let verdict = verdict_from_report(json!({
                "score_normalised": 1, "lpLockedPct": lp,
                "tokenProgram": SPL_TOKEN_PROGRAM, "risks": []
            }));
            assert!(
                !verdict.is_safe,
                "LP {lp} cannot be fabricated as 100% locked"
            );
            assert_eq!(verdict.lp_locked_pct, lp);
        }
    }

    #[test]
    fn raw_scores_and_provider_errors_cannot_authorize_entries() {
        // RugCheck's documented example has raw score 1272 and normalized score24.
        // Only the normalized value can be compared with our threshold35.
        let mut report = json!({"score": 1272, "score_normalised": 24,
            "lpLockedPct": 100.0, "risks": [{"level": "warn", "name": "Low liquidity"}]});
        assert!(verdict_from_report(report.clone()).is_safe);
        report.as_object_mut().unwrap().remove("score_normalised");
        for raw_score in [1, 1272] {
            report["score"] = json!(raw_score);
            let verdict = verdict_from_report(report.clone());
            assert!(!verdict.is_safe);
            assert!(verdict
                .verdict
                .contains("Invalid RugCheck normalized score"));
            assert!(!verdict.verdict.contains("HIGH_RUGCHECK_SCORE"));
        }
        report["score_normalised"] = json!(24);
        report["error"] = json!("failed to build report");
        assert!(!verdict_from_report(report.clone()).is_safe);
        report["error"] = json!("");
        assert!(verdict_from_report(report.clone()).is_safe);
        for score in [json!(101), json!(24.5), json!("24")] {
            report["score_normalised"] = score;
            assert!(!verdict_from_report(report.clone()).is_safe);
        }
    }

    #[test]
    fn unknown_or_critical_risk_severity_cannot_be_ignored() {
        for level in [Value::Null, json!(""), json!("unknown"), json!("critical")] {
            let verdict = verdict_from_report(json!({"score_normalised": 1,
                "lpLockedPct": 100.0, "risks": [{"name": "unsafe", "level": level}]}));
            assert!(!verdict.is_safe);
            assert!(!verdict.is_transient_failure());
        }
    }

    #[test]
    fn verification_timestamps_bound_reuse_and_legacy_verdicts_expire() {
        let mut verdict = verdict_from_report(json!({
            "score_normalised": 1, "lpLockedPct": 85.0, "risks": []
        }));
        verdict.checked_at_epoch = 1000.0;
        assert!(verdict.is_fresh_at(1000.0));
        assert!(verdict.is_fresh_at(1059.9));
        for now in [999.0, 1060.0, f64::NAN, f64::INFINITY] {
            assert!(!verdict.is_fresh_at(now));
        }
        let mut legacy = serde_json::to_value(&verdict).unwrap();
        legacy.as_object_mut().unwrap().remove("checked_at_epoch");
        let restored: TokenSecurityVerdict = serde_json::from_value(legacy).unwrap();
        assert!(!restored.is_fresh_at(1.0));
        for invalid in [0.0, -1.0, f64::NAN, f64::INFINITY] {
            verdict.checked_at_epoch = invalid;
            assert!(!verdict.is_fresh_at(1000.0));
        }
    }

    #[test]
    fn expired_approval_rechecks_and_cannot_survive_provider_outage() {
        let listener = std::net::TcpListener::bind("127.0.0.1:0").unwrap();
        let url = format!("http://{}", listener.local_addr().unwrap());
        drop(listener);
        let mut shield = ContractSecurityShield::new(Some(url.clone()));
        shield.rugcheck_url_template = url;
        let mut expired = verdict_from_report(json!({
            "score_normalised": 1, "lpLockedPct": 85.0, "risks": []
        }));
        expired.checked_at_epoch = now_epoch_seconds() - SECURITY_CACHE_TTL_SECONDS;
        shield.cache.write().unwrap().insert("mint".into(), expired);
        let verdict = shield.verify_solana_token("mint");
        assert!(!verdict.is_safe);
        assert!(verdict.is_transient_failure());
        assert!(verdict.is_fresh_at(now_epoch_seconds()));
    }

    #[test]
    fn approval_renews_before_admission_expiry_and_failed_refresh_blocks_entry() {
        let listener = std::net::TcpListener::bind("127.0.0.1:0").unwrap();
        let url = format!("http://{}", listener.local_addr().unwrap());
        drop(listener);
        let mut shield = ContractSecurityShield::new(Some(url.clone()));
        shield.rugcheck_url_template = url;
        let mut approval = verdict_from_report(json!({
            "score_normalised": 1, "lpLockedPct": 85.0, "risks": []
        }));
        approval.checked_at_epoch = now_epoch_seconds() - 10.0;
        shield
            .cache
            .write()
            .unwrap()
            .insert("mint".into(), approval.clone());
        assert_eq!(shield.verify_solana_token("mint"), approval);
        approval.checked_at_epoch = now_epoch_seconds() - 31.0;
        assert!(approval.is_fresh_at(now_epoch_seconds()));
        shield
            .cache
            .write()
            .unwrap()
            .insert("mint".into(), approval);
        let renewed = shield.verify_solana_token("mint");
        assert!(
            !renewed.is_safe,
            "an unavailable renewal must not extend approval"
        );
        assert!(renewed.is_transient_failure());
        assert!(renewed.is_fresh_at(now_epoch_seconds()));
    }

    #[test]
    fn early_approval_refresh_does_not_shorten_hard_denial_cache() {
        let mut shield = ContractSecurityShield::new(Some("http://127.0.0.1:0".into()));
        shield.rugcheck_url_template = "http://127.0.0.1:0".into();
        let mut denied = verdict_from_report(json!({
            "score_normalised": 90, "lpLockedPct": 85.0, "risks": []
        }));
        denied.checked_at_epoch = now_epoch_seconds() - 45.0;
        assert!(!denied.is_safe && !denied.is_transient_failure());
        shield
            .cache
            .write()
            .unwrap()
            .insert("mint".into(), denied.clone());
        assert_eq!(shield.verify_solana_token("mint"), denied);
    }

    #[test]
    fn stale_denial_recovers_only_after_both_sources_pass() {
        use base64::Engine;
        use std::io::{Read, Write};
        let listener = std::net::TcpListener::bind("127.0.0.1:0").unwrap();
        let url = format!("http://{}", listener.local_addr().unwrap());
        let server = std::thread::spawn(move || {
            for _ in 0..2 {
                let (mut socket, _) = listener.accept().unwrap();
                socket
                    .set_read_timeout(Some(Duration::from_secs(5)))
                    .unwrap();
                let mut request = Vec::new();
                while !request.ends_with(b"\r\n\r\n") {
                    let mut byte = [0];
                    socket.read_exact(&mut byte).unwrap();
                    request.push(byte[0]);
                    assert!(request.len() < 8192);
                }
                let headers = String::from_utf8_lossy(&request);
                let content_length = headers
                    .lines()
                    .filter_map(|line| line.split_once(':'))
                    .find(|(name, _)| name.eq_ignore_ascii_case("content-length"))
                    .map(|(_, value)| value.trim().parse::<usize>().unwrap())
                    .unwrap_or(0);
                assert!(content_length < 8192);
                let mut request_body = vec![0; content_length];
                socket.read_exact(&mut request_body).unwrap();
                let body = if request.starts_with(b"POST ") {
                    let mut mint = vec![0; 82];
                    mint[44] = 6;
                    mint[45] = 1;
                    json!({"result": {"value": {"owner": SPL_TOKEN_PROGRAM,
                        "data": [base64::engine::general_purpose::STANDARD.encode(mint), "base64"]}}})
                } else {
                    json!({"score_normalised": 1, "lpLockedPct": 85.0, "risks": []})
                }.to_string();
                write!(socket, "HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{}", body.len(), body).unwrap();
            }
        });
        let mut shield = ContractSecurityShield::new(Some(url.clone()));
        shield.rugcheck_url_template = url;
        let mut denied = verdict_from_report(json!({}));
        assert!(!denied.is_transient_failure());
        denied.checked_at_epoch = now_epoch_seconds() - SECURITY_CACHE_TTL_SECONDS;
        shield.cache.write().unwrap().insert("mint".into(), denied);
        let verified = shield.verify_solana_token("mint");
        assert!(verified.is_safe);
        let evidence = verified.rugcheck_provenance.as_ref().unwrap();
        assert_eq!(evidence.body_hash_scope, "complete");
        assert_eq!(evidence.accepted_lp_locked_pct, Some(85.0));
        server.join().unwrap();
        assert_eq!(shield.verify_solana_token("mint"), verified);
    }

    #[test]
    fn transport_diagnostics_never_include_credential_bearing_urls() {
        let error = ureq::get("http://user:supersecret@127.0.0.1:0/?api-key=supersecret")
            .call()
            .unwrap_err();
        let detail = ContractSecurityShield::safe_http_error(&error);
        assert!(!detail.contains("supersecret"));
        assert!(!detail.contains("127.0.0.1"));
        assert!(detail.starts_with("transport "));
        let verdict = ContractSecurityShield::build_verdict(
            "mint",
            None,
            None,
            None,
            1,
            0.0,
            &["RugCheck verification unavailable (HTTP 429)".into()],
        );
        assert!(verdict.is_transient_failure());
        assert_eq!(verdict.verdict, "RUGCHECK_UNAVAILABLE (HTTP 429)");
    }

    #[test]
    fn only_unavailable_verification_is_transient_not_observed_dangers() {
        let warning = Some("RPC_VERIFY_WARNING (timeout)".into());
        let unavailable = vec!["RugCheck verification unavailable".into()];
        let verdict = ContractSecurityShield::build_verdict(
            "mint",
            None,
            None,
            warning.clone(),
            1,
            0.0,
            &unavailable,
        );
        assert!(!verdict.is_safe, "new entries must still fail closed");
        assert!(verdict.is_transient_failure());
        assert!(
            !verdict.verdict.contains("UNLOCKED_LP"),
            "unknown is not observed unlocked LP"
        );

        for (auth, score, lp, risks) in [
            (None, 1, 85.0, vec!["Top holders high ownership".into()]),
            (None, 1, 0.0, vec![]),
            (Some("authority".into()), 1, 0.0, unavailable.clone()),
            (None, 36, 0.0, unavailable.clone()),
            (None, 1, 0.0, vec!["Invalid RugCheck response".into()]),
        ] {
            let verdict = ContractSecurityShield::build_verdict(
                "mint",
                auth,
                None,
                warning.clone(),
                score,
                lp,
                &risks,
            );
            assert!(!verdict.is_transient_failure(), "{}", verdict.verdict);
        }
        let hard_mint = ContractSecurityShield::build_verdict(
            "mint",
            None,
            None,
            Some("RPC_MINT_HARD_FAIL (invalid mint layout)".into()),
            1,
            0.0,
            &unavailable,
        );
        assert!(!hard_mint.is_transient_failure());
    }

    #[test]
    fn reverify_bypasses_and_replaces_cached_approval() {
        // A closed local port makes both verification sources fail immediately.
        let listener = std::net::TcpListener::bind("127.0.0.1:0").unwrap();
        let url = format!("http://{}", listener.local_addr().unwrap());
        drop(listener);
        let mut shield = ContractSecurityShield::new(Some(url.clone()));
        shield.rugcheck_url_template = url;
        let safe = verdict_from_report(json!({
            "score_normalised": 1, "lpLockedPct": 85.0, "risks": []
        }));
        shield.cache.write().unwrap().insert("mint".into(), safe);
        assert!(shield.verify_solana_token("mint").is_safe);
        assert!(!shield.reverify_solana_token("mint").is_safe);
        assert!(
            !shield
                .cache
                .read()
                .unwrap()
                .get(&"mint".to_string())
                .unwrap()
                .is_safe
        );
    }

    #[test]
    fn verification_errors_and_malformed_accounts_fail_closed() {
        use base64::Engine;
        for value in [
            json!({}),
            json!({"error": {"code": -1}}),
            json!({"result": {"value": null}}),
        ] {
            assert!(ContractSecurityShield::decode_rpc_mint(&value).is_err());
        }
        let mut raw = vec![0u8; 82];
        raw[45] = 1;
        let response = |raw: &[u8]| {
            json!({"result": {"value": {
                "owner": TOKEN_2022_PROGRAM,
                "data": [base64::engine::general_purpose::STANDARD.encode(raw), "base64"]
            }}})
        };
        assert_eq!(
            ContractSecurityShield::decode_rpc_mint(&response(&raw)).unwrap(),
            (None, None)
        );
        raw.resize(166, 0);
        raw[165] = 1;
        raw.extend([1, 0, 0, 0]);
        assert!(ContractSecurityShield::decode_rpc_mint(&response(&raw)).is_err());
        let verdict = ContractSecurityShield::build_verdict(
            "mint",
            None,
            None,
            Some("RPC_VERIFY_WARNING (unavailable)".into()),
            1,
            0.0,
            &[],
        );
        assert!(!verdict.is_safe);
        let (_, _, risks) =
            ContractSecurityShield::parse_rugcheck_json(&json!({}), &mut Vec::new());
        assert!(!risks.is_empty());
    }

    #[test]
    fn discovery_urls_and_pool_filtering() {
        let engine = AutoDiscoveryEngine::new(None);
        let urls = engine.build_solana_pool_urls();
        assert_eq!(urls.len(), 7);
        assert!(urls.iter().any(|u| u.contains("duration=5m&page=1")));
        assert!(urls.iter().any(|u| u.contains("duration=5m&page=2")));
        assert!(urls.iter().any(|u| u.contains("duration=1h&page=1")));
        assert!(urls.iter().any(|u| u.contains("duration=1h&page=2")));
        assert!(urls.iter().any(|u| u.contains("duration=6h&page=1")));
        assert!(urls.iter().any(|u| u.contains("duration=6h&page=2")));
        assert!(urls.iter().any(|u| u.contains("sort=h6_tx_count_desc")));

        let page1 = vec![
            json!({
                "attributes": {
                    "address": "PoolDeep1",
                    "name": "ALPHA / SOL",
                    "base_token_price_usd": "0.15",
                    "reserve_in_usd": "240000.0",
                    "price_change_percentage": {"m5": "3.2", "h1": "8.5", "h6": "14.0"},
                    "transactions": {"m5": {"buys": 42, "sells": 11}}
                },
                "relationships": {
                    "base_token": {"data": {"id": "solana_MintAlpha111"}}
                }
            }),
            json!({
                "attributes": {
                    "address": "PoolShallowIgnored",
                    "name": "SHALLOW / SOL",
                    "base_token_price_usd": "0.01",
                    "reserve_in_usd": "50000.0"
                },
                "relationships": {
                    "base_token": {"data": {"id": "solana_MintShallow"}}
                }
            }),
        ];
        let parsed = engine.parse_pool_pages(&[page1.clone(), page1]);
        assert_eq!(parsed.len(), 1);
        assert_eq!(parsed[0].symbol, "ALPHA");
        assert_eq!(parsed[0].token_address, "MintAlpha111");
        assert_eq!(parsed[0].buys_5m, 42);
    }

    #[test]
    fn multi_source_pools_filter_deduplicate_and_rank_breakouts() {
        let mut engine = AutoDiscoveryEngine::new(None);
        engine.config.hft.min_pool_liquidity_usd = 110_000.0;
        let gecko = |address: &str, mint: &str, dex: &str, liquidity: f64| {
            json!({
                "attributes": {
                    "address": address, "name": "TOKEN / SOL",
                    "base_token_price_usd": "0.15", "reserve_in_usd": liquidity,
                    "price_change_percentage": {"m5": "-1", "h1": "8.5"},
                    "transactions": {"m5": {"buys": 100, "sells": 120}}
                },
                "relationships": {
                    "base_token": {"data": {"id": format!("solana_{mint}")}},
                    "dex": {"data": {"id": dex}}
                }
            })
        };
        let mut gecko_pools = vec![
            gecko("shallow", "duplicate", "pumpswap", 120_000.0),
            gecko("deep", "duplicate", "raydium", 240_000.0),
            gecko("mega", "mega", "raydium", 2_500_001.0),
            gecko("max", "max", "orca", 2_500_000.0),
            gecko("min", "min", "pumpswap", 110_000.0),
            gecko("below", "below", "pumpswap", 109_999.0),
        ];
        for dex in ["meteora", "meteora-damm-v2", "raydium-clmm", "pump-fun"] {
            gecko_pools.push(gecko(dex, dex, dex, 200_000.0));
        }
        let pair = json!({
            "chainId": "solana", "dexId": "pumpswap", "pairAddress": "ds-breakout",
            "baseToken": {"address": "breakout", "symbol": "BO"},
            "priceUsd": "0.25", "liquidity": {"usd": 150_000.0},
            "priceChange": {"m5": 0.40, "h1": 7.5},
            "txns": {"m5": {"buys": 12, "sells": 11}}
        });
        let mut pairs = vec![pair.clone()];
        for (field, value) in [("chainId", "ethereum"), ("dexId", "orca")] {
            let mut invalid = pair.clone();
            invalid[field] = json!(value);
            invalid["baseToken"]["address"] = json!(value);
            pairs.push(invalid);
        }
        let mut duplicate = pair.clone();
        duplicate["dexId"] = json!("raydium");
        duplicate["baseToken"]["address"] = json!("duplicate");
        duplicate["pairAddress"] = json!("ds-deepest");
        duplicate["liquidity"]["usd"] = json!(300_000.0);
        pairs.push(duplicate);
        let mut mega = pair.clone();
        mega["baseToken"]["address"] = json!("ds-mega");
        mega["liquidity"]["usd"] = json!(5_000_000.0);
        pairs.push(mega);
        let mut sell_heavy = pair.clone();
        sell_heavy["baseToken"]["address"] = json!("sell-heavy");
        sell_heavy["txns"]["m5"] = json!({"buys": 200, "sells": 201});
        pairs.push(sell_heavy);
        let mut faster = pair;
        faster["baseToken"]["address"] = json!("faster");
        faster["txns"]["m5"]["buys"] = json!(13);
        pairs.push(faster);

        let parsed = engine.parse_pool_pages(&[gecko_pools.clone()]);
        assert_eq!(parsed.len(), 3);
        let deepest = parsed
            .iter()
            .find(|c| c.token_address == "duplicate")
            .unwrap();
        assert_eq!(deepest.pool_address, "deep");
        let parsed = engine.parse_pool_pages(&[gecko_pools, pairs]);
        let tokens: Vec<_> = parsed.iter().map(|c| c.token_address.as_str()).collect();
        assert_eq!(
            tokens,
            [
                "faster",
                "duplicate",
                "breakout",
                "sell-heavy",
                "max",
                "min"
            ]
        );
        assert_eq!(parsed[1].pool_address, "ds-deepest");
        let breakout = &parsed[2];
        assert_eq!(breakout.chain, "solana");
        assert_eq!(breakout.pool_address, "ds-breakout");
        assert_eq!(breakout.symbol, "BO");
        assert_eq!(breakout.price_usd, 0.25);
        assert_eq!(breakout.liquidity_usd, 150_000.0);
        assert_eq!(breakout.price_change_5m_pct, 0.40);
        assert_eq!(breakout.price_change_1h_pct, 7.5);
        assert_eq!((breakout.buys_5m, breakout.sells_5m), (12, 11));
    }

    #[test]
    fn dexscreener_urls_are_production_only_and_pairs_response_is_parsed() {
        use std::io::{Read, Write};
        let mut engine = AutoDiscoveryEngine::new(None);
        let urls = engine.build_discovery_urls();
        assert_eq!(urls.len(), 12);
        for sort in ["liquidity", "volume24h"] {
            assert!(urls.contains(&format!(
                "{RAYDIUM_POOL_LIST}?poolType=standard&poolSortField={sort}&sortType=desc&pageSize=100&page=1"
            )));
        }
        for query in [
            "pumpswap",
            "raydium",
            "So11111111111111111111111111111111111111112",
        ] {
            assert!(urls.contains(&format!(
                "https://api.dexscreener.com/latest/dex/search?q={query}"
            )));
        }
        let listener = std::net::TcpListener::bind("127.0.0.1:0").unwrap();
        engine.base_url = format!("http://{}", listener.local_addr().unwrap());
        let urls = engine.build_discovery_urls();
        assert_eq!(urls.len(), 7);
        assert!(urls.iter().all(|url| url.starts_with(&engine.base_url)));
        let server = std::thread::spawn(move || {
            let (mut socket, _) = listener.accept().unwrap();
            socket
                .set_read_timeout(Some(Duration::from_secs(5)))
                .unwrap();
            let mut request = Vec::new();
            while !request.ends_with(b"\r\n\r\n") {
                let mut byte = [0];
                socket.read_exact(&mut byte).unwrap();
                request.push(byte[0]);
                assert!(request.len() < 4096);
            }
            let body = r#"{"pairs":[{"chainId":"solana","dexId":"raydium","pairAddress":"pool","baseToken":{"address":"mint","symbol":"TEST"},"priceUsd":"1","liquidity":{"usd":200000},"priceChange":{"m5":1,"h1":2},"txns":{"m5":{"buys":15,"sells":5}}}]}"#;
            write!(socket, "HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{}", body.len(), body).unwrap();
        });
        let page = engine.fetch_page(&engine.base_url);
        server.join().unwrap();
        let candidates = engine.parse_pool_pages(&[page]);
        assert_eq!(candidates.len(), 1);
        assert_eq!(candidates[0].token_address, "mint");
        assert_eq!(candidates[0].buys_5m, 15);
        assert_eq!(
            candidates[0].discovery_source,
            crate::engine::DiscoverySource::DexScreener
        );
    }

    fn raydium_metadata_fixture(pool_byte: u8, token_byte: u8) -> Value {
        json!({
            "id": b58encode(&[pool_byte; 32]), "programId": RAYDIUM_CPMM_PROGRAM,
            "type": "Standard", "mintA": {"address": b58encode(&[token_byte; 32])},
            "mintB": {"address": WSOL_MINT}, "tvl": 350_000.0,
            "day": {"volume": 10_000.0, "priceChange": 50.0}, "feeRate": 0.0025
        })
    }

    #[test]
    fn raydium_identity_seeds_are_bounded_and_require_supported_program_quote_and_depth() {
        let engine = AutoDiscoveryEngine::new(None);
        let valid = raydium_metadata_fixture(1, 2);
        let mut reverse = raydium_metadata_fixture(3, 4);
        reverse["mintA"]["address"] = json!(USDC_MINT);
        reverse["mintB"]["address"] = json!(b58encode(&[4; 32]));
        let mut rows = vec![valid.clone(), valid.clone(), reverse];
        for (path, value) in [
            ("/programId", json!(SPL_TOKEN_PROGRAM)),
            ("/type", json!("Concentrated")),
            ("/mintB/address", json!(b58encode(&[5; 32]))),
            ("/mintA/address", json!(USDC_MINT)),
            ("/id", json!("invalid/address?query")),
            ("/tvl", json!(119_999.0)),
            ("/tvl", json!(2_500_000.01)),
            ("/tvl", json!("NaN")),
            ("/day/volume", json!(-1.0)),
        ] {
            let mut invalid = raydium_metadata_fixture(6, 7);
            *invalid.pointer_mut(path).unwrap() = value;
            rows.push(invalid);
        }
        let identities = engine.raydium_pool_identities(&[rows]);
        assert_eq!(identities.len(), 2);
        assert!(identities
            .iter()
            .any(|row| row.token_address == b58encode(&[2; 32]) && row.quote_address == WSOL_MINT));
        assert!(identities
            .iter()
            .any(|row| row.token_address == b58encode(&[4; 32]) && row.quote_address == USDC_MINT));

        let mut conflict = valid.clone();
        conflict["mintA"]["address"] = json!(b58encode(&[8; 32]));
        assert!(engine
            .raydium_pool_identities(&[vec![valid.clone(), conflict, valid]])
            .is_empty());

        let rows: Vec<_> = (10..50)
            .map(|i| {
                let mut row = raydium_metadata_fixture(i, 100);
                row["day"]["volume"] = json!(i as f64);
                row
            })
            .collect();
        let identities = engine.raydium_pool_identities(&[rows]);
        assert_eq!(identities.len(), MAX_RAYDIUM_ENRICHMENT_POOLS);
        assert_eq!(identities.first().unwrap().volume_24h_usd, 49.0);
        assert_eq!(identities.last().unwrap().volume_24h_usd, 20.0);
        let url = engine.raydium_enrichment_url(&identities).unwrap();
        assert_eq!(url.rsplit('/').next().unwrap().split(',').count(), 30);
        assert!(engine.raydium_enrichment_url(&[]).is_none());
        let mut mock = engine;
        mock.base_url = "http://localhost".into();
        assert!(mock.raydium_enrichment_url(&identities).is_none());
    }

    #[test]
    fn raydium_enrichment_requires_exact_identity_and_actual_short_window_observations() {
        let engine = AutoDiscoveryEngine::new(None);
        let metadata = raydium_metadata_fixture(1, 2);
        let identities = engine.raydium_pool_identities(&[vec![metadata.clone()]]);
        let pair = json!({
            "chainId": "solana", "dexId": "raydium", "pairAddress": b58encode(&[1; 32]),
            "baseToken": {"address": b58encode(&[2; 32]), "symbol": "TEST"},
            "quoteToken": {"address": WSOL_MINT}, "priceUsd": "0.1",
            "liquidity": {"usd": 350_000}, "priceChange": {"m5": 0.7, "h1": -2.0},
            "txns": {"m5": {"buys": 7, "sells": 9}}
        });
        let mut rows = vec![pair.clone()];
        for (path, value) in [
            ("/chainId", json!("ethereum")),
            ("/dexId", json!("orca")),
            ("/pairAddress", json!(b58encode(&[3; 32]))),
            ("/baseToken/address", json!(WSOL_MINT)),
            ("/quoteToken/address", json!(USDC_MINT)),
        ] {
            let mut invalid = pair.clone();
            *invalid.pointer_mut(path).unwrap() = value;
            rows.push(invalid);
        }
        let verified = AutoDiscoveryEngine::verified_raydium_pairs(&identities, rows);
        assert_eq!(verified.len(), 1);
        let candidates = engine.parse_pool_pages(&[vec![metadata.clone()], verified]);
        assert_eq!(candidates.len(), 1);
        assert_eq!(candidates[0].price_change_5m_pct, 0.7);
        assert_eq!(candidates[0].price_change_1h_pct, -2.0);
        assert_eq!((candidates[0].buys_5m, candidates[0].sells_5m), (7, 9));
        assert!(engine
            .parse_pool_pages(&[vec![metadata.clone()]])
            .is_empty());

        let mut missing_windows = pair.clone();
        missing_windows
            .as_object_mut()
            .unwrap()
            .remove("priceChange");
        missing_windows.as_object_mut().unwrap().remove("txns");
        let verified =
            AutoDiscoveryEngine::verified_raydium_pairs(&identities, vec![missing_windows]);
        let candidates = engine.parse_pool_pages(&[vec![metadata], verified]);
        // Preserve the existing conservative parser defaults; never substitute 24h metadata.
        assert_eq!(candidates[0].price_change_5m_pct, 0.0);
        assert_eq!(candidates[0].price_change_1h_pct, 0.0);
        assert_eq!(candidates[0].buys_5m, 0);
        for liquidity in [119_999.0, 2_500_000.01] {
            let mut changed_depth = pair.clone();
            changed_depth["liquidity"]["usd"] = json!(liquidity);
            let verified =
                AutoDiscoveryEngine::verified_raydium_pairs(&identities, vec![changed_depth]);
            assert!(engine.parse_pool_pages(&[verified]).is_empty());
        }
    }

    #[test]
    fn raydium_response_envelope_requires_success_and_caps_rows() {
        use std::io::Write;
        let listener = std::net::TcpListener::bind("127.0.0.1:0").unwrap();
        let url = format!("http://{}", listener.local_addr().unwrap());
        let server = std::thread::spawn(move || {
            for body in [
                json!({"success": true, "data": {"data": vec![raydium_metadata_fixture(1, 2); 101]}}),
                json!({"success": false, "data": {"data": [raydium_metadata_fixture(1, 2)]}}),
                json!({"success": true, "data": [raydium_metadata_fixture(1, 2)]}),
            ] {
                let (mut socket, _) = listener.accept().unwrap();
                socket
                    .set_read_timeout(Some(Duration::from_secs(5)))
                    .unwrap();
                let mut request = Vec::new();
                while !request.ends_with(b"\r\n\r\n") {
                    let mut byte = [0];
                    socket.read_exact(&mut byte).unwrap();
                    request.push(byte[0]);
                    assert!(request.len() < 4096);
                }
                let body = body.to_string();
                write!(socket, "HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{}", body.len(), body).unwrap();
            }
        });
        let engine = AutoDiscoveryEngine::new(None);
        assert_eq!(engine.fetch_page(&url).len(), 100);
        assert!(engine.fetch_page(&url).is_empty());
        assert!(engine.fetch_page(&url).is_empty());
        server.join().unwrap();
    }

    #[test]
    fn unsupported_mint_extension_remains_hard_failure_with_clean_rugcheck() {
        use base64::Engine;
        use std::io::Write;
        let mut raw = vec![0u8; 166];
        raw[45] = 1;
        raw[165] = 1;
        raw.extend([255, 255, 0, 0]);
        assert_eq!(
            ContractSecurityShield::decode_binary_mint_authorities(TOKEN_2022_PROGRAM, &raw),
            Err("UNSUPPORTED_TOKEN_EXTENSION".into())
        );
        let listener = std::net::TcpListener::bind("127.0.0.1:0").unwrap();
        let url = format!("http://{}", listener.local_addr().unwrap());
        let server = std::thread::spawn(move || {
            for _ in 0..2 {
                let (mut socket, _) = listener.accept().unwrap();
                socket
                    .set_read_timeout(Some(Duration::from_secs(5)))
                    .unwrap();
                let mut request = Vec::new();
                while !request.ends_with(b"\r\n\r\n") {
                    let mut byte = [0];
                    socket.read_exact(&mut byte).unwrap();
                    request.push(byte[0]);
                    assert!(request.len() < 8192);
                }
                let content_length = String::from_utf8_lossy(&request)
                    .lines()
                    .filter_map(|line| line.split_once(':'))
                    .find(|(name, _)| name.eq_ignore_ascii_case("content-length"))
                    .map(|(_, value)| value.trim().parse::<usize>().unwrap())
                    .unwrap_or(0);
                assert!(content_length < 8192);
                socket.read_exact(&mut vec![0; content_length]).unwrap();
                let body = if request.starts_with(b"POST ") {
                    json!({"result": {"value": {"owner": TOKEN_2022_PROGRAM,
                        "data": [base64::engine::general_purpose::STANDARD.encode(&raw), "base64"]}}})
                } else {
                    json!({"score_normalised": 1, "lpLockedPct": 85.0, "risks": []})
                }.to_string();
                write!(socket, "HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{}", body.len(), body).unwrap();
            }
        });
        let mut shield = ContractSecurityShield::new(Some(url.clone()));
        shield.rugcheck_url_template = url;
        let verdict = shield.reverify_solana_token("mint");
        server.join().unwrap();
        assert!(!verdict.is_safe);
        assert!(!verdict.is_transient_failure());
        assert_eq!(
            verdict.verdict,
            "RPC_MINT_HARD_FAIL (UNSUPPORTED_TOKEN_EXTENSION)"
        );
        assert_eq!(verdict.rugcheck_normalised_score, 1);
        assert_eq!(verdict.lp_locked_pct, 85.0);
    }

    #[test]
    fn contract_security_shield_verdicts_and_binary_mint_checks() {
        // 1. Safe SPL/Token-2022 mint (mintAuthority == None, freezeAuthority == None)
        let mut raw_mint = vec![0u8; 82];
        raw_mint[44] = 6;
        raw_mint[45] = 1;
        let (m_auth, f_auth) =
            ContractSecurityShield::decode_binary_mint_authorities(SPL_TOKEN_PROGRAM, &raw_mint)
                .unwrap();
        assert!(m_auth.is_none());
        assert!(f_auth.is_none());

        let safe_verdict = ContractSecurityShield::build_verdict(
            "MintSafe111",
            m_auth,
            f_auth,
            None,
            1,
            99.5,
            &[],
        );
        assert!(safe_verdict.is_safe);
        assert_eq!(safe_verdict.verdict, "PASSED_SOLANA_CONTRACT_SHIELD");

        // 2. Active freezeAuthority -> rejected
        raw_mint[46..50].copy_from_slice(&1u32.to_le_bytes());
        raw_mint[50..82].fill(9);
        let (_, f_active) =
            ContractSecurityShield::decode_binary_mint_authorities(TOKEN_2022_PROGRAM, &raw_mint)
                .unwrap();
        assert!(f_active.is_some());
        let bad_verdict = ContractSecurityShield::build_verdict(
            "MintFreeze111",
            None,
            f_active,
            None,
            1,
            99.5,
            &[],
        );
        assert!(!bad_verdict.is_safe);
        assert!(bad_verdict.verdict.contains("ACTIVE_FREEZE_AUTHORITY"));

        // 3. RugCheck danger flag -> rejected
        let rc_json = json!({
            "score_normalised": 85,
            "lpLockedPct": 100.0,
            "risks": [
                {"level": "danger", "name": "Freeze Authority still enabled"}
            ]
        });
        let mut dangers = Vec::new();
        let (score, lp, _) = ContractSecurityShield::parse_rugcheck_json(&rc_json, &mut dangers);
        assert_eq!(score, 85);
        assert_eq!(lp, 100.0);
        assert_eq!(dangers.len(), 1);
        let rc_verdict = ContractSecurityShield::build_verdict(
            "MintRug111",
            None,
            None,
            None,
            score,
            lp,
            &dangers,
        );
        assert!(!rc_verdict.is_safe);
        assert!(rc_verdict.verdict.contains("RUGCHECK_DANGER"));
    }

    #[test]
    fn pool_report_disambiguates_zero_summary_lp_for_held_pools() {
        use base64::Engine;
        use std::io::Write;
        let run_case = |report_body: Value| -> TokenSecurityVerdict {
            let listener = std::net::TcpListener::bind("127.0.0.1:0").unwrap();
            let base = format!("http://{}", listener.local_addr().unwrap());
            let server = std::thread::spawn(move || {
                for _ in 0..3 {
                    let (mut socket, _) = listener.accept().unwrap();
                    socket
                        .set_read_timeout(Some(Duration::from_secs(5)))
                        .unwrap();
                    let mut request = Vec::new();
                    while !request.ends_with(b"\r\n\r\n") {
                        let mut byte = [0];
                        socket.read_exact(&mut byte).unwrap();
                        request.push(byte[0]);
                        assert!(request.len() < 8192);
                    }
                    let head = String::from_utf8_lossy(&request);
                    let content_length = head
                        .lines()
                        .filter_map(|line| line.split_once(':'))
                        .find(|(name, _)| name.eq_ignore_ascii_case("content-length"))
                        .map(|(_, value)| value.trim().parse::<usize>().unwrap())
                        .unwrap_or(0);
                    socket.read_exact(&mut vec![0; content_length]).unwrap();
                    let first_line = head.lines().next().unwrap_or_default();
                    let body = if first_line.starts_with("POST ") {
                        let mut mint = vec![0u8; 82];
                        mint[44] = 6;
                        mint[45] = 1;
                        json!({"result": {"value": {"owner": SPL_TOKEN_PROGRAM,
                            "data": [base64::engine::general_purpose::STANDARD.encode(mint), "base64"]}}})
                    } else if first_line.contains("/report/summary") {
                        json!({"score_normalised": 1, "lpLockedPct": 0.0, "risks": []})
                    } else {
                        report_body.clone()
                    }
                    .to_string();
                    write!(socket, "HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{}", body.len(), body).unwrap();
                }
            });
            let mut shield = ContractSecurityShield::new(Some(base.clone()));
            shield.rugcheck_url_template = format!("{base}/v1/tokens/{{mint}}/report/summary");
            let verdict = shield.reverify_solana_pool_token("mint-kitty", Some("pool-kitty"));
            server.join().unwrap();
            verdict
        };

        // 1. Dust secondary DLMM has 0% LP, but held CPMM pool has 99.54% LP -> SAFE.
        let safe = run_case(json!({
            "mint": "mint-kitty",
            "rugged": false,
            "score_normalised": 1,
            "risks": [],
            "markets": [
                {"pubkey": "dust-dlmm", "lp": {"lpLockedPct": 0.0}},
                {"pubkey": "pool-kitty", "lp": {"lpLockedPct": 99.54}}
            ]
        }));
        assert!(safe.is_safe);
        assert_eq!(safe.lp_locked_pct, 99.54);
        assert_eq!(safe.verdict, "PASSED_SOLANA_CONTRACT_SHIELD");
        assert_eq!(
            safe.rugcheck_provenance.as_ref().unwrap().source,
            "rugcheck_pool_report"
        );
        assert_eq!(
            safe.rugcheck_provenance.as_ref().unwrap().scope,
            "pool_market"
        );

        // 2. Held pool transiently omitted from upstream markets while unrugged -> transient (no false eject).
        let omitted = run_case(json!({
            "mint": "mint-kitty",
            "rugged": false,
            "score_normalised": 1,
            "risks": [],
            "markets": [{"pubkey": "dust-dlmm", "lp": {"lpLockedPct": 0.0}}]
        }));
        assert!(!omitted.is_safe);
        assert!(omitted.is_transient_failure());

        // 3. Held pool genuinely has 0% LP -> hard failure (latches security exit).
        let unlocked = run_case(json!({
            "mint": "mint-kitty",
            "rugged": false,
            "score_normalised": 1,
            "risks": [],
            "markets": [{"pubkey": "pool-kitty", "lp": {"lpLockedPct": 0.0}}]
        }));
        assert!(!unlocked.is_safe);
        assert!(!unlocked.is_transient_failure());
        assert_eq!(unlocked.verdict, "UNLOCKED_LP (0.0%)");

        // 4. Secondary DLMM triggers token-wide `Large Amount of LP Unlocked` (`score=51`) while
        //    held primary pool (`pool-kitty`) has 99.99% LP locked (`CATE` live regression) -> SAFE.
        let cate_dlmm = run_case(json!({
            "mint": "mint-kitty",
            "rugged": false,
            "score_normalised": 51,
            "risks": [{"level": "danger", "name": "Large Amount of LP Unlocked"}],
            "markets": [
                {"pubkey": "pool-kitty", "lp": {"lpLockedPct": 99.99}},
                {"pubkey": "secondary-dlmm", "lp": {"lpLockedPct": 0.0}}
            ]
        }));
        assert!(cate_dlmm.is_safe);
        assert_eq!(cate_dlmm.lp_locked_pct, 99.99);
        assert_eq!(cate_dlmm.verdict, "PASSED_SOLANA_CONTRACT_SHIELD");
    }

    #[test]
    fn dexscreener_pair_filters_clmm_non_sol_usdc_quotes_and_stable_mints() {
        let engine = AutoDiscoveryEngine::new(None);
        let valid_wsol = json!({
            "chainId": "solana", "dexId": "pumpswap", "pairAddress": "pool-wsol",
            "baseToken": {"address": "MintAlpha1111111111111111111111111111111111", "symbol": "ALPHA"},
            "quoteToken": {"address": WSOL_MINT, "symbol": "SOL"},
            "priceUsd": "0.10", "liquidity": {"usd": 240_000.0},
            "priceChange": {"m5": 1.2, "h1": 4.5},
            "txns": {"m5": {"buys": 18, "sells": 9}}
        });
        let mut non_sol_quote = valid_wsol.clone();
        non_sol_quote["pairAddress"] = json!("pool-pump-quote");
        non_sol_quote["liquidity"]["usd"] = json!(320_000.0);
        non_sol_quote["quoteToken"]["address"] =
            json!("pumpCmXqMfrsAkQ5r49WcJnRayYRqmXz6ae8H7H9Dfn");

        let mut clmm_pool = valid_wsol.clone();
        clmm_pool["dexId"] = json!("raydium");
        clmm_pool["pairAddress"] = json!("pool-clmm");
        clmm_pool["labels"] = json!(["CLMM"]);
        clmm_pool["liquidity"]["usd"] = json!(500_000.0);

        let mut usdt_base = valid_wsol.clone();
        usdt_base["pairAddress"] = json!("pool-usdt");
        usdt_base["baseToken"]["address"] = json!(USDT_MINT);

        let parsed =
            engine.parse_pool_pages(&[vec![valid_wsol, non_sol_quote, clmm_pool, usdt_base]]);
        assert_eq!(parsed.len(), 1);
        assert_eq!(parsed[0].pool_address, "pool-wsol");

        let rows: Vec<_> = (10..80)
            .map(|i| {
                let mut row = raydium_metadata_fixture(i, 100);
                row["day"]["volume"] = json!(i as f64);
                row
            })
            .collect();
        let bounded60 = engine
            .raydium_pool_identities_bounded(&[rows], MAX_PRODUCTION_RAYDIUM_ENRICHMENT_POOLS);
        assert_eq!(bounded60.len(), 60);
    }
}
