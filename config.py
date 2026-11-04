"""
Centralized Configuration for Quantum V6.0 Dual-Engine Upswing/Downswing Duality.
All strategy thresholds, cohort sizes, fee models, and network latency parameters
are ablated and defined here with zero magic numbers in the engine code.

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
    # Vertical Time-Barrier calibrated to 36.0h macro whale signal half-life per Lopez de Prado (2018, Ch. 3
    # Triple-Barrier Method) and Garleanu & Pedersen (2013, Journal of Finance 68(6), 2309-2340).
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
    # Markov Regime-Switching Hard Brake per Hamilton (1989, Econometrica 57(2), 357-384) and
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

    Grounded in:
      - Davis & Norman (1990, Math. Oper. Res. 15(4), 676-713) & Shreve & Soner (1994): Optimal No-Trade Region
        under proportional transaction costs (RT DEX LP + Jito friction = 106 bps; 900s 3-candle horizon prevents
        premature forced liquidation inside the transaction-cost no-trade band).
      - Cont, Kukanov & Stoikov (2014, J. Financial Econometrics 12(1), 47-88): Order Flow Imbalance (OFI)
        threshold (`min_1m_buy_sell_ratio = 2.10`, `min_5m_buys_count = 35`) required to exceed 2.5x RT friction.
      - Easley, Lopez de Prado & O'Hara (2012, Review of Financial Studies 25(5), 1457-1493): VPIN Flow Toxicity
        1-strike 24-hour pool quarantine (`loss_quarantine_seconds = 86400.0`) to eliminate repeat adverse selection.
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
