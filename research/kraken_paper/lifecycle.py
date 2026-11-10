"""Bounded application-dequeue lifecycle, with no CLI or default connection.

Receipts are in memory, not durable journal acknowledgments or proof of source
arrival time. This module does not validate market data or authorize a study.
The optional public factory is lazy; only explicit context entry connects.
"""
from __future__ import annotations

from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
import hashlib
import importlib.metadata
import math
import signal
import socket
import threading
import time


DEPENDENCY_VERSION = "17.4"
WS_URL = "wss://ws.kraken.com/v2"
SUBSCRIPTIONS = (
    '{"method":"subscribe","params":{"channel":"instrument","snapshot":true},"req_id":1}',
    '{"method":"subscribe","params":{"channel":"book","symbol":["BTC/USD"],"depth":10,"snapshot":true},"req_id":2}',
    '{"method":"subscribe","params":{"channel":"trade","symbol":["BTC/USD"],"snapshot":true},"req_id":3}',
)
SECOND = 1_000_000_000


class LifecycleError(ValueError):
    pass


class EmergencyDeadline(BaseException):
    """Bypass third-party Exception cleanup that may wait past the hard limit."""


@dataclass(frozen=True)
class Limits:
    observation_ns: int = 30 * SECOND
    cleanup_ns: int = 3 * SECOND
    connect_ns: int = 10 * SECOND
    poll_ns: int = SECOND // 4
    close_ns: int = SECOND
    max_message_bytes: int = 2 * 1024 * 1024
    max_payload_bytes: int = 8 * 1024 * 1024
    max_messages: int = 10_000

    def __post_init__(self):
        for name, value in vars(self).items():
            if type(value) is not int or value <= 0:
                raise LifecycleError(f"invalid_limit:{name}")
        if self.close_ns >= self.cleanup_ns:
            raise LifecycleError("close_must_fit_cleanup_reserve")
        if self.max_message_bytes > self.max_payload_bytes:
            raise LifecycleError("message_limit_exceeds_payload_limit")
        for value in (self.connect_ns, self.observation_ns + self.cleanup_ns):
            try:
                if not math.isfinite(value / SECOND):
                    raise OverflowError
            except OverflowError:
                raise LifecycleError("unrepresentable_deadline") from None


def system_clock():
    return {"wall_ns": time.time_ns(), "monotonic_ns": time.monotonic_ns()}


@contextmanager
def absolute_deadline(end_ns):
    """Unix main-thread emergency guard; separate handshake and capture scopes."""
    if threading.current_thread() is not threading.main_thread():
        raise LifecycleError("deadline_requires_main_thread")
    if signal.getitimer(signal.ITIMER_REAL) != (0.0, 0.0):
        raise LifecycleError("existing_alarm")
    remaining = end_ns - time.monotonic_ns()
    if remaining <= 0:
        raise EmergencyDeadline("emergency_deadline")
    old = signal.getsignal(signal.SIGALRM)

    def expired(_signum, _frame):
        raise EmergencyDeadline("emergency_deadline")

    try:
        signal.signal(signal.SIGALRM, expired)
        signal.setitimer(signal.ITIMER_REAL, remaining / SECOND)
        yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, old)


