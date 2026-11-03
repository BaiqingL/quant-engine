from typing import Any, Dict, List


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

        # Engine 1: P8 Downswing & Trend Perps ($6,000)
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

        # Engine 2: S8 Upswing Cabal Spot ($4,000)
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

        # Overlay: Y2 Autonomous Cash Sweep & Profit Ratchet ($0 Core)
        p5 = pod_stats["STRAT_5_Y2_BASIS_AND_SWEEP"]
        p5["open_positions_count"] = 3  # Kamino USDC, JitoSOL, HL Carry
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
