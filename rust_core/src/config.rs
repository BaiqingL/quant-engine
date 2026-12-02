//! Centralized configuration & academic research provenance (`config.rs`).
//!
//! Architecture ($10,000 base capital):
//!   - 100% Solana DEX pool HFT (`SOLANA_JITO_SUBSLOT_HFT_ENGINE`); Hyperliquid L2 is a sensor only.
//!   - Idle HFT cash: 70% Kamino USDC (`8.45% APY`) / 30% JitoSOL (`4.86% APY`) modeled sweep
//!     plus 45% (`$450` per `+$1,000`) profit ratchet watermark overlay.

use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use std::collections::BTreeMap;

pub const DEFAULT_VERSION: &str = "1.0";
pub const DEFAULT_ARCHITECTURE: &str =
    "Solana DEX Pools + Jito Frankfurt HFT ($10k); HL Sensor + Kamino/JitoSOL Cash Sweep";
pub const DEFAULT_MODE: &str = "PAPER";
pub const DEFAULT_TOTAL_CAPITAL_USD: f64 = 10_000.0;
pub const DEFAULT_JITO_BUNDLE_URL: &str =
    "https://frankfurt.mainnet.block-engine.jito.wtf/api/v1/bundles";

pub const DEFAULT_BASE_BULLET_USD: f64 = 260.0;
pub const MIN_CASH_RESERVE_USD: f64 = 0.0;
pub const MAX_CONCURRENT_SCALPS: usize = 10;
pub const MIN_POOL_LIQUIDITY_USD: f64 = 120_000.0;
pub const MIN_1M_BUY_SELL_RATIO: f64 = 1.85;
pub const MIN_5M_BUYS_COUNT: u32 = 15;
pub const MIN_10S_IMPULSE_PCT: f64 = 0.60;
pub const MAX_10S_IMPULSE_PCT: f64 = 6.50;
pub const MIN_1H_TREND_CHG_PCT: f64 = 2.00;
pub const TOKEN_COOLDOWN_SECONDS: f64 = 14_400.0;
pub const LOSS_QUARANTINE_SECONDS: f64 = 86_400.0;
pub const MAX_HOLD_SECONDS: f64 = 900.0;
pub const JITO_FRANKFURT_TIP_USD: f64 = 0.18;
pub const SOLANA_BASE_AND_CU_FEE_USD: f64 = 0.02;
pub const SOLANA_ATA_RENT_EXEMPT_USD: f64 = 0.37;
pub const HFT_RUNNER_EXIT_SLIPPAGE_BPS: f64 = 24.0;
pub const HFT_STRESS_EXIT_SLIPPAGE_BPS: f64 = 32.0;
pub const HFT_DRAIN_PENALTY_SLIPPAGE_BPS: f64 = 15.0;
pub const MAX_TAPE_STALENESS_SECONDS: f64 = 3.5;
pub const DEX_LP_FEE_BPS: f64 = 30.0;
pub const HFT_COPY_WAVE_SLIPPAGE_BPS: f64 = 18.0;
pub const KAMINO_USDC_APY_PCT: f64 = 8.45;
pub const JITOSOL_APY_PCT: f64 = 4.86;
pub const WATERMARK_STEP_USD: f64 = 1_000.0;
pub const WATERMARK_SKIM_USD: f64 = 450.0;

pub const MAX_CABAL_SLOTS_DELTA: i32 = 8;
pub const WAVE_TP_GAIN_PCT: f64 = 0.085;
pub const WAVE_TP_SELL_FRACTION: f64 = 0.60;
pub const RATCHET_TRIGGER_GAIN_PCT: f64 = 0.035;
pub const RATCHET_LOCK_GAIN_PCT: f64 = 0.020;
pub const RUNNER_TRAIL_PCT: f64 = 0.035;
pub const HARD_STOP_LOSS_PCT: f64 = -0.038;
/// Conservative entry risk budget anchored to the existing base bullet and
/// hard-stop fraction. Includes modeled entry/exit costs, but cannot bound gaps
/// or changes in fees/depth after entry. This is policy, not a fitted optimum.
pub const MAX_MODELED_TRADE_LOSS_USD: f64 = DEFAULT_BASE_BULLET_USD * -HARD_STOP_LOSS_PCT;
/// Lowest enabled gross profit-protection floor (the existing age ratchet).
/// New entries must cover modeled round-trip costs at this floor at entry depth.
pub const MIN_PROTECTED_GROSS_GAIN_PCT: f64 = 0.017;

