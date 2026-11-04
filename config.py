"""
Centralized Configuration for Quantum V6.0 Dual-Engine Upswing/Downswing Duality.
Configuration defaults and research provenance. RESEARCH_NOTES distinguishes
paper equations from engineering proxies; PARAMETER_RESEARCH covers every field.
Some native thresholds remain compiled into Rust; these are documented below.

Architecture ($10,000 Initial Capital):
  1. Engine 1 — Downswing & Macro Trend Perp Engine (`Strategy P8`, $6,000 / 60%):
     - Copies top 24 verified $150k+ Hyperliquid Whales + 6 Shadow Vaults (0% vault fee)
     - Fades top 25 verified Toxic Losers (PF <= 0.72, 30d ROI <= -28%)
     - Short-only on weak altcoins; allows Longs only on high-consensus market leaders
  2. Engine 2 — Upswing & Breakout Cabal Spot Engine (`Strategy S8`, $4,000 / 40%):
     - 60% Solana ($2,400) / 40% Base ($1,600), horizontal zero-MEV scaling (up to 12 slots)
     - Reads Engine 1's live Whale Short Ratio: automatically engages Downswing Brakes
       when Perp Short Ratio >= 65% and sweeps idle Spot cash into Kamino USDC (8.45% APY)
  3. Zero-Capital Cash Sweep & 45% Dual-Chain Profit Ratchet Overlay (`Strategy Y2`, $0 Core)
"""

from dataclasses import dataclass, field
from typing import Any, Dict, List, Tuple


