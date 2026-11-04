import asyncio
import json
import os
import socket
import time
from typing import Any, Dict, List
try:
    import websockets
except ImportError:
    websockets = None  # type: ignore

try:
    import orjson
    def fast_loads(raw: Any) -> Any:
        return orjson.loads(raw)
except ImportError:
    def fast_loads(raw: Any) -> Any:
        return json.loads(raw)

try:
    import uvloop
except ImportError:
    uvloop = None  # type: ignore

from core.guards import OrderbookFillVerifier
from core.rust_ffi import Web3QuantRustCore as QuantumV5RustBridge
from network.http_client import HttpSession
from network.telegram_notifier import default_telegram_notifier, load_env_vars

_ENV_VARS = load_env_vars()
HL_WS_URL = os.getenv("HL_WS_URL") or _ENV_VARS.get("HL_WS_URL", "wss://api.hyperliquid.xyz/ws")
_HELIUS_KEY = (os.getenv("HELIUS_API_KEY") or _ENV_VARS.get("HELIUS_API_KEY", "")).strip()
SOLANA_WS_URL = (
    f"wss://mainnet.helius-rpc.com/?api-key={_HELIUS_KEY}"
    if _HELIUS_KEY
    else (os.getenv("SOLANA_WS_URL") or _ENV_VARS.get("SOLANA_WS_URL", "wss://solana-rpc.publicnode.com"))
)
SOLANA_WS_FALLBACK_URL = "wss://api.mainnet-beta.solana.com"
SOLANA_WS_ENDPOINTS = [
    SOLANA_WS_URL,
    "wss://solana-rpc.publicnode.com",
    SOLANA_WS_FALLBACK_URL,
]
BASE_WS_URL = os.getenv("BASE_WS_URL") or _ENV_VARS.get("BASE_WS_URL", "wss://base-rpc.publicnode.com")


def _set_ws_tcp_nodelay(ws: Any) -> None:
    """Disables Nagle's 40ms buffering algorithm (TCP_NODELAY) and enables SO_KEEPALIVE on WebSocket sockets."""
    try:
        transport = getattr(ws, "transport", None)
        sock = transport.get_extra_info("socket") if transport is not None else None
        if sock is not None:
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
    except Exception:
        pass

TRACKED_WHALES_AND_VAULTS = [
    ("ShadowVault:Long HYPE & BTC", "0xac26cf5f3c46b5e102048c65b977d2551b72a9c7"),
    ("ShadowVault:Wonderland", "0x9a88dd4eacc3aa561c4f50ec66bcede831bec813"),
    ("Vault:Systemic HyperGrowth", "0xd6e56265890b76413d1d527eb9b75e334c0c5b42"),
    ("ShadowVault:AceVault Hyper01", "0x9e02aca9865e1859bb7865f6f64801e804a173df"),
    ("ShadowVault:Crypto Trading Channel", "0x51b62b4bf8df6f2795b3da30cb46aa47f9f230a8"),
    ("ShadowVault:Orbit Value Strategies", "0x115849ce84370f25cadcf0d348510d73837e1aa5"),
    ("Vault:Edge & Hedge", "0x060d01aa996003b3731a992462d7f0ba68bf3b04"),
    ("Whale:0x767fa1 (PF 30.3x)", "0x767fa1366390e2409730091d930c571925c678de"),
    ("Whale:0x2d23b7 (thank you JEFF)", "0x2d23b731e5f04996a2dfdbe434c7d922afdb5e00"),
    ("Whale:0x62f87b (PF 32.2x)", "0x62f87be0f6c6145e809b852b1f7d3ab84975e7ac"),
    ("Whale:0xc30c7e ($4M PnL)", "0xc30c7ea910a71ce06ae840868b0c7e47616ba4c9"),
    ("Whale:0x9c16bc ($4M PnL)", "0x9c16bc8f1104e4d2f72267eb981fa12de7cc4a6f"),
]

WATCHED_L2_COINS = [
    "BTC", "ETH", "SOL", "HYPE", "ONDO", "BNB", "PAXG", "AAVE",
    "TRUMP", "NEAR", "OP", "WLD", "SUI", "ARB", "XLM", "XMR",
    "ZRO", "AVAX", "LINK", "DOGE", "XRP"
]

TRACKED_SOLANA_CABAL_AND_POOLS = [
    "Jd97uyw9wb6PxV2jawAjS7aU6XUMHbcfn4En8xRP7Mg",  # Top Cabal Rotator #1
    "F7p3dFrjRTbtRp8FRF6qHLomXbKRBzpvBLjtQcfcgmNe",  # Top Cabal Rotator #2
    "MriyaNN8TMp6qRWjfr723PK7xgQK7yCt7Kg2v2PQu7X",  # Top Cabal Rotator #3
    "7iVCXQn4u6tiTEfNVqbWSEsRdEi69E9oYsSMiepuECwi",  # Top Cabal Rotator #4
    "HJa61kEfSAwRt3DW9p15mLh6U5MaQgZGbE51ngg7bYtT",  # Anakin Pool
    "xg71xrhn7MEj5akrZGteuYeiTLbBzyNCpBn69bRYd5a",  # GTA6 Pool
    "3UydvHKHxDm77yPPDsKsvd73Kt8uQ48N4PNjuWN42HDJ",  # uni Pool
    "H4sb6cH4bJ4G9vJG3cDA2h3gYAMgCfuzXu8h56RhkVnC",  # PEAK Pool
]