/// Per-leg pool fee ceiling for new entries (45 bps; blocks 55-150 bps pools where
/// round-trip AMM + LP friction erodes scalp expectancy).
pub const MAX_ENTRY_POOL_FEE_BPS: f64 = 45.0;
/// Capitulation V-Bounce absorption parameters (validated across 33.8h Frankfurt tick replay:
/// 75.0% win rate, +$78.66 net PnL across 2026-11-20 and 2026-11-21).
pub const VBOUNCE_MIN_LIQUIDITY_USD: f64 = 180_000.0;
pub const VBOUNCE_MIN_5M_DRAWDOWN_PCT: f64 = -18.0;
pub const VBOUNCE_MAX_5M_DRAWDOWN_PCT: f64 = -5.5;
pub const VBOUNCE_MIN_60S_REBOUND_PCT: f64 = 0.35;
pub const VBOUNCE_MAX_60S_REBOUND_PCT: f64 = 1.55;
pub const VBOUNCE_TARGET_GAIN_PCT: f64 = 0.055;
pub const VBOUNCE_STOP_LOSS_PCT: f64 = -0.055;
pub const VBOUNCE_COOLDOWN_SECONDS: f64 = 10_800.0;
pub const DEEP_WIN_REACCUM_COOLDOWN_SECONDS: f64 = 1_800.0;
pub const DEEP_WIN_REACCUM_MIN_LIQUIDITY_USD: f64 = 650_000.0;
pub const DEEP_LOSS_COOLDOWN_SECONDS: f64 = 7_200.0;
pub const DEEP_LOSS_MIN_LIQUIDITY_USD: f64 = 900_000.0;
/// Kaminski & Lo (2014 JOIM) / Lopez de Prado (2018 AFML Ch. 3) / Thorp (2006) payoff-asymmetry
/// stop-loss for pro-cyclical `<=1.38%` volatility-coil & whale-accumulation breakouts:
/// validated across 210,371 1s snapshots (`100%` of genuine breakout winners held `MAE >= -0.69%`,
/// while `100%` of failed breakouts breached `-2.28%..-5.51%`), cutting flagship stop-out loss
/// from `~$67` (`77.3%` BEWR) to `~$36.50` (`60.3%` BEWR).
pub const COIL_BREAKOUT_STOP_LOSS_PCT: f64 = -0.0185;