@dataclass
class PerpRiskConfig:
    """Engine 1 ($5,000 / 50%): Downswing & Macro Trend Perp Engine."""

    strategy_id: str = "PERP_DUALITY_ENGINE"
    allocated_capital_usd: float = 5000.0
    active_copy_allocation_usd: float = 5000.0
    fixed_margin_per_trade_usd: float = 250.0
    min_free_cash_buffer_usd: float = 300.0
    max_concurrent_positions: int = 12
    max_same_side_perp_positions: int = 8
    tier1_allowed_long_leaders: Tuple[str, ...] = ("BTC", "HYPE", "SOL", "ETH", "PAXG")

    # Explicit Exchange Fee & Network Latency Model (Nuremberg -> Tokyo L1)
    hl_taker_fee_bps: float = 4.5
    hl_maker_fee_bps: float = 1.5
    hl_network_latency_drift_bps: float = 4.8

    # L2 Orderbook Microstructure Gates
    min_l2_depth_10bps_usd: float = 15_000.0
    max_l2_spread_bps: float = 4.5
    min_open_interest_usd: float = 10_000_000.0
    min_24h_volume_usd: float = 3_000_000.0
    max_slippage_bps: int = 25

    # Leverage & ATR Scaling
    min_leverage: float = 3.0
    max_leverage: int = 6
    atr_period_hours: int = 14
    atr_target_vol_numerator: float = 0.048

    # Ablated Elite Whale Qualification (Ablation Family 2 Winner: $150k Min Equity, N=24, PF>=1.70x)
    min_pf_consensus_ratio: float = 0.80
    dynamic_long_leader_min_consensus: float = 0.85
    dynamic_long_leader_min_elites: int = 3
    min_aligned_entities: int = 2
    min_elite_whale_pf: float = 1.85
    min_whale_account_value_usd: float = 150_000.0
    max_whale_account_value_usd: float = 10_000_000.0
    min_whale_30d_pnl_usd: float = 35_000.0
    min_whale_7d_roi: float = 0.05
    min_whale_30d_roi: float = 0.25
    max_whale_30d_roi: float = 10.0
    min_whale_alltime_roi: float = 0.20
    min_whale_30d_turnover_x: float = 5.0
    max_whale_30d_turnover_x: float = 250.0
    min_trader_win_rate: float = 0.54
    min_trader_profit_factor: float = 1.70
    min_closed_fills_sample: int = 15
    max_elite_whales_tracked: int = 24

    # Ablated Toxic Loser Cohort (Ablation Family 1 Winner: N=25, PF<=0.72, 30d ROI<=-28%)
    max_toxic_losers_tracked: int = 25
    loser_max_account_value_usd: float = 1_500_000.0
    loser_min_30d_turnover_x: float = 25.0
    loser_max_7d_roi: float = -0.22
    loser_max_30d_roi: float = -0.28
    loser_max_profit_factor: float = 0.72
    loser_max_win_rate: float = 0.40
    min_trapped_loser_notional_usd: float = 25_000.0
    contrarian_single_boost: float = 1.25
    contrarian_dual_boost: float = 1.35

    # Ablated Resting Limit & Stepped ATR Runner Trail (Ablation Family 4 Winner: 75m TTL + 2.0% Runaway Cancel)
    # Local vertical barrier inspired by López de Prado (2018) and signal persistence
    # in Gârleanu & Pedersen (2013); 36h is not an empirically estimated half-life.
    limit_order_ttl_minutes: int = 75
    max_runaway_cancel_pct: float = 0.020
    adverse_gap_knife_overshoot_pct: float = 0.015
    signal_cooldown_seconds: float = 21600.0
    price_improvement_min_pct: float = -0.025
    price_improvement_max_pct: float = 0.0025
    resting_limit_discount_pct: float = 0.0015
    step1_ratchet_trigger_atr_mult: float = 1.3
    step1_ratchet_sl_atr_mult: float = 0.8
    tp1_atr_mult: float = 2.2
    tp1_close_fraction: float = 0.50
    breakeven_ratchet_atr_mult: float = 0.30
    runner_trail_atr_mult: float = 1.4
    super_runner_trigger_atr_mult: float = 3.8
    super_runner_tight_trail_atr_mult: float = 0.85
    stale_scratch_hold_hours: float = 36.0
    stale_scratch_max_peak_atr: float = 0.6
    stale_scratch_trigger_atr: float = -1.6
    tp2_atr_mult: float = 5.5
    sl_atr_mult: float = 2.8
    stop_loss_margin_pct: float = -0.30
    take_profit_margin_pct: float = 1.00
    max_consecutive_losses: int = 3

    priority_shadow_vaults: Dict[str, Dict[str, Any]] = field(default_factory=lambda: {
        "0xac26cf5f3c46b5e102048c65b977d2551b72a9c7": {
            "name": "Long HYPE & BTC | Short Garbage",
            "shadow_weight_pct": 45.0,
            "shadow_weight_mult": 1.65,
            "calmar_pf_floor": 9.25,
        },
        "0x9a88dd4eacc3aa561c4f50ec66bcede831bec813": {
            "name": "Wonderland",
            "shadow_weight_pct": 25.0,
            "shadow_weight_mult": 1.60,
            "calmar_pf_floor": 3.25,
        },
        "0x8fc7c0442e582bca195978c5a4fdec2e7c5bb0f7": {
            "name": "Elsewhere",
            "shadow_weight_pct": 15.0,
            "shadow_weight_mult": 1.40,
            "calmar_pf_floor": 3.43,
        },
        "0x9e02aca9865e1859bb7865f6f64801e804a173df": {
            "name": "AceVault Hyper01",
            "shadow_weight_pct": 15.0,
            "shadow_weight_mult": 1.50,
            "calmar_pf_floor": 2.23,
        },
        "0x51b62b4bf8df6f2795b3da30cb46aa47f9f230a8": {
            "name": "Crypto Trading Channel",
            "shadow_weight_pct": 12.0,
            "shadow_weight_mult": 1.45,
            "calmar_pf_floor": 3.14,
        },
        "0x115849ce84370f25cadcf0d348510d73837e1aa5": {
            "name": "Orbit Value Strategies",
            "shadow_weight_pct": 10.0,
            "shadow_weight_mult": 1.40,
            "calmar_pf_floor": 2.15,
        },
    })


