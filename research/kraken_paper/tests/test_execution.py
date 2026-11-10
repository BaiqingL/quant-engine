from copy import deepcopy
from datetime import datetime, timedelta
from pathlib import Path
import hashlib
import json
import socket
import unittest
from unittest import mock
import zlib

from research.kraken_paper import execution as e


START = 1794272400 * e.SECOND  # Fabricated 2026-11-10 01:00 UTC window.
EXPECTED = {"qty_min": "0.0001", "cost_min": "0.5", "price_increment": "0.1",
            "qty_increment": "0.00000001", "qty_precision": 8, "price_precision": 1}


def source_time(ns):
    seconds, fraction = divmod(ns, e.SECOND)
    value = datetime(1970, 1, 1) + timedelta(seconds=seconds)
    return value.strftime("%Y-%m-%dT%H:%M:%S") + f".{fraction:09d}Z"


def crc(asks, bids):
    parts = []
    for levels in (asks, bids):
        for level in levels:
            for field in ("price", "qty"):
                parts.append(str(level[field]).replace(".", "").lstrip("0"))
    return zlib.crc32("".join(parts).encode()) & 0xffffffff


def book(at, *, kind="snapshot", qty="100.0", with_time=True):
    asks, bids = [{"price": "101.0", "qty": qty}], [{"price": "99.0", "qty": qty}]
    row = {"symbol": "BTC/USD", "asks": asks, "bids": bids, "checksum": crc(asks, bids)}
    if with_time:
        row["timestamp"] = source_time(at)
    return {"channel": "book", "type": kind, "data": [row]}


def trade(at, *, tid=1, price="100.0", qty="0.5", **changes):
    return {"symbol": "BTC/USD", "side": "buy", "ord_type": "limit", "price": price,
            "qty": qty, "trade_id": tid, "timestamp": source_time(at), **changes}


def trades(*rows, kind="update"):
    return {"channel": "trade", "type": kind, "data": list(rows)}


class Fixture:
    def __init__(self):
        self.now = START - 75 * e.SECOND
        self.sequence, self.raw_sequence = 2, 0
        self.events = []
        self.fail_kind = self.late_kind = self.bad_hash_kind = None
        first = {"durable": True, "event_sha256": "a" * 64, "sequence": 1,
                 "persisted_at": self.clock(START - 3600 * e.SECOND + 10 * e.SECOND)}
        first["linked_ack"] = {"durable": True, "event_sha256": "b" * 64, "sequence": 2,
                               "persisted_at": self.clock(START - 3600 * e.SECOND + 11 * e.SECOND)}
        self.observer = e.ExecutionObserver(window_start_ns=START, expected_instrument=EXPECTED,
                                           decision_ack=first, event_sink=self.sink, source_mode="synthetic")

    def clock(self, at=None):
        value = self.now if at is None else at
        return {"wall_ns": value, "monotonic_ns": value - 12345}

    def sink(self, event):
        self.events.append(deepcopy(event))
        if event["kind"] == self.fail_kind:
            raise OSError("synthetic fsync failure")
        self.now += 1
        if event["kind"] == self.late_kind:
            self.now = max(self.now, START + e.MINUTE)
        self.sequence += 1
        return {"durable": True, "event_sha256": "c" * 64 if event["kind"] == self.bad_hash_kind else e.event_sha256(event),
                "sequence": self.sequence, "persisted_at": self.clock()}

    def raw(self, payload, at=None):
        if at is not None:
            self.now = max(self.now, at)
        raw = payload if type(payload) is bytes else json.dumps(payload, separators=(",", ":")).encode()
        before = self.clock()
        self.now += 1
        after = self.clock()
        self.raw_sequence += 1
        self.sequence += 1
        self.now += 1
        digest = hashlib.sha256(raw).hexdigest()
        return {"sequence": self.raw_sequence, "raw": raw, "bytes": len(raw), "sha256": digest,
                "before": before, "after": after, "complete": True, "truncated": False,
                "message_type": "text", "raw_ack": {"durable": True, "sha256": digest, "bytes": len(raw),
                    "sequence": self.sequence, "persisted_at": self.clock(), "path": "fabricated.bin", "kind": "ws"}}

    def consume(self, payload, at=None):
        return self.observer.consume(self.raw(payload, at))

    def prerequisites(self, *, with_book_time=True):
        for req, channel in ((1, "instrument"), (2, "book"), (3, "trade")):
            result = {"channel": channel, "snapshot": req != 3}
            if req != 1:
                result["symbol"] = "BTC/USD"
            if req == 2:
                result["depth"] = 10
            self.consume({"method": "subscribe", "req_id": req, "success": True, "result": result})
        row = {"symbol": "BTC/USD", "base": "BTC", "quote": "USD", "status": "online", **EXPECTED}
        self.consume({"channel": "instrument", "type": "snapshot", "data": {"pairs": [row]}})
        self.consume(book(START - 59 * e.SECOND, with_time=with_book_time), START - 59 * e.SECOND)

    def arm(self):
        self.prerequisites()
        self.now += 1
        return self.observer.tick(self.clock())

    def fresh_book(self):
        self.consume(book(START, kind="update"), START)

    def valid_candidate(self):
        self.arm()
        self.fresh_book()
        return self.consume(trades(trade(START)), START)

    def finish(self, complete=True):
        self.now = max(self.now, START + e.MINUTE)
        return self.observer.finish(self.clock(), lifecycle_complete=complete)


class ExecutionTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(mock.patch.object(socket.socket, "connect", side_effect=AssertionError("network forbidden")))
        self.enterContext(mock.patch.object(socket, "create_connection", side_effect=AssertionError("network forbidden")))

    def test_exact_integer_nanoseconds_and_invalid_source_clocks(self):
        self.assertEqual(e.timestamp_ns("1970-01-01T00:00:00.000000001Z"), 1)
        self.assertEqual(e.timestamp_ns("1969-12-31T23:59:59.999999999Z"), -1)
        text = "9999-12-31T23:59:59.123456789Z"
        days = (datetime(9999, 12, 31) - datetime(1970, 1, 1)).days
        self.assertEqual(e.timestamp_ns(text), (days * 86400 + 86399) * e.SECOND + 123456789)
        for bad in ("2026-02-30T00:00:00Z", "2026-01-01T00:00:60Z", "2026-01-01T00:00:00+00:00", "2026-01-01T00:00:00.1234567890Z", True):
            with self.subTest(bad=bad), self.assertRaises(e.ExecutionError):
                e.timestamp_ns(bad)

    def test_valid_reference_requires_arm_and_both_durable_links(self):
        f = Fixture()
        report = f.valid_candidate()
        candidate = report["candidate"]
        self.assertTrue(candidate["valid"])
        self.assertTrue(candidate["book_audit"]["valid"])
        self.assertLess(candidate["ack"]["sequence"], candidate["linked_ack"]["sequence"])
        self.assertLess(candidate["linked_ack"]["persisted_at"]["wall_ns"], START + e.MINUTE)
        self.assertEqual(candidate["price"], "100.0")
        self.assertEqual([row["acknowledged_kind"] for row in f.events if row["kind"] == "execution_acknowledgement"], ["execution_arm", "execution_reference"])
        self.assertTrue(f.finish()["coverage_valid"])
        self.assertFalse(report["source_admission"])

    def test_no_auto_arm_when_metadata_arrives_after_tick(self):
        f = Fixture()
        f.now = START - 60 * e.SECOND
        self.assertIsNone(f.observer.tick(f.clock())["arm"])
        f.prerequisites()
        self.assertIsNone(f.observer.snapshot()["arm"])
        f.fresh_book()
        with self.assertRaisesRegex(e.ExecutionError, "not_durably_armed"):
            f.consume(trades(trade(START)))
        self.assertTrue(f.observer.candidate["consumed"])
        self.assertFalse(f.observer.candidate["valid"])

    def test_arm_only_in_window_and_requires_fresh_crc_book(self):
        f = Fixture()
        self.assertIsNone(f.observer.tick(f.clock())["arm"])
        f.prerequisites()
        f.now = START - 50 * e.SECOND
        self.assertIsNone(f.observer.tick(f.clock())["arm"])
        f.now = START
        with self.assertRaisesRegex(e.ExecutionError, "arm_window_missed"):
            f.observer.tick(f.clock())

    def test_backlog_timestamp_only_exclusion_and_wire_order(self):
        f = Fixture()
        f.arm()
        f.fresh_book()
        report = f.consume(trades(trade(START - 1, tid=1, price="88"),
                                  trade(START, tid=9, price="103"), trade(START + 1, tid=10, price="97")))
        self.assertEqual(report["candidate"]["row_index"], 1)
        self.assertEqual(report["candidate"]["price"], "103")
        self.assertEqual([v["disposition"] for v in f.events if v["kind"] == "trade_row"], ["backlog", "candidate", "after_candidate"])
        index = [v for v in f.events if v["kind"] == "trade_batch_index"][0]
        self.assertEqual([v["row_index"] for v in index["rows"]], [0, 1, 2])

    def test_first_bad_price_consumes_without_later_valid_replacement(self):
        f = Fixture()
        f.arm(); f.fresh_book()
        with self.assertRaisesRegex(e.ExecutionError, "invalid_trade_price"):
            f.consume(trades(trade(START, price="0"), trade(START + 1, tid=2)))
        self.assertEqual(f.observer.candidate["row_index"], 0)
        self.assertFalse(f.observer.candidate["valid"])
        with self.assertRaisesRegex(e.ExecutionError, "observer_not_running"):
            f.consume(trades(trade(START + 2, tid=3)))

    def test_malformed_or_end_timestamp_consumes_invalid(self):
        for bad in (None, "malformed", source_time(START + e.MINUTE)):
            with self.subTest(bad=bad):
                f = Fixture(); f.arm(); f.fresh_book()
                row = trade(START); row["timestamp"] = bad
                with self.assertRaises(e.ExecutionError):
                    f.consume(trades(row, trade(START, tid=2)))
                self.assertEqual(f.observer.candidate["row_index"], 0)
                self.assertFalse(f.observer.candidate["valid"])

    def test_candidate_reserved_before_batch_persistence_failure(self):
        f = Fixture(); f.arm(); f.fresh_book()
        f.fail_kind = "trade_batch_index"
        with self.assertRaisesRegex(OSError, "fsync"):
            f.consume(trades(trade(START)))
        self.assertTrue(f.observer.candidate["consumed"])
        self.assertFalse(f.observer.candidate["valid"])
        self.assertTrue(f.observer.halted)

    def test_bad_sink_ack_and_late_reference_link_cannot_validate(self):
        for setting in ("bad_hash_kind", "late_kind", "fail_kind"):
            with self.subTest(setting=setting):
                f = Fixture(); f.arm(); f.fresh_book()
                setattr(f, setting, "execution_acknowledgement")
                with self.assertRaises((e.ExecutionError, OSError)):
                    f.consume(trades(trade(START)))
                self.assertFalse(f.observer.candidate["valid"])
                self.assertTrue(f.observer.halted)

    def test_arm_link_at_start_is_late(self):
        f = Fixture(); f.prerequisites()
        original = f.sink
        def late(event):
            if event["kind"] == "execution_acknowledgement":
                f.now = START
            return original(event)
        f.observer.sink = late
        with self.assertRaisesRegex(e.ExecutionError, "arm_persistence_late"):
            f.observer.tick(f.clock())
        self.assertFalse(f.observer.arm["valid"])

    def test_later_duplicate_does_not_rewrite_known_candidate(self):
        f = Fixture(); original = f.valid_candidate()["candidate"]
        with self.assertRaisesRegex(e.ExecutionError, "duplicate_trade_id"):
            f.consume(trades(trade(START)))
        self.assertEqual(f.observer.candidate, original)
        self.assertTrue(f.observer.candidate["valid"])
        self.assertFalse(f.observer.coverage_valid)
        self.assertFalse(f.finish(False)["coverage_valid"])

    def test_same_batch_later_order_anomaly_preserves_first(self):
        f = Fixture(); f.arm(); f.fresh_book()
        with self.assertRaisesRegex(e.ExecutionError, "decreasing_trade"):
            f.consume(trades(trade(START, tid=5), trade(START - 1, tid=4)))
        self.assertTrue(f.observer.candidate["valid"])
        self.assertEqual(f.observer.candidate["trade_id"], 5)
        self.assertFalse(f.observer.coverage_valid)

    def test_id_gaps_are_not_invented_integrity_failures(self):
        f = Fixture(); f.arm(); f.fresh_book()
        report = f.consume(trades(trade(START, tid=1), trade(START + 1, tid=100)))
        self.assertTrue(report["coverage_valid"])

    def test_invalid_latest_book_never_falls_back(self):
        f = Fixture(); f.arm()
        bad = book(START, kind="update"); bad["data"][0]["checksum"] ^= 1
        with self.assertRaisesRegex(e.ExecutionError, "book_crc32_mismatch"):
            f.consume(bad, START)
        self.assertFalse(f.observer._book_evidence["valid"])
        self.assertIsNone(f.observer.candidate)
        with self.assertRaises(e.ExecutionError):
            f.consume(trades(trade(START)))

    def test_missing_snapshot_source_time_is_unknown_not_fabricated(self):
        f = Fixture(); f.prerequisites(with_book_time=False)
        f.observer.tick(f.clock())
        report = f.consume(trades(trade(START)), START)
        self.assertTrue(report["candidate"]["valid"])
        self.assertFalse(report["candidate"]["book_audit"]["valid"])
        self.assertIsNone(report["candidate"]["book_audit"]["source_age_ns"])
        self.assertFalse(report["coverage_valid"])

    def test_stale_book_separate_from_valid_price_reference(self):
        f = Fixture(); f.arm()
        candidate = f.consume(trades(trade(START)), START)["candidate"]
        self.assertTrue(candidate["valid"])
        self.assertFalse(candidate["book_audit"]["valid"])
        self.assertEqual(candidate["book_audit"]["ask_qty"], "100.0")

    def test_official_crc_example_preserves_published_decimal_precision(self):
        path = Path(__file__).parents[2] / "kraken_source/tests/fixtures/kraken_book_crc_reference.json"
        fixture = json.loads(path.read_text())
        self.assertEqual(fixture["expected_crc32"], 3310070434)
        f = Fixture()
        f.consume(fixture["snapshot"])
        self.assertTrue(f.observer._book_evidence["valid"])
        self.assertEqual(f.observer._book_evidence["ask_qty"], "0.00100000")
        self.assertEqual(f.observer._book_evidence["bid_qty"], "0.10000000")

    def test_candidate_link_exactly_at_end_is_invalid(self):
        f = Fixture(); f.arm(); f.fresh_book()
        original = f.sink
        def exact_end(event):
            if event["kind"] == "execution_acknowledgement":
                f.now = START + e.MINUTE - 1
            return original(event)
        f.observer.sink = exact_end
        with self.assertRaisesRegex(e.ExecutionError, "reference_persistence_late"):
            f.consume(trades(trade(START)))
        self.assertEqual(f.observer.candidate["linked_ack"]["persisted_at"]["wall_ns"], START + e.MINUTE)
        self.assertFalse(f.observer.candidate["valid"])

    def test_wrong_explicit_execution_venue_fails(self):
        f = Fixture()
        with self.assertRaisesRegex(e.ExecutionError, "source_venue"):
            f.consume({"channel": "heartbeat", "execution_venue": "bitnomial-exchange"})

    def test_snapshot_false_ack_and_unexpected_snapshot_fail(self):
        f = Fixture()
        with self.assertRaisesRegex(e.ExecutionError, "subscription_snapshot"):
            f.consume({"method": "subscribe", "req_id": 3, "success": True,
                       "result": {"channel": "trade", "symbol": "BTC/USD", "snapshot": True}})
        f = Fixture(); f.arm(); f.fresh_book()
        with self.assertRaisesRegex(e.ExecutionError, "unexpected_trade_snapshot"):
            f.consume(trades(trade(START), kind="snapshot"))
        self.assertIsNone(f.observer.candidate)

    def test_wrong_market_and_metadata_conflict_fail(self):
        f = Fixture(); f.arm(); f.fresh_book()
        with self.assertRaisesRegex(e.ExecutionError, "trade_identity"):
            f.consume(trades(trade(START, symbol="BTC/USDT")))
        f = Fixture(); f.arm()
        row = {"symbol": "BTC/USD", "base": "BTC", "quote": "USD", "status": "online", **EXPECTED, "qty_min": "1"}
        with self.assertRaisesRegex(e.ExecutionError, "instrument_conflict_qty_min"):
            f.consume({"channel": "instrument", "type": "update", "data": {"pairs": [row]}})

    def test_raw_hash_clock_and_ack_integrity_reject(self):
        for change in ("hash", "clock", "ack", "complete"):
            with self.subTest(change=change):
                f = Fixture(); record = f.raw({"channel": "heartbeat"})
                if change == "hash": record["sha256"] = "0" * 64
                elif change == "clock": record["after"]["monotonic_ns"] = 0
                elif change == "ack": record["raw_ack"]["sha256"] = "0" * 64
                else: record["complete"] = False
                with self.assertRaises(e.ExecutionError):
                    f.observer.consume(record)
                self.assertTrue(f.observer.halted)

    def test_strict_json_and_fixed_bounds(self):
        for raw in (b'{"channel":"heartbeat","channel":"trade"}', b'{"x":NaN}'):
            f = Fixture()
            with self.assertRaises(e.ExecutionError): f.consume(raw)
        f = Fixture()
        with mock.patch.object(e, "MAX_RECORDS", 0), self.assertRaises(e.ExecutionError):
            f.consume({"channel": "heartbeat"})
        f = Fixture(); f.arm(); f.fresh_book()
        with mock.patch.object(e, "MAX_BATCH", 1), self.assertRaises(e.ExecutionError):
            f.consume(trades(trade(START), trade(START, tid=2)))
        self.assertIsNone(f.observer.candidate)

    def test_postcutoff_retained_without_selection_and_missing_finish(self):
        f = Fixture(); f.arm()
        report = f.consume(trades(trade(START + e.MINUTE)), START + e.MINUTE)
        self.assertIsNone(report["candidate"])
        final = f.finish()
        self.assertIn("missing_reference", final["failures"])
        self.assertFalse(final["coverage_valid"])

    def test_reports_and_sink_events_detached(self):
        f = Fixture(); report = f.valid_candidate()
        report["candidate"]["price"] = "1"
        f.events[-1]["acknowledgement"]["durable"] = False
        self.assertEqual(f.observer.snapshot()["candidate"]["price"], "100.0")
        self.assertTrue(f.observer.candidate["ack"]["durable"])

    def test_malformed_nested_source_shapes_fail_closed_after_candidate(self):
        for payload in ({"channel": "status", "data": [None]},
                        {"method": "subscribe", "req_id": 1, "success": True, "result": []},
                        {"channel": "instrument", "type": "update", "data": {"pairs": [None]}}):
            with self.subTest(payload=payload):
                f = Fixture(); known = f.valid_candidate()["candidate"]
                with self.assertRaises(e.ExecutionError):
                    f.consume(payload)
                self.assertTrue(f.observer.halted)
                self.assertFalse(f.observer.coverage_valid)
                self.assertEqual(f.observer.candidate, known)
                self.assertFalse(f.finish()["coverage_valid"])
        fresh = Fixture()
        with self.assertRaisesRegex(e.ExecutionError, "subscription_result_shape"):
            fresh.consume({"method": "subscribe", "req_id": 1, "success": True, "result": []})
        self.assertTrue(fresh.observer.halted)
        self.assertFalse(fresh.observer.coverage_valid)

    def test_unexpected_ordinary_processing_exception_also_fails_closed(self):
        f = Fixture(); known = f.valid_candidate()["candidate"]
        with mock.patch.object(f.observer, "_trades", side_effect=RuntimeError("decoder bug")):
            with self.assertRaisesRegex(e.ExecutionError, "decoder bug"):
                f.consume(trades(trade(START + 1, tid=2)))
        self.assertTrue(f.observer.halted)
        self.assertFalse(f.observer.coverage_valid)
        self.assertEqual(f.observer.candidate, known)


if __name__ == "__main__":
    unittest.main()