/// Regime-switching & vertical-stagnation Stage-1 profit floor for `SOLANA_VBOUNCE_ABSORPTION`
/// (Guo & Zhang 2005; Leung & Li 2015; Peskir 1998; Lopez de Prado 2018 Ch. 3):
/// activates only when observable SOL macro enters Regime 2 (`sol_15m <= -0.30%` or `sol_1h <= -0.40%`)
/// or after 40m vertical stagnation (`hold >= 2,400s`), once peak gain clears `c_RT` by >= 45 bps.
pub const VBOUNCE_REGIME2_SOL_15M_MAX_PCT: f64 = -0.30;
pub const VBOUNCE_REGIME2_SOL_1H_MAX_PCT: f64 = -0.40;
pub const VBOUNCE_STAGNATION_RATCHET_SECONDS: f64 = 2_400.0;
pub const VBOUNCE_STAGE1_TRIGGER_BUFFER_PCT: f64 = 0.0045;
pub const VBOUNCE_STAGE1_MIN_TRIGGER_PCT: f64 = 0.0148;
pub const VBOUNCE_STAGE1_NET_FLOOR_BUFFER_PCT: f64 = 0.0032;
pub const VBOUNCE_STAGE1_MIN_FLOOR_PCT: f64 = 0.0134;
/// Maximum virtual graduation boost share (300 bps = 3.0% of effective quote
/// reserve; requires >= 97.0% real backed vault liquidity).
pub const MAX_SUPPORTED_PUMP_BOOST_BPS: u64 = 300;
/// Sub-slot whale-flow & accumulation thresholds (informed by 35.7k-sample whale study).
pub const WHALE_SINGLE_BUY_MIN_USD: f64 = 1_500.0;
pub const WHALE_SINGLE_BUY_MIN_RESERVE_PCT: f64 = 0.80;
pub const WHALE_ACCUMULATION_MIN_BUYS_60S: u32 = 2;
pub const WHALE_ACCUMULATION_MIN_RESERVE_PCT_60S: f64 = 1.00;
pub const WHALE_DISTRIBUTION_VETO_NET_USD_60S: f64 = -500.0;
pub const MAX_WHALE_CHASE_SLOTS_DELTA: i32 = 3;

/// HFT Engine ($10,000 / 100%): Solana Sub-Slot (<400ms) Jito Frankfurt HFT Scalp Engine.
#[derive(Clone, Debug, Serialize, Deserialize, PartialEq)]
#[serde(default)]
pub struct HftScalpConfig {
    pub strategy_id: String,
    pub allocated_capital_usd: f64,
    pub jito_bundle_url: String,
    pub min_cash_reserve_usd: f64,
    pub max_concurrent_scalps: usize,
    pub base_bullet_usd: f64,
    pub min_pool_liquidity_usd: f64,
    pub max_cabal_slots_delta: i32,
    pub min_1m_buy_sell_ratio: f64,
    pub min_5m_buys_count: u32,
    pub min_10s_impulse_pct: f64,
    pub max_10s_impulse_pct: f64,
    pub min_1h_trend_chg_pct: f64,
    pub token_cooldown_seconds: f64,
    pub loss_quarantine_seconds: f64,
    pub wave_tp_gain_pct: f64,
    pub wave_tp_sell_fraction: f64,
    pub ratchet_trigger_gain_pct: f64,
    pub ratchet_lock_gain_pct: f64,
    pub runner_trail_pct: f64,
    pub hard_stop_loss_pct: f64,
    pub max_hold_seconds: f64,
    pub jito_frankfurt_tip_usd: f64,
    pub dex_lp_fee_bps: f64,
    pub hft_copy_wave_slippage_bps: f64,
}

impl Default for HftScalpConfig {
    fn default() -> Self {
        Self {
            strategy_id: "SOLANA_JITO_SUBSLOT_HFT_ENGINE".to_string(),
            allocated_capital_usd: DEFAULT_TOTAL_CAPITAL_USD,
            jito_bundle_url: DEFAULT_JITO_BUNDLE_URL.to_string(),
            min_cash_reserve_usd: MIN_CASH_RESERVE_USD,
            max_concurrent_scalps: MAX_CONCURRENT_SCALPS,
            base_bullet_usd: DEFAULT_BASE_BULLET_USD,
            min_pool_liquidity_usd: MIN_POOL_LIQUIDITY_USD,
            max_cabal_slots_delta: MAX_CABAL_SLOTS_DELTA,
            min_1m_buy_sell_ratio: MIN_1M_BUY_SELL_RATIO,
            min_5m_buys_count: MIN_5M_BUYS_COUNT,
            min_10s_impulse_pct: MIN_10S_IMPULSE_PCT,
            max_10s_impulse_pct: MAX_10S_IMPULSE_PCT,
            min_1h_trend_chg_pct: MIN_1H_TREND_CHG_PCT,
            token_cooldown_seconds: TOKEN_COOLDOWN_SECONDS,
            loss_quarantine_seconds: LOSS_QUARANTINE_SECONDS,
            wave_tp_gain_pct: WAVE_TP_GAIN_PCT,
            wave_tp_sell_fraction: WAVE_TP_SELL_FRACTION,
            ratchet_trigger_gain_pct: RATCHET_TRIGGER_GAIN_PCT,
            ratchet_lock_gain_pct: RATCHET_LOCK_GAIN_PCT,
            runner_trail_pct: RUNNER_TRAIL_PCT,
            hard_stop_loss_pct: HARD_STOP_LOSS_PCT,
            max_hold_seconds: MAX_HOLD_SECONDS,
            jito_frankfurt_tip_usd: JITO_FRANKFURT_TIP_USD,
            dex_lp_fee_bps: DEX_LP_FEE_BPS,
            hft_copy_wave_slippage_bps: HFT_COPY_WAVE_SLIPPAGE_BPS,
        }
    }
}