@dataclass
class SpotRiskConfig:
    """Engine 2 ($5,000 / 33.3%): Upswing & Breakout Cabal Spot Swing Engine."""

    strategy_id: str = "SPOT_DUALITY_ENGINE"
    allocated_capital_usd: float = 5000.0
    solana_allocation_usd: float = 3000.0
    base_allocation_usd: float = 2000.0
    min_solana_cash_reserve_usd: float = 500.0
    min_base_cash_reserve_usd: float = 300.0

    # Cross-Pod Duality Downswing Brake Parameters (Ablation Family 3 Winner: 65% Whale Short Ratio)
    # Deterministic regime proxy motivated by Hamilton (1989, Econometrica 57(2), 357-384) and
    # Ang & Bekaert (2002, Review of Financial Studies 15(4), 1137-1187): when Perp Short Ratio >= 65%
    # (Bear/High-Vol state), long-only illiquid spot allocation is hard-gated to 0 slots (100% Kamino/JitoSOL APY).
    downswing_whale_short_ratio_trigger: float = 0.65
    downswing_min_buy_sell_ratio: float = 1.65
    downswing_min_liquidity_usd: float = 180_000.0
    downswing_max_concurrent_slots: int = 0
    upswing_max_concurrent_slots: int = 12

    # Horizontal Zero-MEV Bullet Sizing & Entry Filters
    base_bullet_usd: float = 110.0
    min_bullet_usd: float = 90.0
    max_bullet_usd: float = 175.0
    max_buys_per_token: int = 1
    min_market_cap_usd: float = 150_000.0
    max_market_cap_usd: float = 18_000_000.0
    base_max_market_cap_usd: float = 65_000_000.0
    min_liquidity_usd: float = 110_000.0
    lp_drain_emergency_drop_pct: float = 0.25
    max_crowded_rt_cost_pct: float = 3.00
    max_lp_fee_bps: float = 50.0
    min_liq_to_fdv_pct: float = 3.0
    min_buy_sell_ratio: float = 1.30
    max_6h_blowoff_chg_pct: float = 85.0
    min_6h_chg_pct: float = -10.0
    anti_exhaustion_max_6h_chg_pct: float = 35.0
    anti_exhaustion_pullback_discount_pct: float = 0.12
    spot_limit_ttl_minutes: int = 45
    spot_limit_runaway_cancel_mult: float = 1.25
    spot_limit_broken_support_mult: float = 0.88

    # Explicit DEX LP Fee, AMM Impact, Block Latency Drift & Jito Bribe Model
    dex_lp_fee_bps: float = 30.0
    solana_latency_drift_bps: float = 65.0
    base_latency_drift_bps: float = 45.0
    solana_jito_bribe_usd: float = 0.12
    base_priority_gas_usd: float = 0.03

    # Ablated Exit & Time-Stop Parameters (Ablation Family 5 Winner: -18% SL + 35% Trim @ +22% TP0)
    stage1_5_winner_lock_trigger_pct: float = 18.0
    stage1_5_winner_lock_floor_mult: float = 1.035
    stage2_peak_trail_trigger_pct: float = 35.0
    stage2_peak_trail_retain_mult: float = 0.84
    tp0_gain_pct: float = 0.22
    tp0_sell_fraction: float = 0.35
    tp1_gain_pct: float = 0.55
    tp1_sell_fraction: float = 0.50
    tp2_gain_pct: float = 1.40
    tp2_sell_fraction: float = 0.50
    runner_trail_pct: float = 0.16
    breakeven_ratchet_gain_pct: float = 0.22
    hard_stop_loss_pct: float = -0.18
    time_stop_hours: float = 2.5
    max_hold_hours_sub_tp1: float = 5.0
    time_stop_min_peak_gain_pct: float = 0.12
    max_consecutive_losses: int = 2

    seed_cabal_rotators: List[Dict[str, Any]] = field(default_factory=lambda: [
        {"wallet": "Jd97uyw9wb6PxV2jawAjS7aU6XUMHbcfn4En8xRP7Mg", "chain": "solana", "archetype": "Solana Cabal Lead Rotator #1"},
        {"wallet": "F7p3dFrjRTbtRp8FRF6qHLomXbKRBzpvBLjtQcfcgmNe", "chain": "solana", "archetype": "Solana Cabal Lead Rotator #2"},
        {"wallet": "MriyaNN8TMp6qRWjfr723PK7xgQK7yCt7Kg2v2PQu7X", "chain": "solana", "archetype": "Solana Cabal Lead Rotator #3"},
        {"wallet": "7iVCXQn4u6tiTEfNVqbWSEsRdEi69E9oYsSMiepuECwi", "chain": "solana", "archetype": "Solana Cabal Lead Rotator #4"},
        {"wallet": "0x82b2e9b842b8e29489566e00a80379a3f65c4060", "chain": "base", "archetype": "Base Aerodrome Mid-Cap Whale #1"},
        {"wallet": "0x41921210112a69c9231f2e0f60b65e69f432b323", "chain": "base", "archetype": "Base Ecosystem Cabal Whale #2"},
    ])


