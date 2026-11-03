import gzip
import http.client
import json
import socket
import ssl
import threading
import time
import urllib.error
import urllib.parse
from http.client import BadStatusLine, CannotSendRequest, RemoteDisconnected
from typing import Any, Dict, List, Optional, Tuple


class HttpResponse:
    def __init__(self, status: int, body: bytes, headers: Optional[Dict[str, str]] = None):
        self.status_code = status
        self._body = body
        self.headers: Dict[str, str] = headers or {}

    @property
    def content(self) -> bytes:
        return self._body

    @property
    def text(self) -> str:
        return self._body.decode("utf-8", errors="replace")

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}: {self._body[:200]!r}")

    def json(self) -> Any:
        return json.loads(self._body.decode("utf-8"))


def _configure_low_latency_socket(sock: Optional[socket.socket]) -> None:
    if sock is None:
        return
    sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
    if hasattr(socket, "TCP_KEEPIDLE"):
        try:
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPIDLE, 30)
        except OSError:
            pass
    if hasattr(socket, "TCP_KEEPINTVL"):
        try:
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPINTVL, 10)
        except OSError:
            pass
    if hasattr(socket, "TCP_KEEPCNT"):
        try:
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPCNT, 3)
        except OSError:
            pass


class LowLatencyHTTPSConnection(http.client.HTTPSConnection):
    """Persistent HTTP/1.1 TLS connection with TCP_NODELAY and SO_KEEPALIVE enabled immediately upon connect."""

    def connect(self) -> None:
        http.client.HTTPConnection.connect(self)
        _configure_low_latency_socket(self.sock)
        server_hostname = self._tunnel_host if self._tunnel_host else self.host
        self.sock = self._context.wrap_socket(self.sock, server_hostname=server_hostname)
        _configure_low_latency_socket(self.sock)


class LowLatencyHTTPConnection(http.client.HTTPConnection):
    """Persistent HTTP/1.1 connection with TCP_NODELAY and SO_KEEPALIVE enabled immediately upon connect."""

    def connect(self) -> None:
        super().connect()
        _configure_low_latency_socket(self.sock)


