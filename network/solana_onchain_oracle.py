"""Processed-commitment pool observations, not execution quotes or swap counts.

Owner/discriminator validated PumpSwap, Raydium CPMM and Orca Whirlpool.
Raydium V4 and ZeroFi fail closed: vault ratios alone do not establish their
executable reserves. Latency depends on RPC/network; processed slots can fork.
"""
from core.bounded_cache import BoundedCache
import base64
import logging
import os
import threading
import time
from typing import Any, Dict, List, Optional, Tuple

from functools import lru_cache
from core.rust_ffi import Web3QuantRustCore
from network.http_client import HttpSession
from network.telegram_notifier import load_env_vars

log = logging.getLogger(__name__)
_ALPHABET = b"123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"
TOKEN_PROGRAMS = {
    "TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA",
    "TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb",
}
WSOL = "So11111111111111111111111111111111111111112"
USDC = "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v"
# owner -> (kind, minimum length, Anchor account name, mint/vault offsets)
LAYOUTS = {
    "pAMMBay6oceH9fJKBRHGP5D4bD4sWpmSwMn52FMfXEA":
        ("PUMP", 301, "Pool", (43, 75, 139, 171)),
    "CPMMoo8L3F4NbTegBCKVNunggL7H1ZpdTHKxQB5qKP1C":
        ("CPMM", 637, "PoolState", (168, 200, 72, 104)),
    "whirLbMiicVdio4qvUfM5KAg6Ct8VwpYzGff3uctyCc":
        ("WHIRLPOOL", 653, "Whirlpool", (101, 181, 133, 213)),
}


def b58encode(raw_bytes: bytes) -> str:
    n = int.from_bytes(raw_bytes, "big")
    res = bytearray()
    while n:
        n, r = divmod(n, 58)
        res.append(_ALPHABET[r])
    for byte in raw_bytes:
        if byte:
            break
        res.append(_ALPHABET[0])
    return res[::-1].decode("ascii")


def account_bytes(account):
    if not isinstance(account, dict) or account.get("executable"):
        raise ValueError("missing or executable account")
    data = account.get("data")
    if not isinstance(data, list) or len(data) != 2 or data[1] != "base64":
        raise ValueError("expected base64 account data")
    return base64.b64decode(data[0], validate=True)


@lru_cache(maxsize=1)
def _native():
    return Web3QuantRustCore()


def _checked(result):
    if result.status == -2:
        raise ValueError("unsupported TransferFeeConfig")
    if result.status != 0:
        raise ValueError("invalid native Solana account or price")
    return result


def decode_pool(account):
    layout = LAYOUTS.get(account.get("owner")) if isinstance(account, dict) else None
    if layout is None:
        raise ValueError("unsupported pool owner (including V4/ZeroFi)")
    kind = layout[0]
    raw = account_bytes(account)
    result = _checked(_native().lib.rust_decode_solana_pool(raw, len(raw), _KINDS[kind]))
    return kind, tuple(b58encode(bytes(key)) for key in result.keys), raw


_KINDS = {"PUMP": 1, "CPMM": 2, "WHIRLPOOL": 3}


def _token(account, vault):
    raw = account_bytes(account)
    owner = {"TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA": 1,
             "TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb": 2}.get(account.get("owner"), 0)
    return _checked(_native().lib.rust_decode_solana_token(raw, len(raw), owner, vault))


def mint_decimals(account):
    return _token(account, 0).decimals


def vault_amount(account, mint):
    result = _token(account, 1)
    if b58encode(bytes(result.mint)) != mint:
        raise ValueError("invalid vault mint")
    return result.amount