@dataclass
class HftScalpConfig:
    """Engine 3 ($5,000 / 33.3%): Solana Sub-Slot (<400ms) Jito Frankfurt HFT Scalp Engine.

    Research motivation and limitations are recorded in RESEARCH_NOTES below.
    Volume ratios are OFI proxies; loss quarantine does not compute VPIN;
    fixed horizons do not solve a transaction-cost no-trade region.
    """

    strategy_id: str = "SOLANA_JITO_SUBSLOT_HFT_ENGINE"
    allocated_capital_usd: float = 5000.0
    min_cash_reserve_usd: float = 300.0
    max_concurrent_scalps: int = 3
    base_bullet_usd: float = 140.0
    min_pool_liquidity_usd: float = 120_000.0
    max_cabal_slots_delta: int = 8
    min_1m_buy_sell_ratio: float = 1.85
    min_5m_buys_count: int = 15
    min_10s_impulse_pct: float = 0.60
    max_10s_impulse_pct: float = 6.50
    min_1h_trend_chg_pct: float = 2.00
    token_cooldown_seconds: float = 21600.0
    loss_quarantine_seconds: float = 86400.0
    # Ablated Wave TP & Stop-Loss Configs (dynamically scaled by pool liquidity & impulse in Rust):
    #   - Base Wave TP = +8.5% (scales from +6.0% on deep $500k+ pools up to +11.5% on high-impulse $120k pools)
    #   - Base Stop-Loss = -3.8% (scales from -2.8% on deep pools to -4.4% on shallower pools, maintaining >=2.2x R:R)
    #   - Profit Ratchet = once gain >= +3.5%, locks stop-loss at +1.4% guaranteed net profit above 1.06% RT fees
    wave_tp_gain_pct: float = 0.085
    wave_tp_sell_fraction: float = 0.60
    ratchet_trigger_gain_pct: float = 0.035
    ratchet_lock_gain_pct: float = 0.014
    runner_trail_pct: float = 0.035
    hard_stop_loss_pct: float = -0.038
    max_hold_seconds: float = 900.0
    jito_frankfurt_tip_usd: float = 0.18
    dex_lp_fee_bps: float = 30.0
    hft_copy_wave_slippage_bps: float = 18.0


@dataclass
class YieldSweepConfig:
    """Zero-Capital Autonomous Idle-Cash Sweep & 45% Dual-Chain Profit Ratchet Overlay."""

    strategy_id: str = "CASH_SWEEP_OVERLAY"
    allocated_capital_usd: float = 0.0
    kamino_usdc_apy_pct: float = 8.45
    jitosol_apy_pct: float = 4.86
    hl_spot_perp_carry_apr_pct: float = 7.30
    perp_short_positive_funding_apr_pct: float = 10.95
    profit_ratchet_watermark_step_usd: float = 1000.0
    profit_ratchet_skim_usd: float = 450.0
    hlp_vault_address: str = "0xdfc24b077bc1425ad1dea75bcb6f8158e10df303"