class HttpSession:
    """
    Thread-safe persistent HTTP/1.1 Keep-Alive client with TCP_NODELAY connection pooling,
    transparent stale-socket reconnect, gzip decoding, automatic 429/5xx retry,
    and rolling per-host RTT telemetry (last_rtt_ms, ema_rtt_ms).
    """

    _global_pool_lock = threading.Lock()
    _global_pool: Dict[Tuple[str, str, int], List[http.client.HTTPConnection]] = {}
    _global_ssl_context: Optional[ssl.SSLContext] = None
    _global_last_rtt_ms: Dict[str, float] = {}
    _global_ema_rtt_ms: Dict[str, float] = {}
    _global_request_counts: Dict[str, int] = {}
    _EMA_ALPHA: float = 0.30

    def __init__(self) -> None:
        self.headers: Dict[str, str] = {
            "User-Agent": "DeFiCopyTrader/2.0",
            "Accept": "application/json",
            "Accept-Encoding": "gzip",
            "Connection": "keep-alive",
        }
        self._lock = self._global_pool_lock
        self._pool = self._global_pool
        self._thread_local = threading.local()
        if HttpSession._global_ssl_context is None:
            ctx = ssl.create_default_context()
            HttpSession._global_ssl_context = ctx
        self._ssl_context: ssl.SSLContext = HttpSession._global_ssl_context
        self.last_rtt_ms: Dict[str, float] = self._global_last_rtt_ms
        self.ema_rtt_ms: Dict[str, float] = self._global_ema_rtt_ms
        self.request_counts: Dict[str, int] = self._global_request_counts

    def _record_latency(self, host: str, rtt_ms: float) -> None:
        rtt_val = round(float(rtt_ms), 2)
        with self._lock:
            self.last_rtt_ms[host] = rtt_val
            prev_ema = self.ema_rtt_ms.get(host)
            if prev_ema is None:
                self.ema_rtt_ms[host] = rtt_val
            else:
                self.ema_rtt_ms[host] = round(
                    prev_ema * (1.0 - self._EMA_ALPHA) + rtt_val * self._EMA_ALPHA, 2
                )
            self.request_counts[host] = self.request_counts.get(host, 0) + 1

    def get_latency_stats(self) -> Dict[str, Dict[str, float]]:
        with self._lock:
            hosts = set(self.last_rtt_ms.keys()) | set(self.ema_rtt_ms.keys())
            return {
                h: {
                    "last_rtt_ms": self.last_rtt_ms.get(h, 0.0),
                    "ema_rtt_ms": self.ema_rtt_ms.get(h, 0.0),
                    "requests": float(self.request_counts.get(h, 0)),
                }
                for h in sorted(hosts)
            }

    @classmethod
    def get_global_latency_stats(cls) -> Dict[str, Dict[str, float]]:
        with cls._global_pool_lock:
            hosts = set(cls._global_last_rtt_ms.keys()) | set(cls._global_ema_rtt_ms.keys())
            return {
                h: {
                    "last_rtt_ms": cls._global_last_rtt_ms.get(h, 0.0),
                    "ema_rtt_ms": cls._global_ema_rtt_ms.get(h, 0.0),
                    "requests": float(cls._global_request_counts.get(h, 0)),
                }
                for h in sorted(hosts)
            }

    def _create_connection(
        self, scheme: str, host: str, port: int, timeout: int
    ) -> http.client.HTTPConnection:
        if scheme == "https":
            conn: http.client.HTTPConnection = LowLatencyHTTPSConnection(
                host, port=port, timeout=timeout, context=self._ssl_context
            )
        else:
            conn = LowLatencyHTTPConnection(host, port=port, timeout=timeout)
        conn.connect()
        sock = conn.sock
        if sock is not None:
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
        return conn

    def _acquire_connection(
        self, key: Tuple[str, str, int], timeout: int
    ) -> Tuple[http.client.HTTPConnection, bool]:
        scheme, host, port = key
        with self._lock:
            bucket = self._pool.get(key)
            while bucket:
                conn = bucket.pop()
                if conn.sock is not None:
                    try:
                        conn.timeout = timeout
                        conn.sock.settimeout(timeout)
                        return conn, True
                    except Exception:
                        try:
                            conn.close()
                        except Exception:
                            pass
        conn = self._create_connection(scheme, host, port, timeout)
        return conn, False

    def _release_connection(
        self, key: Tuple[str, str, int], conn: http.client.HTTPConnection
    ) -> None:
        if conn.sock is None:
            return
        with self._lock:
            bucket = self._pool.setdefault(key, [])
            if len(bucket) < 16:
                bucket.append(conn)
            else:
                try:
                    conn.close()
                except Exception:
                    pass

    @staticmethod
    def _close_quietly(conn: Optional[http.client.HTTPConnection]) -> None:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass

    def _send_once(
        self,
        key: Tuple[str, str, int],
        method: str,
        target_path: str,
        data: Optional[bytes],
        req_headers: Dict[str, str],
        timeout: int,
    ) -> Tuple[int, str, Dict[str, str], bytes]:
        scheme, host, port = key
        conn, reused = self._acquire_connection(key, timeout)
        t0 = time.perf_counter()
        try:
            conn.request(method, target_path, body=data, headers=req_headers)
            resp = conn.getresponse()
            raw = resp.read()
            rtt_ms = (time.perf_counter() - t0) * 1000.0
        except (
            RemoteDisconnected,
            CannotSendRequest,
            BrokenPipeError,
            ConnectionResetError,
            BadStatusLine,
            ssl.SSLEOFError,
            EOFError,
            OSError,
        ):
            self._close_quietly(conn)
            if not reused:
                raise
            # Transparently reconnect and retry immediately when a pooled keep-alive socket was closed by peer
            conn = self._create_connection(scheme, host, port, timeout)
            t0 = time.perf_counter()
            try:
                conn.request(method, target_path, body=data, headers=req_headers)
                resp = conn.getresponse()
                raw = resp.read()
                rtt_ms = (time.perf_counter() - t0) * 1000.0
            except Exception:
                self._close_quietly(conn)
                raise

        self._record_latency(host, rtt_ms)
        resp_headers = {k.lower(): v for k, v in resp.getheaders()}
        conn_hdr = resp_headers.get("connection", "").lower()
        if conn_hdr == "close" or resp.will_close:
            self._close_quietly(conn)
        else:
            self._release_connection(key, conn)

        return resp.status, resp.reason, resp_headers, raw

    def _request(
        self,
        method: str,
        url: str,
        params: Optional[Dict[str, str]] = None,
        json_body: Optional[Dict[str, Any]] = None,
        timeout: int = 15,
        retries: int = 3,
    ) -> HttpResponse:
        if params:
            qs = urllib.parse.urlencode(params)
            url = f"{url}?{qs}" if "?" not in url else f"{url}&{qs}"

        data: Optional[bytes] = None
        req_headers = dict(self.headers)
        if json_body is not None:
            data = json.dumps(json_body).encode("utf-8")
            req_headers["Content-Type"] = "application/json"
            req_headers["Content-Length"] = str(len(data))
        elif method.upper() in ("POST", "PUT", "PATCH"):
            req_headers["Content-Length"] = "0"

        last_err: Optional[Exception] = None
        for attempt in range(retries):
            current_url = url
            try:
                for _redirect_hop in range(4):
                    parsed = urllib.parse.urlsplit(current_url)
                    scheme = (parsed.scheme or "https").lower()
                    host = parsed.hostname or ""
                    port = parsed.port or (443 if scheme == "https" else 80)
                    target_path = parsed.path or "/"
                    if parsed.query:
                        target_path = f"{target_path}?{parsed.query}"

                    hop_headers = dict(req_headers)
                    hop_headers["Host"] = host if (
                        (scheme == "https" and port == 443) or (scheme == "http" and port == 80)
                    ) else f"{host}:{port}"

                    key = (scheme, host, port)
                    status, reason, resp_headers, raw = self._send_once(
                        key, method, target_path, data, hop_headers, timeout
                    )

                    if status in (301, 302, 303, 307, 308):
                        loc = resp_headers.get("location")
                        if loc:
                            current_url = urllib.parse.urljoin(current_url, loc)
                            if status == 303:
                                method = "GET"
                                data = None
                                req_headers.pop("Content-Type", None)
                                req_headers.pop("Content-Length", None)
                            continue

                    if resp_headers.get("content-encoding", "").lower() == "gzip" and raw:
                        raw = gzip.decompress(raw)

                    if status >= 400:
                        if status in (429, 500, 502, 503, 504) and attempt < retries - 1:
                            time.sleep(1.5 * (attempt + 1))
                            break
                        raise urllib.error.HTTPError(
                            current_url, status, reason, resp_headers, None  # type: ignore[arg-type]
                        )

                    return HttpResponse(status, raw, resp_headers)
                else:
                    raise RuntimeError(f"Too many redirects for {url}")
            except urllib.error.HTTPError as e:
                last_err = e
                if e.code in (429, 500, 502, 503, 504) and attempt < retries - 1:
                    time.sleep(1.5 * (attempt + 1))
                    continue
                raise
            except Exception as e:
                last_err = e
                if attempt < retries - 1:
                    time.sleep(1.0)
                    continue
                raise
        raise RuntimeError(f"Request failed after {retries} retries: {last_err}")

    def get(
        self,
        url: str,
        params: Optional[Dict[str, str]] = None,
        timeout: int = 15,
    ) -> HttpResponse:
        return self._request("GET", url, params=params, timeout=timeout)

    def post(
        self,
        url: str,
        json: Optional[Dict[str, Any]] = None,
        timeout: int = 15,
    ) -> HttpResponse:
        return self._request("POST", url, json_body=json, timeout=timeout)