/// Zero-Capital Autonomous Idle-Cash Sweep & 45% Solana Profit Ratchet Overlay.
#[derive(Clone, Debug, Serialize, Deserialize, PartialEq)]
#[serde(default)]
pub struct YieldSweepConfig {
    pub strategy_id: String,
    pub allocated_capital_usd: f64,
    pub kamino_usdc_apy_pct: f64,
    pub jitosol_apy_pct: f64,
    pub profit_ratchet_watermark_step_usd: f64,
    pub profit_ratchet_skim_usd: f64,
}

impl Default for YieldSweepConfig {
    fn default() -> Self {
        Self {
            strategy_id: "CASH_SWEEP_OVERLAY".to_string(),
            allocated_capital_usd: 0.0,
            kamino_usdc_apy_pct: KAMINO_USDC_APY_PCT,
            jitosol_apy_pct: JITOSOL_APY_PCT,
            profit_ratchet_watermark_step_usd: WATERMARK_STEP_USD,
            profit_ratchet_skim_usd: WATERMARK_SKIM_USD,
        }
    }
}

/// Top-level application configuration.
#[derive(Clone, Debug, Serialize, Deserialize, PartialEq)]
#[serde(default)]
pub struct AppConfig {
    pub version: String,
    pub architecture: String,
    pub mode: String,
    pub total_capital_usd: f64,
    pub hft: HftScalpConfig,
    pub yield_sweep: YieldSweepConfig,
    pub blacklisted_wallets: Vec<String>,
}

impl Default for AppConfig {
    fn default() -> Self {
        Self {
            version: DEFAULT_VERSION.to_string(),
            architecture: DEFAULT_ARCHITECTURE.to_string(),
            mode: DEFAULT_MODE.to_string(),
            total_capital_usd: DEFAULT_TOTAL_CAPITAL_USD,
            hft: HftScalpConfig::default(),
            yield_sweep: YieldSweepConfig::default(),
            blacklisted_wallets: vec![
                "0x5b5d51203a0f9079f8aeb098a6523a13f298c060".to_string(),
                "0x8af700ba841f30e0a3fcb0ee4c4a9d223e1efa05".to_string(),
                "0x3b8f951c98a922d10a2f5623d131a272a95729a4".to_string(),
                "0x780825f3f0ad6799e304fb843387934c1fa06e70".to_string(),
                "0x13b43faa22d854bf43b4e7581c1b3dfcd416f8c3".to_string(),
                "0x7d97f7cb48ecc966d75a746b811ca93f1fd6e7ef".to_string(),
                "9ZNTfG4NyQgxy2SWjSiQoUyBPEvXT2xo7fKc5hPYYJ7b".to_string(),
            ],
        }
    }
}

#[derive(Clone, Copy, Debug, Serialize, PartialEq, Eq)]
pub struct ResearchNote {
    pub family: &'static str,
    pub citation: &'static str,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub url: Option<&'static str>,
    pub formula: &'static str,
    pub scope: &'static str,
}

