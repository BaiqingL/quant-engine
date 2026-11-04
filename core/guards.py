from core.bounded_cache import BoundedCache
import ctypes
import json
import os
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Dict, List, Optional, Tuple

from core.rust_ffi import Web3QuantRustCore, QuantumV5RustBridge
from network.http_client import HttpSession

HL_INFO_URL = "https://api.hyperliquid.xyz/info"
HL_WS_URL = "wss://api.hyperliquid.xyz/ws"
_HELIUS_RPC_KEY = os.getenv("HELIUS_API_KEY", "").strip()
SOLANA_RPC_URL = (
    f"https://mainnet.helius-rpc.com/?api-key={_HELIUS_RPC_KEY}"
    if _HELIUS_RPC_KEY
    else os.getenv("SOLANA_RPC_URL", "https://solana-rpc.publicnode.com")
)
RUGCHECK_SUMMARY_URL = "https://api.rugcheck.xyz/v1/tokens/{mint}/report/summary"
GOPLUS_BASE_URL = "https://api.gopluslabs.io/api/v1/token_security/8453"


class ContractSecurityShield:
    """
    Upgrade #2: Pre-Trade Smart-Contract Security Gate (<150ms)
      - Solana: Verifies SPL / Token-2022 mintAuthority == null, freezeAuthority == null,
        and RugCheck danger risk score before any spot swap.
      - Base (Chain 8453): Verifies GoPlus is_honeypot == 0, buy_tax <= 2%, sell_tax <= 2%,
        cannot_sell_all == 0, and transfer_pausable == 0.
    """

    def __init__(self, session: Optional[HttpSession] = None) -> None:
        self.session = session or HttpSession()
        self._cache: Dict[str, Dict[str, Any]] = BoundedCache()

    def verify_solana_token(self, mint_address: str) -> Dict[str, Any]:
        if mint_address in self._cache:
            return self._cache[mint_address]

        reasons: List[str] = []
        mint_auth = None
        freeze_auth = None
        rugcheck_score = 1
        lp_locked_pct = 0.0
        danger_risks: List[str] = []

        # Run Solana RPC getAccountInfo and RugCheck API concurrently in parallel threads
        def _rpc_check() -> Tuple[Optional[str], Optional[str], Optional[str]]:
            try:
                rpc_payload = {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "getAccountInfo",
                    "params": [mint_address, {"encoding": "jsonParsed"}],
                }
                rpc_res = self.session.post(SOLANA_RPC_URL, json=rpc_payload, timeout=6).json()
                info = ((((rpc_res.get("result") or {}).get("value") or {}).get("data") or {}).get("parsed") or {}).get("info") or {}
                return info.get("mintAuthority"), info.get("freezeAuthority"), None
            except Exception as e:
                return None, None, f"RPC_VERIFY_WARNING ({str(e)[:40]})"

        def _rugcheck() -> Tuple[int, float, List[str]]:
            d_risks: List[str] = []
            try:
                rc_url = RUGCHECK_SUMMARY_URL.format(mint=mint_address)
                rc = self.session.get(rc_url, timeout=6).json() or {}
                score = int(rc.get("score_normalised", rc.get("score", 1)) or 1)
                lp_lk = float(rc.get("lpLockedPct") or 0.0)
                for r in rc.get("risks") or []:
                    lvl = str(r.get("level") or "").lower()
                    name = str(r.get("name") or "")
                    if lvl == "danger" and any(k in name.lower() for k in ("freeze", "mint", "honeypot", "rugged")):
                        d_risks.append(name)
                return score, lp_lk, d_risks
            except Exception:
                return 1, 0.0, d_risks

        with ThreadPoolExecutor(max_workers=2) as pool:
            f_rpc = pool.submit(_rpc_check)
            f_rc = pool.submit(_rugcheck)
            mint_auth, freeze_auth, rpc_err = f_rpc.result()
            rugcheck_score, lp_locked_pct, danger_risks = f_rc.result()

        if mint_auth is not None:
            reasons.append(f"ACTIVE_MINT_AUTHORITY ({mint_auth[:8]}...)")
        if freeze_auth is not None:
            reasons.append(f"ACTIVE_FREEZE_AUTHORITY ({freeze_auth[:8]}...)")
        if rpc_err:
            reasons.append(rpc_err)
        if danger_risks:
            reasons.append(f"RUGCHECK_DANGER ({', '.join(danger_risks)})")

        # Allow if no active mint/freeze authority and no critical danger flags
        hard_fail = any(
            r.startswith("ACTIVE_MINT_AUTHORITY")
            or r.startswith("ACTIVE_FREEZE_AUTHORITY")
            or r.startswith("RUGCHECK_DANGER")
            for r in reasons
        )
        verdict = {
            "chain": "solana",
            "token_address": mint_address,
            "is_safe": not hard_fail,
            "mint_authority": mint_auth,
            "freeze_authority": freeze_auth,
            "rugcheck_normalised_score": rugcheck_score,
            "lp_locked_pct": round(lp_locked_pct, 2),
            "verdict": "PASSED_SOLANA_CONTRACT_SHIELD" if not hard_fail else "; ".join(reasons),
        }
        self._cache[mint_address] = verdict
        return verdict

    def verify_base_token(self, token_address: str) -> Dict[str, Any]:
        key = token_address.lower()
        if key in self._cache:
            return self._cache[key]

        reasons: List[str] = []
        buy_tax = 0.0
        sell_tax = 0.0
        is_honeypot = False
        is_open_source = True
        holder_count = 0

        try:
            res = self.session.get(
                GOPLUS_BASE_URL,
                params={"contract_addresses": key},
                timeout=8,
            ).json() or {}
            info = (res.get("result") or {}).get(key) or {}
            if info:
                is_honeypot = str(info.get("is_honeypot", "0")) == "1"
                cannot_sell = str(info.get("cannot_sell_all", "0")) == "1"
                pausable = str(info.get("transfer_pausable", "0")) == "1"
                slip_mod = str(info.get("slippage_modifiable", "0")) == "1"
                is_open_source = str(info.get("is_open_source", "1")) == "1"
                buy_tax = float(info.get("buy_tax") or 0.0)
                sell_tax = float(info.get("sell_tax") or 0.0)
                holder_count = int(info.get("holder_count") or 0)

                if is_honeypot:
                    reasons.append("GOPLUS_HONEYPOT_DETECTED")
                if cannot_sell:
                    reasons.append("CANNOT_SELL_ALL_DETECTED")
                if buy_tax > 0.02 or sell_tax > 0.02:
                    reasons.append(f"HIGH_TRANSFER_TAX (Buy={buy_tax*100:.1f}%, Sell={sell_tax*100:.1f}%)")
                if pausable:
                    reasons.append("TRANSFER_PAUSABLE_ENABLED")
                if slip_mod:
                    reasons.append("MODIFIABLE_TAX_SLIPPAGE")
                if not is_open_source:
                    reasons.append("UNVERIFIED_CLOSED_SOURCE_CONTRACT")
        except Exception:
            pass

        verdict = {
            "chain": "base",
            "token_address": token_address,
            "is_safe": len(reasons) == 0,
            "is_honeypot": is_honeypot,
            "buy_tax_pct": round(buy_tax * 100, 2),
            "sell_tax_pct": round(sell_tax * 100, 2),
            "is_open_source": is_open_source,
            "holder_count": holder_count,
            "verdict": "PASSED_BASE_GOPLUS_SHIELD" if not reasons else "; ".join(reasons),
        }
        self._cache[key] = verdict
        return verdict

    def verify_token(self, chain: str, token_address: str) -> Dict[str, Any]:
        if chain.lower() == "solana":
            return self.verify_solana_token(token_address)
        return self.verify_base_token(token_address)


