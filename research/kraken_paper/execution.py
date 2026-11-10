"""One bounded Kraken observation window; no network, orders or accounting.

Raw persistence and derived-event persistence are injected. A successful supplied
acknowledgement is a contract assertion, not independent collection attestation.
"""
from __future__ import annotations

from copy import deepcopy
from datetime import datetime
from decimal import Decimal
import hashlib
import json
import re

from research.kraken_source.validate import AuditError, Book, number, parse


CONTRACT_SHA256 = "5564f0d31c55b836dcdb52ae798a56f1507d31c1a10460ab32b0d2cc2128ce86"
SECOND = 1_000_000_000
MINUTE = 60 * SECOND
DAY = 86400 * SECOND
MAX_MESSAGE = 2 * 1024 * 1024
MAX_PAYLOAD = 16 * 1024 * 1024
MAX_RECORDS = 20_000
MAX_TRADE_ROWS = 50_000
MAX_BATCH = 1000
SUBSCRIPTIONS = (
    '{"method":"subscribe","params":{"channel":"instrument","execution_venue":"international","snapshot":true},"req_id":1}',
    '{"method":"subscribe","params":{"channel":"book","symbol":["BTC/USD"],"depth":10,"snapshot":true},"req_id":2}',
    '{"method":"subscribe","params":{"channel":"trade","symbol":["BTC/USD"],"snapshot":false},"req_id":3}',
)
_RFC3339 = re.compile(r"(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)(?:\.(\d{1,9}))?Z\Z", re.ASCII)
_HASH = re.compile(r"[0-9a-f]{64}\Z")
_CONSTRAINTS = ("qty_min", "cost_min", "price_increment", "qty_increment")
_PRECISIONS = ("qty_precision", "price_precision")


class ExecutionError(ValueError):
    pass


def _require(condition, reason):
    if not condition:
        raise ExecutionError(reason)


def _integer(value, minimum=0):
    _require(type(value) is int and value >= minimum, "invalid_integer")
    return value


def _clock(value):
    _require(type(value) is dict and set(value) == {"wall_ns", "monotonic_ns"}, "invalid_clock")
    return {key: _integer(item) for key, item in value.items()}


def _not_before(later, earlier):
    return all(later[key] >= earlier[key] for key in ("wall_ns", "monotonic_ns"))


