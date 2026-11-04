import asyncio
import math
import logging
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
except ImportError:
    orjson = None


def fast_loads(raw: Any) -> Any:
    return orjson.loads(raw) if orjson is not None else json.loads(raw)

try:
    import uvloop
except ImportError:
    uvloop = None  # type: ignore

from core.state_store import publish_portfolio_state, realtime_transaction
from core.guards import OrderbookFillVerifier
from core.rust_ffi import Web3QuantRustCore as QuantumV5RustBridge
from network.http_client import HttpSession
from network.solana_onchain_oracle import SolanaOnChainOracle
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
        self.solana_oracle = SolanaOnChainOracle(self.http)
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
        self._tick_task = None
        self._spot_tick_pending = False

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
        perp_positions = state.setdefault("perp_positions", {})
        balances = state.setdefault("balances", {})
        cooldowns = state.setdefault("hft_token_cooldowns", {})
        for ck, exp_t in list(cooldowns.items()):
            if now > float(exp_t):
                cooldowns.pop(ck, None)

        # 1. Sample live L2 microstructure across all watched orderbooks
        snap_map: Dict[str, Dict[str, float]] = {}
        for coin, book in list(self.live_l2_books.items()):
            age = now - float(book.get("time") or 0.0) / 1000.0
            if not -2.0 <= age <= 10.0:
                continue
            lvls = book.get("levels") or [[], []]
            if len(lvls) != 2:
                continue
            bids, asks = (lvls[0] or [])[:5], (lvls[1] or [])[:5]
            if not bids or not asks:
                continue
            hist = self.hft_l2_history.setdefault(coin, [])
            self.hft_l2_history[coin] = [x for x in hist if (now - x[0]) <= 10.0]
            hist = self.hft_l2_history[coin]
            result = self.rust_core.evaluate_l2_hft_entry(bids, asks, hist[0][1] if hist else 0.0, len(hist))
            if result.mid <= 0:
                continue
            snap_map[coin] = {name: getattr(result, name) for name in
                              ("mid", "spread_bps", "depth_usd", "obi_5", "micro_edge_bps", "vel_8s_bps")}
            snap_map[coin].update(samples=len(hist), decision=result)

        changed = False

        # 2. Mark-to-market & sub-minute exit evaluation for open L2_OFI_SCALP positions
        for h_key, h_pos in list(hft_positions.items()):
            if h_pos.get("scalp_type") != "L2_OFI_SCALP":
                continue
            coin = h_pos.get("coin") or h_key.replace("L2:", "")
            snap = snap_map.get(coin)
            if snap is None:
                continue
            cur_px = snap["mid"]
            if cur_px <= 0.0:
                continue

            h_pos["current_px_usd"] = round(cur_px, 6)
            entry_px = max(float(h_pos["entry_px_usd"]), 1e-9)
            side = h_pos.get("side", "LONG")
            side_sign = 1.0 if side == "LONG" else -1.0
            lev = float(h_pos.get("leverage") or 4.0)
            rem_cost = float(h_pos.get("remaining_cost_usd") or 200.0)
            hold_secs = max(0.0, now - float(h_pos.get("opened_at_epoch") or now))
            result = self.rust_core.lib.rust_evaluate_l2_hft_tick(
                int(side_sign), entry_px, cur_px, float(h_pos.get("peak_raw_move") or 0.0),
                float(h_pos.get("stop_loss_px_usd") or 0.0), rem_cost, lev, hold_secs,
                float(h_pos.get("max_hold_seconds") or 180.0), int(bool(h_pos.get("wave_tp_triggered"))), snap["obi_5"])
            if result.action_code < 0:
                continue
            h_pos.update(peak_raw_move=result.peak_move, peak_px_usd=round(result.peak_px, 6),
                         gain_pct=result.gain_pct, peak_gain_pct=result.peak_gain_pct,
                         unrealized_pnl_usd=result.upnl, current_value_usd=result.value,
                         hold_seconds=round(hold_secs, 1), stop_loss_px_usd=result.stop)
            changed = True
            frac = result.fraction
            if frac > 0.0:
                act_label = {1: "WS_HFT_MICRO_TP_60PCT", 2: "WS_HFT_RUNNER_TRAIL_EXIT",
                             3: "WS_HFT_OBI_FLIP_PROFIT_LOCK", 4: "WS_HFT_SCALP_EXIT"}[result.action_code]
                if result.action_code == 1:
                    h_pos["wave_tp_triggered"] = True
                cost_sold, fee_u, pnl, proceeds = result.cost_sold, result.fee, result.pnl, result.proceeds
                h_pos["remaining_cost_usd"] = result.remaining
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
                    h_key in hft_positions or h_key in cooldowns or coin in perp_positions
                ):
                    continue
                decision = snap["decision"]
                if decision.action_code:
                    candidates.append((decision.score, coin, snap))

            candidates.sort(key=lambda x: x[0], reverse=True)
            for score, coin, snap in candidates:
                if len(hft_positions) >= 3 or float(balances.get("hft_cash_usd") or 0.0) < 600.0:
                    break
                h_key = f"L2:{coin}"
                decision = snap["decision"]
                side = "LONG" if decision.action_code > 0 else "SHORT"
                entry_px = decision.mid
                bullet_u, lev = decision.bullet_usd, 4.0
                if bullet_u <= 0 or float(balances.get("hft_cash_usd") or 0.0) - bullet_u - decision.entry_fee < 300.0:
                    continue
                entry_fee_u, tp_px, sl_px = decision.entry_fee, decision.tp_px, decision.sl_px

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
                result = self.rust_core.evaluate_l2_hft_entry(bids, asks, 0.0, 0)
                self.sol_perp_l2_obi = result.obi_5

    def _check_l2_fillable(self, coin: str, is_buy: bool, notional_usd: float) -> Dict[str, Any]:
        book = self.live_l2_books.get(coin)
        if not book:
            return {"fillable": False, "vwap_px": 0.0, "depth_10bps": 0.0}
        levels = book.get("levels") or [[], []]
        bids, asks = levels[0] or [], levels[1] or []
        if not bids or not asks:
            return {"fillable": False, "vwap_px": 0.0, "depth_10bps": 0.0}

        import ctypes
        def array(levels, key):
            return (ctypes.c_double * len(levels))(*(float(x[key]) for x in levels))
        result = self.rust_core.lib.rust_walk_l2_book(
            int(is_buy), notional_usd, array(bids, "px"), array(bids, "sz"), len(bids),
            array(asks, "px"), array(asks, "sz"), len(asks), 10.0, 15000.0, 0.0, 0.0)
        return {"fillable": bool(result.fillable), "vwap_px": result.raw_vwap_px,
                "depth_10bps": result.opposing_depth_10bps_usd, "slip_bps": result.slippage_bps,
                "obi": result.obi, "aligned_obi": result.aligned_obi,
                "micro_px": result.micro_px, "execution_score": result.execution_score}

    def _fetch_spot_prices(self, state):
        spot_positions = state.get("spot_positions") or {}
        hft_positions = state.get("hft_positions") or {}
        spot_limits = state.get("spot_resting_limit_orders") or {}
        balances = state.setdefault("balances", {})
        addrs = (
            list(spot_positions.keys())
            + [k for k, v in hft_positions.items() if v.get("scalp_type") != "L2_OFI_SCALP" and not str(k).startswith("L2:")]
            + [lim.get("token_address") for lim in spot_limits.values() if lim.get("token_address")]
        )
        if not addrs:
            return {}, {}

        sol_items = [
            v for v in list(spot_positions.values()) + list(hft_positions.values()) + list(spot_limits.values())
            if v.get("chain") == "solana" and v.get("pool_address") and v.get("token_address")
        ]
        sol_px = float(self.live_mids.get("SOL") or 92.0)
        px_map, liq_map, _ = self.solana_oracle.fetch_live_onchain_tape(sol_items, sol_price_usd=sol_px)

        expected_pools = {
            v["token_address"]: v["pool_address"]
            for v in sol_items
            if v.get("token_address") and v.get("pool_address")
        }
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
                        if b_addr in expected_pools and pair.get("pairAddress") != expected_pools[b_addr]:
                            continue
                        px_map[b_addr] = float(px)
                        px_map[b_addr.lower()] = float(px)
                        liq_map[b_addr] = float(liq or 100000.0)
                        liq_map[b_addr.lower()] = float(liq or 100000.0)
            except Exception:
                if not px_map:
                    return {}, {}

        return px_map, liq_map

    def _refresh_spot_prices_on_push(self, state, prices=None):
        if prices is None:
            return False
        px_map, liq_map = prices
        now = time.time()
        spot_positions = state.get("spot_positions") or {}
        hft_positions = state.get("hft_positions") or {}
        spot_limits = state.get("spot_resting_limit_orders") or {}
        balances = state.setdefault("balances", {})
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
            if hft_res.action_code == -9:
                continue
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

            result = self.rust_core.lib.rust_evaluate_spot_tick(
                int(pos.get("chain", "solana") == "solana"), entry_px, cur_px,
                peak_px, pos["peak_gain_pct"], float(pos.get("stop_loss_35pct_px_usd") or 0),
                float(pos["remaining_cost_usd"]), float(pos.get("entry_liquidity_usd") or 0),
                float(liq_map.get(t_addr, 0)), pos["hold_hours"],
                int(bool(pos.get("tp0_triggered"))), int(bool(pos.get("tp1_triggered"))),
                int(bool(pos.get("tp2_triggered"))),
                int(bool(pos.get("stage_1_5_winner_lock_triggered"))),
                int(bool(pos.get("stage_2_peak_trail_82pct_triggered"))),
            )
            if result.action_code == -9:
                continue
            pos["stop_loss_35pct_px_usd"] = result.new_stop_loss_px_usd
            pos["stage_1_5_winner_lock_triggered"] = bool(result.stage1_5_locked)
            pos["stage_2_peak_trail_82pct_triggered"] = bool(result.stage2_locked)
            changed = True
            if result.action_code and result.fraction_to_sell > 0:
                cost_sold = round(result.cost_sold_usd, 2)
                proceeds = round(result.net_proceeds_usd, 2)
                pnl = round(proceeds - cost_sold, 2)
                pos["remaining_cost_usd"] = round(float(pos["remaining_cost_usd"]) - cost_sold, 2)
                chain_key = "spot_solana_cash_usd" if pos.get("chain", "solana") == "solana" else "spot_base_cash_usd"
                balances[chain_key] = round(float(balances.get(chain_key) or 0) + proceeds, 2)
                balances["spot_cash_usd"] = round(float(balances.get("spot_cash_usd") or 0) + proceeds, 2)
                balances["spot_invested_usd"] = round(float(balances.get("spot_invested_usd") or 0) - cost_sold, 2)
                balances["realized_pnl_usd"] = round(float(balances.get("realized_pnl_usd") or 0) + pnl, 2)
                if result.action_code in (1, 2, 3):
                    pos[f"tp{result.action_code - 1}_triggered"] = True
                if result.fraction_to_sell >= 1:
                    spot_positions.pop(t_addr, None)
                state.setdefault("trade_log", []).append({
                    "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                    "mode": state.get("mode", "PAPER"), "engine": "SPOT_ENGINE",
                    "action": f"WS_SPOT_EXIT_{result.action_code}", "symbol": pos.get("symbol"),
                    "fee_paid_usd": round(result.sell_fee_usd, 2), "realized_pnl_usd": pnl,
                })

        # Resting spot entries are owned by CopyTradingEngine (security and budget gates).

        return changed

    def _schedule_realtime_tick(self, trigger_spot_check=False):
        # Called only by the event loop. Coalesce bursts; never queue tick workers.
        self._spot_tick_pending |= trigger_spot_check
        if self._tick_task is not None and not self._tick_task.done():
            return
        spot = self._spot_tick_pending
        self._spot_tick_pending = False
        self._tick_task = asyncio.create_task(self._run_tick(spot))

    async def _run_tick(self, spot):
        worker = asyncio.create_task(asyncio.to_thread(self._process_realtime_tick, spot))
        try:
            await asyncio.shield(worker)
        except asyncio.CancelledError:
            # Cancelling to_thread cannot stop its thread: keep the guard until it exits.
            await worker
            raise
        except Exception:
            logging.getLogger(__name__).exception("Realtime tick failed")

    @staticmethod
    def _read_json(path):
        try:
            with open(path, "rb") as handle:
                return fast_loads(handle.read())
        except (OSError, ValueError):
            return {}

    def _process_realtime_tick(self, trigger_spot_check=False):
        prices = None
        if trigger_spot_check and time.time() - self.last_spot_dex_push_ts >= 1.0:
            self.last_spot_dex_push_ts = time.time()
            prices = self._fetch_spot_prices(self._read_json(self.state_path))
        self._apply_realtime_tick(prices)

    @realtime_transaction
    def _apply_realtime_tick(self, prices=None):
        now = time.time()
        if now - self.last_flush_ts < 0.15 or not os.path.exists(self.state_path):
            return
        self.last_flush_ts = now

        try:
            with open(self.state_path, "rb") as f:
                state = fast_loads(f.read())
        except Exception:
            return

        changed = self._evaluate_subsecond_l2_obi_hft(state)
        if prices is not None:
            changed = self._refresh_spot_prices_on_push(state, prices) or changed

        perp_positions = state.setdefault("perp_positions", {})
        resting_limits = state.setdefault("perp_resting_limit_orders", {})
        balances = state.setdefault("balances", {})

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
            opened = float(pos.get("opened_at_epoch") or now)
            if "opened_at_epoch" not in pos and pos.get("opened_at"):
                import calendar
                try:
                    opened = calendar.timegm(time.strptime(pos["opened_at"], "%Y-%m-%dT%H:%M:%SZ"))
                except (ValueError, TypeError):
                    pass
            result = self.rust_core.lib.rust_evaluate_perp_tick(
                int(direction), entry_px, mark_px, float(pos.get("peak_favor_px") or entry_px),
                float(pos.get("stop_loss_px") or 0.0), float(pos.get("tp1_50pct_at_2_2_atr_px") or 0.0),
                float(pos.get("breakeven_ratchet_at_0_3_atr_px") or 0.0), float(pos.get("take_profit_px") or 0.0),
                margin_usd, lev, float(pos.get("hourly_atr_14_pct") or 0.90),
                int(bool(pos.get("tp1_triggered"))), int(bool(pos.get("step1_1_3_atr_ratchet_triggered"))),
                max(0.0, now - opened) / 3600.0, 4.5, 0.0)
            if result.action_code == -9:
                continue
            pos.update(unrealized_pnl_usd=result.unrealized_pnl_usd, margin_roi_pct=result.margin_roi_pct,
                       peak_favor_px=result.peak_favor_px, peak_favor_atr_mult=result.peak_favor_atr_mult,
                       current_atr_mult=result.current_atr_mult, stop_loss_px=result.new_stop_loss_px)
            changed = True
            if result.action_code == 1:
                pos["step1_1_3_atr_ratchet_triggered"] = True
                pos["step1_sl_0_8_atr_px"] = result.new_stop_loss_px
            if result.action_code >= 2:
                if result.action_code == 2:
                    pos["tp1_triggered"] = True
                    pos.update(margin_usd=result.new_margin_usd, notional_usd=result.new_notional_usd,
                               size_coins=result.new_size_coins)
                    released_margin = margin_usd - result.new_margin_usd
                else:
                    released_margin = margin_usd
                    perp_positions.pop(coin, None)
                pos["fees_paid_usd"] = round(float(pos.get("fees_paid_usd") or 0.0) + result.fee_paid_usd, 2)
                balances["perp_cash_usd"] = round(balances.get("perp_cash_usd", 0.0) + result.cash_returned_usd, 2)
                balances["perp_margin_used_usd"] = round(max(0.0, balances.get("perp_margin_used_usd", 0.0) - released_margin), 2)
                balances["realized_pnl_usd"] = round(balances.get("realized_pnl_usd", 0.0) + result.net_realized_pnl_usd, 2)
                state.setdefault("trade_log", []).append({
                    "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                    "mode": state.get("mode", "PAPER"), "engine": "WS_SUBSECOND_STREAM_P7",
                    "action": {2: "WS_TP1_50PCT_RATCHET_LOCK", 3: "WS_CLOSE_SL", 4: "WS_CLOSE_TP2", 5: "WS_CLOSE_STALE"}[result.action_code],
                    "coin": coin, "mark_px": mark_px, "gross_pnl_usd": result.gross_realized_pnl_usd,
                    "fee_paid_usd": result.fee_paid_usd, "realized_pnl_usd": result.net_realized_pnl_usd,
                })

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
            decision = self.rust_core.lib.rust_evaluate_perp_limit(
                int(direction), limit_px, mark_px, float(lim.get("best_favorable_px_seen") or mark_px),
                float(lim.get("tp1_50pct_at_2_2_atr_px") or 0.0), now - q_ep, 5400.0, 0.022, 0.005,
                float(lim["margin_usd"]), float(lim["volatility_scaled_leverage"]), 1.5)
            if decision.action_code == -9:
                continue
            lim["expires_in_minutes"] = decision.expires_in_minutes
            lim["best_favorable_px_seen"] = decision.best_favorable_px
            changed = True
            if decision.action_code < 0:
                resting_limits.pop(coin, None)
                cooldowns[f"{coin}:{side}"] = now + 21600.0
                continue
            if decision.action_code == 1 and balances.get("perp_cash_usd", 0.0) - float(lim["margin_usd"]) >= 300.0:
                notional = float(lim["margin_usd"]) * float(lim["volatility_scaled_leverage"])
                l2_res = self._check_l2_fillable(coin, is_buy=(side == "LONG"), notional_usd=notional)
                if l2_res["fillable"] and ((l2_res["vwap_px"] or limit_px) - limit_px) * direction <= 0:
                    fill_px = limit_px
                    margin_u = float(lim["margin_usd"])
                    lev = float(lim["volatility_scaled_leverage"])
                    maker_fee_usd = decision.maker_fee_usd
                    perp_positions[coin] = {
                        "sleeve": "SLEEVE_2_PERP_P6_ENSEMBLE",
                        "strategy_id": "P7_WS_SUBSECOND_LIMIT_FILL",
                        "coin": coin,
                        "side": side,
                        "execution_mode": "WS_L2_VERIFIED_PULLBACK_LIMIT_FILL",
                        "entry_px": fill_px,
                        "mark_px": mark_px,
                        "size_coins": decision.size_coins,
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
            state["updated_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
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
                else:
                    raw_books = json.dumps(shm_books_payload).encode("utf-8")
                with open("/dev/shm/q5_live_l2_books.json.tmp", "wb") as bf:
                    bf.write(raw_books)
                os.replace("/dev/shm/q5_live_l2_books.json.tmp", "/dev/shm/q5_live_l2_books.json")
            except Exception:
                pass  # Book telemetry is optional; portfolio persistence is not.
            publish_portfolio_state(self.state_path, state)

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
                            try:
                                wl = await asyncio.to_thread(self._read_json, wl_path)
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
                            self._schedule_realtime_tick(trigger_spot_check=False)
                        elif ch == "l2Book":
                            c = data.get("coin")
                            if c:
                                self.live_l2_books[c] = data
                                self.l2_updates_received += 1
                                lvls = data.get("levels") or [[], []]
                                bids, asks = (lvls[0] or [])[:5], (lvls[1] or [])[:5]
                                if bids and asks:
                                    result = self.rust_core.evaluate_l2_hft_entry(bids, asks, 0.0, 0)
                                    if result.mid > 0.0:
                                        self.live_mids[c] = result.mid
                                        h_arr = self.hft_l2_history.setdefault(c, [])
                                        h_arr.append((now_ws, result.mid, result.obi_5))
                                        if len(h_arr) > 80:
                                            self.hft_l2_history[c] = [x for x in h_arr if (now_ws - x[0]) <= 10.0][-512:]
                                self._schedule_realtime_tick(trigger_spot_check=False)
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
                            self._schedule_realtime_tick(trigger_spot_check=True)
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
                            self._schedule_realtime_tick(trigger_spot_check=True)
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