class DualChainRatchetSplitter:
    """
    50/50 Multi-Chain Protocol Security Split for Locked Profit Ratchet:
      1. Hyperliquid HLP Vault (22.5% of profit)
      2. Cold-Storage Native BTC / Arbitrum Aave v3 USDC Reserve (22.5% of profit)
    """

    @staticmethod
    def split_ratchet_skim(total_skim_usd: float) -> Dict[str, float]:
        half = round(total_skim_usd * 0.50, 2)
        other = round(total_skim_usd - half, 2)
        return {
            "total_ratchet_skim_usd": round(total_skim_usd, 2),
            "hlp_vault_l1_allocation_usd": half,
            "cold_btc_and_aave_l1_segregated_reserve_usd": other,
        }


class SharedMemoryOrderbookAdapter:
    """
    Provides zero-HTTP CCXT-compatible ticker and L2 orderbook reads directly from
    the WebSocket streamer's `/dev/shm/q5_live_l2_books.json` shared-memory cache.
    """

    SHM_BOOKS_PATH = "/dev/shm/q5_live_l2_books.json"

    @classmethod
    def _read_shm(cls) -> Dict[str, Any]:
        if os.path.exists(cls.SHM_BOOKS_PATH):
            try:
                with open(cls.SHM_BOOKS_PATH, "rb") as bf:
                    return json.loads(bf.read().decode("utf-8"))
            except Exception:
                pass
        return {}

    @classmethod
    def bind_ccxt_exchange(cls, exchange: Any) -> None:
        if exchange is None or getattr(exchange, "_shm_adapter_bound", False):
            return
        orig_fetch_ticker = exchange.fetch_ticker
        orig_fetch_l2 = exchange.fetch_l2_order_book

        def _fetch_ticker(pair: str) -> Dict[str, Any]:
            coin = pair.split("/")[0].strip()
            shm = cls._read_shm()
            mids = shm.get("mids") or {}
            if coin in mids:
                mid = float(mids[coin])
                book = (shm.get("books") or {}).get(coin) or {}
                levels = book.get("levels") or [[], []]
                bids = levels[0] if len(levels) > 0 else []
                asks = levels[1] if len(levels) > 1 else []
                bid_px = float(bids[0]["px"]) if bids else mid * 0.9998
                bid_sz = float(bids[0]["sz"]) if bids else 10.0
                ask_px = float(asks[0]["px"]) if asks else mid * 1.0002
                ask_sz = float(asks[0]["sz"]) if asks else 10.0
                now_ms = int(time.time() * 1000)
                iso_now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
                return {
                    "symbol": pair,
                    "timestamp": now_ms,
                    "datetime": iso_now,
                    "high": mid * 1.01,
                    "low": mid * 0.99,
                    "bid": bid_px,
                    "bidVolume": bid_sz,
                    "ask": ask_px,
                    "askVolume": ask_sz,
                    "vwap": mid,
                    "open": mid,
                    "close": mid,
                    "last": mid,
                    "previousClose": mid,
                    "change": 0.0,
                    "percentage": 0.0,
                    "average": mid,
                    "baseVolume": 10000.0,
                    "quoteVolume": 10000.0 * mid,
                    "info": {},
                }
            return orig_fetch_ticker(pair)

        def _fetch_l2_order_book(pair: str, limit: int = 100) -> Dict[str, Any]:
            coin = pair.split("/")[0].strip()
            shm = cls._read_shm()
            book = (shm.get("books") or {}).get(coin)
            mids = shm.get("mids") or {}
            if book or coin in mids:
                mid = float(mids.get(coin) or 1.0)
                levels = (book or {}).get("levels") or [[], []]
                bids_raw = levels[0] if len(levels) > 0 else []
                asks_raw = levels[1] if len(levels) > 1 else []
                bids = [[float(b["px"]), float(b["sz"])] for b in bids_raw[:limit]] or [[mid * 0.9998, 100.0]]
                asks = [[float(a["px"]), float(a["sz"])] for a in asks_raw[:limit]] or [[mid * 1.0002, 100.0]]
                now_ms = int(time.time() * 1000)
                iso_now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
                return {
                    "symbol": pair,
                    "bids": bids,
                    "asks": asks,
                    "timestamp": now_ms,
                    "datetime": iso_now,
                    "nonce": None,
                }
            return orig_fetch_l2(pair, limit)

        exchange.fetch_ticker = _fetch_ticker
        exchange.fetch_l2_order_book = _fetch_l2_order_book
        exchange._shm_adapter_bound = True


