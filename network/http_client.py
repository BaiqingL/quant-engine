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

        except Exception:
            # IncompleteRead and other protocol failures must not leak sockets.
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