@dataclass
class AppConfig:
    version: str = "1.0"
    architecture: str = "Dual-Engine Upswing / Downswing + Solana Sub-Slot HFT System ($5k Perps / $5k Spot / $5k HFT)"
    mode: str = "PAPER"
    total_capital_usd: float = 15_000.0

    perp: PerpRiskConfig = field(default_factory=PerpRiskConfig)
    spot: SpotRiskConfig = field(default_factory=SpotRiskConfig)
    hft: HftScalpConfig = field(default_factory=HftScalpConfig)
    yield_sweep: YieldSweepConfig = field(default_factory=YieldSweepConfig)

    blacklisted_wallets: List[str] = field(default_factory=lambda: [
        "0x5b5d51203a0f9079f8aeb098a6523a13f298c060",
        "0x8af700ba841f30e0a3fcb0ee4c4a9d223e1efa05",
        "0x3b8f951c98a922d10a2f5623d131a272a95729a4",
        "0x780825f3f0ad6799e304fb843387934c1fa06e70",
        "0x13b43faa22d854bf43b4e7581c1b3dfcd416f8c3",
        "0x7d97f7cb48ecc966d75a746b811ca93f1fd6e7ef",
        "9ZNTfG4NyQgxy2SWjSiQoUyBPEvXT2xo7fKc5hPYYJ7b",
    ])

