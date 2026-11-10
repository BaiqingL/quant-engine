"""One bounded, anonymous Kraken source-feasibility capture; no strategy code.

The exact four GETs and three public subscriptions are fixed here. Run only after
source review. A successful capture is transport evidence, not a passed source
audit, live paper study, trading eligibility check, or profitability result.
WebSocket clocks surround application recv(), which may dequeue buffered data;
they must never be described as precise physical socket-arrival timestamps.
"""
from __future__ import annotations

import argparse
from contextlib import contextmanager
from decimal import Decimal
import hashlib
import http.client
import importlib.metadata
import json
import os
from pathlib import Path
import signal
import threading
import time
import urllib.error
import urllib.request


SCHEMA = "kraken-btcusd-source-capture-v1"
DEPENDENCY_VERSION = "17.4"
URLS = (
    "https://api.kraken.com/0/public/Time",
    "https://api.kraken.com/0/public/AssetPairs?pair=XBTUSD",
    "https://api.kraken.com/0/public/OHLC?pair=XBTUSD&interval=1440&since=1776902400",
    "https://api.kraken.com/0/public/OHLC?pair=XBTUSD&interval=60&since=1794096000",
)
WS_URL = "wss://ws.kraken.com/v2"
SUBSCRIPTIONS = (
    {"method": "subscribe", "params": {"channel": "instrument", "snapshot": True}, "req_id": 1},
    {"method": "subscribe", "params": {"channel": "book", "symbol": ["BTC/USD"],
                                       "depth": 10, "snapshot": True}, "req_id": 2},
    {"method": "subscribe", "params": {"channel": "trade", "symbol": ["BTC/USD"],
                                       "snapshot": True}, "req_id": 3},
)
REQUEST_SECONDS = 10
TOTAL_SECONDS = 120
CAPTURE_SECONDS = 30
MAX_HTTP_BYTES = 512 * 1024
MAX_ERROR_BYTES = 64 * 1024
MAX_WS_MESSAGE_BYTES = 2 * 1024 * 1024
MAX_WS_BYTES = 8 * 1024 * 1024
MAX_WS_MESSAGES = 10_000
HTTP_SPACING_SECONDS = 1


class ProbeError(ValueError):
    pass


def sha256(raw):
    return hashlib.sha256(raw).hexdigest()


def clock():
    return {"wall_ns": time.time_ns(), "monotonic_ns": time.monotonic_ns()}