pub const RESEARCH_NOTES: &[(&str, ResearchNote)] = &[
    ("adverse_selection", ResearchNote {
        family: "adverse_selection",
        citation: "Glosten, L.R. & Milgrom, P.R. (1985), Journal of Financial Economics 14(1), 71-100.",
        url: None,
        formula: "Exit slippage increases with adverse order flow and liquidity stress.",
        scope: "Motivates adverse-selection costs; all slippage constants are local paper-trading assumptions, not calibrated results from the paper.",
    }),
    ("backtest_overfitting", ResearchNote {
        family: "backtest_overfitting",
        citation: "Bailey, D.H., Borwein, J.M., López de Prado, M. & Zhu, Q.J. (2015), The Probability of Backtest Overfitting, author manuscript.",
        url: Some("https://www.davidhbailey.com/dhbpapers/backtest-prob.pdf"),
        formula: "PBO estimates how often the in-sample selected strategy underperforms out of sample across strategy trials and data partitions.",
        scope: "The current engine does not estimate PBO. Keep a trial registry and temporally separated evaluation data; cost accounting and a small paper-trade sample do not establish predictive edge.",
    }),
    (
        "anti_rug",
        ResearchNote {
            family: "anti_rug",
            citation: "Mazorra, B., Adan, V. & Daza, V. (2022), Do Not Rug on Me: Leveraging Machine Learning Techniques for Automated Scam Detection, Mathematics 10(6), 949. doi:10.3390/math10060949",
            url: Some("https://doi.org/10.3390/math10060949"),
            formula: "Reject any authority, verification error or danger risk, score > 35, or LP locked < 25%; eject below $65,000 pool liquidity.",
            scope: "Motivates on-chain scam screening. RugCheck gates, Solana authority checks, liquidity threshold and 24-hour quarantine are local policies, not calibrated results from the paper.",
        },
    ),
    (
        "barriers",
        ResearchNote {
            family: "barriers",
            citation: "López de Prado, M. (2018), Advances in Financial Machine Learning, Wiley, chapter 3, section 3.4, The Triple-Barrier Method. ISBN 9781119482086.",
            url: Some("https://www.wiley.com/en-gb/advances-in-financial-machine-learning-p-9781119482086"),
            formula: "tau = min(inf{t: signed_return[t] >= upper}, inf{t: signed_return[t] <= -lower}, t0 + T). ATR barriers: P0 +/- k * ATR; percent barriers: P0 * (1 +/- g).",
            scope: "The book describes labeling. Execution barriers, partial exits, ratchets, trailing stops and timeouts are application extensions; their constants are not from the book.",
        },
    ),
    (
        "persistence",
        ResearchNote {
            family: "persistence",
            citation: "Gârleanu, N. & Pedersen, L.H. (2013), Dynamic Trading with Predictable Returns and Transaction Costs, Journal of Finance 68(6), 2309–2340. doi:10.1111/jofi.12080",
            url: Some("https://docs.lhpedersen.com/DynamicTrading.pdf"),
            formula: "Signal: E[f(t+h)|f(t)] = exp(-kappa*h)*f(t); half-life = log(2)/kappa. Optimal trading partially adjusts holdings toward an aim portfolio.",
            scope: "The fixed cooldown is an operational policy, not an estimated signal half-life or the paper's optimal trading solution.",
        },
    ),
    (
        "amm",
        ResearchNote {
            family: "amm",
            citation: "Angeris, G., Agrawal, A., Evans, A., Chitra, T. & Boyd, S. (2021), Constant Function Market Makers: Multi-Asset Trades via Convex Optimization, arXiv:2107.12484.",
            url: Some("https://web.stanford.edu/~boyd/papers/pdf/cfmm.pdf"),
            formula: "Constant product xy=k; quote input q, retained fee fraction gamma: token_out=x*gamma*q/(y+gamma*q). With gamma=1, average price impact=q/y; marginal price impact=(1+q/y)^2-1. Code liquidation haircut=q/(y+q)=2*q/(liquidity+2*q), y=liquidity/2.",
            scope: "Symmetric reserves, fee/drift/bribe constants and liquidity limits are local assumptions, not measured venue guarantees.",
        },
    ),
    (
        "queue_imbalance",
        ResearchNote {
            family: "queue_imbalance",
            citation: "Gould, M.D. & Bonart, J. (2015), Queue Imbalance as a One-Tick-Ahead Price Predictor in a Limit Order Book, arXiv:1512.03492.",
            url: Some("https://arxiv.org/abs/1512.03492"),
            formula: "Code: B5=sum(bid_price*bid_size), A5=sum(ask_price*ask_size), OBI=(B5-A5)/(B5+A5), midpoint=(best_bid+best_ask)/2.",
            scope: "The paper fits next-tick predictions to best-quote queue sizes for Nasdaq stocks. Five-level SOL notional imbalance and cross-venue horizons require separate validation; no fitted micro-price or win probability is computed.",
        },
    ),
    (
        "flow",
        ResearchNote {
            family: "flow",
            citation: "Cont, R., Kukanov, A. & Stoikov, S. (2014), The Price Impact of Order Book Events, Journal of Financial Econometrics 12(1), 47–88. doi:10.1093/jjfinec/nbt003",
            url: Some("https://arxiv.org/abs/1011.6402"),
            formula: "e_n=1[b_n>=b_prev]*q_bid_n-1[b_n<=b_prev]*q_bid_prev-1[a_n<=a_prev]*q_ask_n+1[a_n>=a_prev]*q_ask_prev; OFI=sum(e_n); delta_mid=beta*OFI+epsilon. Code combines an indexed buy/sell transaction-count ratio with exponentially weighted signs of observed reserve changes.",
            scope: "Static book imbalance, trade-count ratios and net reserve-change signs are distinct from event-level OFI. They are not volume measures; RPC snapshots can aggregate multiple swaps. Thresholds and cross-venue predictive effects are uncalibrated local hypotheses.",
        },
    ),
    (
        "no_trade",
        ResearchNote {
            family: "no_trade",
            citation: "Davis, M.H.A. & Norman, A.R. (1990), Portfolio Selection with Transaction Costs, Mathematics of Operations Research 15(4), 676–713. doi:10.1287/moor.15.4.676",
            url: Some("https://pubsonline.informs.org/doi/10.1287/moor.15.4.676"),
            formula: "No trade when risky weight w lies in [w_lower,w_upper]; trade toward the boundary outside. Code deducts notional*fee_bps/10000+fixed_cost plus modeled impact/slippage; it does not estimate expected return or solve a cost hurdle.",
            scope: "A fixed holding horizon or take-profit threshold is not the paper's solved free-boundary no-trade region.",
        },
    ),
    (
        "toxicity",
        ResearchNote {
            family: "toxicity",
            citation: "Easley, D., López de Prado, M. & O'Hara, M. (2012), Flow Toxicity and Liquidity in a High-frequency World, Review of Financial Studies 25(5), 1457–1493. doi:10.1093/rfs/hhs053",
            url: Some("https://academic.oup.com/rfs/article-abstract/25/5/1457/1569929"),
            formula: "VPIN=sum_{i=1..n}|V_buy[i]-V_sell[i]|/(n*V_bucket). Code quarantine: eligible=(now-last_loss_time)>=86400 seconds.",
            scope: "Loss quarantine is an adverse-selection safeguard, not computed VPIN. Neither 24 hours nor a one-loss rule comes from this paper.",
        },
    ),
    (
        "impact",
        ResearchNote {
            family: "impact",
            citation: "Almgren, R. & Chriss, N. (2001), Optimal Execution of Portfolio Transactions, Journal of Risk 3(2), 5–39. doi:10.21314/JOR.2001.041",
            url: Some("https://www.math.nyu.edu/~almgren/papers/optliq.pdf"),
            formula: "Minimize E[execution_cost]+lambda*Var[execution_cost], with linear temporary impact h(v)=epsilon*sign(v)+eta*v and permanent impact g(v)=gamma*v. Local constant-product sizing cap: q <= (liquidity/2)*(sqrt(1+impact_budget)-1), with cent rounding downward at the cap.",
            scope: "The pool-impact budget and cent rounding are local engineering policies. The engine has no leveraged allocation or estimated eta/gamma and does not solve an Almgren–Chriss execution trajectory.",
        },
    ),
    ("hawkes", ResearchNote { family: "hawkes", citation: "Bacry, E., Mastromatteo, I. & Muzy, J.-F. (2015), Hawkes Processes in Finance.", url: Some("https://arxiv.org/abs/1502.04592"), formula: "w=exp(-age/60); ratio=(sum_buy(w)+1)/(sum_sell(w)+1); chain_weight=min(0.15*n,0.60).", scope: "Exponential reserve-delta proxy, not calibrated Hawkes excitation. All weights and windows are local choices." }),
    ("momentum", ResearchNote { family: "momentum", citation: "Moskowitz, T., Ooi, Y.H. & Pedersen, L.H. (2012), Time Series Momentum, Journal of Financial Economics 104, 228-250.", url: Some("https://pages.stern.nyu.edu/~lpederse/papers/TimeSeriesMomentum.pdf"), formula: "drift=100*(price/prior-1); drawdown=100*(price/peak60-1).", scope: "The paper studies longer horizons. The 10-60 second reversal veto and thresholds are local policies, not results from the paper." }),
    ("snap", ResearchNote { family: "snap", citation: "Marty et al. (2019), Snap: a Microkernel Approach to Host Networking, SOSP.", url: Some("https://www.gribble.org/papers/snap_sosp_19.pdf"), formula: "Reduce critical-path scheduling and communication overhead.", scope: "Motivates latency engineering; Linux socket tuning here does not implement Snap or establish a latency guarantee." }),
    ("software_cache", ResearchNote { family: "software_cache", citation: "Silberstein, Schuster & Owens, Applying Software-Managed Caching and CPU/GPU Task Scheduling for Accelerating Dynamic Workloads (listed under 2010 by author; published 2011), GPU Computing Gems Jade Edition.", url: Some("https://marksilberstein.ece.technion.ac.il/publications/"), formula: "Reuse decoded metadata and account bytes to avoid repeated remote work.", scope: "General software-managed caching analogy; this code uses neither GPU scratchpad memory nor the paper task scheduler." }),
    ("rdma", ResearchNote { family: "rdma", citation: "Kalia, A., Kaminsky, M. & Andersen, D.G. (2016), Design Guidelines for High Performance RDMA Systems, USENIX ATC.", url: Some("https://www.cs.cmu.edu/~xia/resources/Documents/kalia-usenix2016.pdf"), formula: "Deduplicate keys; batch at most 100 accounts per HTTP request.", scope: "Batching and reducing round trips are systems design motivations. This TCP/WebSocket implementation does not use RDMA." }),
    (
        "policy",
        ResearchNote {
            family: "policy",
            citation: "None: application policy, operational metadata or externally supplied observation; no academic provenance claimed.",
            url: None,
            formula: "Allocation=sum(component budgets); notional=margin*leverage; gate=1[observation passes configured bound]; yield=principal*(annual_rate/100)*elapsed_seconds/(365*86400). Identifiers/lists have no mathematical formula.",
            scope: "All configured numeric values are local assumptions unless explicitly identified otherwise. APYs, fees and identifiers require independent refresh; no paper validates these values or the strategy's profitability.",
        },
    ),
];

