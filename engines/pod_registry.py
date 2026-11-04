from typing import Any, Dict, List


class StrategyPodRegistry:
    """
    Web3 Quant 3-Engine Duality + HFT Architecture (With Full Fee & Latency Accounting):
      - Engine 1 ($5,000 / 50%): Perps Engine (Downswing & Macro Trend Perpetuals)
      - Engine 2 ($2,500 / 25%): Spot Swing Engine (Upswing DEX Multi-Hour Breakouts)
      - Engine 3 ($2,500 / 25%): Solana HFT Engine (Sub-Slot <400ms Jito Frankfurt Wave Scalper)
      - Overlay  ($0 Core):      Cash Sweep & Reserve (Kamino USDC + JitoSOL + HL Carry + 45% Floor)
    """

    POD_DEFINITIONS = [
        {
            "pod_id": "PERP_ENGINE",
            "short_name": "Perps Engine ($5,000)",
            "sleeve_key": "2_perps",
            "engine_tag": "PERP",
            "market": "Hyperliquid L1 Perpetuals",
            "allocated_capital_usd": 5000.0,
            "target_weight_pct": 33.33,
            "fee_model": "1.5 bps Maker / 4.5 bps Taker + 4.8 bps Latency Drift",
            "thesis": "Downswing & macro trend perpetuals copying top $150k+ whales and shadow vaults",
        },
        {
            "pod_id": "SPOT_ENGINE",
            "short_name": "Spot Swing Engine ($5,000)",
            "sleeve_key": "3_spot",
            "engine_tag": "SPOT",
            "market": "Solana (60%) & Base (40%) Multi-Hour DEX Breakouts",
            "allocated_capital_usd": 5000.0,
            "target_weight_pct": 33.33,
            "fee_model": "30 bps LP Fee + AMM Impact + Block Latency Drift + Gas",
            "thesis": "Upswing DEX breakouts (+22% / +55% / +140% TPs) with automatic downswing brakes",
        },
        {
            "pod_id": "HFT_ENGINE",
            "short_name": "Solana HFT Engine ($5,000)",
            "sleeve_key": "4_hft",
            "engine_tag": "HFT",
            "market": "Solana Jito Frankfurt (4.45ms) + Cross-Chain HL Lead-Lag",
            "allocated_capital_usd": 5000.0,
            "target_weight_pct": 33.34,
            "fee_model": "30 bps LP Fee + 18 bps Wave Slippage + $0.18 Jito Frankfurt Bundle Tip",
            "thesis": "Slot-N+1 Cabal front-runner (<400ms): sells 60% into retail copy-wave at +6%..+12.5% (5m max hold) & front-runs SOL-PERP dumps",
        },
        {
            "pod_id": "CASH_SWEEP_OVERLAY",
            "short_name": "Cash Sweep & Reserve",
            "sleeve_key": "5_yield_carry",
            "engine_tag": "SWEEP",
            "market": "Kamino USDC + JitoSOL + HL Carry",
            "allocated_capital_usd": 0.0,
            "target_weight_pct": 0.0,
            "fee_model": "0 bps Atomic Lending Sweep",
            "thesis": "Sweeps uninvested Perp, Spot & HFT cash into yield and locks 45% of high-water-mark profits",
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
            explicit_fee = float(entry.get("fee_paid_usd") or 0.0)
            raw_rpnl = entry.get("realized_pnl_usd")
            rpnl = float(raw_rpnl) if raw_rpnl is not None else (-explicit_fee if explicit_fee > 0 else 0.0)

            if "HFT" in eng or "HFT_" in act or "SLOT0" in act:
                target_id = "HFT_ENGINE"
                if explicit_fee == 0.0 and ("BUY" in act or "SELL" in act or "WAVE_TP" in act or "EJECT" in act):
                    vol = float(entry.get("bullet_usd") or entry.get("proceeds_usd") or 140.0)
                    explicit_fee = round(vol * 0.0048 + 0.18, 2)
            elif "PERP" in eng or "SLEEVE_2" in eng or "P6" in eng or "P7" in eng or "P8" in eng:
                target_id = "PERP_ENGINE"
                if explicit_fee == 0.0 and ("OPEN_" in act or "CLOSE_" in act or "TP1" in act or "LIMIT_FILLED" in act):
                    notional = float(entry.get("notional_usd") or (float(entry.get("margin_usd") or 250.0) * float(entry.get("leverage") or 4.5)))
                    if "TP1" in act:
                        notional *= 0.50
                    explicit_fee = round(notional * (0.00015 if "LIMIT" in act else 0.00045), 2)
            elif "SPOT" in eng or "SLEEVE_3" in eng or "S6" in eng or "S7" in eng or "S8" in eng:
                target_id = "SPOT_ENGINE"
                if explicit_fee == 0.0 and ("BUY" in act or "SELL" in act or "TP0" in act or "TP1" in act):
                    vol = float(entry.get("s6_dynamic_bullet_usd") or entry.get("bullet_usd") or entry.get("proceeds_usd") or 135.0)
                    explicit_fee = round(vol * 0.0095 + 0.12, 2)
            else:
                target_id = "CASH_SWEEP_OVERLAY"

            ps = pod_stats[target_id]
            ps["trades_executed"] += 1
            ps["fees_paid_usd"] = round(ps["fees_paid_usd"] + explicit_fee, 2)
            ps["realized_pnl_usd"] = round(ps["realized_pnl_usd"] + rpnl, 2)
            if rpnl > 0:
                ps["winning_positions"] += 1
            elif rpnl < 0:
                ps["losing_positions"] += 1

        # 1. Perps Engine ($5,000)
        p2 = pod_stats["PERP_ENGINE"]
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

        # 2. Spot Swing Engine ($2,500)
        p3 = pod_stats["SPOT_ENGINE"]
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

        # 3. Solana HFT Engine ($2,500)
        p4 = pod_stats["HFT_ENGINE"]
        hfts = list((state.get("hft_positions") or {}).values())
        p4["open_positions_count"] = len(hfts)
        p4["unrealized_pnl_usd"] = round(sum(float(x.get("unrealized_pnl_usd") or 0.0) for x in hfts), 2)
        for x in hfts:
            if float(x.get("unrealized_pnl_usd") or 0.0) >= 0:
                p4["winning_positions"] += 1
            else:
                p4["losing_positions"] += 1

        # 4. Cash Sweep & Reserve ($0 Core)
        p5 = pod_stats["CASH_SWEEP_OVERLAY"]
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