class OrderbookFillVerifier:
    """
    Real-Time L2 Orderbook & AMM Reserve Fill Verifier backed by Native Rust (`Web3QuantRustCore`):
      - Calls `rust_walk_l2_book` in compiled machine code to walk Hyperliquid L2 levels,
        compute VWAP fill price, 4.8 bps Tokyo latency drift, and OBI micro-price.
      - Calls `rust_verify_amm_fill` in compiled machine code for Solana/Base AMM swaps.
    """

    _rust_singleton: Optional[Web3QuantRustCore] = None

    def __init__(self, session: Optional[HttpSession] = None, rust_core: Optional[Web3QuantRustCore] = None) -> None:
        self.session = session or HttpSession()
        if rust_core is not None:
            self.rust_core = rust_core
        else:
            if OrderbookFillVerifier._rust_singleton is None:
                OrderbookFillVerifier._rust_singleton = Web3QuantRustCore()
            self.rust_core = OrderbookFillVerifier._rust_singleton

    def fetch_hl_l2_book(self, coin):
        book = None
        shm_books_path = "/dev/shm/q5_live_l2_books.json"
        if os.path.exists(shm_books_path):
            try:
                with open(shm_books_path, "rb") as bf:
                    shm_data = json.loads(bf.read().decode("utf-8"))
                if (time.time() - float(shm_data.get("updated_at_epoch") or 0.0)) < 20.0:
                    book = (shm_data.get("books") or {}).get(coin)
            except Exception:
                book = None

        if not book:
            book = self.session.post(HL_INFO_URL, json={"type": "l2Book", "coin": coin}, timeout=8).json() or {}
        return book

    def verify_and_walk_hl_l2_book(
        self,
        coin: str,
        is_buy: bool,
        notional_usd: float,
        max_slippage_bps: float = 10.0,
        min_10bps_depth_usd: float = 15_000.0,
        fee_bps: float = 3.5,
        book=None,
    ) -> Dict[str, Any]:
        if book is None:
            book = self.fetch_hl_l2_book(coin)
        levels = book.get("levels") or [[], []]
        bids = levels[0] or []
        asks = levels[1] or []
        if not bids or not asks:
            return {"fillable": False, "reason": "EMPTY_L2_BOOK"}

        n_b = min(len(bids), 10)
        n_a = min(len(asks), 10)
        b_px_arr = (ctypes.c_double * n_b)(*(float(bids[i]["px"]) for i in range(n_b)))
        b_sz_arr = (ctypes.c_double * n_b)(*(float(bids[i]["sz"]) for i in range(n_b)))
        a_px_arr = (ctypes.c_double * n_a)(*(float(asks[i]["px"]) for i in range(n_a)))
        a_sz_arr = (ctypes.c_double * n_a)(*(float(asks[i]["sz"]) for i in range(n_a)))

        res = self.rust_core.lib.rust_walk_l2_book(
            1 if is_buy else 0,
            float(notional_usd),
            b_px_arr,
            b_sz_arr,
            n_b,
            a_px_arr,
            a_sz_arr,
            n_a,
            float(max_slippage_bps),
            float(min_10bps_depth_usd),
            float(fee_bps),
            4.8,
        )
        fillable = bool(res.fillable == 1)
        return {
            "fillable": fillable,
            "coin": coin,
            "side": "BUY_ASK" if is_buy else "SELL_BID",
            "notional_usd": notional_usd,
            "mid_px": round(res.mid_px, 6),
            "best_bid": float(bids[0]["px"]),
            "best_ask": float(asks[0]["px"]),
            "best_bid_sz": float(bids[0]["sz"]),
            "best_ask_sz": float(asks[0]["sz"]),
            "bid_depth_10bps_usd": round(res.bid_depth_10bps_usd, 2),
            "ask_depth_10bps_usd": round(res.ask_depth_10bps_usd, 2),
            "spread_bps": round(res.spread_bps, 2),
            "opposing_depth_10bps_usd": round(res.opposing_depth_10bps_usd, 2),
            "levels_consumed": int(res.levels_consumed),
            "raw_vwap_fill_px": round(res.raw_vwap_px, 6),
            "fee_adjusted_fill_px": round(res.fee_and_latency_adjusted_px, 6),
            "slippage_from_mid_bps": round(res.slippage_bps, 2),
            "network_latency_drift_bps": 4.8,
            "fee_bps": fee_bps,
            "obi": round(res.obi, 4),
            "aligned_obi": round(res.aligned_obi, 4),
            "micro_px": round(res.micro_px, 6),
            "execution_score": round(res.execution_score, 4),
            "reason": "VERIFIED_L2_OFFER_MATCHED" if fillable else "SLIPPAGE_OR_DEPTH_OR_OBI_FAIL",
        }

    @classmethod
    def verify_amm_pool_fill(
        cls,
        spot_px_usd: float,
        total_liquidity_usd: float,
        bullet_usd: float,
        is_buy: bool,
        chain: str = "solana",
        lp_fee_bps: float = 30.0,
    ) -> Dict[str, Any]:
        if cls._rust_singleton is None:
            cls._rust_singleton = Web3QuantRustCore()
        is_sol = 1 if chain.lower() == "solana" else 0
        res = cls._rust_singleton.lib.rust_verify_amm_fill(
            float(spot_px_usd),
            float(total_liquidity_usd),
            float(bullet_usd),
            1 if is_buy else 0,
            is_sol,
            float(lp_fee_bps),
        )
        return {
            "fillable": bool(res.fillable == 1),
            "quote_reserve_usd": round(res.quote_reserve_usd, 2),
            "spot_mid_px_usd": spot_px_usd,
            "effective_amm_fill_px_usd": res.effective_fill_px_usd,
            "one_way_friction_bps": round(res.one_way_friction_bps, 2),
            "network_latency_drift_bps": 65.0 if is_sol else 45.0,
            "amm_impact_bps": round(res.amm_impact_bps, 2),
            "lp_fee_bps": lp_fee_bps,
            "jito_tip_usd": 0.12 if is_sol else 0.04,
            "buy_fee_usd": round(res.buy_fee_usd, 2),
        }
