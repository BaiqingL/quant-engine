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

from config import AppConfig
from core.state_store import publish_portfolio_state, realtime_transaction
from core.rust_ffi import Web3QuantRustCore as QuantumV5RustBridge
from network.http_client import HttpSession
from network.solana_onchain_oracle import SolanaOnChainOracle
from network.telegram_notifier import default_telegram_notifier, load_env_vars

_ENV_VARS = load_env_vars()
HL_WS_URL = os.getenv("HL_WS_URL") or _ENV_VARS.get("HL_WS_URL", "wss://api.hyperliquid.xyz/ws")
_HELIUS_KEY = (os.getenv("HELIUS_API_KEY") or _ENV_VARS.get("HELIUS_API_KEY", "")).strip()
SOLANA_WS_URL = os.getenv("HELIUS_FRANKFURT_WS_URL") or _ENV_VARS.get("HELIUS_FRANKFURT_WS_URL") or (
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
    """Solana pool push updates with a sensor-only SOL Hyperliquid book."""

    def __init__(self, state_path: str = "data/portfolio_state.json") -> None:
        self.state_path = state_path
        self.rust_core = QuantumV5RustBridge()
        self.http = HttpSession()
        self.solana_oracle = SolanaOnChainOracle(self.http)
        self.live_mids: Dict[str, float] = {}
        self.live_l2_books: Dict[str, Dict[str, Any]] = {}
        self.ticks_received: int = 0
        self.l2_updates_received: int = 0
        self.solana_slot_events: int = 0
        self.latest_solana_slot: int = 0
        self.active_solana_ws_url: str = SOLANA_WS_URL
        self.last_flush_ts: float = time.time()
        self.last_pool_push_ts: float = 0.0
        self.started_at: float = time.time()
        self.sol_px_history: List[Any] = []
        self.sol_perp_3s_impulse_pct: float = 0.0
        self.sol_perp_l2_obi: float = 0.0
        self._tick_task = None
        self._pool_tick_pending = False


    def _update_cross_chain_sol_impulse(self) -> None:
        now = time.time()
        self.sol_perp_3s_impulse_pct = 0.0
        self.sol_perp_l2_obi = 0.0
        self.sensor_updated_at_epoch = 0.0
        sol_book = self.live_l2_books.get("SOL") or {}
        observed = float(sol_book.get("time") or 0.0) / 1000.0
        if not -2.0 <= now - observed <= 5.0:
            return
        levels = sol_book.get("levels") or [[], []]
        result = self.rust_core.evaluate_sol_l2_sensor(levels[0], levels[1], 0.0, 0)
        if result.mid <= 0:
            return
        self.sol_perp_l2_obi = result.obi_5
        self.sensor_updated_at_epoch = observed
        history = getattr(self, "sol_px_history", [])
        if not history or observed > history[-1][0]:
            history.append((observed, result.mid))
        history = [x for x in history if observed - x[0] <= 8.0]
        self.sol_px_history = history
        prior = [x for x in history if x[0] <= observed - 3.0]
        if prior:
            old_px = prior[-1][1]
            self.sol_perp_3s_impulse_pct = round((result.mid / old_px - 1) * 100, 3)


    def _fetch_pool_prices(self, state):
        hft_positions = state.get("hft_positions") or {}
        balances = state.setdefault("balances", {})
        addrs = list(hft_positions)
        if not addrs:
            return {}, {}

        sol_items = [
            v for v in list(hft_positions.values())
            if v.get("chain") == "solana" and v.get("pool_address") and v.get("token_address")
        ]
        sol_px = float(self.live_mids.get("SOL") or 0.0)
        px_map, liq_map, _ = self.solana_oracle.fetch_live_onchain_tape(sol_items, sol_price_usd=sol_px)

        expected_pools = {
            v["token_address"]: v["pool_address"]
            for v in sol_items
            if v.get("token_address") and v.get("pool_address")
        }
        missing_addrs = [a for a in addrs if a not in px_map]
        if missing_addrs:
            try:
                url = f"https://api.dexscreener.com/latest/dex/tokens/{','.join(missing_addrs[:25])}"
                data = self.http.get(url, timeout=6).json() or {}
                for pair in data.get("pairs") or []:
                    if pair.get("chainId") != "solana":
                        continue
                    b_addr = (pair.get("baseToken") or {}).get("address")
                    px = pair.get("priceUsd")
                    liq = (pair.get("liquidity") or {}).get("usd")
                    if b_addr and px and b_addr not in px_map:
                        if b_addr in expected_pools and pair.get("pairAddress") != expected_pools[b_addr]:
                            continue
                        px_map[b_addr] = float(px)
                        liq_map[b_addr] = float(liq or 100000.0)
            except Exception:
                if not px_map:
                    return {}, {}

        return px_map, liq_map

    def _refresh_hft_prices_on_push(self, state, prices=None):
        if prices is None:
            return False
        px_map, liq_map = prices
        now = time.time()
        hft_positions = state.get("hft_positions") or {}
        balances = state.setdefault("balances", {})
        changed = False

        # 0. Update open Solana Sub-Slot HFT Scalps on every 3s Solana WS push (`rust_evaluate_hft_scalp_tick`)
        for h_addr, h_pos in list(hft_positions.items()):
            cur_px = px_map.get(h_addr)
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

        return changed

    def _schedule_realtime_tick(self, trigger_pool_check=False):
        # Called only by the event loop. Coalesce bursts; never queue tick workers.
        self._pool_tick_pending |= trigger_pool_check
        if self._tick_task is not None and not self._tick_task.done():
            return
        spot = self._pool_tick_pending
        self._pool_tick_pending = False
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

    def _process_realtime_tick(self, trigger_pool_check=False):
        prices = None
        if trigger_pool_check and time.time() - self.last_pool_push_ts >= 1.0:
            self.last_pool_push_ts = time.time()
            prices = self._fetch_pool_prices(self._read_json(self.state_path))
        self._apply_realtime_tick(prices)

    @realtime_transaction
    def _apply_realtime_tick(self, prices=None):
        now = time.time()
        if now - self.last_flush_ts < 0.15 or not os.path.exists(self.state_path):
            return
        self.last_flush_ts = now

        try:
            with open(self.state_path, "rb") as f:
                from core.schema import normalize_portfolio
                state = normalize_portfolio(fast_loads(f.read()))
        except Exception:
            return

        self._update_cross_chain_sol_impulse()
        state["cross_chain_sensor"] = {
            "updated_at_epoch": self.sensor_updated_at_epoch,
            "sol_perp_3s_impulse_pct": self.sol_perp_3s_impulse_pct,
            "sol_perp_l2_obi": self.sol_perp_l2_obi,
        }
        changed = True  # Publish sensor observations even without a position update.
        if prices is not None:
            changed = self._refresh_hft_prices_on_push(state, prices) or changed

        if changed:
            state["updated_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
            elapsed = max(time.time() - self.started_at, 1.0)
            total_ev = self.l2_updates_received + self.solana_slot_events
            merged_http_lat = dict((state.get("ws_stream_telemetry") or {}).get("http_keepalive_latency_ms") or {})
            merged_http_lat.update(self.http.get_latency_stats())
            def _mask(u: str) -> str:
                return u.split("?")[0] + "?api-key=***" if "?api-key=" in u else u

            state["ws_stream_telemetry"] = {
                "status": "CONNECTED_SUBSECOND_PUSH",
                "endpoints": [HL_WS_URL, _mask(self.active_solana_ws_url)],
                "solana_failover_endpoints": [_mask(x) for x in SOLANA_WS_ENDPOINTS],
                "tcp_nodelay_enabled": True,
                "http_keepalive_latency_ms": merged_http_lat,
                "mids_ticks_received": self.ticks_received,
                "l2_book_updates_received": self.l2_updates_received,
                "solana_slot_events_pushed": self.solana_slot_events,
                "latest_solana_slot": self.latest_solana_slot,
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
                            self._schedule_realtime_tick(trigger_pool_check=True)
                        elif method == "slotNotification":
                            self.solana_slot_events += 1
                            res = (msg.get("params") or {}).get("result") or {}
                            if res.get("slot"):
                                self.latest_solana_slot = int(res["slot"])
            except Exception:
                endpoint_idx = (endpoint_idx + 1) % len(SOLANA_WS_ENDPOINTS)
                await asyncio.sleep(1.5)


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

    async def stream_hyperliquid(self):
        while True:
            try:
                async with websockets.connect(HL_WS_URL, ping_interval=20, ping_timeout=15) as ws:
                    _set_ws_tcp_nodelay(ws)
                    await ws.send(json.dumps({"method": "subscribe", "subscription": {"type": "l2Book", "coin": "SOL"}}))
                    async for raw in ws:
                        msg = fast_loads(raw)
                        data = msg.get("data") or {}
                        if msg.get("channel") != "l2Book" or data.get("coin") != "SOL":
                            continue
                        self.live_l2_books['SOL'] = data
                        self.l2_updates_received += 1
                        levels = data.get('levels') or [[], []]
                        result = self.rust_core.evaluate_sol_l2_sensor(levels[0], levels[1], 0., 0)
                        if result.mid > 0:
                            self.live_mids['SOL'] = result.mid
                        self._schedule_realtime_tick(trigger_pool_check=True)
            except Exception:
                await asyncio.sleep(2.)

    async def run_forever(self) -> None:
        print("Starting Solana HFT push engine (SOL sensor + Solana + Telegram)...")
        await asyncio.gather(
            self.stream_hyperliquid(),
            self.stream_solana_cabal_logs(),
            self.stream_telegram_commands(),
        )


if __name__ == "__main__":
    streamer = MultiChainPushStreamer()
    if uvloop is not None:
        uvloop.run(streamer.run_forever())
    else:
        asyncio.run(streamer.run_forever())