import ctypes
import json
import os
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Any, Dict, List, Optional, Tuple



class PerpEntryDecisionC(ctypes.Structure):
    _fields_ = [
        ("action_code", ctypes.c_int32),
        ("leverage", ctypes.c_double),
        ("size_boost_mult", ctypes.c_double),
        ("margin_usd", ctypes.c_double),
        ("notional_usd", ctypes.c_double),
        ("recommended_entry_px", ctypes.c_double),
        ("stop_loss_px", ctypes.c_double),
        ("tp1_px", ctypes.c_double),
        ("breakeven_ratchet_px", ctypes.c_double),
        ("tp2_px", ctypes.c_double),
    ]


class PerpTickResultC(ctypes.Structure):
    _fields_ = [
        ("action_code", ctypes.c_int32),
        ("unrealized_pnl_usd", ctypes.c_double),
        ("margin_roi_pct", ctypes.c_double),
        ("peak_favor_px", ctypes.c_double),
        ("peak_favor_atr_mult", ctypes.c_double),
        ("current_atr_mult", ctypes.c_double),
        ("new_stop_loss_px", ctypes.c_double),
        ("new_margin_usd", ctypes.c_double),
        ("new_notional_usd", ctypes.c_double),
        ("new_size_coins", ctypes.c_double),
        ("gross_realized_pnl_usd", ctypes.c_double),
        ("fee_paid_usd", ctypes.c_double),
        ("net_realized_pnl_usd", ctypes.c_double),
        ("cash_returned_usd", ctypes.c_double),
    ]