# Research provenance. Paper equations motivate model families; they do NOT
# establish our numerical thresholds, wallet lists, fees, or expected returns.
# In particular, the existing code uses proxies, not fitted Markov/VPIN models.
RESEARCH_NOTES = {
    "volatility": {
        "citation": "Moreira, A. & Muir, T. (2017), Volatility-Managed Portfolios, Journal of Finance 72(4), 1611–1644. doi:10.1111/jofi.12513",
        "url": "https://onlinelibrary.wiley.com/doi/10.1111/jofi.12513",
        "formula": "Paper: r_managed[t+1] = c / realized_variance[t] * r[t+1]. Code: L = clip(0.048 / ATR_fraction, 3, 6).",
        "scope": "Inverse ATR leverage is a volatility-targeting proxy, not the paper's inverse-variance strategy. Bounds and target are local calibration.",
    },
    "barriers": {
        "citation": "López de Prado, M. (2018), Advances in Financial Machine Learning, Wiley, chapter 3, section 3.4, The Triple-Barrier Method. ISBN 9781119482086.",
        "url": "https://www.wiley.com/en-gb/advances-in-financial-machine-learning-p-9781119482086",
        "formula": "tau = min(inf{t: signed_return[t] >= upper}, inf{t: signed_return[t] <= -lower}, t0 + T). ATR barriers: P0 +/- k * ATR; percent barriers: P0 * (1 +/- g).",
        "scope": "The book describes labeling. Execution barriers, partial exits, ratchets, trailing stops and timeouts are application extensions; their constants are not from the book.",
    },
    "persistence": {
        "citation": "Gârleanu, N. & Pedersen, L.H. (2013), Dynamic Trading with Predictable Returns and Transaction Costs, Journal of Finance 68(6), 2309–2340. doi:10.1111/jofi.12080",
        "url": "https://docs.lhpedersen.com/DynamicTrading.pdf",
        "formula": "Signal: E[f(t+h)|f(t)] = exp(-kappa*h)*f(t); half-life = log(2)/kappa. Optimal trading partially adjusts holdings toward an aim portfolio.",
        "scope": "Our fixed cooldown/TTL/36h horizon is not an estimated signal half-life or the paper's optimal trading solution.",
    },
    "regimes": {
        "citation": "Hamilton, J.D. (1989), A New Approach to the Economic Analysis of Nonstationary Time Series and the Business Cycle, Econometrica 57(2), 357–384. doi:10.2307/1912559; Ang, A. & Bekaert, G. (2002), International Asset Allocation With Regime Shifts, Review of Financial Studies 15(4), 1137–1187. doi:10.1093/rfs/15.4.1137",
        "url": "https://www0.gsb.columbia.edu/faculty/gbekaert/papers/international%20assel%20allocation.pdf",
        "formula": "P_ij = Pr(S[t]=j|S[t-1]=i); posterior[j] proportional to likelihood(y[t]|j)*sum_i(P_ij*posterior_previous[i]). Code proxy: bear = short_count/position_count >= 0.65; slots = 0 if bear else 12.",
        "scope": "The hard whale-ratio gate is deterministic; no transition probabilities or latent-state filter are estimated.",
    },
    "amm": {
        "citation": "Angeris, G., Agrawal, A., Evans, A., Chitra, T. & Boyd, S. (2021), Constant Function Market Makers: Multi-Asset Trades via Convex Optimization, arXiv:2107.12484.",
        "url": "https://web.stanford.edu/~boyd/papers/pdf/cfmm.pdf",
        "formula": "Constant product xy=k; quote input q, retained fee fraction gamma: token_out=x*gamma*q/(y+gamma*q). With gamma=1, average price impact=q/y; marginal price impact=(1+q/y)^2-1. Code uses conservative first-order marginal proxy 2*q/y, y=liquidity/2.",
        "scope": "Symmetric reserves, fee/drift/bribe constants and liquidity limits are local assumptions, not measured venue guarantees.",
    },
    "microprice": {
        "citation": "Stoikov, S. (2018), The micro-price: a high-frequency estimator of future prices, Quantitative Finance 18(12), 1959–1966. doi:10.1080/14697688.2018.1489139",
        "url": "https://www.tandfonline.com/doi/abs/10.1080/14697688.2018.1489139",
        "formula": "Weighted-mid proxy=(ask*bid_size+bid*ask_size)/(bid_size+ask_size); edge_bps=10000*(proxy-mid)/mid. L2 scalp uses top-five USD depths in place of best-quote sizes.",
        "scope": "Stoikov's micro-price incorporates conditional future price adjustments; this weighted mid is only a proxy.",
    },
    "flow": {
        "citation": "Cont, R., Kukanov, A. & Stoikov, S. (2014), The Price Impact of Order Book Events, Journal of Financial Econometrics 12(1), 47–88. doi:10.1093/jjfinec/nbt003",
        "url": "https://arxiv.org/abs/1011.6402",
        "formula": "e_n=1[b_n>=b_prev]*q_bid_n-1[b_n<=b_prev]*q_bid_prev-1[a_n<=a_prev]*q_ask_n+1[a_n>=a_prev]*q_ask_prev; OFI=sum(e_n); delta_mid=beta*OFI+epsilon. Code OBI=(B5-A5)/(B5+A5); buy/sell ratio=buy_volume/sell_volume.",
        "scope": "Static OBI and volume ratios are not event-level OFI. Their thresholds and momentum windows are local calibrations.",
    },
    "no_trade": {
        "citation": "Davis, M.H.A. & Norman, A.R. (1990), Portfolio Selection with Transaction Costs, Mathematics of Operations Research 15(4), 676–713. doi:10.1287/moor.15.4.676",
        "url": "https://pubsonline.informs.org/doi/10.1287/moor.15.4.676",
        "formula": "No trade when risky weight w lies in [w_lower,w_upper]; trade toward the boundary outside. Code cost hurdle: expected_move > round_trip_friction; fee_usd=notional*fee_bps/10000+fixed_cost.",
        "scope": "A fixed holding horizon or take-profit threshold is not the paper's solved free-boundary no-trade region.",
    },
    "toxicity": {
        "citation": "Easley, D., López de Prado, M. & O'Hara, M. (2012), Flow Toxicity and Liquidity in a High-frequency World, Review of Financial Studies 25(5), 1457–1493. doi:10.1093/rfs/hhs053",
        "url": "https://academic.oup.com/rfs/article-abstract/25/5/1457/1569929",
        "formula": "VPIN=sum_{i=1..n}|V_buy[i]-V_sell[i]|/(n*V_bucket). Code quarantine: eligible=(now-last_loss_time)>=86400 seconds.",
        "scope": "Loss quarantine is an adverse-selection safeguard, not computed VPIN. Neither 24 hours nor a one-loss rule comes from this paper.",
    },
    "kelly": {
        "citation": "Thorp, E.O. (2006), The Kelly Criterion in Blackjack, Sports Betting, and the Stock Market, Handbook of Asset and Liability Management, volume 1, chapter 9, 385–428. doi:10.1016/S1872-0978(06)01009-X",
        "url": "https://sites.oxy.edu/lengyel/M330/thorp/paper.htm",
        "formula": "Binary payoff odds b: f*=(b*p-(1-p))/b; fractional f=alpha*f*. Local OBI proxy p=(1+abs(OBI))/2, b=1, alpha=0.25, bankroll=5000 USD gives margin_K=1250*abs(OBI).",
        "scope": "OBI is not a calibrated win probability. Even odds is a sizing proxy, not the actual TP/SL payoff; this is not an empirically optimal Kelly allocation.",
    },
    "impact": {
        "citation": "Almgren, R. & Chriss, N. (2001), Optimal Execution of Portfolio Transactions, Journal of Risk 3(2), 5–39. doi:10.21314/JOR.2001.041",
        "url": "https://www.math.nyu.edu/~almgren/papers/optliq.pdf",
        "formula": "Minimize E[execution_cost]+lambda*Var[execution_cost], with linear temporary impact h(v)=epsilon*sign(v)+eta*v and permanent impact g(v)=gamma*v. Local cap: D5=sum(top5 bid price*size)+sum(top5 ask price*size); margin_D=0.05*D5/4. bullet_usd=min(round_cents(min(margin_K,margin_D)),floor_cents(margin_D)); entry_fee=round_cents(bullet_usd*4*1.5/10000+0.02).",
        "scope": "5% total depth, 4x leverage and cent rounding are engineering choices. This participation cap is impact-motivated; it does not solve the Almgren–Chriss trajectory or estimate eta/gamma. No minimum size overrides the cap.",
    },
    "policy": {
        "citation": "None: application policy, operational metadata or externally supplied observation; no academic provenance claimed.",
        "formula": "Allocation=sum(component budgets); notional=margin*leverage; gate=1[observation passes configured bound]; yield=principal*(annual_rate/100)*elapsed_seconds/(365*86400). Identifiers/lists have no mathematical formula.",
        "scope": "All configured numeric values are local assumptions unless explicitly identified otherwise. APYs, fees, cohorts and wallet identifiers require independent refresh; no paper validates these values.",
    },
}