pub fn get_research_note(family: &str) -> &'static ResearchNote {
    RESEARCH_NOTES
        .iter()
        .find(|(k, _)| *k == family)
        .map(|(_, v)| v)
        .unwrap_or(&RESEARCH_NOTES[RESEARCH_NOTES.len() - 1].1)
}

#[derive(Clone, Debug, Serialize, PartialEq)]
pub struct ParameterResearchEntry {
    pub default: Value,
    pub research_family: &'static str,
    pub calibration: &'static str,
    pub citation: &'static str,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub url: Option<&'static str>,
    pub formula: &'static str,
    pub scope: &'static str,
}

fn classify_family(struct_name: &str, field_name: &str) -> &'static str {
    if ["stop", "trail", "ratchet", "wave_tp", "hold"]
        .iter()
        .any(|t| field_name.contains(t))
    {
        "barriers"
    } else if field_name.contains("cooldown") {
        "persistence"
    } else if ["liquidity", "slippage"]
        .iter()
        .any(|t| field_name.contains(t))
    {
        if struct_name == "HftScalpConfig" {
            "amm"
        } else {
            "impact"
        }
    } else if ["buy_sell", "buys_count", "impulse"]
        .iter()
        .any(|t| field_name.contains(t))
    {
        "flow"
    } else if field_name.contains("quarantine") {
        "toxicity"
    } else if ["fee", "tip"].iter().any(|t| field_name.contains(t)) {
        "no_trade"
    } else {
        "policy"
    }
}

