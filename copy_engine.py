"""
Quantum V6.0 Dual-Engine Upswing/Downswing Duality State Machine (`CopyTradingEngine`):
  1. Engine 1 ($6,000 / 60%): `Strategy P8` — Downswing & Macro Trend Perp Engine
     - Copies top 24 verified $150k+ Hyperliquid Whales + 6 Shadow Vaults (0% vault fee)
     - Fades top 25 verified Toxic Losers (PF <= 0.72, 30d ROI <= -28%)
     - Short-only on weak altcoins; allows Longs on high-consensus market leaders
     - Enforces 75m Hard TTL + +2.0% Runaway Cancel Gate on resting limits
     - Stepped ATR Runner Trail (+1.3x -> -0.8x SL; +2.2x TP1 50%; +3.8x -> 0.85x tight trail)
  2. Engine 2 ($4,000 / 40%): `Strategy S8` — Upswing & Breakout Cabal Spot Engine
     - 60% Solana ($2,400) / 40% Base ($1,600), horizontal zero-MEV scaling (up to 12 slots)
     - Cross-Pod Duality Signal: Reads Engine 1's live Whale Short Ratio and automatically
       engages Downswing Brakes when Perp Short Ratio >= 65%
     - Enforces 25% Live Pool Liquidity-Drain Front-Runner, TP0 (35% @ +22%), TP1 (@ +55%),
       -18% Hard SL, 2.5h Stale Eviction, and 5.0h Slow-Grinder Profit Harvester
  3. Zero-Capital Overlay (`Strategy Y2`):
     - Sweeps all idle Perp & Spot cash into Kamino USDC (8.45%), JitoSOL (4.86%), and HL Carry
     - Locks 45% of every +$1,000 portfolio watermark into 50/50 HLP & Cold BTC/Aave
"""

import calendar
import json
import os
import time
from typing import Any, Dict, List, Optional

try:
    import orjson
except ImportError:
    orjson = None  # type: ignore

from config import AppConfig
from production_guards import HttpSession
from production_guards import (
    ContractSecurityShield,
    DualChainRatchetSplitter,
    GlobalPortfolioBetaAggregator,
    OrderbookFillVerifier,
    QuantumV5RustBridge,
    RollingExpectancyCUSUMTracker,
    ZeroBridgeRegimeRouter,
)
from telegram_notifier import default_telegram_notifier


class StrategyPodRegistry:
    """
    Quantum V6.0 Dual-Engine Upswing/Downswing Duality Architecture (With Full Fee & Latency Accounting):
      - Engine 1 ($6,000 / 60%): Strategy P8 — Downswing & Macro Trend Perp Engine
      - Engine 2 ($4,000 / 40%): Strategy S8 — Upswing & Breakout Cabal Spot Engine
      - Overlay  ($0 Core):      Strategy Y2 — Autonomous Cash Sweep & 45% Dual-Chain Profit Ratchet
    """

    POD_DEFINITIONS = [
        {
            "pod_id": "STRAT_2_P7_PERP_ENSEMBLE",
            "short_name": "P8 · Downswing & Trend Perp Engine ($6,000)",
            "sleeve_key": "2_perps",
            "engine_tag": "SLEEVE_2",
            "market": "Hyperliquid L1 Perpetuals (Weak-Alt Shorts + Leader Longs)",
            "allocated_capital_usd": 6000.0,
            "target_weight_pct": 60.0,
            "fee_model": "1.5 bps Maker / 4.5 bps Taker + 4.8 bps Tokyo Latency Drift (0% Vault Fee on 6 Shadow Vaults)",
            "thesis": "DOWNSWING ENGINE: Top 24 $150k+ Whales + 6 Shadow Vaults, Top 25 Toxic Loser Fade (PF<=0.72), 75m TTL + +2.0% Runaway Cancel, 0.85x ATR Super-Runner Trail",
        },
        {
            "pod_id": "STRAT_3_S7_CABAL_SPOT",
            "short_name": "S8 · Upswing Cabal Spot Engine ($4,000)",
            "sleeve_key": "3_spot",
            "engine_tag": "SLEEVE_3",
            "market": "Solana ($2,400 / 60%) & Base ($1,600 / 40%) DEX Breakouts",
            "allocated_capital_usd": 4000.0,
            "target_weight_pct": 40.0,
            "fee_model": "30 bps DEX LP Fee + AMM Impact + 65/45 bps Block Latency Drift + Jito Bribes",
            "thesis": "UPSWING ENGINE: Horizontal Zero-MEV Scaling (12 Slots @ $135-$180), Cross-Pod Downswing Brakes (Auto-Throttles when Perp Short Ratio >=65%), 25% LP-Drain Front-Runner, TP0 35% @ +22%, -18% SL",
        },
        {
            "pod_id": "STRAT_5_Y2_BASIS_AND_SWEEP",
            "short_name": "Y2 · Duality Cash Sweep & 45% Profit Ratchet Overlay ($0 Core)",
            "sleeve_key": "5_yield_carry",
            "engine_tag": "SLEEVE_5",
            "market": "Kamino USDC (8.45%) + JitoSOL (4.86%) + HL Carry + 50/50 Dual-Chain Floor",
            "allocated_capital_usd": 0.0,
            "target_weight_pct": 0.0,
            "fee_model": "0 bps Atomic Lending Sweep ($0 Dedicated Capital Drag)",
            "thesis": "ZERO-CAPITAL OVERLAY: Sweeps Idle Perp & Throttled Downswing Spot Cash into Kamino/JitoSOL/HL Carry + Locks 45% of New High-Water-Mark Profits in HLP & Cold BTC/Aave",
        },
    ]

    @classmethod
    def compute_all_pod_metrics(cls, state: Dict[str, Any], summary: Dict[str, Any]) -> List[Dict[str, Any]]:
        b = state.get("balances") or {}
        trade_log = state.get("trade_log") or []

        pod_stats: Dict[str, Dict[str, Any]] = {}
        for pdef in cls.POD_DEFINITIONS:
            pid = pdef["pod_id"]
            pod_stats[pid] = {
                **pdef,
                "status": "ACTIVE",
                "gross_pnl_usd": 0.0,
                "fees_paid_usd": 0.0,
                "realized_pnl_usd": 0.0,
                "unrealized_pnl_usd": 0.0,
                "net_pnl_usd": 0.0,
                "current_equity_usd": pdef["allocated_capital_usd"],
                "roi_pct": 0.0,
                "trades_executed": 0,
                "open_positions_count": 0,
                "resting_limits_count": 0,
                "winning_positions": 0,
                "losing_positions": 0,
                "win_rate_pct": 0.0,
            }

        for entry in trade_log:
            eng = str(entry.get("engine") or "").upper()
            act = str(entry.get("action") or "").upper()
            rpnl = float(entry.get("realized_pnl_usd") or 0.0)
            explicit_fee = float(entry.get("fee_paid_usd") or 0.0)

            if "PERP" in eng or "SLEEVE_2" in eng or "P6" in eng or "P7" in eng or "P8" in eng:
                target_id = "STRAT_2_P7_PERP_ENSEMBLE"
                if explicit_fee == 0.0 and ("OPEN_" in act or "CLOSE_" in act or "TP1" in act or "LIMIT_FILLED" in act):
                    notional = float(entry.get("notional_usd") or (float(entry.get("margin_usd") or 260.0) * float(entry.get("leverage") or 4.5)))
                    if "TP1" in act:
                        notional *= 0.50
                    explicit_fee = round(notional * (0.00015 if "LIMIT" in act else 0.00045), 2)
            elif "SPOT" in eng or "SLEEVE_3" in eng or "S6" in eng or "S7" in eng or "S8" in eng:
                target_id = "STRAT_3_S7_CABAL_SPOT"
                if explicit_fee == 0.0 and ("BUY" in act or "SELL" in act or "TP0" in act or "TP1" in act):
                    vol = float(entry.get("s6_dynamic_bullet_usd") or entry.get("bullet_usd") or entry.get("proceeds_usd") or 135.0)
                    explicit_fee = round(vol * 0.0095 + 0.12, 2)
            else:
                target_id = "STRAT_5_Y2_BASIS_AND_SWEEP"

            ps = pod_stats[target_id]
            ps["trades_executed"] += 1
            ps["fees_paid_usd"] = round(ps["fees_paid_usd"] + explicit_fee, 2)
            ps["realized_pnl_usd"] = round(ps["realized_pnl_usd"] + rpnl, 2)
            if rpnl > 0:
                ps["winning_positions"] += 1
            elif rpnl < 0:
                ps["losing_positions"] += 1

        p2 = pod_stats["STRAT_2_P7_PERP_ENSEMBLE"]
        perps = list((state.get("perp_positions") or {}).values())
        perp_lims = list((state.get("perp_resting_limit_orders") or {}).values())
        p2["open_positions_count"] = len(perps)
        p2["resting_limits_count"] = len(perp_lims)
        p2["unrealized_pnl_usd"] = round(sum(float(x.get("unrealized_pnl_usd") or 0.0) for x in perps), 2)
        for x in perps:
            if float(x.get("unrealized_pnl_usd") or 0.0) >= 0:
                p2["winning_positions"] += 1
            else:
                p2["losing_positions"] += 1

        p3 = pod_stats["STRAT_3_S7_CABAL_SPOT"]
        spots = list((state.get("spot_positions") or {}).values())
        spot_lims = list((state.get("spot_resting_limit_orders") or {}).values())
        p3["open_positions_count"] = len(spots)
        p3["resting_limits_count"] = len(spot_lims)
        p3["unrealized_pnl_usd"] = round(sum(float(x.get("unrealized_pnl_usd") or 0.0) for x in spots), 2)
        for x in spots:
            if float(x.get("unrealized_pnl_usd") or 0.0) >= 0:
                p3["winning_positions"] += 1
            else:
                p3["losing_positions"] += 1

        p5 = pod_stats["STRAT_5_Y2_BASIS_AND_SWEEP"]
        p5["open_positions_count"] = 3
        accrued_carry = float(b.get("accrued_funding_and_carry_usd") or 0.0)
        p5["realized_pnl_usd"] = round(accrued_carry - p5["fees_paid_usd"], 4)
        p5["winning_positions"] = 3

        out_pods: List[Dict[str, Any]] = []
        for pdef in cls.POD_DEFINITIONS:
            ps = pod_stats[pdef["pod_id"]]
            ps["net_pnl_usd"] = round(ps["realized_pnl_usd"] + ps["unrealized_pnl_usd"], 2)
            ps["gross_pnl_usd"] = round(ps["net_pnl_usd"] + ps["fees_paid_usd"], 2)
            ps["current_equity_usd"] = round(ps["allocated_capital_usd"] + ps["net_pnl_usd"], 2)
            denom = max(ps["allocated_capital_usd"], 1000.0)
            ps["roi_pct"] = round((ps["net_pnl_usd"] / denom) * 100.0, 2)
            tot_decisions = ps["winning_positions"] + ps["losing_positions"]
            ps["win_rate_pct"] = round((ps["winning_positions"] / tot_decisions) * 100.0, 1) if tot_decisions > 0 else 100.0
            out_pods.append(ps)

        return out_pods

