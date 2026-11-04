from core.bounded_cache import BoundedCache
import ctypes
import json
import os
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Dict, List, Optional, Tuple

from core.rust_ffi import Web3QuantRustCore, QuantumV5RustBridge
from network.http_client import HttpSession

_HELIUS_RPC_KEY = os.getenv("HELIUS_API_KEY", "").strip()
SOLANA_RPC_URL = (
    f"https://mainnet.helius-rpc.com/?api-key={_HELIUS_RPC_KEY}"
    if _HELIUS_RPC_KEY
    else os.getenv("SOLANA_RPC_URL", "https://solana-rpc.publicnode.com")
)
RUGCHECK_SUMMARY_URL = "https://api.rugcheck.xyz/v1/tokens/{mint}/report/summary"


class ContractSecurityShield:
    """Solana token security gate."""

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


    def verify_token(self, chain: str, token_address: str) -> Dict[str, Any]:
        if chain.lower() == "solana":
            return self.verify_solana_token(token_address)
        return {"is_safe": False, "reasons": ["Only Solana is supported"]}