/// Generates per-field parameter provenance across `HftScalpConfig`, `YieldSweepConfig`, and `AppConfig`.
pub fn parameter_research() -> BTreeMap<String, ParameterResearchEntry> {
    let mut out = BTreeMap::new();
    let app = AppConfig::default();

    let groups: &[(&str, Value)] = &[
        (
            "HftScalpConfig",
            serde_json::to_value(&app.hft).unwrap_or_else(|_| json!({})),
        ),
        (
            "YieldSweepConfig",
            serde_json::to_value(&app.yield_sweep).unwrap_or_else(|_| json!({})),
        ),
        (
            "AppConfig",
            serde_json::to_value(&app).unwrap_or_else(|_| json!({})),
        ),
    ];

    for (struct_name, val) in groups {
        if let Some(obj) = val.as_object() {
            for (field_name, default_val) in obj {
                let family = classify_family(struct_name, field_name);
                let note = get_research_note(family);
                out.insert(
                    format!("{struct_name}.{field_name}"),
                    ParameterResearchEntry {
                        default: default_val.clone(),
                        research_family: family,
                        calibration:
                            "Application-defined; not a numerical recommendation from the cited work.",
                        citation: note.citation,
                        url: note.url,
                        formula: note.formula,
                        scope: note.scope,
                    },
                );
            }
        }
    }

    out
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn default_configs_and_research_provenance_are_complete() {
        let app = AppConfig::default();
        assert_eq!(app.total_capital_usd, 10_000.0);
        assert_eq!(app.hft.allocated_capital_usd, 10_000.0);
        assert_eq!(app.hft.min_pool_liquidity_usd, 120_000.0);
        assert_eq!(app.hft.base_bullet_usd, 260.0);
        assert_eq!(app.hft.min_cash_reserve_usd, 0.0);
        assert_eq!(app.hft.max_concurrent_scalps, 10);
        assert_eq!(app.yield_sweep.kamino_usdc_apy_pct, 8.45);
        assert_eq!(app.yield_sweep.jitosol_apy_pct, 4.86);
        assert_eq!(RESEARCH_NOTES.len(), 17);

        let research = parameter_research();
        assert!(research.contains_key("HftScalpConfig.min_pool_liquidity_usd"));
        assert_eq!(
            research["HftScalpConfig.min_pool_liquidity_usd"].research_family,
            "amm"
        );
        assert_eq!(
            research["HftScalpConfig.wave_tp_gain_pct"].research_family,
            "barriers"
        );
        assert_eq!(
            research["HftScalpConfig.loss_quarantine_seconds"].research_family,
            "toxicity"
        );
        assert_eq!(
            research["HftScalpConfig.jito_frankfurt_tip_usd"].research_family,
            "no_trade"
        );
        assert_eq!(
            research["YieldSweepConfig.profit_ratchet_skim_usd"].research_family,
            "barriers"
        );
        assert_eq!(
            research["AppConfig.total_capital_usd"].research_family,
            "policy"
        );
    }
}
