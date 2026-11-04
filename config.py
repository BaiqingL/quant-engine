"""
Centralized configuration for Solana DEX Pools + Jito Frankfurt HFT.
Configuration defaults and research provenance. RESEARCH_NOTES distinguishes
paper equations from engineering proxies; PARAMETER_RESEARCH covers every field.
Some native thresholds remain compiled into Rust; these are documented below.

Architecture ($15,000 base capital):
  100% Solana DEX pool HFT; Hyperliquid L2 is a sensor only.
  Idle HFT cash: 70% Kamino USDC / 30% JitoSOL (modeled yield in PAPER).
"""

from dataclasses import dataclass, field
from typing import Any, Dict, List, Tuple






@dataclass
class HftScalpConfig:
    """HFT Engine ($15,000 / 100%): Solana Sub-Slot (<400ms) Jito Frankfurt HFT Scalp Engine.

    Research motivation and limitations are recorded in RESEARCH_NOTES below.
    Volume ratios are OFI proxies; loss quarantine does not compute VPIN;
    fixed horizons do not solve a transaction-cost no-trade region.
    """

    strategy_id: str = "SOLANA_JITO_SUBSLOT_HFT_ENGINE"
    allocated_capital_usd: float = 15000.0
    jito_bundle_url: str = "https://frankfurt.mainnet.block-engine.jito.wtf/api/v1/bundles"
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
    """Zero-Capital Autonomous Idle-Cash Sweep & 45% Solana Profit Ratchet Overlay."""

    strategy_id: str = "CASH_SWEEP_OVERLAY"
    allocated_capital_usd: float = 0.0
    kamino_usdc_apy_pct: float = 8.45
    jitosol_apy_pct: float = 4.86
    profit_ratchet_watermark_step_usd: float = 1000.0
    profit_ratchet_skim_usd: float = 450.0


@dataclass
class AppConfig:
    version: str = "1.0"
    architecture: str = "Solana DEX Pools + Jito Frankfurt HFT ($15k); HL Sensor + Kamino/JitoSOL Cash Sweep"
    mode: str = "PAPER"
    total_capital_usd: float = 15_000.0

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
    for cls in (HftScalpConfig, YieldSweepConfig, AppConfig):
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
                family = "amm" if cls in (HftScalpConfig,) else "impact"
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