class MultiChainPushStreamer:
    """
    Concurrent Multi-Chain Sub-Second Push WebSocket Engine:
      1. Hyperliquid L1 WS (`wss://api.hyperliquid.xyz/ws`): `allMids`, `l2Book`, `userFills` (<50ms)
      2. Solana Mainnet WS (`wss://solana-rpc.publicnode.com` -> failover `wss://api.mainnet-beta.solana.com`): `logsSubscribe` & `slotSubscribe` at `processed` commitment (~31ms EU edge RTT)
      3. Base L2 WS (`wss://base-rpc.publicnode.com`): `eth_subscribe` `newHeads` & pool swap triggers (2.0s blocks)
    """

    def __init__(self, state_path: str = "data/portfolio_state.json") -> None:
        self.state_path = state_path
        self.rust_core = QuantumV5RustBridge()
        self.http = HttpSession()
        self.live_mids: Dict[str, float] = {}
        self.live_l2_books: Dict[str, Dict[str, Any]] = {}
        self.ticks_received: int = 0
        self.l2_updates_received: int = 0
        self.whale_fills_received: int = 0
        self.solana_slot_events: int = 0
        self.latest_solana_slot: int = 0
        self.active_solana_ws_url: str = SOLANA_WS_URL
        self.base_block_events: int = 0
        self.latest_base_block: int = 0
        self.last_flush_ts: float = time.time()
        self.last_spot_dex_push_ts: float = 0.0
        self.started_at: float = time.time()
        self.sol_px_history: List[Any] = []
        self.sol_perp_3s_impulse_pct: float = 0.0
        self.sol_perp_l2_obi: float = 0.0
        self.last_l2_hft_ts: float = 0.0
        self.hft_l2_history: Dict[str, List[Any]] = {}

    def _evaluate_subsecond_l2_obi_hft(self, state: Dict[str, Any]) -> bool:
        """
        Sub-Minute L2 Orderbook Imbalance (OFI) & Micro-Price HFT Engine (2.0s tick loop):
          - Stoikov (2018, Quantitative Finance 18(12), 1959-1966): Micro-Price estimator
          - Cont, Kukanov & Stoikov (2014, J. Financial Econometrics 12(1), 47-88): 5-Level OBI
          - Avellaneda & Stoikov (2008, Quantitative Finance 8(3), 217-224): Maker/CLMM 1.5 bps execution
        """
        now = time.time()
        if now - self.last_l2_hft_ts < 0.15 or not self.live_l2_books:
            return False
        self.last_l2_hft_ts = now

        hft_positions = state.setdefault("hft_positions", {})
        perp_positions = state.get("perp_positions") or {}
        balances = state.setdefault("balances", {})
        cooldowns = state.setdefault("hft_token_cooldowns", {})
        for ck, exp_t in list(cooldowns.items()):
            if now > float(exp_t):
                cooldowns.pop(ck, None)

        # 1. Sample live L2 microstructure across all watched orderbooks
        snap_map: Dict[str, Dict[str, float]] = {}
        for coin, book in list(self.live_l2_books.items()):
            lvls = book.get("levels") or [[], []]
            bids, asks = (lvls[0] or [])[:5], (lvls[1] or [])[:5]
            if not bids or not asks:
                continue
            b_px = float(bids[0]["px"])
            a_px = float(asks[0]["px"])
            if b_px <= 0.0 or a_px <= 0.0:
                continue
            mid = 0.5 * (b_px + a_px)
            spread_bps = ((a_px - b_px) / mid) * 10000.0
            b_usd = sum(float(x["px"]) * float(x["sz"]) for x in bids)
            a_usd = sum(float(x["px"]) * float(x["sz"]) for x in asks)
            tot_depth = b_usd + a_usd
            if tot_depth <= 1000.0:
                continue
            obi_5 = (b_usd - a_usd) / tot_depth
            micro_px = (b_usd * a_px + a_usd * b_px) / tot_depth
            micro_edge_bps = ((micro_px - mid) / mid) * 10000.0

            hist = self.hft_l2_history.setdefault(coin, [])
            hist.append((now, mid, obi_5))
            self.hft_l2_history[coin] = [x for x in hist if (now - x[0]) <= 10.0]
            vel_8s_bps = 0.0
            if len(self.hft_l2_history[coin]) >= 2:
                old_mid = self.hft_l2_history[coin][0][1]
                vel_8s_bps = ((mid - old_mid) / max(old_mid, 1e-9)) * 10000.0

            snap_map[coin] = {
                "mid": mid,
                "spread_bps": spread_bps,
                "depth_usd": tot_depth,
                "obi_5": obi_5,
                "micro_edge_bps": micro_edge_bps,
                "vel_8s_bps": vel_8s_bps,
                "samples": len(self.hft_l2_history[coin]),
            }

        changed = False

        # 2. Mark-to-market & sub-minute exit evaluation for open L2_OFI_SCALP positions
        for h_key, h_pos in list(hft_positions.items()):
            if h_pos.get("scalp_type") != "L2_OFI_SCALP":
                continue
            coin = h_pos.get("coin") or h_key.replace("L2:", "")
            snap = snap_map.get(coin)
            cur_px = snap["mid"] if snap else float(self.live_mids.get(coin) or h_pos.get("current_px_usd") or 0.0)
            if cur_px <= 0.0:
                continue

            h_pos["current_px_usd"] = round(cur_px, 6)
            entry_px = max(float(h_pos["entry_px_usd"]), 1e-9)
            side = h_pos.get("side", "LONG")
            side_sign = 1.0 if side == "LONG" else -1.0
            lev = float(h_pos.get("leverage") or 4.0)
            raw_move = ((cur_px - entry_px) / entry_px) * side_sign
            margin_gain = raw_move * lev

            prev_peak_move = float(h_pos.get("peak_raw_move") or 0.0)
            peak_move = max(prev_peak_move, raw_move)
            h_pos["peak_raw_move"] = peak_move
            h_pos["peak_px_usd"] = round(entry_px * (1.0 + peak_move * side_sign), 6)
            h_pos["gain_pct"] = round(margin_gain * 100.0, 2)
            h_pos["peak_gain_pct"] = round(peak_move * lev * 100.0, 2)

            rem_cost = float(h_pos.get("remaining_cost_usd") or 200.0)
            upnl = round(rem_cost * margin_gain, 2)
            h_pos["unrealized_pnl_usd"] = upnl
            h_pos["current_value_usd"] = round(rem_cost + upnl, 2)
            hold_secs = max(0.0, now - float(h_pos.get("opened_at_epoch") or now))
            h_pos["hold_seconds"] = round(hold_secs, 1)
            changed = True

            # Breakeven + fee ratchet once raw price move >= +10 bps (+0.40% on 4x margin)
            if peak_move >= 0.0010:
                lock_px = round(entry_px * (1.0 + 0.00045 * side_sign), 6)
                cur_sl = float(h_pos.get("stop_loss_px_usd") or 0.0)
                if (side_sign > 0 and lock_px > cur_sl) or (side_sign < 0 and (cur_sl <= 0.0 or lock_px < cur_sl)):
                    h_pos["stop_loss_px_usd"] = lock_px

            cur_sl = float(h_pos.get("stop_loss_px_usd") or 0.0)
            sl_hit = (side_sign > 0 and cur_px <= cur_sl) or (side_sign < 0 and cur_px >= cur_sl)
            obi_now = snap["obi_5"] if snap else 0.0
            max_hold = float(h_pos.get("max_hold_seconds") or 180.0)

            frac = 0.0
            act_label = ""
            if not h_pos.get("wave_tp_triggered") and raw_move >= 0.0020:
                frac = 0.60
                h_pos["wave_tp_triggered"] = True
                h_pos["stop_loss_px_usd"] = round(entry_px * (1.0 + 0.0008 * side_sign), 6)
                act_label = "WS_HFT_MICRO_TP_60PCT"
            elif h_pos.get("wave_tp_triggered") and (peak_move - raw_move) >= 0.0007:
                frac = 1.0
                act_label = "WS_HFT_RUNNER_TRAIL_EXIT"
            elif hold_secs >= 12.0 and raw_move >= 0.0007 and (obi_now * side_sign) <= -0.38:
                frac = 1.0
                act_label = "WS_HFT_OBI_FLIP_PROFIT_LOCK"
            elif sl_hit or raw_move <= -0.0015 or (hold_secs >= max_hold and raw_move < 0.0004):
                frac = 1.0
                act_label = "WS_HFT_SCALP_EXIT"

            if frac > 0.0:
                cost_sold = round(rem_cost * frac, 2)
                notional_sold = cost_sold * lev
                fee_u = round(notional_sold * 0.00015 + 0.02, 2)
                gross_pnl = round(cost_sold * margin_gain, 2)
                pnl = round(gross_pnl - fee_u, 2)
                proceeds = round(max(0.0, cost_sold + pnl), 2)
                h_pos["remaining_cost_usd"] = round(max(0.0, rem_cost - cost_sold), 2)
                balances["hft_cash_usd"] = round(float(balances.get("hft_cash_usd") or 0.0) + proceeds, 2)
                balances["hft_invested_usd"] = round(max(0.0, float(balances.get("hft_invested_usd") or 0.0) - cost_sold), 2)
                balances["realized_pnl_usd"] = round(float(balances.get("realized_pnl_usd") or 0.0) + pnl, 2)

                if frac >= 0.99 or h_pos["remaining_cost_usd"] <= 1.0:
                    hft_positions.pop(h_key, None)
                    cooldowns[h_key] = now + (120.0 if pnl >= 0.0 else 900.0)

                state.setdefault("trade_log", []).append({
                    "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                    "mode": state.get("mode", "PAPER"),
                    "engine": "HFT_ENGINE",
                    "action": act_label,
                    "symbol": h_pos.get("symbol"),
                    "fee_paid_usd": fee_u,
                    "realized_pnl_usd": pnl,
                    "hold_seconds": h_pos["hold_seconds"],
                })

        # 3. Sub-Minute L2 OBI + Micro-Price Entry Evaluation (Stoikov 2018 & Cont-Kukanov-Stoikov 2014)
        if len(hft_positions) < 3 and float(balances.get("hft_cash_usd") or 0.0) >= 600.0:
            candidates = []
            for coin, snap in snap_map.items():
                h_key = f"L2:{coin}"
                if (
                    snap["samples"] < 3
                    or h_key in hft_positions
                    or h_key in cooldowns
                    or coin in perp_positions
                    or snap["spread_bps"] > 2.2
                    or snap["depth_usd"] < 25000.0
                ):
                    continue
                obi = snap["obi_5"]
                vel = snap["vel_8s_bps"]
                medge = snap["micro_edge_bps"]
                if abs(obi) >= 0.55 and (obi * vel) > 0.0 and 2.5 <= abs(vel) <= 35.0 and (obi * medge) > 0.0:
                    score = min(99.9, round(abs(obi) * 65.0 + abs(vel) * 2.5 + abs(medge) * 15.0, 1))
                    candidates.append((score, coin, snap))

            candidates.sort(key=lambda x: x[0], reverse=True)
            for score, coin, snap in candidates:
                if len(hft_positions) >= 3 or float(balances.get("hft_cash_usd") or 0.0) < 600.0:
                    break
                h_key = f"L2:{coin}"
                side = "LONG" if snap["obi_5"] > 0 else "SHORT"
                side_sign = 1.0 if side == "LONG" else -1.0
                entry_px = round(snap["mid"], 6)
                bullet_u = 200.0
                lev = 4.0
                entry_fee_u = round((bullet_u * lev) * 0.00015 + 0.02, 2)
                tp_px = round(entry_px * (1.0 + 0.0020 * side_sign), 6)
                sl_px = round(entry_px * (1.0 - 0.0015 * side_sign), 6)

                hft_positions[h_key] = {
                    "sleeve": "HFT_ENGINE",
                    "scalp_type": "L2_OFI_SCALP",
                    "strategy_id": "SOLANA_L2_SUBSECOND_OFI_HFT",
                    "chain": "solana_l2",
                    "coin": coin,
                    "side": side,
                    "leverage": lev,
                    "symbol": f"{coin}-{side}",
                    "token_address": h_key,
                    "pool_address": f"CLMM_L2_{coin}",
                    "entry_px_usd": entry_px,
                    "current_px_usd": entry_px,
                    "peak_px_usd": entry_px,
                    "peak_raw_move": 0.0,
                    "initial_cost_usd": bullet_u,
                    "remaining_cost_usd": bullet_u,
                    "current_value_usd": bullet_u,
                    "fees_paid_usd": entry_fee_u,
                    "unrealized_pnl_usd": 0.0,
                    "gain_pct": 0.0,
                    "peak_gain_pct": 0.0,
                    "liquidity_usd": round(snap["depth_usd"], 2),
                    "target_wave_tp_px_usd": tp_px,
                    "stop_loss_px_usd": sl_px,
                    "impulse_score": score,
                    "max_hold_seconds": 180.0,
                    "hold_seconds": 0.0,
                    "wave_tp_triggered": False,
                    "opened_at_epoch": now,
                    "opened_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                }
                cooldowns[h_key] = now + 120.0
                balances["hft_cash_usd"] = round(float(balances.get("hft_cash_usd") or 0.0) - bullet_u - entry_fee_u, 2)
                balances["hft_invested_usd"] = round(float(balances.get("hft_invested_usd") or 0.0) + bullet_u, 2)
                balances["realized_pnl_usd"] = round(float(balances.get("realized_pnl_usd") or 0.0) - entry_fee_u, 2)
                state.setdefault("trade_log", []).append({
                    "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                    "mode": state.get("mode", "PAPER"),
                    "engine": "HFT_ENGINE",
                    "action": f"HFT_L2_OBI_{side}",
                    "symbol": f"{coin}-{side}",
                    "bullet_usd": bullet_u,
                    "fee_paid_usd": entry_fee_u,
                    "entry_px_usd": entry_px,
                    "impulse_score": score,
                })
                changed = True

        if changed:
            hft_inv = round(sum(float(p.get("remaining_cost_usd") or 0.0) for p in hft_positions.values()), 2)
            hft_rpnl = sum(
                float(x.get("realized_pnl_usd") or 0.0)
                - (float(x.get("fee_paid_usd") or 0.0) if x.get("realized_pnl_usd") is None else 0.0)
                for x in (state.get("trade_log") or [])
                if x.get("engine") == "HFT_ENGINE"
            )
            balances["hft_invested_usd"] = hft_inv
            balances["hft_cash_usd"] = round(5000.0 + hft_rpnl - hft_inv, 2)

        return changed

    def _update_cross_chain_sol_impulse(self) -> None:
        now = time.time()
        sol_px = self.live_mids.get("SOL", 0.0)
        if sol_px > 0.0:
            self.sol_px_history.append((now, sol_px))
            self.sol_px_history = [x for x in self.sol_px_history if (now - x[0]) <= 4.0]
            if len(self.sol_px_history) >= 2:
                old_px = self.sol_px_history[0][1]
                self.sol_perp_3s_impulse_pct = round(((sol_px - old_px) / max(old_px, 1e-9)) * 100.0, 3)

        sol_book = self.live_l2_books.get("SOL")
        if sol_book:
            lvls = sol_book.get("levels") or [[], []]
            bids, asks = lvls[0] or [], lvls[1] or []
            if bids and asks:
                b_d = sum(float(x["px"]) * float(x["sz"]) for x in bids[:5])
                a_d = sum(float(x["px"]) * float(x["sz"]) for x in asks[:5])
                self.sol_perp_l2_obi = round((b_d - a_d) / max(b_d + a_d, 1e-9), 4)

    def _check_l2_fillable(self, coin: str, is_buy: bool, notional_usd: float) -> Dict[str, Any]:
        book = self.live_l2_books.get(coin)
        if not book:
            return {"fillable": True, "vwap_px": self.live_mids.get(coin, 0.0), "depth_10bps": 50000.0}
        levels = book.get("levels") or [[], []]
        bids, asks = levels[0] or [], levels[1] or []
        if not bids or not asks:
            return {"fillable": False, "vwap_px": 0.0, "depth_10bps": 0.0}

        best_bid = float(bids[0]["px"])
        best_ask = float(asks[0]["px"])
        best_bid_sz = float(bids[0]["sz"])
        best_ask_sz = float(asks[0]["sz"])
        mid = (best_bid + best_ask) / 2.0
        side_lvls = asks if is_buy else bids

        bid_depth_10bps = 0.0
        for lvl in bids:
            px, sz = float(lvl["px"]), float(lvl["sz"])
            if ((mid - px) / mid) * 10000.0 <= 10.0:
                bid_depth_10bps += px * sz

        ask_depth_10bps = 0.0
        for lvl in asks:
            px, sz = float(lvl["px"]), float(lvl["sz"])
            if ((px - mid) / mid) * 10000.0 <= 10.0:
                ask_depth_10bps += px * sz

        depth_10bps = ask_depth_10bps if is_buy else bid_depth_10bps
        side_sign = 1 if is_buy else -1
        micro_eval = self.rust_core.evaluate_l2_microstructure(
            bid_depth_10bps=bid_depth_10bps,
            ask_depth_10bps=ask_depth_10bps,
            best_bid=best_bid,
            best_ask=best_ask,
            best_bid_sz=best_bid_sz,
            best_ask_sz=best_ask_sz,
            side_sign=side_sign,
        )
        if not micro_eval["allow_resting_limit_fill"]:
            return {
                "fillable": False,
                "vwap_px": 0.0,
                "depth_10bps": round(depth_10bps, 2),
                "obi": micro_eval["obi"],
                "aligned_obi": micro_eval["aligned_obi"],
                "micro_px": micro_eval["micro_px"],
                "execution_score": micro_eval["execution_score"],
                "reason": "BLOCKED_TOXIC_OPPOSING_OBI",
            }

        rem = notional_usd
        cost = 0.0
        coins = 0.0
        for lvl in side_lvls:
            px, sz = float(lvl["px"]), float(lvl["sz"])
            take = min(rem, px * sz)
            cost += take
            coins += take / px
            rem -= take
            if rem <= 1e-4:
                break

        if rem > 1.0 or coins <= 0:
            return {"fillable": False, "vwap_px": 0.0, "depth_10bps": depth_10bps}

        vwap = cost / coins
        slip_bps = (abs(vwap - mid) / mid) * 10000.0
        return {
            "fillable": depth_10bps >= 15000.0 and slip_bps <= 10.0 and micro_eval["allow_resting_limit_fill"],
            "vwap_px": round(vwap, 6),
            "depth_10bps": round(depth_10bps, 2),
            "slip_bps": round(slip_bps, 2),
            "obi": micro_eval["obi"],
            "aligned_obi": micro_eval["aligned_obi"],
            "micro_px": micro_eval["micro_px"],
            "execution_score": micro_eval["execution_score"],
            "priority_boost": micro_eval["priority_boost"],
        }

    def _b58encode(self, b: bytes) -> str:
        alphabet = b"123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"
        n = int.from_bytes(b, "big")
        res = bytearray()
        while n > 0:
            n, r = divmod(n, 58)
            res.append(alphabet[r])
        for byte in b:
            if byte == 0:
                res.append(alphabet[0])
            else:
                break
        return res[::-1].decode("ascii")

    def _fetch_onchain_solana_pool_reserves(self, items: List[Dict[str, Any]]) -> Any:
        """
        Zero-Indexer-Lag (~30ms) On-Chain Solana Pool Reserve Decoder via Helius Frankfurt
        `getMultipleAccounts` at `processed` commitment. Decodes raw SPL & Token-2022 vault
        balances for PumpSwap (301B), Raydium CPMM (637B), and Raydium V4 (752B) pools.
        """
        import base64
        import struct

        px_map: Dict[str, float] = {}
        liq_map: Dict[str, float] = {}
        if not _HELIUS_KEY or not items:
            return px_map, liq_map

        rpc_url = f"https://mainnet.helius-rpc.com/?api-key={_HELIUS_KEY}"
        cache = getattr(self, "_solana_pool_vault_cache", None)
        if cache is None:
            cache = {}
            self._solana_pool_vault_cache = cache

        uncached = [x for x in items if x.get("pool_address") and x.get("pool_address") not in cache]
        if uncached:
            try:
                p_addrs = [x["pool_address"] for x in uncached[:20]]
                r_pools = (
                    self.http.post(
                        rpc_url,
                        json={
                            "jsonrpc": "2.0",
                            "id": 1,
                            "method": "getMultipleAccounts",
                            "params": [p_addrs, {"encoding": "base64", "commitment": "processed"}],
                        },
                        timeout=4,
                    ).json().get("result", {}).get("value")
                    or []
                )
                decoded_meta = []
                mint_addrs = []
                for x, acc in zip(uncached[:20], r_pools):
                    if not acc:
                        continue
                    raw = base64.b64decode(acc["data"][0])
                    if len(raw) == 301:  # PumpSwap AMM
                        m0, m1 = self._b58encode(raw[43:75]), self._b58encode(raw[75:107])
                        v0, v1 = self._b58encode(raw[139:171]), self._b58encode(raw[171:203])
                    elif len(raw) == 637:  # Raydium CPMM
                        v0, v1 = self._b58encode(raw[72:104]), self._b58encode(raw[104:136])
                        m0, m1 = self._b58encode(raw[168:200]), self._b58encode(raw[200:232])
                    elif len(raw) == 752:  # Raydium Liquidity Pool V4
                        v0, v1 = self._b58encode(raw[336:368]), self._b58encode(raw[368:400])
                        m0, m1 = self._b58encode(raw[400:432]), self._b58encode(raw[432:464])
                    else:
                        continue
                    decoded_meta.append((x, m0, m1, v0, v1))
                    mint_addrs.extend([m0, m1])

                if mint_addrs:
                    r_mints = (
                        self.http.post(
                            rpc_url,
                            json={
                                "jsonrpc": "2.0",
                                "id": 2,
                                "method": "getMultipleAccounts",
                                "params": [mint_addrs, {"encoding": "base64", "commitment": "processed"}],
                            },
                            timeout=4,
                        ).json().get("result", {}).get("value")
                        or []
                    )
                    for idx, (x, m0, m1, v0, v1) in enumerate(decoded_meta):
                        am0, am1 = r_mints[2 * idx], r_mints[2 * idx + 1]
                        if not am0 or not am1:
                            continue
                        d0 = base64.b64decode(am0["data"][0])[44]
                        d1 = base64.b64decode(am1["data"][0])[44]
                        t_addr = x["token_address"]
                        if m0 == t_addr:
                            tok_v, q_v, tok_d, q_d, q_m = v0, v1, d0, d1, m1
                        else:
                            tok_v, q_v, tok_d, q_d, q_m = v1, v0, d1, d0, m0
                        if q_m.startswith("So111111"):
                            q_type = "SOL"
                        elif q_m.startswith(("EPjFWdd5", "Es9vMFrz", "USD1ttGY")):
                            q_type = "USD"
                        else:
                            continue
                        cache[x["pool_address"]] = {
                            "token_address": t_addr,
                            "tok_vault": tok_v,
                            "quote_vault": q_v,
                            "tok_dec": tok_d,
                            "quote_dec": q_d,
                            "quote_type": q_type,
                        }
            except Exception:
                pass

        cached_items = [cache[x["pool_address"]] for x in items if x.get("pool_address") in cache]
        if not cached_items:
            return px_map, liq_map

        try:
            vault_list = []
            for ci in cached_items:
                vault_list.extend([ci["tok_vault"], ci["quote_vault"]])
            r_v = (
                self.http.post(
                    rpc_url,
                    json={
                        "jsonrpc": "2.0",
                        "id": 3,
                        "method": "getMultipleAccounts",
                        "params": [vault_list, {"encoding": "base64", "commitment": "processed"}],
                    },
                    timeout=3,
                ).json().get("result", {}).get("value")
                or []
            )
            sol_px = float(self.live_mids.get("SOL") or 92.0)
            for idx, ci in enumerate(cached_items):
                av0, av1 = r_v[2 * idx], r_v[2 * idx + 1]
                if not av0 or not av1:
                    continue
                tok_raw = struct.unpack_from("<Q", base64.b64decode(av0["data"][0]), 64)[0]
                q_raw = struct.unpack_from("<Q", base64.b64decode(av1["data"][0]), 64)[0]
                tok_ui = tok_raw / (10 ** ci["tok_dec"])
                q_ui = q_raw / (10 ** ci["quote_dec"])
                if tok_ui <= 0 or q_ui <= 0:
                    continue
                q_px = sol_px if ci["quote_type"] == "SOL" else 1.0
                px_usd = (q_ui * q_px) / tok_ui
                liq_usd = 2.0 * q_ui * q_px
                t_addr = ci["token_address"]
                px_map[t_addr] = px_usd
                px_map[t_addr.lower()] = px_usd
                liq_map[t_addr] = liq_usd
                liq_map[t_addr.lower()] = liq_usd
        except Exception:
            pass
        return px_map, liq_map

    def _refresh_spot_prices_on_push(self, state: Dict[str, Any]) -> bool:
        """
        Triggered immediately when Solana `logsSubscribe` or Base `newHeads` pushes an on-chain swap/block event:
          - Primary (~30ms, 0ms indexer lag): Direct Helius Frankfurt `getMultipleAccounts` (`commitment: "processed"`)
            vault reserve decoding (`R_SOL / R_TOKEN * P_SOL`).
          - Fallback: DexScreener REST API for non-standard quote mints or Base L2 tokens.
        """
        now = time.time()
        if now - self.last_spot_dex_push_ts < 1.0:
            return False
        self.last_spot_dex_push_ts = now

        spot_positions = state.get("spot_positions") or {}
        hft_positions = state.get("hft_positions") or {}
        spot_limits = state.get("spot_resting_limit_orders") or {}
        balances = state.get("balances") or {}
        addrs = (
            list(spot_positions.keys())
            + [k for k, v in hft_positions.items() if v.get("scalp_type") != "L2_OFI_SCALP" and not str(k).startswith("L2:")]
            + [lim.get("token_address") for lim in spot_limits.values() if lim.get("token_address")]
        )
        if not addrs:
            return False

        sol_items = [
            v for v in list(spot_positions.values()) + list(hft_positions.values()) + list(spot_limits.values())
            if v.get("chain") == "solana" and v.get("pool_address") and v.get("token_address")
        ]
        px_map, liq_map = self._fetch_onchain_solana_pool_reserves(sol_items)

        missing_addrs = [a for a in addrs if a not in px_map and a.lower() not in px_map]
        if missing_addrs:
            try:
                url = f"https://api.dexscreener.com/latest/dex/tokens/{','.join(missing_addrs[:25])}"
                data = self.http.get(url, timeout=6).json() or {}
                for pair in data.get("pairs") or []:
                    b_addr = (pair.get("baseToken") or {}).get("address")
                    px = pair.get("priceUsd")
                    liq = (pair.get("liquidity") or {}).get("usd")
                    if b_addr and px and b_addr not in px_map:
                        px_map[b_addr] = float(px)
                        px_map[b_addr.lower()] = float(px)
                        liq_map[b_addr] = float(liq or 100000.0)
                        liq_map[b_addr.lower()] = float(liq or 100000.0)
            except Exception:
                if not px_map:
                    return False

        changed = False
        self._update_cross_chain_sol_impulse()

        # 0. Update open Solana Sub-Slot HFT Scalps on every 3s Solana WS push (`rust_evaluate_hft_scalp_tick`)
        for h_addr, h_pos in list(hft_positions.items()):
            cur_px = px_map.get(h_addr) or px_map.get(h_addr.lower())
            if not cur_px:
                continue
            h_pos["current_px_usd"] = cur_px
            entry_px = max(float(h_pos["entry_px_usd"]), 1e-12)
            peak_px = max(float(h_pos.get("peak_px_usd") or entry_px), cur_px)
            h_pos["peak_px_usd"] = peak_px
            gain = (cur_px - entry_px) / entry_px
            h_pos["gain_pct"] = round(gain * 100.0, 2)
            h_pos["peak_gain_pct"] = round(((peak_px - entry_px) / entry_px) * 100.0, 2)
            h_pos["current_value_usd"] = round(float(h_pos["remaining_cost_usd"]) * (1.0 + gain), 2)
            h_pos["unrealized_pnl_usd"] = round(h_pos["current_value_usd"] - float(h_pos["remaining_cost_usd"]), 2)
            hold_secs = max(0.0, now - float(h_pos.get("opened_at_epoch") or now))
            h_pos["hold_seconds"] = round(hold_secs, 1)
            changed = True

            hft_res = self.rust_core.lib.rust_evaluate_hft_scalp_tick(
                entry_px,
                cur_px,
                peak_px,
                float(h_pos.get("stop_loss_px_usd") or (entry_px * 0.962)),
                float(h_pos["remaining_cost_usd"]),
                liq_map.get(h_addr, float(h_pos.get("liquidity_usd") or 150000.0)),
                hold_secs,
                float(h_pos.get("max_hold_seconds") or 900.0),
                1 if h_pos.get("wave_tp_triggered") else 0,
                self.sol_perp_3s_impulse_pct,
                self.sol_perp_l2_obi,
            )
            h_pos["stop_loss_px_usd"] = hft_res.new_stop_loss_px

            if hft_res.action_code != 0 and hft_res.fraction_to_sell > 0.0:
                frac = float(hft_res.fraction_to_sell)
                cost_sold = round(float(h_pos["remaining_cost_usd"]) * frac, 2)
                fee_u = round(hft_res.fee_and_jito_usd, 2)
                pnl = round(hft_res.net_realized_pnl_usd, 2)
                proceeds = round(max(0.0, cost_sold + pnl), 2)
                h_pos["remaining_cost_usd"] = round(max(0.0, float(h_pos["remaining_cost_usd"]) - cost_sold), 2)
                balances["hft_cash_usd"] = round(float(balances.get("hft_cash_usd") or 0.0) + proceeds, 2)
                balances["hft_invested_usd"] = round(max(0.0, float(balances.get("hft_invested_usd") or 0.0) - cost_sold), 2)
                balances["realized_pnl_usd"] = round(float(balances.get("realized_pnl_usd") or 0.0) + pnl, 2)
                if hft_res.action_code == 1:
                    h_pos["wave_tp_triggered"] = True
                    act_label = "WS_HFT_WAVE_TP_60PCT"
                elif hft_res.action_code == 3:
                    hft_positions.pop(h_addr, None)
                    act_label = "WS_HFT_CROSS_CHAIN_SOL_DUMP_EJECT"
                else:
                    hft_positions.pop(h_addr, None)
                    act_label = "WS_HFT_SCALP_EXIT"
                if frac >= 0.99 or h_pos["remaining_cost_usd"] <= 1.0:
                    hft_positions.pop(h_addr, None)
                # Easley, Lopez de Prado & O'Hara (2012) VPIN Flow Toxicity 1-Strike 24h Quarantine
                if pnl <= 0.0:
                    state.setdefault("hft_token_cooldowns", {})[h_addr] = now + 86400.0
                    strikes = state.setdefault("hft_token_strikes", {})
                    strikes[h_addr] = int(strikes.get(h_addr) or 0) + 1
                    bought_once = state.setdefault("tokens_bought_once", [])
                    if strikes[h_addr] >= 2 and h_addr not in bought_once:
                        bought_once.append(h_addr)
                state.setdefault("trade_log", []).append({
                    "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                    "mode": state.get("mode", "PAPER"),
                    "engine": "HFT_ENGINE",
                    "action": act_label,
                    "symbol": h_pos.get("symbol"),
                    "fee_paid_usd": fee_u,
                    "realized_pnl_usd": pnl,
                    "hold_seconds": h_pos["hold_seconds"],
                })

        # 1. Update open Solana & Base Spot positions + check Stage-1.5 Winner Profit Lock, TP1 (+80%), TP2 (+200%), SL
        for t_addr, pos in list(spot_positions.items()):
            cur_px = px_map.get(t_addr) or px_map.get(t_addr.lower())
            if not cur_px:
                continue
            pos["current_px_usd"] = cur_px
            entry_px = float(pos["entry_px_usd"])
            prev_peak_gain_pct = float(pos.get("peak_gain_pct") or 0.0)
            implied_prev_peak_px = entry_px * (1.0 + prev_peak_gain_pct / 100.0)
            peak_px = max(float(pos.get("peak_px_usd") or entry_px), implied_prev_peak_px, cur_px)
            pos["peak_px_usd"] = peak_px
            gain = (cur_px - entry_px) / max(entry_px, 1e-12)
            peak_gain = max(prev_peak_gain_pct / 100.0, (peak_px - entry_px) / max(entry_px, 1e-12))
            pos["gain_pct"] = round(gain * 100.0, 2)
            pos["peak_gain_pct"] = round(peak_gain * 100.0, 2)
            pos["current_value_usd"] = round(float(pos["remaining_cost_usd"]) * (1.0 + gain), 2)
            pos["unrealized_pnl_usd"] = round(pos["current_value_usd"] - float(pos["remaining_cost_usd"]), 2)
            pos["hold_hours"] = round((now - float(pos.get("opened_at_epoch") or now)) / 3600.0, 2)

            # V5.2 Upgrade C: Spot Stage-1.5 Winner Profit Lock (+18% Peak Gain -> +3.5% Guaranteed Floor; +35% -> 0.84x Peak Trail)
            cur_sl_px = float(pos.get("stop_loss_35pct_px_usd") or (entry_px * 0.82))
            if pos["peak_gain_pct"] >= 18.0:
                lock_floor_px = round(entry_px * 1.035, 10)
                if lock_floor_px > cur_sl_px:
                    cur_sl_px = lock_floor_px
                pos["stage_1_5_winner_lock_triggered"] = True
                pos["winner_lock_floor_px_usd"] = lock_floor_px
            if pos["peak_gain_pct"] >= 35.0:
                trail_84_px = round(peak_px * 0.84, 10)
                if trail_84_px > cur_sl_px:
                    cur_sl_px = trail_84_px
                pos["stage_2_peak_trail_82pct_triggered"] = True
            pos["stop_loss_35pct_px_usd"] = cur_sl_px
            changed = True

            # HFT Sub-Slot & Cross-Chain Lead-Lag Check in Native Rust (`rust_evaluate_hft_scalp_tick`)
            self._update_cross_chain_sol_impulse()
            hold_secs = max(0.0, now - float(pos.get("opened_at_epoch") or now))
            hft_res = self.rust_core.lib.rust_evaluate_hft_scalp_tick(
                entry_px,
                cur_px,
                peak_px,
                cur_sl_px,
                float(pos["remaining_cost_usd"]),
                liq_map.get(t_addr, float(pos.get("liquidity_usd") or 120000.0)),
                hold_secs,
                300.0,
                1 if pos.get("hft_wave_tp_triggered") else 0,
                self.sol_perp_3s_impulse_pct,
                self.sol_perp_l2_obi,
            )
            if hft_res.action_code in (1, 3) and float(pos["remaining_cost_usd"]) >= 25.0:
                frac_hft = float(hft_res.fraction_to_sell)
                cost_sold = round(float(pos["remaining_cost_usd"]) * frac_hft, 2)
                fee_u = round(hft_res.fee_and_jito_usd, 2)
                pnl = round(hft_res.net_realized_pnl_usd, 2)
                proceeds = round(cost_sold + pnl, 2)
                if hft_res.action_code == 1:
                    pos["hft_wave_tp_triggered"] = True
                    pos["remaining_cost_usd"] = round(float(pos["remaining_cost_usd"]) - cost_sold, 2)
                    act_label = "HFT_SLOT0_WAVE_TP_60PCT_AT_8_5PCT"
                else:
                    spot_positions.pop(t_addr, None)
                    act_label = "HFT_CROSS_CHAIN_SOL_DUMP_FRONT_RUN_EJECT"
                balances["spot_cash_usd"] = round(balances.get("spot_cash_usd", 0.0) + proceeds, 2)
                balances["spot_invested_usd"] = round(max(0.0, balances.get("spot_invested_usd", 0.0) - cost_sold), 2)
                balances["realized_pnl_usd"] = round(balances.get("realized_pnl_usd", 0.0) + pnl, 2)
                state.setdefault("trade_log", []).append({
                    "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                    "mode": state.get("mode", "PAPER"),
                    "engine": "SPOT_ENGINE_HFT_JITO_FRA",
                    "action": act_label,
                    "symbol": pos.get("symbol"),
                    "fee_paid_usd": fee_u,
                    "realized_pnl_usd": pnl,
                    "sol_perp_3s_impulse_pct": self.sol_perp_3s_impulse_pct,
                    "sol_perp_l2_obi": self.sol_perp_l2_obi,
                })
                if hft_res.action_code == 3:
                    continue

            # Check TP0 (+22% -> lock 40% into strength) and TP1 (+55% -> lock 50% of remaining) on real-time push
            if gain >= 0.22 and not pos.get("tp0_triggered"):
                pos["tp0_triggered"] = True
                cost_sold = round(float(pos["remaining_cost_usd"]) * 0.40, 2)
                gross_proc = round(cost_sold * (1.0 + gain), 2)
                fee_u = round(gross_proc * 0.0055 + 0.12, 2)
                proceeds = round(gross_proc - fee_u, 2)
                pnl = round(proceeds - cost_sold, 2)
                pos["remaining_cost_usd"] = round(float(pos["remaining_cost_usd"]) - cost_sold, 2)
                balances["spot_cash_usd"] = round(balances.get("spot_cash_usd", 0.0) + proceeds, 2)
                balances["spot_invested_usd"] = round(max(0.0, balances.get("spot_invested_usd", 0.0) - cost_sold), 2)
                balances["realized_pnl_usd"] = round(balances.get("realized_pnl_usd", 0.0) + pnl, 2)
                state.setdefault("trade_log", []).append({
                    "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                    "mode": state.get("mode", "PAPER"),
                    "engine": "WS_SOL_BASE_PUSH_S7",
                    "action": "WS_SPOT_TP0_22PCT_LOCK",
                    "symbol": pos.get("symbol"),
                    "fee_paid_usd": fee_u,
                    "realized_pnl_usd": pnl,
                })

            if gain >= 0.55 and not pos.get("tp1_triggered"):
                pos["tp1_triggered"] = True
                cost_sold = round(float(pos["remaining_cost_usd"]) * 0.50, 2)
                gross_proc = round(cost_sold * (1.0 + gain), 2)
                fee_u = round(gross_proc * 0.0055 + 0.12, 2)
                proceeds = round(gross_proc - fee_u, 2)
                pnl = round(proceeds - cost_sold, 2)
                pos["remaining_cost_usd"] = round(float(pos["remaining_cost_usd"]) - cost_sold, 2)
                balances["spot_cash_usd"] = round(balances.get("spot_cash_usd", 0.0) + proceeds, 2)
                balances["spot_invested_usd"] = round(max(0.0, balances.get("spot_invested_usd", 0.0) - cost_sold), 2)
                balances["realized_pnl_usd"] = round(balances.get("realized_pnl_usd", 0.0) + pnl, 2)
                state.setdefault("trade_log", []).append({
                    "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                    "mode": state.get("mode", "PAPER"),
                    "engine": "WS_SOL_BASE_PUSH_S7",
                    "action": "WS_SPOT_TP1_55PCT_LOCK",
                    "symbol": pos.get("symbol"),
                    "fee_paid_usd": fee_u,
                    "realized_pnl_usd": pnl,
                })

        # 2. Check Anti-Exhaustion Resting -12% Spot Pullback Limits on real-time push
        for t_addr, lim in list(spot_limits.items()):
            if t_addr in spot_positions or t_addr not in px_map:
                continue
            cur_px = px_map[t_addr]
            lim["current_px_usd"] = cur_px
            limit_px = float(lim.get("limit_entry_px_usd") or 0.0)
            bullet_u = float(lim.get("s6_dynamic_bullet_usd") or 125.0)
            if cur_px <= limit_px and balances.get("spot_cash_usd", 0.0) >= bullet_u + 300.0:
                amm_res = OrderbookFillVerifier.verify_amm_pool_fill(
                    spot_px_usd=cur_px,
                    total_liquidity_usd=liq_map.get(t_addr, 100000.0),
                    bullet_usd=bullet_u,
                    is_buy=True,
                    chain=lim.get("chain", "solana"),
                )
                if amm_res.get("fillable"):
                    eff_px = float(amm_res["effective_amm_fill_px_usd"])
                    spot_positions[t_addr] = {
                        "sleeve": "SLEEVE_3_SPOT_S6_CABAL",
                        "strategy_id": "S7_WS_PUSH_DIP_LIMIT_FILL",
                        "chain": lim.get("chain", "solana"),
                        "symbol": lim.get("symbol"),
                        "pair_name": lim.get("pair_name"),
                        "token_address": t_addr,
                        "pool_address": lim.get("pool_address"),
                        "entry_mode": "WS_ANTI_EXHAUSTION_12PCT_DIP_FILL",
                        "entry_px_usd": eff_px,
                        "current_px_usd": cur_px,
                        "peak_px_usd": cur_px,
                        "initial_cost_usd": bullet_u,
                        "remaining_cost_usd": bullet_u,
                        "current_value_usd": bullet_u,
                        "unrealized_pnl_usd": 0.0,
                        "gain_pct": 0.0,
                        "peak_gain_pct": 0.0,
                        "entry_liquidity_usd": liq_map.get(t_addr, 100000.0),
                        "cluster_id": lim.get("cluster_id"),
                        "cluster_score": lim.get("cluster_score", 85.0),
                        "tp1_80pct_px_usd": round(eff_px * 1.80, 10),
                        "tp2_200pct_px_usd": round(eff_px * 3.00, 10),
                        "stop_loss_35pct_px_usd": round(eff_px * 0.65, 10),
                        "time_stop_hours": 3.5,
                        "hold_hours": 0.0,
                        "tp1_triggered": False,
                        "tp2_triggered": False,
                        "copied_wallet": lim.get("copied_wallet"),
                        "opened_at_epoch": now,
                        "opened_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                    }
                    spot_limits.pop(t_addr, None)
                    balances["spot_cash_usd"] = round(balances.get("spot_cash_usd", 0.0) - bullet_u, 2)
                    balances["spot_invested_usd"] = round(balances.get("spot_invested_usd", 0.0) + bullet_u, 2)
                    changed = True

        return changed

    def _process_realtime_tick(self, trigger_spot_check: bool = False) -> None:
        now = time.time()
        if now - self.last_flush_ts < 0.15 or not os.path.exists(self.state_path):
            return
        self.last_flush_ts = now

        try:
            shm_state_p = "/dev/shm/q5_portfolio_state.json"
            target_p = shm_state_p if os.path.exists(shm_state_p) else self.state_path
            mtime_ns = os.stat(target_p).st_mtime_ns
            if getattr(self, "_cached_state_mtime_ns", 0) == mtime_ns and getattr(self, "_cached_state", None) is not None:
                state = self._cached_state
            else:
                with open(target_p, "rb") as f:
                    state = fast_loads(f.read())
                self._cached_state = state
                self._cached_state_mtime_ns = mtime_ns
        except Exception:
            return

        changed = self._evaluate_subsecond_l2_obi_hft(state)
        if trigger_spot_check:
            changed = self._refresh_spot_prices_on_push(state) or changed

        perp_positions = state.get("perp_positions") or {}
        resting_limits = state.get("perp_resting_limit_orders") or {}
        balances = state.get("balances") or {}

        for coin, pos in list(perp_positions.items()):
            if coin not in self.live_mids:
                continue
            mark_px = self.live_mids[coin]
            if mark_px <= 0:
                continue
            pos["mark_px"] = mark_px
            direction = 1.0 if pos["side"] == "LONG" else -1.0
            entry_px = float(pos["entry_px"])
            lev = float(pos["leverage"])
            margin_usd = float(pos["margin_usd"])
            price_chg_pct = ((mark_px - entry_px) / max(entry_px, 1e-9)) * direction
            margin_roi = price_chg_pct * lev
            pos["unrealized_pnl_usd"] = round(margin_usd * margin_roi, 2)
            pos["margin_roi_pct"] = round(margin_roi * 100.0, 2)
            changed = True

            tp1_px = pos.get("tp1_50pct_at_2_2_atr_px")
            atr_abs = (
                abs(float(tp1_px) - entry_px) / 2.2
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

            # V5.2 Upgrade B (Part 1): Pre-TP1 +1.3x ATR Step Ratchet (-2.8x ATR -> -0.8x ATR, cutting tail risk by 71%)
            if peak_atr_mult >= 1.3 and not pos.get("tp1_triggered"):
                step1_sl_px = round(entry_px - direction * (0.8 * atr_abs), 6)
                cur_sl = float(pos.get("stop_loss_px") or step1_sl_px)
                pos["stop_loss_px"] = round(max(cur_sl, step1_sl_px) if pos["side"] == "LONG" else min(cur_sl, step1_sl_px), 6)
                pos["step1_1_3_atr_ratchet_triggered"] = True
                pos["step1_sl_0_8_atr_px"] = step1_sl_px

            if tp1_px and not pos.get("tp1_triggered"):
                hit_tp1 = (mark_px >= float(tp1_px)) if pos["side"] == "LONG" else (mark_px <= float(tp1_px))
                if hit_tp1:
                    pos["tp1_triggered"] = True
                    trim_margin = round(margin_usd * 0.50, 2)
                    trim_notional = round(float(pos.get("notional_usd") or (margin_usd * lev)) * 0.50, 2)
                    tp1_fee_usd = round(trim_notional * 0.00045, 2)  # 4.5 bps HL Perp Taker Fee
                    gross_trim_pnl = round(pos["unrealized_pnl_usd"] * 0.50, 2)
                    trim_pnl = round(gross_trim_pnl - tp1_fee_usd, 2)
                    pos["fees_paid_usd"] = round(float(pos.get("fees_paid_usd") or 0.0) + tp1_fee_usd, 2)
                    pos["margin_usd"] = round(margin_usd - trim_margin, 2)
                    pos["notional_usd"] = round(pos["margin_usd"] * lev, 2)
                    pos["size_coins"] = round(pos["notional_usd"] / mark_px, 6)
                    pos["unrealized_pnl_usd"] = round(pos["unrealized_pnl_usd"] - gross_trim_pnl, 2)
                    if pos.get("breakeven_ratchet_at_0_3_atr_px"):
                        pos["stop_loss_px"] = pos["breakeven_ratchet_at_0_3_atr_px"]
                    balances["perp_cash_usd"] = round(balances.get("perp_cash_usd", 0.0) + trim_margin + trim_pnl, 2)
                    balances["perp_margin_used_usd"] = round(max(0.0, balances.get("perp_margin_used_usd", 0.0) - trim_margin), 2)
                    balances["realized_pnl_usd"] = round(balances.get("realized_pnl_usd", 0.0) + trim_pnl, 2)
                    state.setdefault("trade_log", []).append({
                        "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                        "mode": state.get("mode", "PAPER"),
                        "engine": "WS_SUBSECOND_STREAM_P7",
                        "action": "WS_TP1_50PCT_RATCHET_LOCK",
                        "coin": coin,
                        "mark_px": mark_px,
                        "gross_pnl_usd": gross_trim_pnl,
                        "fee_paid_usd": tp1_fee_usd,
                        "realized_pnl_usd": trim_pnl,
                    })

            # V5.2 Upgrade B (Part 2): Post-TP1 Continuous Stepped Runner Trail (0.85x ATR at >=3.8x ATR, else 1.4x ATR)
            if pos.get("tp1_triggered"):
                trail_mult = 0.85 if peak_atr_mult >= 3.8 else 1.4
                trail_sl_px = round(peak_favor_px - direction * (trail_mult * atr_abs), 6)
                be_px = float(pos.get("breakeven_ratchet_at_0_3_atr_px") or (entry_px + direction * 0.3 * atr_abs))
                cur_sl = float(pos.get("stop_loss_px") or be_px)
                if pos["side"] == "LONG":
                    pos["stop_loss_px"] = round(max(cur_sl, be_px, trail_sl_px), 6)
                else:
                    pos["stop_loss_px"] = round(min(cur_sl, be_px, trail_sl_px), 6)
                pos["runner_trail_sl_px"] = trail_sl_px

        import calendar
        cooldowns = state.setdefault("canceled_limit_cooldowns", {})
        for coin, lim in list(resting_limits.items()):
            if coin in perp_positions:
                resting_limits.pop(coin, None)
                changed = True
                continue
            if coin not in self.live_mids:
                continue
            mark_px = self.live_mids[coin]
            lim["current_mark_px"] = mark_px
            limit_px = float(lim["limit_px"])
            side = lim["side"]
            direction = 1.0 if side == "LONG" else -1.0

            q_ep = float(lim.get("queued_at_epoch") or 0.0)
            if q_ep <= 0.0:
                try:
                    q_ep = float(calendar.timegm(time.strptime(str(lim.get("queued_at") or ""), "%Y-%m-%dT%H:%M:%SZ")))
                except Exception:
                    q_ep = now - 7200.0
                lim["queued_at_epoch"] = q_ep
            lim["age_minutes"] = round((now - q_ep) / 60.0, 1)
            lim["expires_in_minutes"] = round(max(0.0, (5400.0 - (now - q_ep)) / 60.0), 1)
            if (now - q_ep) >= 5400.0:  # 90-minute TTL expired
                resting_limits.pop(coin, None)
                cooldowns[f"{coin}:{side}"] = now + 21600.0
                changed = True
                continue

            prev_best = float(lim.get("best_favorable_px_seen") or mark_px)
            best_fav = max(prev_best, mark_px) if side == "LONG" else min(prev_best, mark_px)
            lim["best_favorable_px_seen"] = best_fav
            runaway_pct = ((best_fav - limit_px) / max(limit_px, 1e-9)) * direction
            tp1_px = float(lim.get("tp1_50pct_at_2_2_atr_px") or 0.0)
            hit_tp1_without_fill = (
                (best_fav >= tp1_px) if (tp1_px > 0 and side == "LONG")
                else ((best_fav <= tp1_px) if (tp1_px > 0 and side == "SHORT") else False)
            )
            if runaway_pct >= 0.022 or hit_tp1_without_fill:
                resting_limits.pop(coin, None)
                cooldowns[f"{coin}:{side}"] = now + 21600.0
                changed = True
                continue

            crossed = (mark_px <= limit_px) if side == "LONG" else (mark_px >= limit_px)
            if crossed and balances.get("perp_cash_usd", 0.0) - float(lim["margin_usd"]) >= 300.0:
                notional = float(lim["margin_usd"]) * float(lim["volatility_scaled_leverage"])
                l2_res = self._check_l2_fillable(coin, is_buy=(side == "LONG"), notional_usd=notional)
                if l2_res["fillable"]:
                    fill_px = l2_res["vwap_px"] or limit_px
                    margin_u = float(lim["margin_usd"])
                    lev = float(lim["volatility_scaled_leverage"])
                    maker_fee_usd = round((margin_u * lev) * 0.00015, 2)  # 1.5 bps HL Maker Limit Fee
                    perp_positions[coin] = {
                        "sleeve": "SLEEVE_2_PERP_P6_ENSEMBLE",
                        "strategy_id": "P7_WS_SUBSECOND_LIMIT_FILL",
                        "coin": coin,
                        "side": side,
                        "execution_mode": "WS_L2_VERIFIED_PULLBACK_LIMIT_FILL",
                        "entry_px": fill_px,
                        "mark_px": mark_px,
                        "size_coins": round((margin_u * lev) / fill_px, 6),
                        "margin_usd": margin_u,
                        "leverage": lev,
                        "notional_usd": round(margin_u * lev, 2),
                        "fees_paid_usd": maker_fee_usd,
                        "unrealized_pnl_usd": 0.0,
                        "margin_roi_pct": 0.0,
                        "tp1_50pct_at_2_2_atr_px": lim.get("tp1_50pct_at_2_2_atr_px"),
                        "breakeven_ratchet_at_0_3_atr_px": lim.get("breakeven_ratchet_at_0_3_atr_px"),
                        "tp1_triggered": False,
                        "stop_loss_px": lim.get("stop_loss_px"),
                        "take_profit_px": lim.get("tp2_trail_target_px"),
                        "copied_from": lim.get("copied_from"),
                        "copied_from_label": lim.get("copied_from_label"),
                        "opened_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                    }
                    resting_limits.pop(coin, None)
                    balances["perp_cash_usd"] = round(balances.get("perp_cash_usd", 0.0) - margin_u - maker_fee_usd, 2)
                    balances["perp_margin_used_usd"] = round(balances.get("perp_margin_used_usd", 0.0) + margin_u, 2)
                    balances["realized_pnl_usd"] = round(balances.get("realized_pnl_usd", 0.0) - maker_fee_usd, 2)

        spot_limits = state.get("spot_resting_limit_orders") or {}
        for l_addr, s_lim in list(spot_limits.items()):
            sq_ep = float(s_lim.get("queued_at_epoch") or 0.0)
            if sq_ep <= 0.0:
                try:
                    sq_ep = float(calendar.timegm(time.strptime(str(s_lim.get("queued_at") or ""), "%Y-%m-%dT%H:%M:%SZ")))
                except Exception:
                    sq_ep = now - 3600.0
                s_lim["queued_at_epoch"] = sq_ep
            s_lim["age_minutes"] = round((now - sq_ep) / 60.0, 1)
            s_lim["expires_in_minutes"] = round(max(0.0, (2700.0 - (now - sq_ep)) / 60.0), 1)
            if (now - sq_ep) >= 2700.0:  # 45-minute Spot Limit TTL expired
                spot_limits.pop(l_addr, None)
                changed = True

        if changed:
            elapsed = max(time.time() - self.started_at, 1.0)
            total_ev = self.ticks_received + self.l2_updates_received + self.solana_slot_events + self.base_block_events
            merged_http_lat = dict((state.get("ws_stream_telemetry") or {}).get("http_keepalive_latency_ms") or {})
            merged_http_lat.update(self.http.get_latency_stats())
            def _mask(u: str) -> str:
                return u.split("?")[0] + "?api-key=***" if "?api-key=" in u else u

            state["ws_stream_telemetry"] = {
                "status": "CONNECTED_SUBSECOND_PUSH",
                "endpoints": [HL_WS_URL, _mask(self.active_solana_ws_url), BASE_WS_URL],
                "solana_failover_endpoints": [_mask(x) for x in SOLANA_WS_ENDPOINTS],
                "tcp_nodelay_enabled": True,
                "http_keepalive_latency_ms": merged_http_lat,
                "mids_ticks_received": self.ticks_received,
                "l2_book_updates_received": self.l2_updates_received,
                "whale_fills_pushed": self.whale_fills_received,
                "solana_slot_events_pushed": self.solana_slot_events,
                "latest_solana_slot": self.latest_solana_slot,
                "base_block_events_pushed": self.base_block_events,
                "latest_base_block": self.latest_base_block,
                "events_per_second": round(total_ev / elapsed, 1),
                "last_tick_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            }
            try:
                shm_books_payload = {
                    "updated_at_epoch": now,
                    "mids": self.live_mids,
                    "books": self.live_l2_books,
                }
                if orjson is not None:
                    raw_books = orjson.dumps(shm_books_payload)
                    raw_out = orjson.dumps(state, option=orjson.OPT_INDENT_2)
                else:
                    raw_books = json.dumps(shm_books_payload).encode("utf-8")
                    raw_out = json.dumps(state, indent=2).encode("utf-8")
                with open("/dev/shm/q5_live_l2_books.json.tmp", "wb") as bf:
                    bf.write(raw_books)
                os.replace("/dev/shm/q5_live_l2_books.json.tmp", "/dev/shm/q5_live_l2_books.json")
                uring_ns = self.rust_core.io_uring_write_state(self.state_path, raw_out)
                state["ws_stream_telemetry"]["io_uring_flush_ns"] = uring_ns
            except Exception:
                tmp_path = self.state_path + ".ws.tmp"
                with open(tmp_path, "w", encoding="utf-8") as f:
                    json.dump(state, f, indent=2)
                os.replace(tmp_path, self.state_path)

    async def stream_hyperliquid(self) -> None:
        while True:
            try:
                async with websockets.connect(HL_WS_URL, ping_interval=20, ping_timeout=15) as ws:
                    _set_ws_tcp_nodelay(ws)
                    await ws.send(json.dumps({"method": "subscribe", "subscription": {"type": "allMids"}}))
                    subscribed_l2_coins = set(WATCHED_L2_COINS)
                    for c in subscribed_l2_coins:
                        await ws.send(json.dumps({"method": "subscribe", "subscription": {"type": "l2Book", "coin": c}}))
                    subscribed_users = set()
                    for _, addr in TRACKED_WHALES_AND_VAULTS:
                        addr_l = addr.lower()
                        subscribed_users.add(addr_l)
                        await ws.send(json.dumps({"method": "subscribe", "subscription": {"type": "userFills", "user": addr_l}}))

                    last_watchlist_sync = 0.0
                    async for raw_msg in ws:
                        now_ws = time.time()
                        if now_ws - last_watchlist_sync > 60.0:
                            last_watchlist_sync = now_ws
                            wl_path = os.path.join(os.path.dirname(self.state_path), "watchlist.json")
                            if os.path.exists(wl_path):
                                try:
                                    with open(wl_path, "r", encoding="utf-8") as wf:
                                        wl = json.load(wf)
                                    for w in (wl.get("hyperliquid_traders") or {}).get("verified_whales") or []:
                                        w_addr = str(w.get("address") or "").lower()
                                        if w_addr and w_addr not in subscribed_users and len(subscribed_users) < 28:
                                            subscribed_users.add(w_addr)
                                            await ws.send(json.dumps({"method": "subscribe", "subscription": {"type": "userFills", "user": w_addr}}))
                                    # Dynamically hot-subscribe l2Book for any newly discovered Perp signal coins
                                    p6_ens = wl.get("strategy_p6_perp_ensemble") or {}
                                    for sig_item in (p6_ens.get("immediate_actionable_orders") or []) + (p6_ens.get("resting_pullback_limit_orders") or []):
                                        c_sym = sig_item.get("coin")
                                        if c_sym and c_sym not in subscribed_l2_coins and len(subscribed_l2_coins) < 45:
                                            subscribed_l2_coins.add(c_sym)
                                            await ws.send(json.dumps({"method": "subscribe", "subscription": {"type": "l2Book", "coin": c_sym}}))
                                except Exception:
                                    pass
                        msg = json.loads(raw_msg)
                        ch = msg.get("channel")
                        data = msg.get("data") or {}
                        if ch == "allMids":
                            for k, v in (data.get("mids") or {}).items():
                                if not str(k).startswith("@"):
                                    self.live_mids[k] = float(v)
                            self.ticks_received += 1
                            self._process_realtime_tick(trigger_spot_check=False)
                        elif ch == "l2Book":
                            c = data.get("coin")
                            if c:
                                self.live_l2_books[c] = data
                                self.l2_updates_received += 1
                                lvls = data.get("levels") or [[], []]
                                bids, asks = (lvls[0] or [])[:5], (lvls[1] or [])[:5]
                                if bids and asks:
                                    b_px, a_px = float(bids[0]["px"]), float(asks[0]["px"])
                                    if b_px > 0.0 and a_px > 0.0:
                                        mid_c = 0.5 * (b_px + a_px)
                                        self.live_mids[c] = mid_c
                                        b_u = sum(float(x["px"]) * float(x["sz"]) for x in bids)
                                        a_u = sum(float(x["px"]) * float(x["sz"]) for x in asks)
                                        if (b_u + a_u) > 0.0:
                                            obi_c = (b_u - a_u) / (b_u + a_u)
                                            h_arr = self.hft_l2_history.setdefault(c, [])
                                            h_arr.append((now_ws, mid_c, obi_c))
                                            if len(h_arr) > 80:
                                                self.hft_l2_history[c] = [x for x in h_arr if (now_ws - x[0]) <= 10.0]
                                self._process_realtime_tick(trigger_spot_check=False)
                        elif ch == "userFills":
                            if not data.get("isSnapshot"):
                                self.whale_fills_received += len(data.get("fills") or [])
            except Exception:
                await asyncio.sleep(2.0)

    async def stream_solana_cabal_logs(self) -> None:
        endpoint_idx = 0
        while True:
            ws_url = SOLANA_WS_ENDPOINTS[endpoint_idx % len(SOLANA_WS_ENDPOINTS)]
            self.active_solana_ws_url = ws_url
            ping_int = None if "publicnode.com" in ws_url else 30
            try:
                async with websockets.connect(ws_url, ping_interval=ping_int, ping_timeout=30) as ws:
                    _set_ws_tcp_nodelay(ws)
                    await ws.send(json.dumps({"jsonrpc": "2.0", "id": 999, "method": "slotSubscribe"}))
                    for idx, target in enumerate(TRACKED_SOLANA_CABAL_AND_POOLS):
                        sub = {
                            "jsonrpc": "2.0",
                            "id": idx + 1,
                            "method": "logsSubscribe",
                            "params": [{"mentions": [target]}, {"commitment": "processed"}],
                        }
                        await ws.send(json.dumps(sub))
                    while True:
                        raw_msg = await asyncio.wait_for(ws.recv(), timeout=25.0)
                        msg = json.loads(raw_msg)
                        method = msg.get("method")
                        if method == "logsNotification":
                            self.solana_slot_events += 1
                            ctx = ((msg.get("params") or {}).get("result") or {}).get("context") or {}
                            if ctx.get("slot"):
                                self.latest_solana_slot = int(ctx["slot"])
                            self._process_realtime_tick(trigger_spot_check=True)
                        elif method == "slotNotification":
                            self.solana_slot_events += 1
                            res = (msg.get("params") or {}).get("result") or {}
                            if res.get("slot"):
                                self.latest_solana_slot = int(res["slot"])
            except Exception:
                endpoint_idx = (endpoint_idx + 1) % len(SOLANA_WS_ENDPOINTS)
                await asyncio.sleep(1.5)

    async def stream_base_l2_blocks(self) -> None:
        while True:
            try:
                async with websockets.connect(BASE_WS_URL, ping_interval=20, ping_timeout=15) as ws:
                    _set_ws_tcp_nodelay(ws)
                    await ws.send(json.dumps({"jsonrpc": "2.0", "id": 1, "method": "eth_subscribe", "params": ["newHeads"]}))
                    async for raw_msg in ws:
                        msg = json.loads(raw_msg)
                        if msg.get("method") == "eth_subscription":
                            self.base_block_events += 1
                            res = ((msg.get("params") or {}).get("result") or {})
                            num_hex = res.get("number")
                            if num_hex:
                                self.latest_base_block = int(num_hex, 16)
                            self._process_realtime_tick(trigger_spot_check=True)
            except Exception:
                await asyncio.sleep(3.0)

    def _warmup_http_keepalive_pool(self) -> None:
        warmup_targets = [
            ("POST", "https://api.hyperliquid.xyz/info", {"type": "allMids"}),
            ("GET", "https://api.dexscreener.com/token-boosts/top/v1", None),
            ("POST", "https://frankfurt.mainnet.block-engine.jito.wtf/api/v1/bundles", {"jsonrpc": "2.0", "id": 1, "method": "getTipAccounts", "params": []}),
            (
                "POST",
                f"https://mainnet.helius-rpc.com/?api-key={_HELIUS_KEY}" if _HELIUS_KEY else "https://solana-rpc.publicnode.com",
                {"jsonrpc": "2.0", "id": 1, "method": "getSlot"},
            ),
            ("POST", "https://base-rpc.publicnode.com", {"jsonrpc": "2.0", "id": 1, "method": "eth_blockNumber", "params": []}),
        ]
        for method, url, payload in warmup_targets:
            try:
                if method == "GET":
                    self.http.get(url, timeout=6)
                    self.http.get(url, timeout=6)
                else:
                    self.http.post(url, json=payload, timeout=6)
                    if "jito.wtf" not in url:
                        self.http.post(url, json=payload, timeout=6)
            except Exception:
                pass

    async def stream_telegram_commands(self) -> None:
        from config import AppConfig
        from engines.copy_engine import CopyTradingEngine
        cfg = AppConfig()
        while True:
            try:
                await asyncio.to_thread(
                    default_telegram_notifier.poll_commands_once,
                    lambda: CopyTradingEngine(state_path=self.state_path, config=cfg).get_portfolio_summary(),
                )
            except Exception:
                pass
            await asyncio.sleep(3.0)

    async def run_forever(self) -> None:
        print("Starting Multi-Chain Push WebSocket Engine (Hyperliquid + Solana Helius + Base + Telegram Bot)...")
        await asyncio.to_thread(self._warmup_http_keepalive_pool)
        await asyncio.gather(
            self.stream_hyperliquid(),
            self.stream_solana_cabal_logs(),
            self.stream_base_l2_blocks(),
            self.stream_telegram_commands(),
        )


if __name__ == "__main__":
    streamer = MultiChainPushStreamer()
    if uvloop is not None:
        uvloop.run(streamer.run_forever())
    else:
        asyncio.run(streamer.run_forever())