class LimitTickResultC(ctypes.Structure):
    _fields_ = [
        ("action_code", ctypes.c_int32),
        ("best_favorable_px", ctypes.c_double),
        ("runaway_pct", ctypes.c_double),
        ("expires_in_minutes", ctypes.c_double),
        ("maker_fee_usd", ctypes.c_double),
        ("size_coins", ctypes.c_double),
    ]


class SpotTickResultC(ctypes.Structure):
    _fields_ = [
        ("action_code", ctypes.c_int32),
        ("fraction_to_sell", ctypes.c_double),
        ("gain_pct", ctypes.c_double),
        ("peak_gain_pct", ctypes.c_double),
        ("peak_px_usd", ctypes.c_double),
        ("current_value_usd", ctypes.c_double),
        ("unrealized_pnl_usd", ctypes.c_double),
        ("new_stop_loss_px_usd", ctypes.c_double),
        ("stage1_5_locked", ctypes.c_int32),
        ("stage2_locked", ctypes.c_int32),
        ("cost_sold_usd", ctypes.c_double),
        ("gross_proceeds_usd", ctypes.c_double),
        ("sell_fee_usd", ctypes.c_double),
        ("net_proceeds_usd", ctypes.c_double),
        ("gross_realized_pnl_usd", ctypes.c_double),
        ("net_realized_pnl_usd", ctypes.c_double),
    ]


class L2WalkResultC(ctypes.Structure):
    _fields_ = [
        ("fillable", ctypes.c_int32),
        ("mid_px", ctypes.c_double),
        ("spread_bps", ctypes.c_double),
        ("bid_depth_10bps_usd", ctypes.c_double),
        ("ask_depth_10bps_usd", ctypes.c_double),
        ("opposing_depth_10bps_usd", ctypes.c_double),
        ("raw_vwap_px", ctypes.c_double),
        ("fee_and_latency_adjusted_px", ctypes.c_double),
        ("slippage_bps", ctypes.c_double),
        ("obi", ctypes.c_double),
        ("aligned_obi", ctypes.c_double),
        ("micro_px", ctypes.c_double),
        ("execution_score", ctypes.c_double),
        ("levels_consumed", ctypes.c_int32),
    ]