class SolanaOnChainOracle:
    def __init__(self, http_session: Optional[HttpSession] = None) -> None:
        env = load_env_vars()
        key = (os.getenv("HELIUS_API_KEY") or env.get("HELIUS_API_KEY", "")).strip()
        self.rpc_url = os.getenv("SOLANA_RPC_URL") or (
            f"https://mainnet.helius-rpc.com/?api-key={key}" if key
            else "https://solana-rpc.publicnode.com")
        self.http = http_session or HttpSession()
        self.pool_meta_cache = BoundedCache()
        # Instance-local observations avoid lost cross-process tape updates and
        # comparing reserves from distinct pools or pre-restart observations.
        self.rolling_tape = {}
        self._lock = threading.Lock()
        self.last_errors = BoundedCache()

    def _rpc_snapshot(self, pubkeys, min_slot=0):
        if not 0 < len(pubkeys) <= 100:
            raise ValueError("snapshot requires 1..100 accounts")
        options = {"encoding": "base64", "commitment": "processed"}
        if min_slot:
            options["minContextSlot"] = min_slot
        response = self.http.post(self.rpc_url, json={
            "jsonrpc": "2.0", "id": 1, "method": "getMultipleAccounts",
            "params": [pubkeys, options],
        }, timeout=3.5).json()
        if not isinstance(response, dict) or response.get("error"):
            raise ValueError("RPC snapshot failed")
        result = response.get("result") or {}
        values = result.get("value")
        slot = (result.get("context") or {}).get("slot")
        if not isinstance(values, list) or len(values) != len(pubkeys):
            raise ValueError("RPC account count mismatch")
        if not isinstance(slot, int) or slot < min_slot:
            raise ValueError("RPC context missing or regressed")
        return slot, values

    def _rpc_get_multiple_accounts(self, pubkeys):
        out = []
        for i in range(0, len(pubkeys), 96):
            _, values = self._rpc_snapshot(pubkeys[i:i + 96])
            out.extend(values)  # Errors abort; never shift positional alignment.
        return out

    def _discover_pool_vault_metadata(self, items):
        for start in range(0, len(items), 24):
            chunk = items[start:start + 24]
            _, accounts = self._rpc_snapshot([x["pool_address"] for x in chunk])
            candidates = []
            for item, account in zip(chunk, accounts):
                try:
                    kind, keys, _ = decode_pool(account)
                    if item["token_address"] not in keys[:2]:
                        raise ValueError("requested token is not a pool mint")
                    candidates.append((item, kind, keys))
                except (ValueError, TypeError, KeyError) as exc:
                    self.last_errors[item["pool_address"]] = str(exc)
            if not candidates:
                continue
            _, mints = self._rpc_snapshot([m for _, _, keys in candidates for m in keys[:2]])
            for i, (item, kind, keys) in enumerate(candidates):
                try:
                    decimals = tuple(mint_decimals(a) for a in mints[2*i:2*i+2])
                    self.pool_meta_cache[item["pool_address"]] = (kind, keys, decimals)
                except (ValueError, TypeError, KeyError) as exc:
                    self.last_errors[item["pool_address"]] = str(exc)

    def fetch_live_onchain_tape(self, items: List[Dict[str, Any]], sol_price_usd: float = 0.0
            ) -> Tuple[Dict[str, float], Dict[str, float], Dict[str, Dict[str, Any]]]:
        with self._lock:
            return self._fetch(items, sol_price_usd)

    def _fetch(self, items, sol_price_usd):
        prices, liquidity, tape = {}, {}, {}
        now = time.time()
        self.rolling_tape = {k: v for k, v in self.rolling_tape.items() if now - v["time"] <= 300}
        valid = {}
        for item in items:
            if item.get("pool_address") and item.get("token_address") and item.get("chain", "solana") == "solana":
                valid[(item["pool_address"], item["token_address"])] = item
        missing = {p: x for (p, _), x in valid.items() if p not in self.pool_meta_cache}
        try:
            self._discover_pool_vault_metadata(list(missing.values()))
        except Exception:
            log.debug("Pool metadata RPC unavailable", exc_info=True)
        cached = [(key, item, self.pool_meta_cache[key[0]]) for key, item in valid.items()
                  if key[0] in self.pool_meta_cache]
        # Keep each pool + both vaults in the same RPC bank snapshot.
        for start in range(0, len(cached), 32):
            chunk = cached[start:start + 32]
            keys = [address for (pool, _), _, (_, addresses, _) in chunk
                    for address in (pool, addresses[2], addresses[3])]
            min_slot = max((self.rolling_tape.get(key, {}).get("slot", 0) for key, _, _ in chunk), default=0)
            try:
                slot, accounts = self._rpc_snapshot(keys, min_slot)
            except Exception:
                log.debug("Pool reserve RPC unavailable", exc_info=True)
                continue
            for i, (key, item, meta) in enumerate(chunk):
                pool, token = key
                try:
                    kind, addresses, decimals = meta
                    actual_kind, actual_keys, raw = decode_pool(accounts[i*3])
                    if (actual_kind, actual_keys) != (kind, addresses):
                        self.pool_meta_cache.pop(pool, None)
                        raise ValueError("pool metadata changed")
                    m0, m1, _, _ = addresses
                    if token not in (m0, m1):
                        raise ValueError("requested token is not a pool mint")
                    reserves = [vault_amount(accounts[i*3+1], m0), vault_amount(accounts[i*3+2], m1)]
                    token_index = 0 if token == m0 else 1
                    quote = (m0, m1)[1 - token_index]
                    q_px = float(sol_price_usd) if quote == WSOL else (1.0 if quote == USDC else 0.0)
                    result = _checked(_native().lib.rust_solana_pool_price(
                        raw, len(raw), _KINDS[kind], *reserves, *decimals, token_index, q_px, now))
                    px, liq = result.price, result.liquidity
                    tok_ui, q_ui = result.token_amount, result.quote_amount
                    rec = self.rolling_tape.get(key)
                    if rec is None:
                        rec = {"samples": [], "events": [], "q": q_ui, "t": tok_ui}
                    dq, dt = q_ui - rec['q'], tok_ui - rec['t']
                    # Opposite deltas filter simple LP deposits/withdrawals. These
                    # are reserve observations, never claimed transaction counts.
                    events = [e for e in rec['events'] if 0 <= now-e[0] <= 300]
                    if dq * dt < 0 and abs(dq*q_px) >= 5:
                        events.append((now, 1 if dq > 0 else -1))
                    samples = [s for s in rec['samples'] if 0 <= now-s[0] <= 300]
                    samples.append((now, px))
                    self.rolling_tape[key] = dict(samples=samples, events=events, q=q_ui, t=tok_ui, time=now, slot=slot)
                    buys, sells = sum(e[1] > 0 for e in events), sum(e[1] < 0 for e in events)
                    drift = (px/samples[0][1]-1)*100
                    b5 = float(item.get('buys_5m') or item.get('m5_buys') or 0)
                    s5 = float(item.get('sells_5m') or item.get('m5_sells') or 0)
                    bs5 = round((b5 + 1.0) / (s5 + 1.0), 2) if (b5 or s5) else 1.0
                    c5 = drift if abs(drift) > 0.05 else float(item.get('price_change_5m_pct') or item.get('m5_chg_pct') or 0)
                    entry = dict(price_usd=px, liquidity_usd=liq, m5_chg_pct=c5,
                                 h1_chg_pct=float(item.get('price_change_1h_pct') or 0),
                                 m5_buys=b5, m5_sells=s5, m5_bs_ratio=bs5, h1_bs_ratio=bs5,
                                 reserve_buy_observations=buys, reserve_sell_observations=sells,
                                 observed_window_seconds=now-samples[0][0], slot=slot, pool_address=pool,
                                 source='PROCESSED_POOL_OBSERVATION', execution_liquidity_supported=kind != 'WHIRLPOOL')
                    # Deterministic deepest supported pool; never mix tapes across pools.
                    if token not in prices or liq > liquidity[token]:
                        prices[token], liquidity[token], tape[token] = px, liq, entry
                    self.last_errors.pop(pool, None)
                except (ValueError, TypeError, KeyError, IndexError, OverflowError) as exc:
                    self.last_errors[pool] = str(exc)
        return prices, liquidity, tape