def public_connection_factory(limits):
    """Return a pinned, one-attempt context; construction performs no network."""
    if importlib.metadata.version("websockets") != DEPENDENCY_VERSION:
        raise LifecycleError("dependency_version_mismatch")
    from websockets.sync.client import ClientConnection, reconnect

    class OwnedConnection(ClientConnection):
        def __init__(self, sock, protocol, **kwargs):
            # Retain ownership before initialization starts threads or handshake.
            self.socket = sock
            connector.owned_connection = self
            super().__init__(sock, protocol, **kwargs)

    class OneAttempt(reconnect):
        def process_redirect(self, exc):
            return exc

        def open_socket(self, deadline):
            sock = super().open_socket(deadline)
            self.owned_sockets.append(sock)
            return sock

        def enable_tls(self, sock, deadline):
            # The emergency sentinel bypasses library Exception cleanup. Own
            # the TCP socket before TLS begins, and the wrapped socket after it.
            if not any(owned is sock for owned in self.owned_sockets):
                self.owned_sockets.append(sock)
            wrapped = super().enable_tls(sock, deadline)
            self.owned_sockets.append(wrapped)
            return wrapped

    connector = OneAttempt(
        WS_URL, proxy=None, compression=None, ping_interval=None,
        open_timeout=limits.connect_ns / SECOND,
        close_timeout=limits.close_ns / SECOND,
        max_size=limits.max_message_bytes, max_queue=1,
        create_connection=OwnedConnection,
        user_agent_header="Bounded-source-lifecycle/1",
    )
    connector.owned_connection = None  # Survives reconnect.__exit__ deleting connection.
    connector.owned_sockets = []
    return connector


def _error(exc):
    return {"type": type(exc).__name__, "message": str(exc)[:512]}


def _close_evidence(ws):
    protocol = ws.protocol

    def frame(value):
        return None if value is None else {"code": int(value.code), "reason": value.reason}

    return {
        "state": protocol.state.name,
        "sent": frame(protocol.close_sent), "received": frame(protocol.close_rcvd),
        "received_then_sent": protocol.close_rcvd_then_sent,
        "code": ws.close_code, "reason": ws.close_reason,
        "connection_error": None if ws.connection_exc is None else _error(ws.connection_exc),
    }


def _retain(records, message, before, sequence, limits):
    """One bounded entry owns its bytes; no separate raw/metadata mutations."""
    if records and records[-1]["sequence"] == sequence:
        return records[-1]  # Recovery after append but before assignment completed.
    offset = records[-1]["offset"] + records[-1]["bytes"] if records else 0
    available = min(limits.max_message_bytes, limits.max_payload_bytes - offset)
    if isinstance(message, str):
        prefix = message[:available].encode("utf-8")
        raw = prefix[:available]
        truncated = len(message) > available or len(prefix) > available
    elif isinstance(message, bytes):
        raw, truncated = message[:available], len(message) > available
    else:
        raise LifecycleError("unexpected_message_type")
    record = {
        "sequence": sequence, "offset": offset, "before": before, "after": None,
        "eligible": None, "complete": False, "raw": raw,
        "bytes": len(raw), "sha256": hashlib.sha256(raw).hexdigest(),
        "message_type": "text" if isinstance(message, str) else "binary",
        "truncated": truncated,
    }
    records.append(record)
    return record


def _audit_records(result):
    offset, previous = 0, -1
    valid = True
    for record in result["records"]:
        valid &= (record["offset"] == offset and record["sequence"] > previous
                  and record["bytes"] == len(record["raw"])
                  and record["sha256"] == hashlib.sha256(record["raw"]).hexdigest())
        offset += len(record["raw"])
        previous = record["sequence"]
    result["retained_bytes"], result["integrity_valid"] = offset, valid