# Per-field provenance is intentionally exhaustive, including administrative
# fields for which inventing an academic citation would be misleading.
# Each entry stores the exact declared default, source citation and formula.
def _parameter_research():
    from dataclasses import fields
    result = {}
    for cls in (PerpRiskConfig, SpotRiskConfig, HftScalpConfig, YieldSweepConfig, AppConfig):
        instance = cls()
        for item in fields(cls):
            name = item.name
            family = "policy"
            if "atr" in name or "leverage" in name:
                family = "volatility" if name in ("min_leverage", "max_leverage", "atr_period_hours", "atr_target_vol_numerator") else "barriers"
            elif any(term in name for term in ("stop", "trail", "ratchet", "tp0", "tp1", "tp2", "wave_tp", "hold", "scratch")):
                family = "barriers"
            elif any(term in name for term in ("ttl", "cooldown", "runaway")):
                family = "persistence"
            elif "downswing" in name or "upswing_max" in name:
                family = "regimes"
            elif any(term in name for term in ("liquidity", "lp_", "liq_to", "slippage")):
                family = "amm" if cls in (SpotRiskConfig, HftScalpConfig) else "impact"
            elif any(term in name for term in ("buy_sell", "buys_count", "impulse", "l2_")):
                family = "flow"
            elif "quarantine" in name:
                family = "toxicity"
            elif any(term in name for term in ("fee", "bribe", "tip", "gas", "drift", "rt_cost")):
                family = "no_trade"
            result[f"{cls.__name__}.{name}"] = {
                "default": getattr(instance, name), "research_family": family,
                "calibration": "Application-defined; not a numerical recommendation from the cited work.",
                **RESEARCH_NOTES[family],
            }
    return result


PARAMETER_RESEARCH = _parameter_research()