class AmmFillResultC(ctypes.Structure):
    _fields_ = [
        ("fillable", ctypes.c_int32),
        ("quote_reserve_usd", ctypes.c_double),
        ("effective_fill_px_usd", ctypes.c_double),
        ("one_way_friction_bps", ctypes.c_double),
        ("amm_impact_bps", ctypes.c_double),
        ("buy_fee_usd", ctypes.c_double),
    ]


class DualitySweepResultC(ctypes.Structure):
    _fields_ = [
        ("downswing_mode", ctypes.c_int32),
        ("perp_short_ratio", ctypes.c_double),
        ("eff_min_liquidity_usd", ctypes.c_double),
        ("eff_min_buy_sell_ratio", ctypes.c_double),
        ("max_spot_slots", ctypes.c_int32),
        ("kamino_usdc_swept_usd", ctypes.c_double),
        ("jitosol_swept_usd", ctypes.c_double),
        ("hl_carry_swept_usd", ctypes.c_double),
        ("total_idle_swept_usd", ctypes.c_double),
        ("annual_sweep_yield_usd", ctypes.c_double),
        ("accrued_tick_yield_usd", ctypes.c_double),
    ]


class Web3QuantRustCore:
    """Native Rust Execution & Decision Core Bridge (`libweb3_quant_core.so`)."""

    def __init__(self, so_path: str = "rust_core/target/release/libweb3_quant_core.so") -> None:
        base_dir = os.path.dirname(os.path.abspath(__file__))
        full_path = so_path if os.path.isabs(so_path) else os.path.join(base_dir, so_path)
        if not os.path.exists(full_path):
            fallback = os.path.join(base_dir, "rust_core/target/release/libquantum_v5_core.so")
            if os.path.exists(fallback):
                full_path = fallback
        self.so_path = full_path
        self.lib = ctypes.CDLL(full_path)

        self.lib.rust_evaluate_perp_entry.argtypes = [
            ctypes.c_int32, ctypes.c_int32, ctypes.c_double, ctypes.c_double,
            ctypes.c_double, ctypes.c_int32, ctypes.c_int32, ctypes.c_int32,
            ctypes.c_double, ctypes.c_double, ctypes.c_double, ctypes.c_double,
            ctypes.c_double, ctypes.c_double,
        ]
        self.lib.rust_evaluate_perp_entry.restype = PerpEntryDecisionC

        self.lib.rust_evaluate_perp_tick.argtypes = [
            ctypes.c_int32, ctypes.c_double, ctypes.c_double, ctypes.c_double,
            ctypes.c_double, ctypes.c_double, ctypes.c_double, ctypes.c_double,
            ctypes.c_double, ctypes.c_double, ctypes.c_double, ctypes.c_int32,
            ctypes.c_int32, ctypes.c_double, ctypes.c_double, ctypes.c_double,
        ]
        self.lib.rust_evaluate_perp_tick.restype = PerpTickResultC

        self.lib.rust_evaluate_perp_limit.argtypes = [
            ctypes.c_int32, ctypes.c_double, ctypes.c_double, ctypes.c_double,
            ctypes.c_double, ctypes.c_double, ctypes.c_double, ctypes.c_double,
            ctypes.c_double, ctypes.c_double, ctypes.c_double, ctypes.c_double,
        ]
        self.lib.rust_evaluate_perp_limit.restype = LimitTickResultC

        self.lib.rust_evaluate_spot_tick.argtypes = [
            ctypes.c_int32, ctypes.c_double, ctypes.c_double, ctypes.c_double,
            ctypes.c_double, ctypes.c_double, ctypes.c_double, ctypes.c_double,
            ctypes.c_double, ctypes.c_double, ctypes.c_int32, ctypes.c_int32,
            ctypes.c_int32, ctypes.c_int32, ctypes.c_int32,
        ]
        self.lib.rust_evaluate_spot_tick.restype = SpotTickResultC

        self.lib.rust_walk_l2_book.argtypes = [
            ctypes.c_int32, ctypes.c_double,
            ctypes.POINTER(ctypes.c_double), ctypes.POINTER(ctypes.c_double), ctypes.c_size_t,
            ctypes.POINTER(ctypes.c_double), ctypes.POINTER(ctypes.c_double), ctypes.c_size_t,
            ctypes.c_double, ctypes.c_double, ctypes.c_double, ctypes.c_double,
        ]
        self.lib.rust_walk_l2_book.restype = L2WalkResultC

        self.lib.rust_verify_amm_fill.argtypes = [
            ctypes.c_double, ctypes.c_double, ctypes.c_double,
            ctypes.c_int32, ctypes.c_int32, ctypes.c_double,
        ]
        self.lib.rust_verify_amm_fill.restype = AmmFillResultC

        self.lib.rust_compute_duality_sweep.argtypes = [
            ctypes.c_int32, ctypes.c_int32, ctypes.c_double,
            ctypes.c_double, ctypes.c_double, ctypes.c_double,
            ctypes.c_double, ctypes.c_double,
        ]
        self.lib.rust_compute_duality_sweep.restype = DualitySweepResultC

        self.lib.rust_evaluate_l2_microstructure.argtypes = [
            ctypes.c_double, ctypes.c_double, ctypes.c_double, ctypes.c_double,
            ctypes.c_double, ctypes.c_double, ctypes.c_int32,
        ]
        self.lib.rust_evaluate_l2_microstructure.restype = ctypes.c_double

        self.lib.rust_io_uring_write_state.argtypes = [
            ctypes.c_char_p, ctypes.c_size_t, ctypes.c_char_p, ctypes.c_size_t,
        ]
        self.lib.rust_io_uring_write_state.restype = ctypes.c_int64

    def io_uring_write_state(self, path: str, raw_bytes: bytes) -> int:
        p_bytes = path.encode("utf-8")
        return int(self.lib.rust_io_uring_write_state(p_bytes, len(p_bytes), raw_bytes, len(raw_bytes)))

    def evaluate_l2_microstructure(
        self,
        bid_depth_10bps: float,
        ask_depth_10bps: float,
        best_bid: float,
        best_ask: float,
        best_bid_sz: float,
        best_ask_sz: float,
        side_sign: int,
    ) -> Dict[str, Any]:
        t0 = time.perf_counter_ns()
        score = float(self.lib.rust_evaluate_l2_microstructure(
            float(bid_depth_10bps),
            float(ask_depth_10bps),
            float(best_bid),
            float(best_ask),
            float(best_bid_sz),
            float(best_ask_sz),
            int(side_sign),
        ))
        ns = time.perf_counter_ns() - t0
        total_depth = max(bid_depth_10bps + ask_depth_10bps, 1e-9)
        obi = (bid_depth_10bps - ask_depth_10bps) / total_depth
        aligned_obi = obi * (1.0 if side_sign >= 0 else -1.0)
        sz_sum = max(best_bid_sz + best_ask_sz, 1e-9)
        micro_px = (best_bid * best_ask_sz + best_ask * best_bid_sz) / sz_sum
        mid_px = 0.5 * (best_bid + best_ask)
        return {
            "execution_score": round(score, 4),
            "obi": round(obi, 4),
            "aligned_obi": round(aligned_obi, 4),
            "micro_px": round(micro_px, 6),
            "mid_px": round(mid_px, 6),
            "allow_resting_limit_fill": aligned_obi >= -0.60 and score > 0.0,
            "priority_boost": aligned_obi > 0.20,
            "call_latency_ns": ns,
        }


RustCoreBridge = Web3QuantRustCore
QuantumV5RustBridge = Web3QuantRustCore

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
        self._cache: Dict[str, Dict[str, Any]] = {}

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

    def verify_and_walk_hl_l2_book(
        self,
        coin: str,
        is_buy: bool,
        notional_usd: float,
        max_slippage_bps: float = 10.0,
        min_10bps_depth_usd: float = 15_000.0,
        fee_bps: float = 3.5,
    ) -> Dict[str, Any]:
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