def collect(connection_factory, *, limits=Limits(), clock=system_clock,
            guard=absolute_deadline, observation_cutoff_ns=None,
            subscriptions=SUBSCRIPTIONS, on_tick=None, on_record=None):
    """Enter exactly one injected context and collect a bounded raw receipt.

    A factory must be lazy and expose its acquired connection as owned_connection,
    connection, or itself (with socket), even when context entry is interrupted.
    Its owned_sockets also retain any pre-connection TCP/TLS resources. The pinned
    factory retains socket ownership across TLS and before connection initialization.
    The optional absolute cutoff is frozen before entry and bounded by start +
    observation_ns. Omitting it selects relative component-test mode, not a
    prospective study window. Its snapshot=true subscriptions likewise require
    a separately registered adapter if a future study requires snapshot=false.
    Synthetic tests inject clocks and guards together. No retries, post-cutoff draining,
    persistence, schema acceptance, or physical socket-arrival claims occur.
    Before is sampled before recv; after is an upper bound sampled after bounded
    encoding, hashing, and retention, not the exact instant recv returned.
    Eligibility conservatively requires this post-retention upper bound < cutoff.
    The check immediately before recv is its initiation bound, not an atomic OS
    scheduling guarantee. Any ambiguous interruption is an explicit failure.
    """
    if not isinstance(limits, Limits):
        raise LifecycleError("invalid_limits")
    if (not isinstance(subscriptions, tuple) or len(subscriptions) != 3
            or any(not isinstance(value, str) or len(value) > 4096 for value in subscriptions)
            or any(value is not None and not callable(value) for value in (on_tick, on_record))):
        raise LifecycleError("invalid_stream_adapter")
    result = {"status": "failed", "failures": [], "records": [], "sent": [],
              "phase": "setup", "close": None, "possible_unrecorded_message": False,
              "durable": False,
              "clock_semantics": "before recv to after encoding/hash/retention; completion upper bound",
              "source_validated": False}
    records, cleanup = result["records"], ExitStack()
    ws, connector, pending, before, sequence = None, None, None, None, 0
    previous_ns = -1

    def stamp():
        nonlocal previous_ns
        value = clock()
        if (not isinstance(value, dict) or set(value) != {"wall_ns", "monotonic_ns"}
                or any(type(v) is not int or v < 0 for v in value.values())
                or value["monotonic_ns"] < previous_ns):
            raise LifecycleError("invalid_or_reversed_clock")
        previous_ns = value["monotonic_ns"]
        return dict(value)

    def fail(exc):
        result["failures"].append(_error(exc))
        if result["phase"] == "receiving_or_retaining":
            result["possible_unrecorded_message"] = True

    try:
        result["started"] = stamp()
        started_ns = result["started"]["monotonic_ns"]
        cutoff = observation_cutoff_ns
        result["cutoff_mode"] = "absolute" if cutoff is not None else "relative_component_test"
        if cutoff is not None:
            if (type(cutoff) is not int or not started_ns < cutoff <= started_ns + limits.observation_ns):
                raise LifecycleError("invalid_or_expired_observation_cutoff")
            result.update(cutoff_ns=cutoff, emergency_deadline_ns=cutoff + limits.cleanup_ns)
        handshake_end = started_ns + limits.connect_ns
        if cutoff is not None:
            handshake_end = min(handshake_end, cutoff)
        result["handshake_deadline_ns"] = handshake_end
        result["phase"] = "handshake"
        with guard(handshake_end):
            connector = connection_factory(limits)
            ws = cleanup.enter_context(connector)
            result["connected"] = stamp()
            if result["connected"]["monotonic_ns"] >= handshake_end:
                raise EmergencyDeadline("handshake_deadline")
        if cutoff is None:
            cutoff = result["connected"]["monotonic_ns"] + limits.observation_ns
        emergency = cutoff + limits.cleanup_ns
        result.update(cutoff_ns=cutoff, emergency_deadline_ns=emergency)
        with guard(emergency):
            try:
                result["phase"] = "subscriptions"
                for text in subscriptions:
                    sent = {"before": stamp(), "after": None, "text": text}
                    if sent["before"]["monotonic_ns"] >= cutoff:
                        raise LifecycleError("subscriptions_exhausted_observation")
                    result["sent"].append(sent)
                    ws.send(text)
                    sent["after"] = stamp()
                    if sent["after"]["monotonic_ns"] >= cutoff:
                        raise LifecycleError("subscriptions_exhausted_observation")
                result["phase"] = "observing"
                while True:
                    before = stamp()
                    remaining = cutoff - before["monotonic_ns"]
                    if remaining <= 0:
                        break
                    if on_tick is not None:
                        result["phase"] = "stream_callback"
                        on_tick(dict(before))
                        before = stamp()
                        remaining = cutoff - before["monotonic_ns"]
                        if remaining <= 0:
                            break
                    if len(records) >= limits.max_messages:
                        raise LifecycleError("message_count_limit")
                    if records and records[-1]["offset"] + records[-1]["bytes"] >= limits.max_payload_bytes:
                        raise LifecycleError("payload_byte_limit")
                    sequence += 1
                    result["phase"] = "receiving_or_retaining"
                    try:
                        pending = ws.recv(timeout=min(limits.poll_ns, remaining) / SECOND)
                    except TimeoutError:
                        result["phase"] = "observing"
                        continue  # An early ordinary timeout does not end the window.
                    record = _retain(records, pending, before, sequence, limits)
                    pending = None
                    record["after"] = stamp()
                    record["eligible"] = record["after"]["monotonic_ns"] < cutoff
                    record["complete"] = True
                    result["phase"] = "stream_callback"
                    if on_record is not None:
                        on_record(dict(record))
                    result["phase"] = "observing"
                    if record["truncated"]:
                        raise LifecycleError("message_or_payload_byte_limit")
                    if record["message_type"] != "text":
                        raise LifecycleError("unexpected_binary_message")
            except EmergencyDeadline:
                raise
            except (Exception, KeyboardInterrupt) as exc:
                fail(exc)
            result["phase"] = "closing"
            result["close_before"] = stamp()
            cleanup.close()  # Supported context exit; no second connection or drain.
            result["close_after"] = stamp()
            result["close"] = _close_evidence(ws)
            result["close_evidence_phase"] = "after_context_exit"
            _audit_records(result)
            result["finished"] = stamp()
            if result["finished"]["monotonic_ns"] >= emergency:
                raise EmergencyDeadline("cleanup_reserve_exhausted")
            close = result["close"]
            if (close["state"] != "CLOSED" or close["sent"] is None
                    or close["received"] is None or close["code"] != 1000
                    or close["sent"]["code"] != 1000 or close["connection_error"] is not None):
                raise LifecycleError("cleanup_incomplete")
            result["phase"] = "finished"
    except (EmergencyDeadline, Exception, KeyboardInterrupt) as exc:
        fail(exc)
    finally:
        # Never let ExitStack attempt a fresh graceful close outside the guard.
        cleanup.pop_all()
        # Entry may finish acquiring a resource before caller assignment, and
        # connector.__exit__ may delete its active connection before raising.
        if ws is None and connector is not None:
            ws = (getattr(connector, "owned_connection", None)
                  or getattr(connector, "connection", None))
            if ws is None and hasattr(connector, "socket"):
                ws = connector
        if pending is not None:
            try:
                _retain(records, pending, before, sequence, limits)
            except (EmergencyDeadline, Exception, KeyboardInterrupt) as exc:
                fail(exc)
                result["possible_unrecorded_message"] = True
        sockets = list(getattr(connector, "owned_sockets", ())) if connector is not None else []
        if ws is not None:
            sockets.append(ws.socket)
        sockets = list({id(sock): sock for sock in sockets}.values())
        if sockets and result["phase"] != "finished":
            # Emergency local socket abort performs no further application recv.
            # Do not call close_socket(): it can wait on the protocol mutex.
            result["abort_errors"] = []
            for sock in sockets:
                for operation in (lambda: sock.shutdown(socket.SHUT_RDWR), sock.close):
                    try:
                        operation()
                    except (EmergencyDeadline, Exception, KeyboardInterrupt) as exc:
                        result["abort_errors"].append(_error(exc))
            result["socket_abort_attempted"] = True
            result["socket_abort_count"] = len(sockets)
        if ws is not None and result["phase"] != "finished":
            try:
                result["close"] = _close_evidence(ws)
                result["close_evidence_phase"] = "after_local_abort_unconfirmed"
            except (EmergencyDeadline, Exception, KeyboardInterrupt) as exc:
                result["close_evidence_error"] = _error(exc)
        if result["phase"] != "finished":
            _audit_records(result)
        if not result["integrity_valid"] or any(not r["complete"] for r in records):
            fail(LifecycleError("incomplete_or_inconsistent_record"))
        if not result["failures"] and result["phase"] == "finished":
            result["status"] = "lifecycle_complete_pending_source_validation"
    return result
