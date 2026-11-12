import copy
from decimal import Decimal
import json
from pathlib import Path
import re
import socket
import tempfile
import unittest
from unittest import mock
import zlib

from research.kraken_source import validate as v


HERE = Path(__file__).parent
PLAN_PATH = HERE.parent / "capture_plan_v2.json"
FIXTURE_PATH = HERE / "fixtures" / "kraken_book_crc_reference.json"
PLAN = json.loads(PLAN_PATH.read_bytes())
PLAN_HASH = v.digest(PLAN_PATH.read_bytes())
REFERENCE = json.loads(FIXTURE_PATH.read_bytes())
WALL = (v.BOUNDARY + 7200) * 1_000_000_000


def raw(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":")).encode()


def clock(seconds):
    delta = int(Decimal(str(seconds)) * 1_000_000_000)
    return {"wall_ns": WALL + delta, "monotonic_ns": 100_000_000_000 + delta}


def interval(before, after):
    return {"before": clock(before), "after": clock(after)}


def candles(step, count):
    rows = [[v.BOUNDARY - i * step, "100", "101", "99", "100", "100", "1", 1]
            for i in range(count, -1, -1)]
    return {"XXBTZUSD": rows, "last": v.BOUNDARY}


def pair():
    return {"base": "XXBT", "quote": "ZUSD", "altname": "XBTUSD", "wsname": "XBT/USD",
            "aclass_base": "currency", "aclass_quote": "currency", "lot": "unit",
            "lot_multiplier": 1, "status": "online", "lot_decimals": 8, "pair_decimals": 1,
            "ordermin": "0.0001", "costmin": "0.5", "tick_size": "0.1", "fees": [], "fees_maker": []}


def messages():
    result = []
    for i, channel in enumerate(("instrument", "book", "trade"), 1):
        acknowledged = {"channel": channel, "snapshot": True}
        if i != 1:
            acknowledged["symbol"] = "BTC/USD"
        if i == 2:
            acknowledged["depth"] = 10
        result.append({"method": "subscribe", "req_id": i, "success": True, "result": acknowledged})
    result.append({"channel": "instrument", "type": "snapshot", "data": {"pairs": [{
        "symbol": "BTC/USD", "base": "BTC", "quote": "USD", "status": "online",
        "qty_min": "0.0001", "cost_min": "0.5", "price_increment": "0.1",
        "qty_increment": "0.00000001", "qty_precision": 8, "price_precision": 1}]}})
    snapshot = copy.deepcopy(REFERENCE["snapshot"])
    snapshot["data"][0]["timestamp"] = "2026-11-10T02:00:00Z"
    result.append(snapshot)
    result.append({"channel": "book", "type": "update", "data": [{"symbol": "BTC/USD",
        "timestamp": "2026-11-10T02:00:01Z", "asks": [snapshot["data"][0]["asks"][0]],
        "checksum": REFERENCE["expected_crc32"]}]})
    for kind, tid in (("snapshot", 100), ("update", 101)):
        result.append({"channel": "trade", "type": kind, "data": [{"symbol": "BTC/USD",
            "price": "45285.2", "qty": "0.1", "side": "buy", "ord_type": "market",
            "timestamp": "2026-11-10T02:00:01Z", "trade_id": tid}]})
    return result


def book_checksum(asks, bids):
    parts = []
    for levels, reverse in ((asks, False), (bids, True)):
        for price in sorted(levels, reverse=reverse)[:10]:
            parts.extend(format(value, "f").replace(".", "").lstrip("0")
                         for value in levels[price])
    return zlib.crc32("".join(parts).encode()) & 0xffffffff


def deep_snapshot(depth):
    row = {"symbol": "BTC/USD", "asks": [], "bids": []}
    sides = {}
    for name, start, direction in (("asks", 1001, 1), ("bids", 1000, -1)):
        sides[name] = {}
        for index in range(depth):
            price = Decimal(f"{start + direction * index}.0")
            quantity = Decimal(f"{index + 1}.00000000")
            row[name].append({"price": str(price), "qty": str(quantity)})
            sides[name][price] = (price, quantity)
    row["checksum"] = book_checksum(sides["asks"], sides["bids"])
    return row, sides