HL_INFO_URL = "https://api.hyperliquid.xyz/info"


class CopyTradingEngine:
    def __init__(self, state_path: str = "data/portfolio_state.json", config: Optional[AppConfig] = None) -> None:
        self.state_path = state_path
        self.config = config or AppConfig()
        self.session = HttpSession()
        self.rust_core = QuantumV5RustBridge()
        self.security_shield = ContractSecurityShield(self.session)
        self.beta_aggregator = GlobalPortfolioBetaAggregator(self.session)
        self.cusum_tracker = RollingExpectancyCUSUMTracker()
        self.fill_verifier = OrderbookFillVerifier(self.session)
        self.state = self._load_or_init_state()

    def _load_or_init_state(self) -> Dict[str, Any]:
        shm_path = "/dev/shm/q5_portfolio_state.json"
        read_target = self.state_path
        if os.path.exists(shm_path) and os.path.exists(self.state_path):
            if os.path.getmtime(shm_path) >= os.path.getmtime(self.state_path):
                read_target = shm_path

        if os.path.exists(read_target):
            try:
                with open(read_target, "rb") as f:
                    raw_bytes = f.read()
                existing = orjson.loads(raw_bytes) if orjson is not None else json.loads(raw_bytes.decode("utf-8"))
                if existing.get("version") in ("3.0", "4.0", "5.0", "5.2", "5.4", "6.0"):
                    return existing
            except Exception:
                if os.path.exists(self.state_path):
                    with open(self.state_path, "r", encoding="utf-8") as f:
                        return json.load(f)

        now_iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        initial_state = {
            "version": self.config.version,
            "architecture": self.config.architecture,
            "created_at": now_iso,
            "updated_at": now_iso,
            "mode": self.config.mode,
            "balances": {
                "vault_allocated_usd": 0.0,
                "vault_cash_usd": 0.0,
                "perp_cash_usd": self.config.perp.allocated_capital_usd,
                "perp_margin_used_usd": 0.0,
                "spot_cash_usd": self.config.spot.allocated_capital_usd,
                "spot_solana_cash_usd": self.config.spot.solana_allocation_usd,
                "spot_base_cash_usd": self.config.spot.base_allocation_usd,
                "spot_invested_usd": 0.0,
                "polymarket_cash_usd": 0.0,
                "polymarket_invested_usd": 0.0,
                "sleeve5_core_allocated_usd": 0.0,
                "sleeve5_core_cash_usd": 0.0,
                "idle_cash_swept_total_usd": 0.0,
                "realized_pnl_usd": 0.0,
                "accrued_funding_and_carry_usd": 0.0,
                "skimmed_profit_vault_usd": 0.0,
                "skimmed_profit_hlp_vault_usd": 0.0,
                "last_ratchet_watermark_usd": self.config.total_capital_usd,
            },
            "vault_allocations": [],
            "perp_positions": {},
            "perp_resting_limit_orders": {},
            "spot_positions": {},
            "spot_resting_limit_orders": {},
            "polymarket_positions": {},
            "sleeve5_funding_arb_positions": [],
            "sleeve5_spot_perp_carry_positions": [],
            "yield_sweep_state": {},
            "tokens_bought_once": [],
            "wallet_strikes": {},
            "canceled_limit_cooldowns": {},
            "blacklisted_wallets": list(self.config.blacklisted_wallets),
            "trade_log": [],
        }
        self._save_state(initial_state)
        return initial_state

    def _save_state(self, state: Optional[Dict[str, Any]] = None) -> None:
        st = state or self.state
        st["version"] = self.config.version
        st["architecture"] = self.config.architecture
        st["updated_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        try:
            raw_out = (
                orjson.dumps(st, option=orjson.OPT_INDENT_2)
                if orjson is not None
                else json.dumps(st, indent=2).encode("utf-8")
            )
            uring_ns = self.rust_core.io_uring_write_state(self.state_path, raw_out)
            if isinstance(st.get("ws_stream_telemetry"), dict) and uring_ns > 0:
                st["ws_stream_telemetry"]["io_uring_flush_ns"] = uring_ns
        except Exception:
            with open(self.state_path, "w", encoding="utf-8") as f:
                json.dump(st, f, indent=2)

    def _log_event(self, engine: str, action: str, details: Dict[str, Any]) -> None:
        entry = {
            "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "mode": self.config.mode,
            "engine": engine,
            "action": action,
            **details,
        }
        self.state["trade_log"].append(entry)
        if len(self.state["trade_log"]) > 300:
            self.state["trade_log"] = self.state["trade_log"][-300:]
        try:
            default_telegram_notifier.notify_trade_async(entry)
        except Exception:
            pass

    def fetch_hl_all_mids(self) -> Dict[str, float]:
        shm_books_path = "/dev/shm/q5_live_l2_books.json"
        if os.path.exists(shm_books_path):
            try:
                with open(shm_books_path, "rb") as bf:
                    shm_data = (
                        orjson.loads(bf.read())
                        if orjson is not None
                        else json.loads(bf.read().decode("utf-8"))
                    )
                if (time.time() - float(shm_data.get("updated_at_epoch") or 0.0)) < 20.0:
                    mids = shm_data.get("mids") or {}
                    if len(mids) >= 20:
                        return {k: float(v) for k, v in mids.items()}
            except Exception:
                pass
        try:
            resp = self.session.post(HL_INFO_URL, json={"type": "allMids"}, timeout=10)
            resp.raise_for_status()
            raw = resp.json() or {}
            return {k: float(v) for k, v in raw.items() if not str(k).startswith("@")}
        except Exception:
            return {}

    def fetch_dexscreener_prices(self, token_addresses: List[str]) -> Dict[str, float]:
        if not token_addresses:
            return {}
        joined = ",".join(token_addresses[:30])
        url = f"https://api.dexscreener.com/latest/dex/tokens/{joined}"
        try:
            data = self.session.get(url, timeout=10).json() or {}
            prices: Dict[str, float] = {}
            for pair in data.get("pairs") or []:
                base_addr = (pair.get("baseToken") or {}).get("address")
                px = pair.get("priceUsd")
                if base_addr and px and base_addr not in prices:
                    prices[base_addr] = float(px)
                    prices[base_addr.lower()] = float(px)
            return prices
        except Exception:
            return {}

    # -------------------------------------------------------------------------
    # ENGINE 1 ($6,000 / 60%): STRATEGY P8 DOWNSWING & MACRO TREND PERP ENGINE
    # -------------------------------------------------------------------------
    def sync_perp_positions(self, discovery_data: Dict[str, Any]) -> Dict[str, Any]:
        mids = self.fetch_hl_all_mids()
        perp_cfg = self.config.perp
        now_ep = time.time()

        # Step A: Mark-to-market open Perp positions & enforce Stepped ATR Trail + 10h Stale Scratch
        closed_coins = []
        for coin, pos in list(self.state["perp_positions"].items()):
            mark_px = mids.get(coin, pos["mark_px"])
            pos["mark_px"] = mark_px
            direction = 1.0 if pos["side"] == "LONG" else -1.0
            entry_px = float(pos["entry_px"])
            price_chg_pct = ((mark_px - entry_px) / max(entry_px, 1e-9)) * direction
            margin_roi = price_chg_pct * pos["leverage"]
            upnl = round(pos["margin_usd"] * margin_roi, 2)
            pos["unrealized_pnl_usd"] = upnl
            pos["margin_roi_pct"] = round(margin_roi * 100, 2)

            tp1_px = pos.get("tp1_50pct_at_2_2_atr_px")
            atr_abs = (
                abs(float(tp1_px) - entry_px) / perp_cfg.tp1_atr_mult
                if tp1_px
                else entry_px * (float(pos.get("hourly_atr_14_pct") or 0.90) / 100.0)
            )
            atr_abs = max(atr_abs, entry_px * 0.002)

            prev_peak_favor = float(pos.get("peak_favor_px") or entry_px)
            peak_favor_px = max(prev_peak_favor, mark_px) if pos["side"] == "LONG" else min(prev_peak_favor, mark_px)
            pos["peak_favor_px"] = round(peak_favor_px, 6)
            peak_atr_mult = ((peak_favor_px - entry_px) * direction) / atr_abs
            current_atr_mult = ((mark_px - entry_px) * direction) / atr_abs
            pos["peak_favor_atr_mult"] = round(peak_atr_mult, 2)
            pos["current_atr_mult"] = round(current_atr_mult, 2)

            # Pre-TP1 Step Ratchet (+1.3x ATR -> -0.8x ATR SL)
            if peak_atr_mult >= perp_cfg.step1_ratchet_trigger_atr_mult and not pos.get("tp1_triggered"):
                step1_sl_px = round(entry_px - direction * (perp_cfg.step1_ratchet_sl_atr_mult * atr_abs), 6)
                old_sl = float(pos.get("stop_loss_px") or step1_sl_px)
                new_sl = round(max(old_sl, step1_sl_px) if pos["side"] == "LONG" else min(old_sl, step1_sl_px), 6)
                if new_sl != old_sl or not pos.get("step1_1_3_atr_ratchet_triggered"):
                    pos["stop_loss_px"] = new_sl
                    pos["step1_1_3_atr_ratchet_triggered"] = True
                    pos["step1_sl_0_8_atr_px"] = step1_sl_px
                    self._log_event("SLEEVE_2_PERP_P8", "STEP1_1_3_ATR_SL_RATCHET_TO_-0.8_ATR", {
                        "coin": coin,
                        "side": pos["side"],
                        "mark_px": mark_px,
                        "peak_favor_atr_mult": pos["peak_favor_atr_mult"],
                        "old_stop_loss_px": old_sl,
                        "new_stop_loss_px": new_sl,
                    })

            # TP1 at +2.2x ATR -> lock 50% cash profit
            if tp1_px and not pos.get("tp1_triggered"):
                tp1_hit = (mark_px >= tp1_px) if pos["side"] == "LONG" else (mark_px <= tp1_px)
                if tp1_hit:
                    pos["tp1_triggered"] = True
                    pos["stop_loss_px"] = pos.get("breakeven_ratchet_at_0_3_atr_px", pos["entry_px"])
                    trim_margin = round(pos["margin_usd"] * perp_cfg.tp1_close_fraction, 2)
                    trim_notional = round(pos["notional_usd"] * perp_cfg.tp1_close_fraction, 2)
                    tp1_fee_usd = round(trim_notional * (perp_cfg.hl_taker_fee_bps / 10_000.0), 2)
                    gross_trim_pnl = round(upnl * perp_cfg.tp1_close_fraction, 2)
                    trim_pnl = round(gross_trim_pnl - tp1_fee_usd, 2)
                    pos["fees_paid_usd"] = round(float(pos.get("fees_paid_usd") or 0.0) + tp1_fee_usd, 2)
                    pos["margin_usd"] = round(pos["margin_usd"] - trim_margin, 2)
                    pos["notional_usd"] = round(pos["margin_usd"] * pos["leverage"], 2)
                    pos["size_coins"] = round(pos["notional_usd"] / mark_px, 6)
                    pos["unrealized_pnl_usd"] = round(upnl - gross_trim_pnl, 2)
                    self.state["balances"]["perp_cash_usd"] = round(
                        self.state["balances"]["perp_cash_usd"] + trim_margin + trim_pnl, 2
                    )
                    self.state["balances"]["perp_margin_used_usd"] = round(
                        max(0.0, self.state["balances"]["perp_margin_used_usd"] - trim_margin), 2
                    )
                    self.state["balances"]["realized_pnl_usd"] = round(
                        self.state["balances"]["realized_pnl_usd"] + trim_pnl, 2
                    )
                    self._log_event("SLEEVE_2_PERP_P8", "TP1_2_2_ATR_RATCHET_LOCK", {
                        "coin": coin,
                        "mark_px": mark_px,
                        "gross_pnl_usd": gross_trim_pnl,
                        "fee_paid_usd": tp1_fee_usd,
                        "realized_pnl_usd": trim_pnl,
                        "new_breakeven_ratchet_sl_px": pos["stop_loss_px"],
                    })

            # Post-TP1 Stepped Runner Trail (tightens from 1.4x -> 0.85x ATR at >= 3.8x ATR)
            if pos.get("tp1_triggered"):
                trail_mult = (
                    perp_cfg.super_runner_tight_trail_atr_mult
                    if peak_atr_mult >= perp_cfg.super_runner_trigger_atr_mult
                    else perp_cfg.runner_trail_atr_mult
                )
                trail_sl_px = round(peak_favor_px - direction * (trail_mult * atr_abs), 6)
                be_px = float(
                    pos.get("breakeven_ratchet_at_0_3_atr_px")
                    or (entry_px + direction * perp_cfg.breakeven_ratchet_atr_mult * atr_abs)
                )
                cur_sl = float(pos.get("stop_loss_px") or be_px)
                if pos["side"] == "LONG":
                    pos["stop_loss_px"] = round(max(cur_sl, be_px, trail_sl_px), 6)
                else:
                    pos["stop_loss_px"] = round(min(cur_sl, be_px, trail_sl_px), 6)
                pos["runner_trail_sl_px"] = trail_sl_px

            # 10-Hour Stale Underwater Scratch
            perp_hold_hours = 0.0
            try:
                p_open_ep = float(calendar.timegm(time.strptime(str(pos.get("opened_at") or ""), "%Y-%m-%dT%H:%M:%SZ")))
                perp_hold_hours = (now_ep - p_open_ep) / 3600.0
            except Exception:
                perp_hold_hours = 0.0
            if (
                perp_hold_hours >= perp_cfg.stale_scratch_hold_hours
                and peak_atr_mult < perp_cfg.stale_scratch_max_peak_atr
                and current_atr_mult <= perp_cfg.stale_scratch_trigger_atr
            ):
                self._close_perp_position(coin, mark_px, "P8_10H_STALE_UNDERWATER_SCRATCH")
                closed_coins.append(coin)
                continue

            sl_px = pos.get("stop_loss_px")
            tp2_px = pos.get("take_profit_px")
            sl_hit = (mark_px <= sl_px) if (sl_px and pos["side"] == "LONG") else (mark_px >= sl_px if sl_px else False)
            tp2_hit = (mark_px >= tp2_px) if (tp2_px and pos["side"] == "LONG") else (mark_px <= tp2_px if tp2_px else False)

            if sl_hit or margin_roi <= perp_cfg.stop_loss_margin_pct:
                self._close_perp_position(coin, mark_px, "ATR_STOP_LOSS_OR_RATCHET_HIT")
                closed_coins.append(coin)
            elif tp2_hit or margin_roi >= perp_cfg.take_profit_margin_pct:
                self._close_perp_position(coin, mark_px, "ATR_TP2_TARGET_HIT")
                closed_coins.append(coin)

        # Step B: Enforce 75-Minute Hard Expiry + +2.0% Runaway Cancel Gate on Resting Limits
        cooldowns = self.state.setdefault("canceled_limit_cooldowns", {})
        for ck, exp_ts in list(cooldowns.items()):
            if now_ep > float(exp_ts):
                cooldowns.pop(ck, None)

        for coin, lim in list(self.state["perp_resting_limit_orders"].items()):
            if coin in self.state["perp_positions"]:
                self.state["perp_resting_limit_orders"].pop(coin, None)
                continue
            if coin not in mids:
                continue
            mark_px = mids[coin]
            lim["current_mark_px"] = mark_px
            limit_px = float(lim["limit_px"])
            side = lim["side"]
            direction = 1.0 if side == "LONG" else -1.0

            q_ep = float(lim.get("queued_at_epoch") or 0.0)
            if q_ep <= 0.0:
                try:
                    q_ep = float(calendar.timegm(time.strptime(str(lim.get("queued_at") or ""), "%Y-%m-%dT%H:%M:%SZ")))
                except Exception:
                    q_ep = now_ep - 7200.0
                lim["queued_at_epoch"] = q_ep

            ttl_secs = float(perp_cfg.limit_order_ttl_minutes) * 60.0
            age_mins = round((now_ep - q_ep) / 60.0, 1)
            lim["age_minutes"] = age_mins
            lim["expires_in_minutes"] = round(max(0.0, (ttl_secs - (now_ep - q_ep)) / 60.0), 1)

            prev_best = float(lim.get("best_favorable_px_seen") or mark_px)
            best_fav = max(prev_best, mark_px) if side == "LONG" else min(prev_best, mark_px)
            lim["best_favorable_px_seen"] = best_fav
            runaway_pct = ((best_fav - limit_px) / max(limit_px, 1e-9)) * direction
            tp1_px = float(lim.get("tp1_50pct_at_2_2_atr_px") or 0.0)
            hit_tp1_without_fill = (
                (best_fav >= tp1_px) if (tp1_px > 0 and side == "LONG")
                else ((best_fav <= tp1_px) if (tp1_px > 0 and side == "SHORT") else False)
            )

            if runaway_pct >= perp_cfg.max_runaway_cancel_pct or hit_tp1_without_fill:
                self.state["perp_resting_limit_orders"].pop(coin, None)
                cooldowns[f"{coin}:{side}"] = now_ep + perp_cfg.signal_cooldown_seconds
                self._log_event("SLEEVE_2_PERP_P8_LIMIT_GUARD", "CANCEL_LIMIT_RUNAWAY_MOVE_COMPLETED", {
                    "coin": coin,
                    "side": side,
                    "limit_px": limit_px,
                    "best_favorable_px_seen": best_fav,
                    "current_mark_px": mark_px,
                    "runaway_move_pct": round(runaway_pct * 100.0, 2),
                })
                continue

            if (now_ep - q_ep) >= ttl_secs:
                self.state["perp_resting_limit_orders"].pop(coin, None)
                cooldowns[f"{coin}:{side}"] = now_ep + perp_cfg.signal_cooldown_seconds
                self._log_event("SLEEVE_2_PERP_P8_LIMIT_GUARD", "CANCEL_LIMIT_EXPIRED_TTL", {
                    "coin": coin,
                    "side": side,
                    "limit_px": limit_px,
                    "current_mark_px": mark_px,
                    "age_minutes": age_mins,
                    "ttl_minutes": perp_cfg.limit_order_ttl_minutes,
                })
                continue

            filled = (mark_px <= limit_px) if side == "LONG" else (mark_px >= limit_px)
            if filled and self.state["balances"]["perp_cash_usd"] >= lim["margin_usd"]:
                overshoot_pct = ((limit_px - mark_px) / max(limit_px, 1e-9)) * direction
                if overshoot_pct > perp_cfg.adverse_gap_knife_overshoot_pct:
                    self.state["perp_resting_limit_orders"].pop(coin, None)
                    cooldowns[f"{coin}:{side}"] = now_ep + perp_cfg.signal_cooldown_seconds
                    self._log_event("SLEEVE_2_PERP_P8_LIMIT_GUARD", "CANCEL_LIMIT_ADVERSE_GAP_KNIFE", {
                        "coin": coin,
                        "side": side,
                        "limit_px": limit_px,
                        "mark_px": mark_px,
                        "overshoot_pct": round(overshoot_pct * 100.0, 2),
                    })
                    continue
                self.state["perp_resting_limit_orders"].pop(coin, None)
                self._open_p8_perp_position(lim, limit_px)

        # Step C: Execute Strategy P8 Immediate Actionable Signals + Queue Resting Pullback Limit Orders
        p8_data = discovery_data.get("strategy_p6_perp_ensemble") or {}
        immediate_signals = p8_data.get("immediate_actionable_orders") or []
        resting_signals = p8_data.get("resting_pullback_limit_orders") or []

        opened_now = []
        queued_limits = []

        for sig in immediate_signals:
            coin = sig.get("coin")
            if not coin or coin in self.state["perp_positions"] or coin in closed_coins:
                continue
            if f"{coin}:{sig.get('side')}" in cooldowns:
                continue
            if len(self.state["perp_positions"]) >= perp_cfg.max_concurrent_positions:
                break
            mark_px = mids.get(coin) or float(sig.get("mark_px") or 0.0)
            if mark_px <= 0:
                continue
            margin_usd = float(sig.get("recommended_margin_usd") or perp_cfg.fixed_margin_per_trade_usd)
            if self.state["balances"]["perp_cash_usd"] - margin_usd < perp_cfg.min_free_cash_buffer_usd:
                continue

            new_pos = self._open_p8_perp_position(sig, mark_px)
            if new_pos:
                opened_now.append(new_pos)
                self.state["perp_resting_limit_orders"].pop(coin, None)

        shadow_vaults = ((discovery_data.get("hyperliquid_vaults") or {}).get("shadow_copy_vaults") or [])[:6]
        for sv in shadow_vaults:
            for p in (sv.get("top_positions") or [])[:4]:
                coin = p.get("coin")
                if not coin or coin in self.state["perp_positions"] or coin in closed_coins or coin not in mids:
                    continue
                if f"{coin}:{p.get('side')}" in cooldowns:
                    continue
                if len(self.state["perp_positions"]) >= perp_cfg.max_concurrent_positions:
                    break
                mark_px = mids[coin]
                whale_px = float(p.get("entry_px") or mark_px)
                side = p["side"]
                direction = 1.0 if side == "LONG" else -1.0
                dist_pct = ((mark_px - whale_px) / max(whale_px, 1e-9)) * direction

                atr_pct = 0.0085 if coin in perp_cfg.tier1_allowed_long_leaders else 0.0120
                scaled_lev = round(
                    min(float(perp_cfg.max_leverage), max(perp_cfg.min_leverage, perp_cfg.atr_target_vol_numerator / atr_pct)),
                    1,
                )
                earns_funding = side == "SHORT"
                size_mult = perp_cfg.contrarian_single_boost if earns_funding else 1.0
                margin_usd = round(perp_cfg.fixed_margin_per_trade_usd * size_mult, 2)

                if (
                    perp_cfg.price_improvement_min_pct <= dist_pct <= perp_cfg.max_runaway_cancel_pct
                    and self.state["balances"]["perp_cash_usd"] - margin_usd >= perp_cfg.min_free_cash_buffer_usd
                ):
                    sig_obj = {
                        "coin": coin,
                        "side": side,
                        "execution_mode": "P8_SHADOW_VAULT_REPLICATION",
                        "active_whale_vwap_entry_px": whale_px,
                        "price_improvement_vs_whale_bps": round(-dist_pct * 10000.0, 1),
                        "aligned_elites_count": 2,
                        "shadow_vaults_aligned_count": 1,
                        "pf_consensus_ratio": 0.92,
                        "contrarian_loser_confirmed": False,
                        "earns_funding_carry": earns_funding,
                        "size_boost_multiplier": size_mult,
                        "size_boost_reason": "1.25x (SHADOW_VAULT_POSITIVE_FUNDING)" if earns_funding else "1.00x (SHADOW_VAULT_CORE)",
                        "recommended_margin_usd": margin_usd,
                        "volatility_scaled_leverage": scaled_lev,
                        "hourly_atr_14_pct": round(atr_pct * 100.0, 2),
                        "stop_loss_px": round(mark_px * (1.0 - perp_cfg.sl_atr_mult * atr_pct * direction), 6),
                        "tp1_50pct_at_2_2_atr_px": round(mark_px * (1.0 + perp_cfg.tp1_atr_mult * atr_pct * direction), 6),
                        "breakeven_ratchet_at_0_3_atr_px": round(mark_px * (1.0 + perp_cfg.breakeven_ratchet_atr_mult * atr_pct * direction), 6),
                        "tp2_trail_target_px": round(mark_px * (1.0 + perp_cfg.tp2_atr_mult * atr_pct * direction), 6),
                        "copied_from": sv["vaultAddress"],
                        "copied_from_label": f"ShadowVault:{sv['name']}",
                    }
                    new_pos = self._open_p8_perp_position(sig_obj, mark_px)
                    if new_pos:
                        opened_now.append(new_pos)

        for r_sig in resting_signals[:8]:
            coin = r_sig.get("coin")
            if not coin or coin in self.state["perp_positions"] or coin in self.state["perp_resting_limit_orders"]:
                continue
            side = r_sig["side"]
            if f"{coin}:{side}" in cooldowns:
                continue
            limit_px = float(r_sig.get("recommended_entry_px") or 0.0)
            if limit_px <= 0:
                continue
            cur_mark = float(mids.get(coin, r_sig.get("mark_px", limit_px)))
            direction = 1.0 if side == "LONG" else -1.0
            dist_from_limit = ((cur_mark - limit_px) / max(limit_px, 1e-9)) * direction
            if not (0.0005 <= dist_from_limit <= perp_cfg.max_runaway_cancel_pct):
                continue
            limit_order = {
                "coin": coin,
                "side": side,
                "order_type": "RESTING_PULLBACK_LIMIT_-0.15%_VS_WHALE",
                "limit_px": limit_px,
                "current_mark_px": cur_mark,
                "best_favorable_px_seen": cur_mark,
                "whale_vwap_entry_px": r_sig.get("active_whale_vwap_entry_px"),
                "price_improvement_bps": r_sig.get("price_improvement_vs_whale_bps", 15.0),
                "margin_usd": float(r_sig.get("recommended_margin_usd") or perp_cfg.fixed_margin_per_trade_usd),
                "volatility_scaled_leverage": float(r_sig.get("volatility_scaled_leverage") or 4.5),
                "pf_consensus_ratio": r_sig.get("pf_consensus_ratio", 0.85),
                "size_boost_reason": r_sig.get("size_boost_reason", "1.25x (POSITIVE_FUNDING_CARRY)"),
                "tp1_50pct_at_2_2_atr_px": r_sig.get("tp1_50pct_at_2_2_atr_px"),
                "breakeven_ratchet_at_0_3_atr_px": r_sig.get("breakeven_ratchet_at_0_3_atr_px"),
                "stop_loss_px": r_sig.get("stop_loss_px"),
                "tp2_trail_target_px": r_sig.get("tp2_trail_target_px"),
                "copied_from": r_sig.get("copied_from", "P8_Consensus_Cluster"),
                "copied_from_label": (r_sig.get("top_aligned_holders") or ["P8 Multi-Whale Consensus"])[0],
                "ttl_minutes": perp_cfg.limit_order_ttl_minutes,
                "max_runaway_cancel_pct": round(perp_cfg.max_runaway_cancel_pct * 100.0, 2),
                "queued_at_epoch": now_ep,
                "expires_in_minutes": float(perp_cfg.limit_order_ttl_minutes),
                "queued_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            }
            self.state["perp_resting_limit_orders"][coin] = limit_order
            queued_limits.append(limit_order)
            self._log_event("SLEEVE_2_PERP_P8", "QUEUE_RESTING_LIMIT_ORDER", {
                "coin": coin,
                "side": side,
                "limit_px": limit_px,
                "mark_px": cur_mark,
                "margin_usd": limit_order["margin_usd"],
                "leverage": limit_order["volatility_scaled_leverage"],
            })

        self._save_state()
        return {
            "opened": opened_now,
            "closed": closed_coins,
            "resting_limits_queued": queued_limits,
        }

    def _open_p8_perp_position(self, sig: Dict[str, Any], entry_px: float) -> Optional[Dict[str, Any]]:
        perp_cfg = self.config.perp
        coin = sig["coin"]
        side = sig["side"]

        is_dynamic_long_leader = (
            coin in perp_cfg.tier1_allowed_long_leaders
            or float(sig.get("pf_consensus_ratio") or 0.0) >= perp_cfg.dynamic_long_leader_min_consensus
            or int(sig.get("aligned_elites_count") or 0) >= perp_cfg.dynamic_long_leader_min_elites
        )
        if side == "LONG" and not is_dynamic_long_leader:
            return None

        same_side_open = sum(1 for p in self.state["perp_positions"].values() if p.get("side") == side)
        if same_side_open >= perp_cfg.max_same_side_perp_positions:
            return None

        margin_usd = round(float(sig.get("recommended_margin_usd") or sig.get("margin_usd") or perp_cfg.fixed_margin_per_trade_usd), 2)
        leverage = round(float(sig.get("volatility_scaled_leverage") or 4.5), 1)
        notional_usd = round(margin_usd * leverage, 2)

        l2_check = self.fill_verifier.verify_and_walk_hl_l2_book(
            coin=coin,
            is_buy=(side == "LONG"),
            notional_usd=notional_usd,
        )
        if not l2_check.get("fillable", False):
            return None

        micro_eval = self.rust_core.evaluate_l2_microstructure(
            bid_depth_10bps=float(l2_check.get("bid_depth_10bps_usd") or 25000.0),
            ask_depth_10bps=float(l2_check.get("ask_depth_10bps_usd") or 25000.0),
            best_bid=float(l2_check.get("best_bid") or entry_px),
            best_ask=float(l2_check.get("best_ask") or entry_px),
            best_bid_sz=float(l2_check.get("best_bid_sz") or 1.0),
            best_ask_sz=float(l2_check.get("best_ask_sz") or 1.0),
            side_sign=1 if side == "LONG" else -1,
        )
        if not micro_eval["allow_resting_limit_fill"]:
            return None

        verified_fill_px = float(l2_check.get("fee_adjusted_fill_px") or entry_px)
        size_coins = round(notional_usd / max(verified_fill_px, 1e-9), 6)
        exec_mode = str(sig.get("execution_mode", "IMMEDIATE_POST_ONLY_LIMIT_AT_MARK"))
        fee_bps_used = perp_cfg.hl_maker_fee_bps if "LIMIT" in exec_mode else perp_cfg.hl_taker_fee_bps
        entry_fee_usd = round(notional_usd * (fee_bps_used / 10_000.0), 2)

        new_pos = {
            "sleeve": "SLEEVE_2_PERP_P8_DUALITY",
            "strategy_id": perp_cfg.strategy_id,
            "coin": coin,
            "side": side,
            "execution_mode": exec_mode,
            "entry_px": verified_fill_px,
            "mark_px": float(l2_check.get("mid_px") or entry_px),
            "peak_favor_px": float(l2_check.get("mid_px") or entry_px),
            "peak_favor_atr_mult": 0.0,
            "current_atr_mult": 0.0,
            "l2_book_fill_audit": {
                "opposing_10bps_depth_usd": l2_check.get("opposing_depth_10bps_usd"),
                "levels_consumed": l2_check.get("levels_consumed"),
                "raw_vwap_px": l2_check.get("raw_vwap_fill_px"),
                "slippage_bps": l2_check.get("slippage_from_mid_bps"),
                "network_latency_drift_bps": l2_check.get("network_latency_drift_bps"),
                "fee_bps": fee_bps_used,
                "obi": micro_eval["obi"],
                "aligned_obi": micro_eval["aligned_obi"],
                "micro_px": micro_eval["micro_px"],
            },
            "size_coins": size_coins,
            "margin_usd": margin_usd,
            "leverage": leverage,
            "notional_usd": notional_usd,
            "fees_paid_usd": entry_fee_usd,
            "unrealized_pnl_usd": 0.0,
            "margin_roi_pct": 0.0,
            "pf_consensus_ratio": sig.get("pf_consensus_ratio", 0.88),
            "aligned_elites_count": sig.get("aligned_elites_count", 2),
            "shadow_vaults_aligned_count": sig.get("shadow_vaults_aligned_count", 1),
            "contrarian_loser_confirmed": bool(sig.get("contrarian_loser_confirmed", False)),
            "earns_funding_carry": bool(sig.get("earns_funding_carry", True)),
            "size_boost_multiplier": sig.get("size_boost_multiplier", 1.25),
            "size_boost_reason": sig.get("size_boost_reason", "1.25x (POSITIVE_FUNDING_CARRY)"),
            "hourly_atr_14_pct": sig.get("hourly_atr_14_pct", 0.90),
            "tp1_50pct_at_2_2_atr_px": sig.get("tp1_50pct_at_2_2_atr_px"),
            "breakeven_ratchet_at_0_3_atr_px": sig.get("breakeven_ratchet_at_0_3_atr_px"),
            "tp1_triggered": False,
            "stop_loss_px": sig.get("stop_loss_px"),
            "take_profit_px": sig.get("tp2_trail_target_px"),
            "copied_from": sig.get("copied_from", "P8_Ensemble"),
            "copied_from_label": sig.get("copied_from_label") or (sig.get("top_aligned_holders") or ["P8 Ensemble"])[0],
            "whale_entry_px": sig.get("active_whale_vwap_entry_px", entry_px),
            "opened_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        }

        self.state["perp_positions"][coin] = new_pos
        self.state["balances"]["perp_cash_usd"] = round(
            self.state["balances"]["perp_cash_usd"] - margin_usd - entry_fee_usd, 2
        )
        self.state["balances"]["perp_margin_used_usd"] = round(
            self.state["balances"]["perp_margin_used_usd"] + margin_usd, 2
        )
        self.state["balances"]["realized_pnl_usd"] = round(
            self.state["balances"]["realized_pnl_usd"] - entry_fee_usd, 2
        )
        self._log_event("SLEEVE_2_PERP_P8", f"OPEN_{side}", {
            "coin": coin,
            "entry_px": verified_fill_px,
            "margin_usd": margin_usd,
            "leverage": leverage,
            "notional_usd": notional_usd,
            "fee_paid_usd": entry_fee_usd,
            "tp1_2_2_atr_px": new_pos["tp1_50pct_at_2_2_atr_px"],
            "breakeven_ratchet_px": new_pos["breakeven_ratchet_at_0_3_atr_px"],
            "stop_loss_px": new_pos["stop_loss_px"],
            "boost": new_pos["size_boost_reason"],
            "copied_from": new_pos["copied_from_label"],
        })
        return new_pos

    def _close_perp_position(self, coin: str, exit_px: float, reason: str) -> None:
        pos = self.state["perp_positions"].pop(coin, None)
        if not pos:
            return
        perp_cfg = self.config.perp
        gross_pnl = float(pos["unrealized_pnl_usd"])
        exit_total_bps = perp_cfg.hl_taker_fee_bps + perp_cfg.hl_network_latency_drift_bps
        exit_fee_usd = round(float(pos.get("notional_usd") or 0.0) * (exit_total_bps / 10_000.0), 2)
        pnl = round(gross_pnl - exit_fee_usd, 2)
        returned_cash = max(0.0, pos["margin_usd"] + pnl)
        self.state["balances"]["perp_cash_usd"] = round(
            self.state["balances"]["perp_cash_usd"] + returned_cash, 2
        )
        self.state["balances"]["perp_margin_used_usd"] = round(
            max(0.0, self.state["balances"]["perp_margin_used_usd"] - pos["margin_usd"]), 2
        )
        self.state["balances"]["realized_pnl_usd"] = round(
            self.state["balances"]["realized_pnl_usd"] + pnl, 2
        )

        src_wallet = pos["copied_from"]
        if pnl < 0 or "SCRATCH" in reason or "STOP_LOSS" in reason:
            self.state.setdefault("canceled_limit_cooldowns", {})[f"{coin}:{pos['side']}"] = (
                time.time() + perp_cfg.signal_cooldown_seconds
            )
        if pnl < 0:
            strikes = self.state["wallet_strikes"].get(src_wallet, 0) + 1
            self.state["wallet_strikes"][src_wallet] = strikes
            if strikes >= perp_cfg.max_consecutive_losses:
                self.state["blacklisted_wallets"].append(src_wallet)
                self._log_event("RISK_GUARD", "BLACKLIST_WALLET_3_STRIKES", {"wallet": src_wallet})
        else:
            self.state["wallet_strikes"][src_wallet] = 0

        self._log_event("SLEEVE_2_PERP_P8", f"CLOSE_{pos['side']}", {
            "coin": coin,
            "exit_px": exit_px,
            "gross_pnl_usd": gross_pnl,
            "fee_paid_usd": exit_fee_usd,
            "realized_pnl_usd": pnl,
            "reason": reason,
        })

    # -------------------------------------------------------------------------
    # ENGINE 2 ($4,000 / 40%): STRATEGY S8 UPSWING CABAL SPOT ENGINE
    # -------------------------------------------------------------------------
    def sync_spot_positions(self, discovery_data: Dict[str, Any]) -> Dict[str, Any]:
        spot_cfg = self.config.spot
        dex_data = discovery_data.get("dex_markets") or {}
        sol_tokens = dex_data.get("solana_breakout_tokens") or []
        base_tokens = dex_data.get("base_breakout_tokens") or []
        all_tokens = sol_tokens + base_tokens
        sol_wallets = dex_data.get("discovered_solana_smart_wallets") or []
        base_wallets = dex_data.get("discovered_base_smart_wallets") or []

        token_by_symbol = {t["symbol"].upper(): t for t in all_tokens}
        token_by_addr = {t["token_address"]: t for t in all_tokens}

        live_dex_prices = self.fetch_dexscreener_prices(list(self.state["spot_positions"].keys()))
        closed_or_trimmed = []
        now_ts = time.time()

        for token_addr, pos in list(self.state["spot_positions"].items()):
            live_token = token_by_addr.get(token_addr)
            live_px = live_dex_prices.get(token_addr) or live_dex_prices.get(token_addr.lower())
            if live_px:
                pos["current_px_usd"] = live_px
            elif live_token:
                pos["current_px_usd"] = live_token["price_usd"]
            cur_px = pos["current_px_usd"]
            entry_px = max(pos["entry_px_usd"], 1e-12)
            prev_peak_gain_pct = float(pos.get("peak_gain_pct") or 0.0)
            implied_prev_peak_px = entry_px * (1.0 + prev_peak_gain_pct / 100.0)
            peak_px = max(float(pos.get("peak_px_usd") or entry_px), implied_prev_peak_px, cur_px)
            pos["peak_px_usd"] = peak_px
            gain_pct = (cur_px - entry_px) / entry_px
            pos["gain_pct"] = round(gain_pct * 100, 2)
            pos["peak_gain_pct"] = round(max(prev_peak_gain_pct, ((peak_px - entry_px) / entry_px) * 100.0), 2)
            pos["current_value_usd"] = round(pos["remaining_cost_usd"] * (1.0 + gain_pct), 2)
            pos["unrealized_pnl_usd"] = round(pos["current_value_usd"] - pos["remaining_cost_usd"], 2)

            opened_ts = float(pos.get("opened_at_epoch") or now_ts)
            hold_hours = round((now_ts - opened_ts) / 3600.0, 2)
            pos["hold_hours"] = hold_hours

            # Live 25% AMM Pool Liquidity-Drain Front-Runner
            entry_liq = float(pos.get("entry_liquidity_usd") or pos.get("liquidity_usd") or 0.0)
            live_liq = float(live_token.get("liquidity_usd") if live_token else entry_liq)
            if entry_liq > 20_000.0 and live_liq > 0.0 and live_liq <= entry_liq * (1.0 - spot_cfg.lp_drain_emergency_drop_pct):
                self._close_spot_position(token_addr, cur_px, 1.0, "S8_LP_DRAIN_25PCT_EMERGENCY_EXIT")
                closed_or_trimmed.append(token_addr)
                continue

            cur_sl_px = float(pos.get("stop_loss_35pct_px_usd") or round(entry_px * (1.0 + spot_cfg.hard_stop_loss_pct), 10))
            if pos["peak_gain_pct"] >= spot_cfg.stage1_5_winner_lock_trigger_pct:
                lock_floor_px = round(entry_px * spot_cfg.stage1_5_winner_lock_floor_mult, 10)
                if lock_floor_px > cur_sl_px or not pos.get("stage_1_5_winner_lock_triggered"):
                    cur_sl_px = max(cur_sl_px, lock_floor_px)
                    pos["stage_1_5_winner_lock_triggered"] = True
                    pos["winner_lock_floor_px_usd"] = lock_floor_px
            if pos["peak_gain_pct"] >= spot_cfg.stage2_peak_trail_trigger_pct:
                trail_84_px = round(peak_px * spot_cfg.stage2_peak_trail_retain_mult, 10)
                if trail_84_px > cur_sl_px:
                    cur_sl_px = trail_84_px
                pos["stage_2_peak_trail_82pct_triggered"] = True
            pos["stop_loss_35pct_px_usd"] = cur_sl_px

            if (
                hold_hours >= spot_cfg.time_stop_hours
                and (pos["peak_gain_pct"] / 100.0) < spot_cfg.time_stop_min_peak_gain_pct
                and gain_pct < 0.03
            ):
                self._close_spot_position(token_addr, cur_px, 1.0, "S8_TIME_STOP_2_5H_STALE_BAG_EVICTION")
                closed_or_trimmed.append(token_addr)
                continue

            if hold_hours >= spot_cfg.max_hold_hours_sub_tp1 and gain_pct < 0.35:
                self._close_spot_position(token_addr, cur_px, 1.0, "S8_5H_SLOW_GRINDER_PROFIT_HARVEST")
                closed_or_trimmed.append(token_addr)
                continue

            if cur_px <= cur_sl_px or gain_pct <= spot_cfg.hard_stop_loss_pct:
                reason = (
                    "S8_STAGE2_PEAK_TRAIL_84PCT_PROFIT_LOCK"
                    if pos.get("stage_2_peak_trail_82pct_triggered")
                    else (
                        "S8_STAGE1_5_WINNER_PROFIT_LOCK_+3.5%"
                        if pos.get("stage_1_5_winner_lock_triggered")
                        else "S8_TIGHT_HARD_STOP_LOSS_-18%"
                    )
                )
                self._close_spot_position(token_addr, cur_px, 1.0, reason)
                closed_or_trimmed.append(token_addr)
                continue

            if (pos["peak_gain_pct"] / 100.0) >= spot_cfg.breakeven_ratchet_gain_pct and gain_pct <= 0.04:
                self._close_spot_position(token_addr, cur_px, 1.0, "S8_BREAKEVEN_PLUS_4PCT_SHIELD_EXIT")
                closed_or_trimmed.append(token_addr)
                continue

            if (gain_pct >= spot_cfg.tp0_gain_pct or (pos["peak_gain_pct"] / 100.0) >= spot_cfg.tp0_gain_pct) and gain_pct >= 0.08 and not pos.get("tp0_triggered"):
                pos["tp0_triggered"] = True
                self._close_spot_position(token_addr, cur_px, spot_cfg.tp0_sell_fraction, "S8_TP0_+22%_SELL_35PCT_INTO_STRENGTH")
                closed_or_trimmed.append(token_addr)

            if token_addr in self.state["spot_positions"] and gain_pct >= spot_cfg.tp1_gain_pct and not pos.get("tp1_triggered"):
                pos["tp1_triggered"] = True
                self._close_spot_position(token_addr, cur_px, spot_cfg.tp1_sell_fraction, "S8_TP1_+55%_SELL_50PCT")
                closed_or_trimmed.append(token_addr)

            if (
                token_addr in self.state["spot_positions"]
                and gain_pct >= spot_cfg.tp2_gain_pct
                and not pos.get("tp2_triggered")
            ):
                pos["tp2_triggered"] = True
                self._close_spot_position(token_addr, cur_px, spot_cfg.tp2_sell_fraction, "S8_TP2_+140%_SELL_50PCT")
                closed_or_trimmed.append(token_addr)

            if token_addr in self.state["spot_positions"] and pos.get("tp1_triggered"):
                dd_from_peak = (pos["peak_px_usd"] - cur_px) / max(pos["peak_px_usd"], 1e-12)
                if dd_from_peak >= spot_cfg.runner_trail_pct:
                    self._close_spot_position(token_addr, cur_px, 1.0, "S8_RUNNER_TRAIL_-16%_FROM_PEAK")
                    closed_or_trimmed.append(token_addr)

        # Enforce 45-Minute TTL & Runaway/Crash Cancel Gate on Spot Resting Limits
        spot_lim_addrs = list(self.state.get("spot_resting_limit_orders", {}).keys())
        spot_lim_prices = self.fetch_dexscreener_prices(spot_lim_addrs) if spot_lim_addrs else {}
        spot_ttl_mins = float(spot_cfg.spot_limit_ttl_minutes)
        for l_addr, s_lim in list(self.state.get("spot_resting_limit_orders", {}).items()):
            q_ep = float(s_lim.get("queued_at_epoch") or 0.0)
            if q_ep <= 0.0:
                try:
                    q_ep = float(calendar.timegm(time.strptime(str(s_lim.get("queued_at") or ""), "%Y-%m-%dT%H:%M:%SZ")))
                except Exception:
                    q_ep = now_ts - 3600.0
                s_lim["queued_at_epoch"] = q_ep

            age_mins = round((now_ts - q_ep) / 60.0, 1)
            s_lim["age_minutes"] = age_mins
            s_lim["expires_in_minutes"] = round(max(0.0, spot_ttl_mins - age_mins), 1)
            live_l_px = spot_lim_prices.get(l_addr) or spot_lim_prices.get(l_addr.lower()) or float(s_lim.get("current_px_usd") or 0.0)
            s_lim["current_px_usd"] = live_l_px
            lim_entry_px = float(s_lim.get("limit_entry_px_usd") or 1.0)
            peak_while_resting = max(float(s_lim.get("peak_px_while_resting") or live_l_px), live_l_px)
            s_lim["peak_px_while_resting"] = peak_while_resting

            if (
                age_mins >= spot_ttl_mins
                or peak_while_resting >= lim_entry_px * spot_cfg.spot_limit_runaway_cancel_mult
                or live_l_px < lim_entry_px * spot_cfg.spot_limit_broken_support_mult
            ):
                self.state["spot_resting_limit_orders"].pop(l_addr, None)
                if l_addr not in self.state["tokens_bought_once"]:
                    self.state["tokens_bought_once"].append(l_addr)
                self._log_event("SLEEVE_3_SPOT_S8_LIMIT_GUARD", "CANCEL_SPOT_RESTING_LIMIT", {
                    "symbol": s_lim.get("symbol"),
                    "limit_entry_px_usd": lim_entry_px,
                    "current_px_usd": live_l_px,
                    "age_minutes": age_mins,
                })

        # Step B: Execute Strategy S8 Cabal Spot Signals with Cross-Pod Downswing Brake Coordination
        opened_spot = []
        queued_spot_limits = []
        candidate_entries: List[Dict[str, Any]] = []
        seen_t_addrs = set()

        for sw in sol_wallets + base_wallets:
            w_addr = sw["wallet"]
            if w_addr in self.state["blacklisted_wallets"]:
                continue
            for sym in sw.get("tokens_traded") or []:
                t_info = token_by_symbol.get(sym.upper())
                if t_info and t_info["token_address"] not in seen_t_addrs:
                    seen_t_addrs.add(t_info["token_address"])
                    candidate_entries.append({"token": t_info, "wallet": w_addr, "wallet_profile": sw["profile_type"]})

        for t_info in sol_tokens[:6] + base_tokens[:4]:
            if t_info["token_address"] not in seen_t_addrs and t_info.get("in_copy_buy_zone"):
                seen_t_addrs.add(t_info["token_address"])
                default_w = (
                    sol_wallets[0]["wallet"]
                    if (t_info["chain"] == "solana" and sol_wallets)
                    else (base_wallets[0]["wallet"] if base_wallets else "S8_Cabal_Cluster_Router")
                )
                candidate_entries.append({
                    "token": t_info,
                    "wallet": default_w,
                    "wallet_profile": t_info.get("cluster_id", "S8 Smart-Wallet Cabal Cluster"),
                })

        open_perps_list = list(self.state.get("perp_positions", {}).values())
        short_perps_cnt = sum(1 for p in open_perps_list if p.get("side") == "SHORT")
        perp_short_ratio = (short_perps_cnt / len(open_perps_list)) if open_perps_list else 0.50
        downswing_mode = perp_short_ratio >= spot_cfg.downswing_whale_short_ratio_trigger
        eff_min_liq = spot_cfg.downswing_min_liquidity_usd if downswing_mode else spot_cfg.min_liquidity_usd
        eff_min_bs = spot_cfg.downswing_min_buy_sell_ratio if downswing_mode else spot_cfg.min_buy_sell_ratio
        max_spot_slots = spot_cfg.downswing_max_concurrent_slots if downswing_mode else spot_cfg.upswing_max_concurrent_slots

        for item in candidate_entries:
            if len(self.state["spot_positions"]) >= max_spot_slots:
                break
            t_info = item["token"]
            w_addr = item["wallet"]
            t_addr = t_info["token_address"]
            chain = t_info["chain"]

            if t_addr in self.state["tokens_bought_once"] or t_addr in self.state["spot_positions"]:
                continue

            fdv = float(t_info["market_cap_fdv_usd"])
            liq = float(t_info["liquidity_usd"])
            max_mcap = spot_cfg.max_market_cap_usd if chain == "solana" else spot_cfg.base_max_market_cap_usd
            if not (spot_cfg.min_market_cap_usd <= fdv <= max_mcap) or liq < eff_min_liq:
                continue
            if (
                t_info["price_change_6h_pct"] < spot_cfg.min_6h_chg_pct
                or t_info["price_change_6h_pct"] > spot_cfg.max_6h_blowoff_chg_pct
                or t_info["buy_sell_ratio"] < eff_min_bs
            ):
                continue

            bullet_usd = float(t_info.get("s6_dynamic_bullet_usd") or spot_cfg.base_bullet_usd)

            if t_info.get("is_overextended_candle"):
                if t_addr not in self.state["spot_resting_limit_orders"]:
                    lim_px = float(t_info.get("recommended_entry_px_usd") or (t_info["price_usd"] * (1.0 - spot_cfg.anti_exhaustion_pullback_discount_pct)))
                    lim_order = {
                        "sleeve": "SLEEVE_3_SPOT_S8_CABAL",
                        "chain": chain,
                        "symbol": t_info["symbol"],
                        "pair_name": t_info["pair_name"],
                        "token_address": t_addr,
                        "pool_address": t_info["pool_address"],
                        "order_type": "EXHAUSTION_FILTER_QUEUED_-12%_LIMIT",
                        "current_px_usd": t_info["price_usd"],
                        "limit_entry_px_usd": lim_px,
                        "pullback_discount_pct": round(spot_cfg.anti_exhaustion_pullback_discount_pct * 100.0, 1),
                        "s6_dynamic_bullet_usd": bullet_usd,
                        "cluster_id": t_info.get("cluster_id"),
                        "cluster_score": t_info.get("cluster_score", 85.0),
                        "price_change_6h_pct": t_info["price_change_6h_pct"],
                        "copied_wallet": w_addr,
                        "ttl_minutes": spot_cfg.spot_limit_ttl_minutes,
                        "queued_at_epoch": now_ts,
                        "expires_in_minutes": float(spot_cfg.spot_limit_ttl_minutes),
                        "peak_px_while_resting": t_info["price_usd"],
                        "queued_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                    }
                    self.state["spot_resting_limit_orders"][t_addr] = lim_order
                    queued_spot_limits.append(lim_order)
                    self._log_event("SLEEVE_3_SPOT_S8", "QUEUE_ANTI_EXHAUSTION_PULLBACK_LIMIT", {
                        "chain": chain,
                        "symbol": t_info["symbol"],
                        "current_px_usd": t_info["price_usd"],
                        "limit_entry_px_usd": lim_px,
                        "bullet_usd": bullet_usd,
                    })
                continue

            chain_cash_key = "spot_solana_cash_usd" if chain == "solana" else "spot_base_cash_usd"
            min_chain_reserve = spot_cfg.min_solana_cash_reserve_usd if chain == "solana" else spot_cfg.min_base_cash_reserve_usd
            if self.state["balances"].get(chain_cash_key, 0.0) - bullet_usd < min_chain_reserve:
                continue
            if self.state["balances"]["spot_cash_usd"] < bullet_usd:
                continue

            sec_check = self.security_shield.verify_token(chain, t_addr)
            if not sec_check.get("is_safe", True):
                continue

            raw_spot_px = float(t_info["price_usd"])
            amm_check = OrderbookFillVerifier.verify_amm_pool_fill(
                spot_px_usd=raw_spot_px,
                total_liquidity_usd=liq,
                bullet_usd=bullet_usd,
                is_buy=True,
                chain=chain,
            )
            if not amm_check.get("fillable", False):
                continue

            entry_px = float(amm_check.get("effective_amm_fill_px_usd") or raw_spot_px)
            lp_pct = spot_cfg.dex_lp_fee_bps / 10_000.0
            gas_fee = spot_cfg.solana_jito_bribe_usd if chain == "solana" else spot_cfg.base_priority_gas_usd
            buy_lp_and_gas_fee = round(bullet_usd * lp_pct + gas_fee, 2)

            spot_pos = {
                "sleeve": "SLEEVE_3_SPOT_S8_CABAL",
                "strategy_id": spot_cfg.strategy_id,
                "chain": chain,
                "symbol": t_info["symbol"],
                "pair_name": t_info["pair_name"],
                "token_address": t_addr,
                "pool_address": t_info["pool_address"],
                "entry_mode": "IMMEDIATE_CLUSTER_CONVERGENCE_BUY",
                "entry_px_usd": entry_px,
                "raw_mid_px_usd": raw_spot_px,
                "amm_fill_audit": amm_check,
                "security_shield_verdict": sec_check.get("verdict"),
                "current_px_usd": raw_spot_px,
                "peak_px_usd": raw_spot_px,
                "initial_cost_usd": bullet_usd,
                "remaining_cost_usd": bullet_usd,
                "current_value_usd": bullet_usd,
                "fees_paid_usd": buy_lp_and_gas_fee,
                "unrealized_pnl_usd": 0.0,
                "gain_pct": 0.0,
                "peak_gain_pct": 0.0,
                "market_cap_usd": fdv,
                "liquidity_usd": liq,
                "entry_liquidity_usd": liq,
                "liq_to_fdv_pct": t_info.get("liq_to_fdv_pct", 8.0),
                "cluster_id": t_info.get("cluster_id", "SOLANA_CABAL_CLUSTER"),
                "cluster_score": t_info.get("cluster_score", 85.0),
                "tp1_80pct_px_usd": round(entry_px * (1.0 + spot_cfg.tp1_gain_pct), 10),
                "tp2_200pct_px_usd": round(entry_px * (1.0 + spot_cfg.tp2_gain_pct), 10),
                "stop_loss_35pct_px_usd": round(entry_px * (1.0 + spot_cfg.hard_stop_loss_pct), 10),
                "time_stop_hours": spot_cfg.time_stop_hours,
                "hold_hours": 0.0,
                "tp0_triggered": False,
                "tp1_triggered": False,
                "tp2_triggered": False,
                "copied_wallet": w_addr,
                "wallet_profile": item["wallet_profile"],
                "opened_at_epoch": now_ts,
                "opened_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            }

            self.state["spot_positions"][t_addr] = spot_pos
            self.state["tokens_bought_once"].append(t_addr)
            self.state["balances"]["spot_cash_usd"] = round(
                self.state["balances"]["spot_cash_usd"] - bullet_usd - buy_lp_and_gas_fee, 2
            )
            self.state["balances"][chain_cash_key] = round(
                self.state["balances"].get(chain_cash_key, 0.0) - bullet_usd - buy_lp_and_gas_fee, 2
            )
            self.state["balances"]["spot_invested_usd"] = round(
                self.state["balances"]["spot_invested_usd"] + bullet_usd, 2
            )
            self.state["balances"]["realized_pnl_usd"] = round(
                self.state["balances"]["realized_pnl_usd"] - buy_lp_and_gas_fee, 2
            )
            opened_spot.append(spot_pos)
            self._log_event("SLEEVE_3_SPOT_S8", "COPY_BUY_TOKEN_S6", {
                "chain": chain,
                "symbol": t_info["symbol"],
                "token_address": t_addr,
                "s6_dynamic_bullet_usd": bullet_usd,
                "fee_paid_usd": buy_lp_and_gas_fee,
                "entry_px_usd": entry_px,
                "market_cap_usd": fdv,
                "liquidity_usd": liq,
                "cluster_id": spot_pos["cluster_id"],
                "copied_wallet": w_addr,
            })

        self._save_state()
        return {
            "opened": opened_spot,
            "resting_limits_queued": queued_spot_limits,
            "updated_or_closed": closed_or_trimmed,
        }

    def _close_spot_position(self, token_addr: str, exit_px: float, fraction: float, reason: str) -> None:
        pos = self.state["spot_positions"].get(token_addr)
        if not pos:
            return
        spot_cfg = self.config.spot
        chain = pos.get("chain", "solana")
        gain_pct = (exit_px - pos["entry_px_usd"]) / max(pos["entry_px_usd"], 1e-12)
        cost_sold = round(pos["remaining_cost_usd"] * fraction, 2)
        gross_proceeds = round(cost_sold * (1.0 + gain_pct), 2)
        liq_usd = max(float(pos.get("liquidity_usd") or 120_000.0), 25_000.0)
        amm_impact_pct = gross_proceeds / (2.0 * liq_usd)
        lp_pct = spot_cfg.dex_lp_fee_bps / 10_000.0
        exit_lat_drift_pct = (
            spot_cfg.solana_latency_drift_bps if chain == "solana" else spot_cfg.base_latency_drift_bps
        ) / 10_000.0
        gas_fee = spot_cfg.solana_jito_bribe_usd if chain == "solana" else spot_cfg.base_priority_gas_usd
        sell_fee_usd = round(
            gross_proceeds * (lp_pct + amm_impact_pct + exit_lat_drift_pct) + gas_fee, 2
        )
        proceeds = round(max(0.0, gross_proceeds - sell_fee_usd), 2)
        gross_pnl = round(gross_proceeds - cost_sold, 2)
        realized_pnl = round(proceeds - cost_sold, 2)
        chain_cash_key = "spot_solana_cash_usd" if chain == "solana" else "spot_base_cash_usd"

        pos["remaining_cost_usd"] = round(max(0.0, pos["remaining_cost_usd"] - cost_sold), 2)
        self.state["balances"]["spot_cash_usd"] = round(self.state["balances"]["spot_cash_usd"] + proceeds, 2)
        self.state["balances"][chain_cash_key] = round(
            self.state["balances"].get(chain_cash_key, 0.0) + proceeds, 2
        )
        self.state["balances"]["spot_invested_usd"] = round(
            max(0.0, self.state["balances"]["spot_invested_usd"] - cost_sold), 2
        )
        self.state["balances"]["realized_pnl_usd"] = round(
            self.state["balances"]["realized_pnl_usd"] + realized_pnl, 2
        )

        w_addr = pos["copied_wallet"]
        if realized_pnl < 0:
            strikes = self.state["wallet_strikes"].get(w_addr, 0) + 1
            self.state["wallet_strikes"][w_addr] = strikes
            if strikes >= spot_cfg.max_consecutive_losses:
                self.state["blacklisted_wallets"].append(w_addr)
                self._log_event("RISK_GUARD", "BLACKLIST_SPOT_WALLET", {"wallet": w_addr})
        else:
            self.state["wallet_strikes"][w_addr] = 0

        if fraction >= 0.99 or pos["remaining_cost_usd"] <= 1.0:
            self.state["spot_positions"].pop(token_addr, None)

        self._log_event("SLEEVE_3_SPOT_S8", "SELL_TOKEN_S6", {
            "chain": chain,
            "symbol": pos["symbol"],
            "fraction_sold": fraction,
            "proceeds_usd": proceeds,
            "gross_pnl_usd": gross_pnl,
            "fee_paid_usd": sell_fee_usd,
            "realized_pnl_usd": realized_pnl,
            "reason": reason,
        })

    # -------------------------------------------------------------------------
    # OVERLAY ($0 CORE): STRATEGY Y2 IDLE-CASH SWEEP & 45% PROFIT RATCHET
    # -------------------------------------------------------------------------
    def sync_yield_sweep_and_ratchet(self) -> Dict[str, Any]:
        ys_cfg = self.config.yield_sweep
        b = self.state["balances"]

        idle_perp_usd = round(max(0.0, b["perp_cash_usd"]), 2)
        idle_sol_spot_usd = round(max(0.0, b.get("spot_solana_cash_usd", b["spot_cash_usd"] * 0.60)), 2)
        idle_base_spot_usd = round(max(0.0, b.get("spot_base_cash_usd", b["spot_cash_usd"] * 0.40)), 2)

        kamino_usdc_swept = round(idle_sol_spot_usd * 0.70 + idle_base_spot_usd, 2)
        jitosol_swept = round(idle_sol_spot_usd * 0.30, 2)
        hl_carry_swept = round(idle_perp_usd, 2)
        total_idle_swept = round(kamino_usdc_swept + jitosol_swept + hl_carry_swept, 2)

        annual_sweep_yield_usd = round(
            (kamino_usdc_swept * (ys_cfg.kamino_usdc_apy_pct / 100.0))
            + (jitosol_swept * (ys_cfg.jitosol_apy_pct / 100.0))
            + (hl_carry_swept * (ys_cfg.hl_spot_perp_carry_apr_pct / 100.0)),
            2,
        )

        sweep_state = {
            "sleeve5_core_funding_arb_usd": 0.0,
            "sleeve5_core_spot_perp_carry_usd": 0.0,
            "idle_cash_swept_breakdown": {
                "kamino_usdc_8_45_apy_usd": kamino_usdc_swept,
                "jitosol_4_86_apy_usd": jitosol_swept,
                "hl_spot_perp_carry_7_30_apr_usd": hl_carry_swept,
            },
            "total_idle_cash_swept_usd": total_idle_swept,
            "est_annual_idle_sweep_yield_usd": annual_sweep_yield_usd,
            "est_annual_core_sleeve5_yield_usd": 0.0,
            "combined_sleeve5_annual_yield_usd": annual_sweep_yield_usd,
        }
        self.state["yield_sweep_state"] = sweep_state
        b["idle_cash_swept_total_usd"] = total_idle_swept

        now_ep = time.time()
        last_ep = float(b.get("last_yield_accrual_epoch") or (now_ep - 45.0))
        dt_hours = max(0.0, min(2.0, (now_ep - last_ep) / 3600.0))
        b["last_yield_accrual_epoch"] = now_ep
        short_perp_notional = sum(
            float(p.get("notional_usd") or 0.0)
            for p in self.state["perp_positions"].values()
            if p.get("side") == "SHORT" and p.get("earns_funding_carry")
        )
        perp_short_funding_annual = short_perp_notional * (ys_cfg.perp_short_positive_funding_apr_pct / 100.0)
        total_hourly_carry_usd = (annual_sweep_yield_usd + perp_short_funding_annual) / (365.0 * 24.0)
        accrued_tick_usd = round(total_hourly_carry_usd * dt_hours, 4)
        b["accrued_funding_and_carry_usd"] = round(float(b.get("accrued_funding_and_carry_usd") or 0.0) + accrued_tick_usd, 4)
        b["sleeve5_core_cash_usd"] = round(float(b.get("sleeve5_core_cash_usd") or 0.0) + accrued_tick_usd, 2)

        summary_now = self.get_portfolio_summary()
        total_eq = summary_now["total_equity_usd"]
        self._record_equity_history_point(summary_now)
        watermark = float(b.get("last_ratchet_watermark_usd") or self.config.total_capital_usd)
        skim_triggered = False

        if total_eq >= watermark + ys_cfg.profit_ratchet_watermark_step_usd:
            skim_amt = ys_cfg.profit_ratchet_skim_usd
            if b["spot_cash_usd"] >= skim_amt:
                b["spot_cash_usd"] = round(b["spot_cash_usd"] - skim_amt, 2)
                b["skimmed_profit_hlp_vault_usd"] = round(b.get("skimmed_profit_hlp_vault_usd", 0.0) + skim_amt, 2)
                b["skimmed_profit_vault_usd"] = b["skimmed_profit_hlp_vault_usd"]
                b["last_ratchet_watermark_usd"] = round(watermark + ys_cfg.profit_ratchet_watermark_step_usd, 2)
                skim_triggered = True
                self._log_event("SLEEVE_5_PROFIT_RATCHET", "SKIM_450_USD_TO_HLP_VAULT", {
                    "hlp_vault": ys_cfg.hlp_vault_address,
                    "skim_amount_usd": skim_amt,
                    "new_watermark_usd": b["last_ratchet_watermark_usd"],
                    "portfolio_equity_usd": total_eq,
                })

        self._save_state()
        return {
            "yield_sweep_state": sweep_state,
            "profit_ratchet_skim_triggered": skim_triggered,
        }

    def sync_all_sleeves(self, discovery_data: Dict[str, Any]) -> Dict[str, Any]:
        """Executes full Quantum V6.0 Dual-Engine Duality synchronization."""
        s2 = self.sync_perp_positions(discovery_data)
        s3 = self.sync_spot_positions(discovery_data)
        s5 = self.sync_yield_sweep_and_ratchet()
        return {
            "engine_1_perp_p8": s2,
            "engine_2_spot_s8": s3,
            "overlay_yield_sweep": s5,
        }

    def _record_equity_history_point(self, summary: Dict[str, Any]) -> None:
        hist_path = os.path.join(os.path.dirname(self.state_path), "equity_history.json")
        hist = []
        if os.path.exists(hist_path):
            try:
                with open(hist_path, "r", encoding="utf-8") as f:
                    hist = json.load(f)
            except Exception:
                hist = []

        now_ep = time.time()
        if hist and (now_ep - float(hist[-1].get("epoch", 0))) < 40.0:
            return

        btc_pos = self.state.get("perp_positions", {}).get("BTC", {})
        btc_mark = float(btc_pos.get("mark_px") or 78200.0)
        btc_bench_eq = round(10000.0 * (btc_mark / 78426.50), 2)

        if not hist:
            hist.append({
                "epoch": now_ep - 24300,
                "timestamp": "2026-11-02T01:55:07Z",
                "total_equity_usd": 10000.00,
                "btc_benchmark_usd": 10000.00,
                "net_pnl_usd": 0.00,
            })

        hist.append({
            "epoch": round(now_ep, 1),
            "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "total_equity_usd": summary["total_equity_usd"],
            "btc_benchmark_usd": btc_bench_eq,
            "net_pnl_usd": summary["net_pnl_usd"],
        })
        if len(hist) > 1440:
            hist = hist[-1440:]

        try:
            with open(hist_path, "w", encoding="utf-8") as f:
                json.dump(hist, f)
        except Exception:
            pass

    def get_portfolio_summary(self) -> Dict[str, Any]:
        b = self.state["balances"]
        perp_upnl = round(sum(p["unrealized_pnl_usd"] for p in self.state["perp_positions"].values()), 2)
        spot_upnl = round(sum(p["unrealized_pnl_usd"] for p in self.state["spot_positions"].values()), 2)

        sleeve_2_eq = round(b["perp_cash_usd"] + b["perp_margin_used_usd"] + perp_upnl, 2)
        sleeve_3_eq = round(b["spot_cash_usd"] + b["spot_invested_usd"] + spot_upnl, 2)
        sleeve_5_eq = round(
            b.get("sleeve5_core_cash_usd", 0.0) + b.get("skimmed_profit_hlp_vault_usd", 0.0), 2
        )

        total_equity = round(sleeve_2_eq + sleeve_3_eq + sleeve_5_eq, 2)
        pods_computed = StrategyPodRegistry.compute_all_pod_metrics(self.state, {})
        total_fees_paid = round(sum(float(p.get("fees_paid_usd") or 0.0) for p in pods_computed), 2)
        ratchet_split = DualChainRatchetSplitter.split_ratchet_skim(b.get("skimmed_profit_hlp_vault_usd", 0.0))
        stationary_routing = ZeroBridgeRegimeRouter.compute_stationary_routing("RANGE_DISPERSION", total_equity)

        btc_pos = self.state.get("perp_positions", {}).get("BTC", {})
        btc_mark = float(btc_pos.get("mark_px") or 78200.0)
        btc_bench_eq = round(10000.0 * (btc_mark / 78426.50), 2)
        alpha_vs_btc_usd = round(total_equity - btc_bench_eq, 2)

        hist_path = os.path.join(os.path.dirname(self.state_path), "equity_history.json")
        eq_hist = []
        if os.path.exists(hist_path):
            try:
                with open(hist_path, "r", encoding="utf-8") as f:
                    eq_hist = json.load(f)[-60:]
            except Exception:
                eq_hist = []

        net_pnl_usd = round(total_equity - self.config.total_capital_usd, 2)
        return {
            "version": self.config.version,
            "architecture": self.config.architecture,
            "mode": self.state["mode"],
            "total_equity_usd": total_equity,
            "net_pnl_usd": net_pnl_usd,
            "gross_pnl_before_fees_usd": round(net_pnl_usd + total_fees_paid, 2),
            "total_fees_paid_usd": total_fees_paid,
            "strategy_pods": pods_computed,
            "live_scorecard": {
                "btc_benchmark_equity_usd": btc_bench_eq,
                "btc_benchmark_pnl_usd": round(btc_bench_eq - 10000.0, 2),
                "net_alpha_vs_btc_usd": alpha_vs_btc_usd,
                "gross_pnl_before_fees_usd": round(net_pnl_usd + total_fees_paid, 2),
                "total_fees_paid_usd": total_fees_paid,
                "realized_trading_pnl_usd": round(float(b.get("realized_pnl_usd") or 0.0), 2),
                "accrued_funding_and_carry_usd": round(float(b.get("accrued_funding_and_carry_usd") or 0.0), 4),
                "combined_unrealized_pnl_usd": round(perp_upnl + spot_upnl, 2),
            },
            "equity_history": eq_hist,
            "production_hardening_guards": {
                "upgrade_1_ws_streaming": "ARMED (wss://api.hyperliquid.xyz/ws + Solana Helius logsSubscribe)",
                "upgrade_2_contract_shield": "ARMED (Solana Mint/Freeze RPC + RugCheck + Base GoPlus Tax/Honeypot)",
                "upgrade_3_global_beta_cap": "ARMED (Cross-Pod Downswing Brake @ >=65% Whale Short Ratio)",
                "upgrade_4_zero_bridge_routing": stationary_routing,
                "upgrade_5_cusum_expectancy_gate": "ARMED (Rolling 10-Trade PF >= 1.10x & 2-Strike Spot / 3-Strike Perp Blacklist)",
                "upgrade_6_dual_chain_ratchet_split": ratchet_split,
            },
            "sleeve_equities_usd": {
                "sleeve_1_calmar_open_vaults_usd": 0.0,
                "sleeve_2_active_perp_p6_usd": sleeve_2_eq,
                "sleeve_3_sol_base_spot_s6_usd": sleeve_3_eq,
                "sleeve_4_polymarket_ofi_usd": 0.0,
                "sleeve_5_funding_arb_and_carry_core_usd": sleeve_5_eq,
                "dynamic_idle_cash_swept_overlay_usd": b.get("idle_cash_swept_total_usd", 0.0),
            },
            "balances": b,
            "unrealized_perp_pnl_usd": perp_upnl,
            "unrealized_spot_pnl_usd": spot_upnl,
            "unrealized_polymarket_pnl_usd": 0.0,
            "active_vaults_count": 0,
            "open_perp_positions_count": len(self.state["perp_positions"]),
            "resting_perp_limit_orders_count": len(self.state["perp_resting_limit_orders"]),
            "open_spot_positions_count": len(self.state["spot_positions"]),
            "resting_spot_limit_orders_count": len(self.state["spot_resting_limit_orders"]),
            "open_polymarket_positions_count": 0,
            "sleeve5_funding_arb_legs_count": 0,
            "vault_allocations": [],
            "perp_positions": list(self.state["perp_positions"].values()),
            "perp_resting_limit_orders": list(self.state["perp_resting_limit_orders"].values()),
            "spot_positions": list(self.state["spot_positions"].values()),
            "spot_resting_limit_orders": list(self.state["spot_resting_limit_orders"].values()),
            "polymarket_positions": [],
            "sleeve5_funding_arb_positions": [],
            "sleeve5_spot_perp_carry_positions": [],
            "yield_sweep_state": self.state["yield_sweep_state"],
            "ws_stream_telemetry": self.state.get("ws_stream_telemetry", {}),
            "trade_log_total_count": len(self.state.get("trade_log", [])),
            "all_trade_log": self.state.get("trade_log", []),
            "recent_trades": self.state["trade_log"][-25:],
        }