def _jsonable(value):
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, dict):
        return {key: _jsonable(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_jsonable(item) for item in value]
    return value


def canonical_bytes(event):
    return json.dumps(event, sort_keys=True, separators=(",", ":"),
                      ensure_ascii=False, allow_nan=False).encode("utf-8")


def event_sha256(event):
    return hashlib.sha256(canonical_bytes(event)).hexdigest()


def timestamp_ns(value):
    """Parse exact UTC integer nanoseconds, including dates outside float range."""
    match = _RFC3339.fullmatch(value) if type(value) is str else None
    _require(match is not None, "invalid_rfc3339")
    try:
        delta = datetime.fromisoformat(match[1]) - datetime(1970, 1, 1)
    except ValueError:
        raise ExecutionError("invalid_rfc3339") from None
    seconds = delta.days * 86400 + delta.seconds
    return seconds * SECOND + int((match[2] or "").ljust(9, "0"))


def _ack_shape(value, *, hash_field="event_sha256", expected=None):
    _require(type(value) is dict and value.get("durable") is True, "durable_ack_missing")
    digest = value.get(hash_field)
    _require(type(digest) is str and _HASH.fullmatch(digest) is not None, "invalid_ack_hash")
    _require(expected is None or digest == expected, "ack_hash_mismatch")
    _integer(value.get("sequence"), 1)
    _clock(value.get("persisted_at"))
    return deepcopy(value)


class ExecutionObserver:
    def __init__(self, *, window_start_ns, expected_instrument, decision_ack,
                 event_sink, source_mode):
        _integer(window_start_ns)
        _require(window_start_ns % DAY in (3600 * SECOND, 23 * 3600 * SECOND), "invalid_window")
        _require(source_mode in ("synthetic", "unverified_external"), "invalid_source_mode")
        _require(callable(event_sink), "invalid_event_sink")
        _require(type(expected_instrument) is dict and
                 set(expected_instrument) == set(_CONSTRAINTS + _PRECISIONS), "invalid_instrument_constraints")
        self.expected = {key: number(expected_instrument[key]) for key in _CONSTRAINTS}
        self.expected.update({key: _integer(expected_instrument[key]) for key in _PRECISIONS})
        _require(all(self.expected[key] <= 18 for key in _PRECISIONS), "instrument_precision_bound")
        self.start, self.end = window_start_ns, window_start_ns + MINUTE
        self.sink, self.mode = event_sink, source_mode
        self.decision_ack = _ack_shape(decision_ack)
        linked = _ack_shape(decision_ack.get("linked_ack"))
        _require(linked["sequence"] > decision_ack["sequence"] and
                 _not_before(linked["persisted_at"], decision_ack["persisted_at"]) and
                 linked["persisted_at"]["wall_ns"] < self.start - MINUTE, "invalid_decision_link")
        self._last_clock, self._journal_sequence = linked["persisted_at"], linked["sequence"]
        self._raw_sequence = 0
        self._raw_bytes = self._records = self._trade_rows = 0
        self._acks, self._instrument = set(), None
        self._instrument_snapshot = False
        self._book, self._book_evidence = Book(), None
        self._last_book_source = None
        self._trade_ids, self._last_trade_id, self._last_trade_source = {}, None, None
        self.arm = self.candidate = None
        self.failures = []
        self.coverage_valid = True
        self.halted = self.finished = self._sink_failed = False

    def _advance(self, value):
        clock = _clock(value)
        _require(_not_before(clock, self._last_clock), "backwards_clock")
        self._last_clock = clock
        return clock

    def _accept_ack(self, ack, *, hash_field, expected):
        ack = _ack_shape(ack, hash_field=hash_field, expected=expected)
        _require(ack["sequence"] > self._journal_sequence, "unordered_ack_sequence")
        self._advance(ack["persisted_at"])
        self._journal_sequence = ack["sequence"]
        return ack

    def _emit(self, kind, **payload):
        event = {"schema": "kraken-paper-execution-event-v1", "kind": kind,
                 "contract_sha256": CONTRACT_SHA256, "source_mode": self.mode,
                 "venue": "kraken_spot", "symbol": "BTC/USD", "execution_venue": "international",
                 "window_start_ns": self.start, "window_end_ns": self.end, **deepcopy(payload)}
        try:
            ack = self.sink(deepcopy(event))
            return self._accept_ack(ack, hash_field="event_sha256", expected=event_sha256(event))
        except BaseException:
            self.halted = self._sink_failed = True
            self.coverage_valid = False
            if "event_persistence_failed" not in self.failures:
                self.failures.append("event_persistence_failed")
            raise

    def _critical(self, kind, payload, deadline):
        ack = self._emit(kind, **payload)
        linked = self._emit("execution_acknowledgement", acknowledged_kind=kind,
                            acknowledgement=ack, deadline_ns=deadline)
        return ack, linked, linked["persisted_at"]["wall_ns"] < deadline

    def _stop(self, reason):
        self.coverage_valid = False
        if reason not in self.failures:
            self.failures.append(reason)
        self.halted = True
        if not self._sink_failed:
            self._emit("execution_failure", reason=reason,
                       candidate_already_valid=bool(self.candidate and self.candidate.get("valid")))
        raise ExecutionError(reason)

    def snapshot(self):
        return deepcopy({"schema": "kraken-paper-execution-report-v1",
                         "contract_sha256": CONTRACT_SHA256, "source_mode": self.mode,
                         "window_start_ns": self.start, "window_end_ns": self.end,
                         "arm": self.arm, "candidate": self.candidate,
                         "coverage_valid": self.coverage_valid, "halted": self.halted,
                         "finished": self.finished, "failures": self.failures,
                         "records": self._records, "raw_bytes": self._raw_bytes,
                         "trade_rows": self._trade_rows, "subscription_acks": sorted(self._acks),
                         "source_admission": False, "contemporaneous_validation": False})

    def tick(self, clock):
        _require(not self.finished and not self.halted, "observer_not_running")
        try:
            at = self._advance(clock)
            if self.arm is not None:
                return self.snapshot()
            if at["wall_ns"] >= self.start:
                self._stop("arm_window_missed")
            if at["wall_ns"] < self.start - MINUTE:
                return self.snapshot()
            book = self._book_evidence
            ready = (self._acks == {1, 2, 3} and self._instrument is not None and book is not None
                     and book["valid"] and 0 <= at["wall_ns"] - book["receipt_time_ns"] <= SECOND)
            if not ready:
                return self.snapshot()
            self.arm = {"valid": False, "tick": at, "ack": None, "linked_ack": None}
            ack, linked, timely = self._critical("execution_arm", {
                "tick": at, "decision_ack": self.decision_ack,
                "instrument": self._instrument, "book": deepcopy(book)}, self.start)
            self.arm.update(ack=ack, linked_ack=linked, valid=timely)
            if not timely:
                self._stop("arm_persistence_late")
            return self.snapshot()
        except (AuditError, KeyError, TypeError, ExecutionError) as exc:
            if self.halted:
                raise
            self._stop(str(exc))

    def _record(self, record):
        _require(type(record) is dict, "invalid_raw_record")
        raw = record.get("raw")
        _require(type(raw) is bytes and len(raw) <= MAX_MESSAGE, "raw_message_bound")
        _require(record.get("complete") is True and record.get("truncated") is False
                 and record.get("message_type") == "text", "incomplete_or_binary_record")
        sequence = _integer(record.get("sequence"), 1)
        _require(sequence > self._raw_sequence, "raw_sequence_reused_or_reversed")
        _require(record.get("bytes") == len(raw) and type(record.get("bytes")) is int
                 and record.get("sha256") == hashlib.sha256(raw).hexdigest(), "raw_hash_or_size")
        before, after = _clock(record.get("before")), _clock(record.get("after"))
        _require(_not_before(before, self._last_clock) and _not_before(after, before), "raw_clock_order")
        _require(self._records < MAX_RECORDS and self._raw_bytes + len(raw) <= MAX_PAYLOAD, "raw_window_bound")
        self._advance(after)
        raw_ack = self._accept_ack(record.get("raw_ack"), hash_field="sha256", expected=record["sha256"])
        _require(type(raw_ack.get("bytes")) is int and raw_ack["bytes"] == len(raw), "raw_ack_size")
        self._records += 1
        self._raw_bytes += len(raw)
        self._raw_sequence = sequence
        return raw, {"raw_sequence": sequence, "raw_sha256": record["sha256"],
                     "raw_ack": raw_ack, "observed_at_ns": after["wall_ns"], "clock": after}

    def consume(self, raw_record):
        _require(not self.finished and not self.halted, "observer_not_running")
        try:
            raw, ref = self._record(raw_record)
            if ref["observed_at_ns"] >= self.end:
                return self.snapshot()  # Retained raw evidence, never a replacement candidate.
            _require(ref["observed_at_ns"] >= self.start - 75 * SECOND, "raw_before_connection_window")
            payload = parse(raw)
            _require(type(payload) is dict and "error" not in payload, "source_error_or_shape")
            _require(payload.get("execution_venue", "international") == "international", "source_venue")
            if payload.get("method") == "subscribe":
                self._subscription(payload)
            else:
                channel = payload.get("channel")
                if channel == "instrument":
                    self._metadata(payload, ref)
                elif channel == "book":
                    self._book_message(payload, ref)
                elif channel == "trade":
                    self._trades(payload, ref)
                elif channel == "status":
                    rows = payload.get("data")
                    _require(type(rows) is list and len(rows) == 1
                             and type(rows[0]) is dict
                             and rows[0].get("system") == "online", "system_not_online")
                else:
                    _require(channel == "heartbeat", "unexpected_source_channel")
            return self.snapshot()
        except Exception as exc:
            if self.halted:
                raise
            self._stop(str(exc))

    def _subscription(self, payload):
        req = _integer(payload.get("req_id"), 1)
        _require(req in (1, 2, 3) and req not in self._acks and payload.get("success") is True,
                 "subscription_ack")
        result = payload["result"]
        _require(type(result) is dict, "subscription_result_shape")
        _require(result.get("channel") == {1: "instrument", 2: "book", 3: "trade"}[req], "subscription_channel")
        _require(result.get("snapshot") is (req != 3), "subscription_snapshot")
        if req == 1:
            _require(result.get("execution_venue", "international") == "international", "subscription_venue")
        else:
            _require(result.get("symbol") == "BTC/USD", "subscription_symbol")
        if req == 2:
            _require(type(result.get("depth")) is int and result["depth"] == 10, "subscription_depth")
        self._acks.add(req)

    def _metadata(self, payload, ref):
        kind = payload.get("type")
        _require(kind in ("snapshot", "update"), "instrument_kind")
        _require((kind == "snapshot" and not self._instrument_snapshot) or
                 (kind == "update" and self._instrument_snapshot), "instrument_snapshot_order")
        data = payload["data"]
        _require(type(data) is dict and type(data.get("pairs", [])) is list, "instrument_shape")
        _require(all(type(row) is dict for row in data.get("pairs", [])), "instrument_pair_shape")
        _require(data.get("execution_venue", "international") == "international", "instrument_venue")
        rows = [row for row in data.get("pairs", []) if type(row) is dict and row.get("symbol") == "BTC/USD"]
        _require(len(rows) <= 1 and (kind != "snapshot" or len(rows) == 1), "instrument_pair_count")
        for row in rows:
            _require(row.get("base") == "BTC" and row.get("quote") == "USD"
                     and row.get("status") == "online"
                     and row.get("execution_venue", "international") == "international", "instrument_identity_status")
            for key in _CONSTRAINTS:
                _require(number(row[key]) == self.expected[key], "instrument_conflict_" + key)
            for key in _PRECISIONS:
                _require(_integer(row[key]) == self.expected[key], "instrument_conflict_" + key)
            self._instrument = {"constraints": _jsonable(self.expected), **deepcopy(ref)}
        self._instrument_snapshot = True

    def _book_message(self, payload, ref):
        self._book_evidence = {"valid": False, **deepcopy(ref)}  # Never fall back after a bad update.
        data, kind = payload.get("data"), payload.get("type")
        _require(type(data) is list and len(data) == 1 and type(data[0]) is dict, "book_shape")
        row = data[0]
        source = None if "timestamp" not in row and kind == "snapshot" else timestamp_ns(row.get("timestamp"))
        _require(source is None or (source <= ref["observed_at_ns"] and
                 (self._last_book_source is None or source >= self._last_book_source)), "book_clock_order")
        self._book.apply(kind, row)
        if source is not None:
            self._last_book_source = source
        bid, ask = max(self._book.bids), min(self._book.asks)
        self._book_evidence.update(valid=True, receipt_time_ns=ref["observed_at_ns"], source_time_ns=source,
                                   bid_price=str(bid), bid_qty=str(self._book.bids[bid][1]),
                                   ask_price=str(ask), ask_qty=str(self._book.asks[ask][1]))

    def _book_audit(self, observed):
        book = deepcopy(self._book_evidence)
        if book is None or not book["valid"]:
            return {"valid": False, "reasons": ["no_valid_latest_book"], "book": book}
        receipt_age = observed - book["receipt_time_ns"]
        source_age = None if book["source_time_ns"] is None else observed - book["source_time_ns"]
        reasons = []
        if not 0 <= receipt_age <= SECOND:
            reasons.append("book_receipt_stale_or_future")
        if source_age is None or not 0 <= source_age <= SECOND:
            reasons.append("book_source_stale_missing_or_future")
        return {**book, "valid": not reasons, "reasons": reasons,
                "receipt_age_ns": receipt_age, "source_age_ns": source_age}

    def _trades(self, payload, ref):
        rows = payload.get("data")
        _require(type(rows) is list and 1 <= len(rows) <= MAX_BATCH, "trade_batch_bound_or_shape")
        _require(self._trade_rows + len(rows) <= MAX_TRADE_ROWS, "trade_row_bound")
        indices = [{"row_index": index, "decoded_row_sha256": event_sha256(_jsonable(row))}
                   for index, row in enumerate(rows)]
        # Reserve by timestamp alone before any derived-event write can fail.
        if (payload.get("type") == "update" and self.candidate is None
                and self.start <= ref["observed_at_ns"] < self.end):
            for index, row in enumerate(rows):
                try:
                    source = timestamp_ns(row.get("timestamp") if type(row) is dict else None)
                except ExecutionError:
                    source = None
                if source is None or source >= self.start:
                    self.candidate = {"consumed": True, "status": "invalid_reference", "valid": False,
                                      "errors": [], "raw_sequence": ref["raw_sequence"],
                                      "raw_sha256": ref["raw_sha256"], "row_index": index,
                                      "observed_at_ns": ref["observed_at_ns"], "source_time_ns": source,
                                      "ack": None, "linked_ack": None}
                    break
        self._emit("trade_batch_index", **deepcopy(ref), rows=indices, message_type=payload.get("type"))
        self._trade_rows += len(rows)
        _require(payload.get("type") == "update", "unexpected_trade_snapshot_or_kind")
        for index, row in enumerate(rows):
            self._trade(row, index, ref)

    def _trade(self, row, index, ref):
        errors = []
        if type(row) is not dict:
            row = {}
            errors.append("trade_row_shape")
        try:
            source = timestamp_ns(row.get("timestamp"))
        except ExecutionError:
            source = None
            errors.append("invalid_trade_timestamp")
        selected = (self.candidate is not None and self.candidate["raw_sequence"] == ref["raw_sequence"]
                    and self.candidate["row_index"] == index and self.candidate["ack"] is None)
        if row.get("symbol") != "BTC/USD" or row.get("side") not in ("buy", "sell") or row.get("ord_type") not in ("limit", "market"):
            errors.append("trade_identity")
        price = quantity = trade_id = None
        for field in ("price", "qty"):
            try:
                value = str(number(row.get(field)))
                if field == "price":
                    price = value
                else:
                    quantity = value
            except AuditError:
                errors.append("invalid_trade_" + field)
        try:
            trade_id = _integer(row.get("trade_id"), 1)
        except ExecutionError:
            errors.append("invalid_trade_id")
        if trade_id is not None:
            identity = event_sha256(_jsonable(row))
            if trade_id in self._trade_ids:
                errors.append("duplicate_trade_id" if identity == self._trade_ids[trade_id] else "conflicting_trade_id")
            if self._last_trade_id is not None and trade_id < self._last_trade_id:
                errors.append("decreasing_trade_id")
            self._trade_ids.setdefault(trade_id, identity)
            self._last_trade_id = trade_id
        if source is not None:
            if self._last_trade_source is not None and source < self._last_trade_source:
                errors.append("decreasing_trade_timestamp")
            self._last_trade_source = source
            if source > ref["observed_at_ns"]:
                errors.append("future_trade_timestamp")
        if selected:
            if source is not None and source >= self.end:
                errors.append("trade_source_after_window")
            if self.arm is None or not self.arm["valid"]:
                errors.append("not_durably_armed")
        disposition = ("candidate" if selected else "backlog" if source is not None and source < self.start
                       else "after_candidate" if self.candidate is not None else "outside_receipt_window")
        self._emit("trade_row", **deepcopy(ref), row_index=index, disposition=disposition,
                   source_time_ns=source, trade_id=trade_id, errors=list(errors))
        if selected:
            audit = self._book_audit(ref["observed_at_ns"])
            self.candidate.update(price=price, qty=quantity, trade_id=trade_id, errors=list(errors), book_audit=audit)
            ack, linked, timely = self._critical("execution_reference", {
                "candidate": deepcopy(self.candidate), "validation_passed": not errors,
                "arm_linked_ack": None if self.arm is None else self.arm["linked_ack"]}, self.end)
            if not timely:
                errors.append("reference_persistence_late")
            self.candidate.update(ack=ack, linked_ack=linked, errors=list(errors), valid=not errors,
                                  status="invalid_reference" if errors else "valid_reference")
            if not audit["valid"]:
                self.coverage_valid = False
            if errors:
                self._stop("invalid_first_candidate:" + ",".join(errors))
        elif errors:
            self._stop("invalid_trade_row:" + ",".join(errors))

    def finish(self, clock, *, lifecycle_complete):
        _require(not self.finished and type(lifecycle_complete) is bool, "invalid_finish")
        try:
            at = self._advance(clock)
            if not lifecycle_complete:
                self.failures.append("lifecycle_incomplete")
            if at["wall_ns"] < self.end:
                self.failures.append("window_ended_early")
            if self.arm is None or not self.arm["valid"]:
                self.failures.append("missing_valid_arm")
            if self.candidate is None:
                self.failures.append("missing_reference")
            if self.failures or self.candidate is None or not self.candidate["valid"]:
                self.coverage_valid = False
            self._emit("execution_finish", clock=at, lifecycle_complete=lifecycle_complete,
                       coverage_valid=self.coverage_valid, failures=list(self.failures),
                       candidate=deepcopy(self.candidate))
            self.finished = True
            return self.snapshot()
        except (AuditError, KeyError, TypeError, ExecutionError) as exc:
            if self._sink_failed:
                raise
            self._stop(str(exc))