def synthetic_capture(directory, *, mutate_results=None, mutate_messages=None, mutate_manifest=None):
    directory.mkdir()
    results = [{"unixtime": v.BOUNDARY + 7200}, {"XXBTZUSD": pair()},
               candles(v.DAY, 200), candles(3600, 48)]
    if mutate_results:
        mutate_results(results)
    manifest = {"schema": "kraken-btcusd-source-capture-v1",
                "source_sha256": PLAN["source_files"]["research/kraken_source/capture.py"],
                "status": "transport_capture_complete_pending_offline_audit",
                "fixed_boundary_unix_seconds": v.BOUNDARY, "strategy_or_returns_evaluated": False,
                **interval(0, 34.3), "requests": []}
    for i, value in enumerate(results):
        body = raw({"error": [], "result": value})
        name = f"http-{i + 1}.body"
        (directory / name).write_bytes(body)
        begin = Decimal("0.1") + Decimal("1.2") * i
        manifest["requests"].append({"url": PLAN["http"]["exact_urls_in_order"][i],
            "method": "GET", "status": 200, "body_complete": True, "body_truncated": False,
            "failure": None, "body_path": name, "body_bytes": len(body), "body_sha256": v.digest(body),
            **interval(begin, begin + Decimal("0.1")), "headers_received": clock(begin + Decimal("0.05"))})
    data = messages()
    if mutate_messages:
        mutate_messages(data)
    ws = {"url": PLAN["websocket"]["exact_url"], "failure": None, "handshake": {"status": 101},
          "payload_integrity_valid": True, "payload_path": "ws-payloads.bin", **interval(3.9, 34.2),
          "connected": clock(4), "close_before": clock(34), "close_after": clock(34.1),
          "sent": [], "messages": []}
    for i, subscription in enumerate(PLAN["websocket"]["subscriptions_in_order"]):
        text = raw(subscription)
        t = Decimal("4.01") + Decimal("0.02") * i
        ws["sent"].append({"text": text.decode(), "sha256": v.digest(text), **interval(t, t + Decimal("0.01"))})
    chunks, offset = [], 0
    for i, message in enumerate(data):
        chunk = raw(message)
        t = Decimal("5") + Decimal("0.1") * i
        ws["messages"].append({"offset": offset, "bytes": len(chunk), "sha256": v.digest(chunk),
            "truncated": False, "schema_checked": True, "message_type": "text", **interval(t, t + Decimal("0.01"))})
        chunks.append(chunk)
        offset += len(chunk)
    payload = b"".join(chunks)
    (directory / "ws-payloads.bin").write_bytes(payload)
    ws.update(payload_sha256=v.digest(payload), received_payload_bytes=len(payload))
    manifest["websocket"] = ws
    if mutate_manifest:
        mutate_manifest(manifest)
    (directory / "manifest.json").write_bytes(raw(manifest))


class OfflineTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.enterContext(mock.patch.object(socket.socket, "connect", side_effect=AssertionError("network forbidden")))
        self.enterContext(mock.patch.object(socket, "create_connection", side_effect=AssertionError("network forbidden")))

    def audit(self, **kwargs):
        directory = self.root / "capture"
        synthetic_capture(directory, **kwargs)
        return v.validate(directory, PLAN_PATH, PLAN_HASH)

    def test_official_crc_reference_exact_strings_and_numeric_lexemes(self):
        for payload in (raw(REFERENCE["snapshot"]), re.sub(rb'"(\d+\.\d+)"', rb'\1', raw(REFERENCE["snapshot"]))):
            snapshot = v.parse(payload)
            book = v.Book()
            book.apply("snapshot", snapshot["data"][0])
            self.assertEqual(v.crc32_book(book.asks, book.bids), 3310070434)

    def test_complete_synthetic_capture_source_facts_only(self):
        report = self.audit()
        self.assertEqual(report["status"], "source_facts_passed_only", report)
        self.assertTrue(report["source_feasibility_passed"])
        self.assertEqual(report["daily"]["covered_required_intervals"], 200)
        self.assertEqual(report["hourly"]["covered_required_intervals"], 48)
        self.assertEqual(report["websocket"]["book_updates_crc_checked"], 1)
        self.assertEqual(report["websocket"]["live_trades"], 1)
        self.assertTrue(report["server_clock"]["zero_offset_compatible"])
        self.assertFalse(report["old_200_closing_hour_gate_established"])
        self.assertFalse(report["strategy_or_returns_evaluated"])
        self.assertFalse(report["future_paper_study_validated"])

    def test_missing_recent_hour_is_explicitly_inconclusive(self):
        report = self.audit(mutate_results=lambda rows: rows[3]["XXBTZUSD"].pop(0))
        self.assertEqual(report["status"], "inconclusive")
        self.assertEqual(report["hourly"]["covered_required_intervals"], 47)
        self.assertIn("recent_48_hour_coverage_incomplete", report["failures"])

    def test_current_final_daily_row_cannot_complete_warmup(self):
        report = v.ohlc(candles(v.DAY, 199), v.DAY, 200)
        self.assertEqual(report["covered_required_intervals"], 199)
        self.assertEqual(report["excluded_uncommitted_start_seconds"], v.BOUNDARY)

    def test_ohlc_duplicate_or_wrong_grid_or_bounds_rejected(self):
        for mutate in (lambda rows: rows[1].__setitem__(0, rows[0][0]),
                       lambda rows: rows[0].__setitem__(0, rows[0][0] + 1),
                       lambda rows: rows[0].__setitem__(4, "999")):
            result = candles(v.DAY, 200)
            mutate(result["XXBTZUSD"])
            with self.assertRaises(v.AuditError):
                v.ohlc(result, v.DAY, 200)

    def test_crc_mismatch_fails_offline_without_network(self):
        report = self.audit(mutate_messages=lambda data: data[5]["data"][0].__setitem__("checksum", 1))
        self.assertEqual(report["status"], "failed")
        self.assertIn("book_crc32_mismatch", report["failures"])
        self.assertFalse(report["new_network_authorized"])

    def test_book_update_order_zero_delete_and_depth_truncation(self):
        book = v.Book()
        book.apply("snapshot", REFERENCE["snapshot"]["data"][0])
        asks = dict(book.asks)
        first = min(asks)
        del asks[first]
        asks[Decimal("45300.0")] = (Decimal("45300.0"), Decimal("0.20000000"))
        # Independent test CRC from the expected final level values.
        parts = []
        for levels, reverse in ((asks, False), (book.bids, True)):
            for key in sorted(levels, reverse=reverse)[:10]:
                parts.extend(format(x, "f").replace(".", "").lstrip("0") for x in levels[key])
        checksum = zlib.crc32("".join(parts).encode()) & 0xffffffff
        book.apply("update", {"symbol": "BTC/USD", "checksum": checksum, "asks": [
            {"price": "45285.2", "qty": "5"}, {"price": "45285.2", "qty": "0"},
            {"price": "45300.0", "qty": "0.20000000"}, {"price": "45301.0", "qty": "9"}]})
        self.assertNotIn(first, book.asks)
        self.assertNotIn(Decimal("45301.0"), book.asks)
        self.assertEqual(len(book.asks), 10)

    def test_supported_book_depths_retain_complete_subscribed_sides(self):
        for depth in (10, 25, 100, 500, 1000):
            with self.subTest(depth=depth):
                row, sides = deep_snapshot(depth)
                book = v.Book(depth=depth)
                book.apply("snapshot", row)
                self.assertEqual(book.depth, depth)
                self.assertEqual(book.asks, sides["asks"])
                self.assertEqual(book.bids, sides["bids"])
                self.assertEqual(v.crc32_book(book.asks, book.bids), row["checksum"])

    def test_book_depth_rejects_unsupported_and_noninteger_values(self):
        for depth in (True, False, None, "25", 25.0, Decimal(25), 0, -1, 1, 20, 1001):
            with self.subTest(depth=depth):
                with self.assertRaisesRegex(v.AuditError, "book_depth"):
                    v.Book(depth=depth)

    def test_default_depth_matches_explicit_ten(self):
        default, explicit = v.Book(), v.Book(depth=10)
        for book in (default, explicit):
            book.apply("snapshot", REFERENCE["snapshot"]["data"][0])
        self.assertEqual(default.depth, 10)
        self.assertEqual(default.asks, explicit.asks)
        self.assertEqual(default.bids, explicit.bids)
        row, _ = deep_snapshot(25)
        with self.assertRaisesRegex(v.AuditError, "book_snapshot_depth"):
            v.Book().apply("snapshot", row)

    def test_snapshot_cannot_exceed_selected_depth(self):
        row, _ = deep_snapshot(26)
        with self.assertRaisesRegex(v.AuditError, "book_snapshot_depth"):
            v.Book(depth=25).apply("snapshot", row)

    def test_deep_tail_updates_preserve_top_ten_checksum(self):
        row, sides = deep_snapshot(25)
        book = v.Book(depth=25)
        book.apply("snapshot", row)
        ask_price, bid_price = max(book.asks), min(book.bids)
        book.apply("update", {"symbol": "BTC/USD", "checksum": row["checksum"],
                              "asks": [{"price": str(ask_price), "qty": "999.00000000"}],
                              "bids": [{"price": str(bid_price), "qty": "888.00000000"}]})
        self.assertEqual(book.asks[ask_price][1], Decimal("999.00000000"))
        self.assertEqual(book.bids[bid_price][1], Decimal("888.00000000"))
        self.assertEqual(v.crc32_book(book.asks, book.bids), row["checksum"])
        self.assertNotEqual(book.asks, sides["asks"])

    def test_deletions_promote_deeper_levels_into_checksum(self):
        row, sides = deep_snapshot(25)
        book = v.Book(depth=25)
        book.apply("snapshot", row)
        ask_price, bid_price = min(sides["asks"]), max(sides["bids"])
        del sides["asks"][ask_price]
        del sides["bids"][bid_price]
        checksum = book_checksum(sides["asks"], sides["bids"])
        self.assertNotEqual(checksum, row["checksum"])
        book.apply("update", {"symbol": "BTC/USD", "checksum": checksum,
                              "asks": [{"price": str(ask_price), "qty": "0"}],
                              "bids": [{"price": str(bid_price), "qty": "0"}]})
        self.assertEqual(book.asks, sides["asks"])
        self.assertEqual(book.bids, sides["bids"])
        self.assertEqual(len(book.asks), 24)

    def test_deep_updates_apply_sequentially_before_truncation(self):
        row, sides = deep_snapshot(25)
        book = v.Book(depth=25)
        book.apply("snapshot", row)
        # The transient better levels disappear within this message. Truncating
        # after each individual update would incorrectly discard the old tails.
        book.apply("update", {"symbol": "BTC/USD", "checksum": row["checksum"],
                              "asks": [{"price": "1000.5", "qty": "5"},
                                       {"price": "1000.5", "qty": "0"}],
                              "bids": [{"price": "1000.4", "qty": "6"},
                                       {"price": "1000.4", "qty": "0"}]})
        self.assertEqual(book.asks, sides["asks"])
        self.assertEqual(book.bids, sides["bids"])

    def test_deep_update_truncates_only_worst_excess_levels(self):
        row, sides = deep_snapshot(25)
        book = v.Book(depth=25)
        book.apply("snapshot", row)
        sides["asks"][Decimal("1000.5")] = (Decimal("1000.5"), Decimal("5"))
        sides["bids"][Decimal("1000.4")] = (Decimal("1000.4"), Decimal("6"))
        del sides["asks"][max(sides["asks"])]
        del sides["bids"][min(sides["bids"])]
        book.apply("update", {"symbol": "BTC/USD",
                              "checksum": book_checksum(sides["asks"], sides["bids"]),
                              "asks": [{"price": "1000.5", "qty": "5"},
                                       {"price": "9999", "qty": "7"}],
                              "bids": [{"price": "1000.4", "qty": "6"},
                                       {"price": "1", "qty": "8"}]})
        self.assertEqual(book.asks, sides["asks"])
        self.assertEqual(book.bids, sides["bids"])
        self.assertEqual(len(book.asks), 25)
        self.assertEqual(len(book.bids), 25)

    def test_fee_conflict_preserved_without_effective_fee_selection(self):
        report = self.audit(mutate_results=lambda data: data[1]["XXBTZUSD"].__setitem__("fees", [[0, "0.40"]]))
        fees = report["websocket"]["fees"]
        self.assertEqual(report["status"], "inconclusive")
        self.assertEqual(fees["conflicts"][0]["rest_percent"], "0.40")
        self.assertEqual(fees["public_base_taker_percent"], "0.80")
        self.assertIsNone(fees["effective_fee_selected"])
        self.assertIn("unresolved", fees["actual_fee_readiness"])

    def test_nan_infinity_and_precision_explosion_rejected(self):
        for value in ("NaN", "Infinity", "-1", "1e10000", True):
            with self.assertRaises(v.AuditError):
                v.number(value)

    def test_clock_integer_second_uncertainty_and_skew(self):
        evidence = v.server_clock_evidence(v.BOUNDARY + 7200, interval(.1, .2))
        self.assertEqual(evidence["server_minus_local_possible_offset_ns"], [-200_000_000, 900_000_000])
        self.assertTrue(evidence["zero_offset_compatible"])
        report = self.audit(mutate_results=lambda data: data[0].__setitem__("unixtime", v.BOUNDARY + 7300))
        self.assertEqual(report["status"], "inconclusive")
        self.assertIn("local_or_server_clock_disagreement", report["failures"])

    def test_overlapping_http_and_out_of_bounds_ws_clocks_fail(self):
        directory = self.root / "first"
        synthetic_capture(directory, mutate_manifest=lambda m: m["requests"][1].__setitem__("before", clock(.15)))
        self.assertEqual(v.validate(directory, PLAN_PATH, PLAN_HASH)["status"], "failed")
        directory = self.root / "second"
        synthetic_capture(directory, mutate_manifest=lambda m: m["websocket"]["messages"][0].__setitem__("after", clock(40)))
        self.assertEqual(v.validate(directory, PLAN_PATH, PLAN_HASH)["status"], "failed")

    def test_raw_payload_corruption_and_wrong_plan_hash_fail(self):
        directory = self.root / "capture"
        synthetic_capture(directory)
        self.assertEqual(v.validate(directory, PLAN_PATH, "0" * 64)["status"], "failed")
        with (directory / "ws-payloads.bin").open("ab") as output:
            output.write(b"extra")
        self.assertIn("evidence_hash_mismatch", v.validate(directory, PLAN_PATH, PLAN_HASH)["failures"])

    def test_no_live_trades_is_inconclusive_not_profit_evidence(self):
        report = self.audit(mutate_messages=lambda data: data.pop())
        self.assertEqual(report["status"], "inconclusive")
        self.assertIn("missing_live_trade_activity", report["failures"])

    def test_failed_capture_is_mandatory_failure_without_source_evaluation(self):
        def mark_failed(manifest):
            manifest["status"] = "failed"
            manifest["stop_reason"] = "websocket_capture_deadline"
        with mock.patch.object(v, "ohlc", side_effect=AssertionError("must not evaluate")), \
                mock.patch.object(v, "inspect_messages", side_effect=AssertionError("must not evaluate")):
            report = self.audit(mutate_manifest=mark_failed)
        self.assertEqual(report["status"], "failed")
        self.assertEqual(report["capture_stop_reason"], "websocket_capture_deadline")
        self.assertFalse(report["source_feasibility_passed"])
        self.assertIn("capture_not_complete", report["failures"])

    def test_trade_gap_is_observation_not_invented_contiguity_failure(self):
        report = self.audit(mutate_messages=lambda data: data[-1]["data"][0].__setitem__("trade_id", 105))
        self.assertEqual(report["status"], "source_facts_passed_only")
        self.assertEqual(report["websocket"]["observed_id_gaps"], 1)


if __name__ == "__main__":
    unittest.main()
