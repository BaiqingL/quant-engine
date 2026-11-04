"""Processed-commitment pool observations, not execution quotes or swap counts.

Owner/discriminator validated PumpSwap, Raydium CPMM and Orca Whirlpool.
Raydium V4 and ZeroFi fail closed: vault ratios alone do not establish their
executable reserves. Latency depends on RPC/network; processed slots can fork.
"""
import base64
import hashlib
import logging
import math
import os
import struct
import threading
import time
from typing import Any, Dict, List, Optional, Tuple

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


def decode_pool(account):
    layout = LAYOUTS.get(account.get("owner")) if isinstance(account, dict) else None
    if layout is None:
        raise ValueError("unsupported pool owner (including V4/ZeroFi)")
    kind, length, name, offsets = layout
    raw = account_bytes(account)
    if len(raw) < length or raw[:8] != hashlib.sha256(f"account:{name}".encode()).digest()[:8]:
        raise ValueError("invalid pool length/discriminator")
    keys = tuple(b58encode(raw[i:i + 32]) for i in offsets)
    if len(set(keys)) != 4 or "11111111111111111111111111111111" in keys:
        raise ValueError("invalid pool keys")
    return kind, keys, raw


def validate_extensions(account, raw, base_length, account_type):
    """Validate Token-2022 TLV framing; only transfer fees are excluded.

    Extended mints are padded to 165 bytes; the type byte precedes TLVs.
    Base decimals and reserve amounts retain their original offsets.
    """
    if len(raw) == base_length:
        return
    if (account.get("owner") != "TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb"
            or len(raw) < 166 or len(raw) == 355
            or raw[165] != account_type or any(raw[base_length:165])):
        raise ValueError("invalid token extension layout")
    offset = 166
    while offset + 2 <= len(raw):
        extension_type = struct.unpack_from("<H", raw, offset)[0]
        if extension_type == 0:
            break  # Uninitialized trailing allocation.
        if offset + 4 > len(raw):
            raise ValueError("truncated token extension header")
        length = struct.unpack_from("<H", raw, offset + 2)[0]
        offset += 4 + length
        if offset > len(raw):
            raise ValueError("truncated token extension value")
        if extension_type == 1:  # ExtensionType::TransferFeeConfig
            raise ValueError("unsupported TransferFeeConfig")


def mint_decimals(account):
    raw = account_bytes(account)
    if account.get("owner") not in TOKEN_PROGRAMS or len(raw) < 82 or raw[45] != 1:
        raise ValueError("invalid mint")
    validate_extensions(account, raw, 82, 1)
    return raw[44]


def vault_amount(account, mint):
    raw = account_bytes(account)
    if (account.get("owner") not in TOKEN_PROGRAMS or len(raw) < 165
            or raw[108] != 1 or b58encode(raw[:32]) != mint):
        raise ValueError("invalid vault owner, mint, length or state")
    validate_extensions(account, raw, 165, 2)
    return struct.unpack_from("<Q", raw, 64)[0]


class SolanaOnChainOracle:
    def __init__(self, http_session: Optional[HttpSession] = None) -> None:
        env = load_env_vars()
        key = (os.getenv("HELIUS_API_KEY") or env.get("HELIUS_API_KEY", "")).strip()
        self.rpc_url = os.getenv("SOLANA_RPC_URL") or (
            f"https://mainnet.helius-rpc.com/?api-key={key}" if key
            else "https://solana-rpc.publicnode.com")
        self.http = http_session or HttpSession()
        self.pool_meta_cache = {}
        # Instance-local observations avoid lost cross-process tape updates and
        # comparing reserves from distinct pools or pre-restart observations.
        self.rolling_tape = {}
        self._lock = threading.Lock()
        self.last_errors = {}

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
                    if kind == "CPMM":
                        if raw[329] & 4 or struct.unpack_from('<Q', raw, 373)[0] > now:
                            raise ValueError("pool swaps disabled or not open")
                        # protocol + fund + creator fees are not tradable reserves.
                        for j in range(2):
                            reserves[j] -= sum(struct.unpack_from('<Q', raw, o + j*8)[0] for o in (341, 357, 397))
                    if min(reserves) <= 0:
                        raise ValueError("empty or invalid reserves")
                    token_index = 0 if token == m0 else 1
                    qi = 1 - token_index
                    quote = (m0, m1)[qi]
                    q_px = float(sol_price_usd) if quote == WSOL else (1.0 if quote == USDC else 0.0)
                    if not math.isfinite(q_px) or q_px <= 0:
                        raise ValueError("missing trusted quote USD price")
                    amounts = [reserves[j] / 10**decimals[j] for j in range(2)]
                    tok_ui, q_ui = amounts[token_index], amounts[qi]
                    if kind == "WHIRLPOOL":
                        sqrt = int.from_bytes(raw[65:81], 'little') / (1 << 64)
                        ratio = sqrt**2 * 10**(decimals[0] - decimals[1])
                        if ratio <= 0:
                            raise ValueError("invalid sqrt price")
                        px = (ratio if token_index == 0 else 1/ratio) * q_px
                        # TVL is not executable CLMM depth; do not publish it as
                        # constant-product liquidity to downstream fill guards.
                        liq = 0.0
                    else:
                        px, liq = q_ui * q_px / tok_ui, 2 * q_ui * q_px
                    if not math.isfinite(px) or px <= 0 or not math.isfinite(liq):
                        raise ValueError("invalid price")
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
                    entry = dict(price_usd=px, liquidity_usd=liq, m5_chg_pct=drift,
                                 h1_chg_pct=float(item.get('price_change_1h_pct') or 0),
                                 m5_buys=0, m5_sells=0, m5_bs_ratio=1.0, h1_bs_ratio=1.0,
                                 reserve_buy_observations=buys, reserve_sell_observations=sells,
                                 observed_window_seconds=now-samples[0][0], slot=slot, pool_address=pool,
                                 source='PROCESSED_POOL_OBSERVATION', execution_liquidity_supported=kind != 'WHIRLPOOL')
                    # Deterministic deepest supported pool; never mix tapes across pools.
                    if token not in prices or liq > liquidity[token]:
                        prices[token], liquidity[token], tape[token] = px, liq, entry
                    self.last_errors.pop(pool, None)
                except (ValueError, TypeError, KeyError, IndexError, OverflowError, struct.error) as exc:
                    self.last_errors[pool] = str(exc)
        return prices, liquidity, tape
