"""Bounded public Kraken GET transport. No retries or account endpoints."""
from __future__ import annotations

import http.client
import urllib.error
import urllib.parse
import urllib.request

from research.kraken_paper.lifecycle import absolute_deadline, EmergencyDeadline, system_clock
from research.kraken_source.capture import NoRedirect

SECOND = 1_000_000_000
BASE = "https://api.kraken.com/0/public/"


def request_url(kind, day_start_ns):
    if type(day_start_ns) is not int or day_start_ns < 201 * 86400 * SECOND or day_start_ns % (86400 * SECOND):
        raise ValueError("invalid_day")
    routes = {"time": "Time", "metadata": "AssetPairs?pair=XBTUSD",
              "ohlc": "OHLC?pair=XBTUSD&interval=1440&since=" + str(day_start_ns // SECOND - 201 * 86400)}
    if kind not in routes:
        raise ValueError("invalid_public_request")
    return BASE + routes[kind]


def fetch(kind, day_start_ns, *, clock=system_clock, guard=absolute_deadline, opener=None):
    url = request_url(kind, day_start_ns)
    return bounded_get(url, kind=kind, clock=clock, guard=guard, opener=opener)


def bounded_get(url, *, kind, max_bytes=524288, error_max_bytes=65536,
                timeout_seconds=10, retain_headers=("content-type", "content-length", "date"),
                clock=system_clock, guard=absolute_deadline, opener=None):
    """Capture one HTTPS GET, retaining bounded partial bodies on failure.

    Public adapters own endpoint selection. ``retain_headers=None`` retains all
    response header pairs, including duplicate cache headers, in received order.
    The spot ``fetch`` wrapper retains its original caps and header projection.
    """
    parsed = urllib.parse.urlsplit(url)
    if (parsed.scheme != "https" or not parsed.hostname or parsed.username is not None
            or parsed.password is not None or parsed.fragment):
        raise ValueError("invalid_https_url")
    if any(type(value) is not int or value <= 0 for value in (max_bytes, error_max_bytes, timeout_seconds)):
        raise ValueError("invalid_request_bounds")
    before = clock()
    result = {"kind": kind, "url": url, "before": before, "after": None,
              "status": None, "headers": {}, "raw": b"", "complete": False,
              "failure": None, "possible_unrecorded_bytes": False}
    response = None
    try:
        with guard(before["monotonic_ns"] + timeout_seconds * SECOND):
            opener = opener or urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())
            request = urllib.request.Request(url, method="GET", headers={"Accept": "application/json", "User-Agent": "defi-paper-research/1"})
            try:
                response = opener.open(request, timeout=timeout_seconds)
            except urllib.error.HTTPError as error:
                response = error
            result["status"] = response.code
            declared_lengths = [value for key, value in response.headers.items() if key.lower() == "content-length"]
            result["headers"] = {key.lower(): value for key, value in response.headers.items()
                                 if retain_headers is None or key.lower() in retain_headers}
            if retain_headers is None:
                result["header_pairs"] = [list(pair) for pair in response.headers.items()]
            cap = max_bytes if response.code == 200 else error_max_bytes
            while len(result["raw"]) <= cap:
                try:
                    part = response.read(min(16384, cap + 1 - len(result["raw"])))
                except http.client.IncompleteRead as error:
                    result["raw"] += error.partial[:cap + 1 - len(result["raw"])]
                    raise
                result["raw"] += part
                if not part:
                    result["complete"] = True
                    break
            if len(result["raw"]) > cap:
                result["raw"] = result["raw"][:cap]
                result["failure"] = "body_byte_limit"
                result["complete"] = False
            declared = declared_lengths[0] if len(declared_lengths) == 1 else None
            if len(declared_lengths) > 1 or declared is not None and (not declared.isascii() or not declared.isdecimal()
                    or len(declared) > 20 or int(declared) != len(result["raw"])):
                result["complete"] = False
                result["failure"] = result["failure"] or "content_length_invalid_or_mismatch"
            response.close()
            response = None
    except (EmergencyDeadline, Exception, KeyboardInterrupt) as error:
        result["failure"] = type(error).__name__
        result["complete"] = False
        result["possible_unrecorded_bytes"] = True
    finally:
        if response is not None:
            # HTTPResponse.close closes the underlying file/socket; it does not drain.
            try:
                response.close()
            except (EmergencyDeadline, Exception, KeyboardInterrupt) as error:
                result["complete"] = False
                result["failure"] = result["failure"] or type(error).__name__
                result["cleanup_failure"] = type(error).__name__
    result["after"] = clock()
    if result["status"] != 200:
        result["complete"] = False
        result["failure"] = result["failure"] or "http_status"
    if result["after"]["monotonic_ns"] >= before["monotonic_ns"] + timeout_seconds * SECOND:
        result["complete"] = False
        result["failure"] = result["failure"] or "request_deadline"
    return result