def encode(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def strict_object(raw):
    def unique(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError("duplicate")
            result[key] = value
        return result

    def reject(_value):
        raise ValueError("nonfinite")

    try:
        value = json.loads(raw.decode("utf-8"), object_pairs_hook=unique,
                           parse_float=Decimal, parse_constant=reject)
        if not isinstance(value, dict):
            raise ValueError("not object")
        return value
    except (ValueError, UnicodeError, RecursionError):
        raise ProbeError("invalid_json_object") from None


class Budget:
    def __init__(self):
        self.end = time.monotonic() + TOTAL_SECONDS

    def remaining(self):
        remaining = self.end - time.monotonic()
        if remaining <= 0:
            raise ProbeError("overall_deadline")
        return remaining


@contextmanager
def deadline(seconds, category, budget):
    """Absolute Unix main-thread deadline, including continuous slow streams."""
    if threading.current_thread() is not threading.main_thread():
        raise ProbeError("deadline_requires_main_thread")
    if signal.getitimer(signal.ITIMER_REAL) != (0.0, 0.0):
        raise ProbeError("existing_alarm")
    remaining = budget.remaining()
    if remaining <= seconds:
        seconds, category = remaining, "overall_deadline"
    old = signal.getsignal(signal.SIGALRM)

    def expired(_signum, _frame):
        raise ProbeError(category)

    signal.signal(signal.SIGALRM, expired)
    signal.setitimer(signal.ITIMER_REAL, seconds)
    try:
        yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, old)


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def http_error_302(self, req, fp, code, msg, headers):
        raise urllib.error.HTTPError(req.full_url, code, msg, headers, fp)
    http_error_301 = http_error_303 = http_error_307 = http_error_308 = http_error_302


def new_file(path, raw):
    with path.open("xb") as output:
        output.write(raw)
        output.flush()
        os.fsync(output.fileno())
    path.chmod(0o444)


def error_name(error):
    return str(error) if isinstance(error, ProbeError) else type(error).__name__


def fetch(url, destination, number, opener, budget, requests):
    if number >= len(URLS) or url != URLS[number]:
        raise ProbeError("unexpected_request")
    metadata = {"url": url, "method": "GET", "before": clock(), "status": None,
                "body_complete": False, "body_truncated": False, "failure": None}
    requests.append(metadata)
    chunks, total, failure = [], 0, None
    limit = MAX_ERROR_BYTES
    response = None
    try:
        with deadline(REQUEST_SECONDS, "request_deadline", budget):
            request = urllib.request.Request(url, method="GET", headers={
                "User-Agent": "Offline-source-feasibility/1", "Accept": "application/json",
                "Accept-Encoding": "identity"})
            try:
                response = opener.open(request, timeout=min(REQUEST_SECONDS, budget.remaining()))
            except urllib.error.HTTPError as exc:
                response = exc
            with response:
                metadata.update(status=int(response.status), response_url=response.geturl(),
                                headers=[list(item) for item in response.headers.items()], headers_received=clock())
                limit = MAX_HTTP_BYTES if response.status == 200 else MAX_ERROR_BYTES
                lengths = [value for key, value in response.headers.items()
                           if key.lower() == "content-length"]
                declared, invalid_length = None, False
                if lengths:
                    try:
                        if (len(lengths) != 1 or not lengths[0].isascii()
                                or not lengths[0].isdecimal()):
                            raise ValueError("invalid content length")
                        declared = int(lengths[0])
                    except (AttributeError, ValueError):
                        invalid_length = True
                metadata.update(declared_content_lengths=lengths,
                                invalid_declared_content_length=invalid_length)
                while total < limit:
                    chunk = response.read1(min(65536, limit - total))
                    if not chunk:
                        metadata["body_complete"] = True
                        break
                    if len(chunk) > limit - total:
                        raise ProbeError("reader_exceeded_limit")
                    chunks.append(chunk)
                    total += len(chunk)
                if total == limit and declared == total:
                    metadata["body_complete"] = True
                metadata["body_truncated"] = not metadata["body_complete"]
                if response.geturl() != url:
                    raise ProbeError("changed_response_url")
                if response.status != 200:
                    raise ProbeError(f"http_status_{response.status}")
                if invalid_length:
                    raise ProbeError("invalid_content_length")
                if not metadata["body_complete"]:
                    raise ProbeError("http_body_limit")
                if declared is not None and declared != total:
                    raise ProbeError("http_length_mismatch")
                if response.headers.get("Content-Encoding", "identity") != "identity":
                    raise ProbeError("unsupported_content_encoding")
    except (Exception, KeyboardInterrupt) as exc:
        if isinstance(exc, http.client.IncompleteRead):
            partial = bytes(exc.partial)
            kept = partial[:max(0, limit - total)]
            chunks.append(kept)
            metadata.update(incomplete_read_partial_bytes=len(kept),
                            incomplete_read_partial_truncated=len(kept) != len(partial))
        failure = error_name(exc)
    finally:
        metadata["after"] = clock()
        raw = b"".join(chunks)
        name = f"http-{number + 1}.body"
        new_file(destination / name, raw)
        metadata.update(body_path=name, body_bytes=len(raw), body_sha256=sha256(raw), failure=failure)
        if response is not None and not metadata["body_complete"]:
            metadata["body_truncated"] = True
    if failure:
        raise ProbeError(failure)
    try:
        payload = strict_object(raw)
        if payload.get("error") != [] or not isinstance(payload.get("result"), dict):
            raise ProbeError("rest_error_or_schema")
    except ProbeError as exc:
        metadata["failure"] = str(exc)
        raise


def websocket_connector(timeout):
    """Pinned connector, one attempt, with redirects explicitly disabled."""
    if importlib.metadata.version("websockets") != DEPENDENCY_VERSION:
        raise ProbeError("dependency_version_mismatch")
    import websockets.http11 as http11
    from websockets.sync.client import reconnect

    # Override environment-derived parser defaults in this standalone process.
    http11.MAX_BODY_SIZE = MAX_ERROR_BYTES
    http11.MAX_LINE_LENGTH = 8192
    http11.MAX_NUM_HEADERS = 64

    class OneAttempt(reconnect):
        def process_redirect(self, exc):
            return exc

    return OneAttempt(WS_URL, proxy=None, compression=None, ping_interval=None,
                      open_timeout=timeout, close_timeout=1, max_size=MAX_WS_MESSAGE_BYTES,
                      max_queue=1, user_agent_header="Offline-source-feasibility/1").connect()


def ws_schema(payload, acknowledgments):
    """Transport schema only; no OHLC values, book reconstruction, or signals."""
    if "error" in payload:
        raise ProbeError("websocket_error_message")
    if payload.get("method") == "subscribe":
        req_id = payload.get("req_id")
        if type(req_id) is not int or req_id not in (1, 2, 3):
            raise ProbeError("unexpected_ack_id")
        result = payload.get("result", {})
        expected = SUBSCRIPTIONS[req_id - 1]["params"]["channel"]
        if (payload.get("success") is not True or not isinstance(result, dict)
                or result.get("channel") != expected or req_id in acknowledgments
                or (req_id != 1 and result.get("symbol") != "BTC/USD")):
            raise ProbeError("invalid_subscription_ack")
        acknowledgments.add(req_id)
    elif payload.get("channel") not in {"instrument", "book", "trade", "status", "heartbeat"}:
        raise ProbeError("unexpected_websocket_message")
    elif payload.get("channel") in {"instrument", "book", "trade"}:
        if payload.get("type") not in {"snapshot", "update"}:
            raise ProbeError("unexpected_data_type")
        if payload["channel"] in {"book", "trade"}:
            data = payload.get("data")
            if not isinstance(data, list) or not data or any(
                    not isinstance(row, dict) or row.get("symbol") != "BTC/USD" for row in data):
                raise ProbeError("unexpected_data_symbol")


def payload_records_valid(raw, records):
    """Records must partition every retained byte exactly, even after SIGALRM."""
    offset = 0
    try:
        for record in records:
            count = record["bytes"]
            if (type(record["offset"]) is not int or record["offset"] != offset
                    or type(count) is not int or count < 0 or offset + count > len(raw)
                    or record["sha256"] != sha256(raw[offset:offset + count])):
                return False
            offset += count
        return offset == len(raw)
    except (KeyError, TypeError):
        return False


def capture_ws(destination, connector, budget, metadata):
    ws, chunks, total, failure = None, [], 0, None
    acknowledgments = set()
    metadata.update(url=WS_URL, before=clock(), messages=[], sent=[], failure=None,
                    received_payload_bytes=0, clock_semantics="application recv/dequeue bounds")
    try:
        with deadline(REQUEST_SECONDS, "websocket_handshake_deadline", budget):
            ws = connector(min(REQUEST_SECONDS, budget.remaining()))
        metadata["connected"] = clock()
        response = ws.response
        metadata["handshake"] = {"status": response.status_code,
                                  "headers": [list(item) for item in response.headers.raw_items()]}
        if response.status_code != 101:
            raise ProbeError("unexpected_handshake_status")
        end = time.monotonic() + CAPTURE_SECONDS
        with deadline(CAPTURE_SECONDS, "websocket_capture_deadline", budget):
            for subscription in SUBSCRIPTIONS:
                raw = encode(subscription)
                sent = {"before": clock(), "text": raw.decode(), "sha256": sha256(raw)}
                metadata["sent"].append(sent)
                ws.send(raw.decode())
                sent["after"] = clock()
            while True:
                remaining = min(end - time.monotonic(), budget.remaining())
                if remaining <= 0:
                    break
                if len(metadata["messages"]) >= MAX_WS_MESSAGES:
                    raise ProbeError("websocket_message_count_limit")
                before = clock()
                try:
                    message = ws.recv(timeout=remaining)
                except TimeoutError:
                    if time.monotonic() < end - 0.001:
                        raise ProbeError("premature_receive_timeout")
                    break
                after = clock()
                raw = message.encode("utf-8") if isinstance(message, str) else bytes(message)
                available = min(MAX_WS_MESSAGE_BYTES, MAX_WS_BYTES - total)
                kept = raw[:available]
                record = {"before": before, "after": after, "offset": total,
                          "bytes": len(kept), "sha256": sha256(kept),
                          "message_type": "text" if isinstance(message, str) else "binary",
                          "truncated": len(kept) != len(raw), "schema_checked": False}
                metadata["messages"].append(record)
                chunks.append(kept)
                total += len(kept)
                if record["truncated"] or total >= MAX_WS_BYTES:
                    raise ProbeError("websocket_payload_limit")
                if not isinstance(message, str):
                    raise ProbeError("unexpected_binary_message")
                ws_schema(strict_object(raw), acknowledgments)
                record["schema_checked"] = True
    except (Exception, KeyboardInterrupt) as exc:
        failure = error_name(exc)
        if failure in {"websocket_capture_deadline", "overall_deadline"}:
            # An alarm can arrive after recv() consumes a complete message but
            # before its record exists. Byte/offset consistency cannot detect
            # that wholly missing record, so hard interruptions always fail.
            metadata["interrupted_message_may_be_unrecorded"] = True
        response = getattr(exc, "response", None)
        if response is not None:
            body = bytes(response.body)[:MAX_ERROR_BYTES]
            new_file(destination / "ws-handshake-error.body", body)
            metadata["handshake"] = {"status": response.status_code,
                "headers": [list(item) for item in response.headers.raw_items()], "body_path": "ws-handshake-error.body",
                "body_bytes": len(body), "body_sha256": sha256(body),
                "body_truncated": len(response.body) > MAX_ERROR_BYTES}
    finally:
        if ws is not None:
            metadata["close_before"] = clock()
            try:
                with deadline(2, "websocket_close_deadline", budget):
                    ws.close(code=1000, reason="bounded feasibility capture ended")
            except Exception as exc:
                metadata["close_failure"] = error_name(exc)
                failure = failure or error_name(exc)
            finally:
                ws.close_socket()
                metadata.update(close_code=ws.close_code, close_reason=ws.close_reason,
                                close_after=clock())
        raw = b"".join(chunks)
        new_file(destination / "ws-payloads.bin", raw)
        metadata.update(after=clock(), payload_path="ws-payloads.bin", payload_sha256=sha256(raw),
                        received_payload_bytes=len(raw), acknowledged_request_ids=sorted(acknowledgments))
        metadata["payload_integrity_valid"] = payload_records_valid(raw, metadata["messages"])
        if not metadata["payload_integrity_valid"]:
            metadata["prior_failure"] = failure
            failure = "websocket_capture_integrity_failure"
        if any(not record.get("schema_checked") for record in metadata["messages"]):
            failure = failure or "websocket_schema_check_interrupted"
        if acknowledgments != {1, 2, 3}:
            failure = failure or "missing_subscription_ack"
        metadata["failure"] = failure
    if failure:
        raise ProbeError(failure)


def capture(destination, *, opener=None, connector=None):
    """Inject only synthetic transports in tests. Actual CLI checks reviewed hash."""
    destination = Path(destination).absolute()
    if destination.parent.is_symlink() or destination.parent.resolve() != destination.parent:
        raise ProbeError("symlink_output_parent")
    destination.mkdir(mode=0o700)  # Never resume or overwrite an existing path.
    parent_fd = os.open(destination.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(parent_fd)
    finally:
        os.close(parent_fd)
    budget = Budget()
    manifest = {"schema": SCHEMA, "source_sha256": sha256(Path(__file__).read_bytes()),
                "before": clock(), "status": "failed", "requests": [], "websocket": {},
                "market": "Kraken BTC/USD spot", "fixed_boundary_unix_seconds": 1794268800,
                "dependency": {"websockets": DEPENDENCY_VERSION},
                "source_audit_passed": False, "strategy_or_returns_evaluated": False,
                "trading_eligibility_verified": False, "account_fees_verified": False,
                "fee_conflict_policy": "Preserve all metadata; no favorable fee selection."}
    opener = opener or urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())
    connector = connector or websocket_connector
    try:
        for number, url in enumerate(URLS):
            if number:
                with deadline(HTTP_SPACING_SECONDS + 1, "spacing_deadline", budget):
                    time.sleep(HTTP_SPACING_SECONDS)
            fetch(url, destination, number, opener, budget, manifest["requests"])
        capture_ws(destination, connector, budget, manifest["websocket"])
        manifest["status"] = "transport_capture_complete_pending_offline_audit"
        manifest["stop_reason"] = "planned_capture_end"
    except (Exception, KeyboardInterrupt) as exc:
        manifest["stop_reason"] = error_name(exc)
    finally:
        manifest["after"] = clock()
        new_file(destination / "manifest.json", encode(manifest) + b"\n")
        fd = os.open(destination, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    return manifest


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", required=True)
    parser.add_argument("--reviewed-source-sha256", required=True)
    args = parser.parse_args()
    if args.reviewed_source_sha256 != sha256(Path(__file__).read_bytes()):
        parser.error("reviewed source hash does not match")
    if importlib.metadata.version("websockets") != DEPENDENCY_VERSION:
        parser.error("install the pinned websockets dependency before capture")
    result = capture(args.output)
    print(json.dumps({"status": result["status"], "stop_reason": result["stop_reason"]}))
    return 0 if result["status"] != "failed" else 1


if __name__ == "__main__":
    raise SystemExit(main())
