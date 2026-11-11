from contextlib import redirect_stdout
from copy import deepcopy
from datetime import datetime, timezone
from email.utils import format_datetime
import hashlib
import io
import json
import os
from pathlib import Path
import socket
import tempfile
import unittest
from unittest import mock

from research.kraken_perpetual_paper import capture, paired_capture, paired_source, source
from research.kraken_perpetual_paper.tests.test_source import NOW_NS, book, encode, funding, ticker


DATE = "Wed, 11 Nov 2026 20:30:00 GMT"
MARK_START = NOW_NS // source.HOUR * 3600 - 2 * 3600


def spot_book():
    return {"error": [], "result": {"XXBTZUSD": {
        "bids": [["99", "0.123456789123456789", NOW_NS // source.SECOND - 100], ["98", "2", 1]],
        "asks": [["101", "1", NOW_NS // source.SECOND], ["102", "3", 0]]}}}


def metadata():
    return {"error": [], "result": {"XXBTZUSD": {
        "base": "XXBT", "quote": "ZUSD", "altname": "XBTUSD", "wsname": "XBT/USD",
        "aclass_base": "currency", "aclass_quote": "currency", "lot": "unit",
        "lot_multiplier": 1, "status": "online", "lot_decimals": 8, "pair_decimals": 1,
        "ordermin": "0.00006", "costmin": "0.5", "tick_size": "0.1", "fees": [], "fees_maker": []}}}


def marks(start=MARK_START, end=MARK_START + 3600):
    return {"candles": [{"time": epoch * 1000, "open": "100.000000001", "high": "102",
                         "low": "99", "close": "101", "volume": "0"}
                        for epoch in range(start, end + 3600, 3600)], "more_candles": False}


def response(kind, index=0):
    before = NOW_NS + index * 100_000_000
    payload = {"spot_time": lambda: {"error": [], "result": {"unixtime": NOW_NS // source.SECOND}},
               "spot_metadata": metadata, "spot_book": spot_book,
               "perpetual_book": book, "perpetual_ticker": ticker,
               "perpetual_funding": funding, "perpetual_mark": marks}[kind]()
    raw = encode(payload)
    return {"kind": kind, "url": paired_capture.ROUTES[kind], "status": 200,
            "before": {"wall_ns": before, "monotonic_ns": 1_000_000_000 + index * 100_000_000},
            "after": {"wall_ns": before + 100_000_000, "monotonic_ns": 1_100_000_000 + index * 100_000_000},
            "complete": True, "failure": None, "raw": raw,
            "headers": {"date": DATE, "content-length": str(len(raw)), "age": "0"},
            "header_pairs": [["Date", DATE], ["Content-Length", str(len(raw))], ["Age", "0"]]}


class PairedSourceTests(unittest.TestCase):
    def test_mark_candles_preserve_exact_values_and_inclusive_coverage(self):
        parsed = paired_source.parse_mark_candles(encode(marks()), MARK_START, MARK_START + 3600)
        self.assertEqual(parsed["candles"][0]["open"], "100.000000001")
        self.assertEqual(parsed["candles"][-1]["time"], (MARK_START + 3600) * 1000)
        self.assertTrue(parsed["requested_coverage_complete"])
        self.assertEqual(parsed["missing_requested_epochs"], [])

    def test_partial_mark_response_preserves_missing_hours_and_pagination(self):
        payload = marks()
        payload["candles"] = payload["candles"][1:]
        payload["more_candles"] = True
        parsed = paired_source.parse_mark_candles(encode(payload), MARK_START, MARK_START + 3600)
        self.assertEqual(parsed["missing_requested_epochs"], [MARK_START])
        self.assertTrue(parsed["more_candles"])
        self.assertFalse(parsed["requested_coverage_complete"])
        payload["candles"] = []
        self.assertEqual(paired_source.parse_mark_candles(encode(payload), MARK_START, MARK_START + 3600)
                         ["missing_requested_epochs"], [MARK_START, MARK_START + 3600])

    def test_mark_duplicate_reordered_offgrid_outside_and_incoherent_rows_rejected(self):
        variants = []
        payload = marks()
        payload["candles"].append(deepcopy(payload["candles"][-1]))
        variants.append(payload)
        payload = marks()
        payload["candles"].reverse()
        variants.append(payload)
        for field, value in (("time", MARK_START * 1000 + 1), ("time", (MARK_START - 3600) * 1000),
                             ("time", str(MARK_START * 1000)), ("high", "99"), ("low", "101"),
                             ("volume", "-1"), ("open", True)):
            payload = marks()
            payload["candles"][0][field] = value
            variants.append(payload)
        for payload in variants:
            with self.subTest(payload=payload), self.assertRaises(ValueError):
                paired_source.parse_mark_candles(encode(payload), MARK_START, MARK_START + 3600)

    def test_mark_window_requires_both_aligned_bounds_at_most_500_hours(self):
        paired_source.validate_mark_window(0, 499 * 3600)
        for first, last in ((None, 3600), (0, None), (True, 3600), (-3600, 0), (0, 1),
                            (3600, 0), (0, 500 * 3600)):
            with self.subTest(first=first, last=last), self.assertRaises(ValueError):
                paired_source.validate_mark_window(first, last)

    def test_current_mark_bar_stays_uncommitted_and_future_bar_fails_clock(self):
        current = NOW_NS // source.HOUR * 3600
        received = response("perpetual_mark")
        parsed = paired_source.parse_mark_candles(encode(marks(current - 3600, current)), current - 3600, current)
        qualified = paired_source.qualify_receipt("perpetual_mark", parsed, received)
        self.assertTrue(qualified["server_clock_qualified"])
        self.assertEqual(qualified["uncommitted_start_epochs"], [current])
        self.assertEqual(qualified["completed_candle_count"], 1)
        parsed = paired_source.parse_mark_candles(encode(marks(current, current + 3600)), current, current + 3600)
        qualified = paired_source.qualify_receipt("perpetual_mark", parsed, received)
        self.assertFalse(qualified["server_clock_qualified"])
        self.assertEqual(qualified["future_start_epochs"], [current + 3600])

    def test_spot_book_preserves_exact_numbers_and_separate_level_times(self):
        raw = encode(spot_book()).replace(b'"0.123456789123456789"', b'0.123456789123456789')
        parsed = paired_source.parse_spot_book(raw)
        self.assertEqual(parsed["bids"][0], ["99", "0.123456789123456789"])
        self.assertEqual(parsed["level_update_seconds"]["bids"][0], ["99", NOW_NS // source.SECOND - 100])
        self.assertTrue(parsed["all_returned_levels_retained"])

    def test_reversed_source_order_normalized_with_timestamps(self):
        payload = spot_book()
        for side in ("bids", "asks"):
            payload["result"]["XXBTZUSD"][side].reverse()
        parsed = paired_source.parse_spot_book(encode(payload))
        self.assertEqual(parsed["bids"][0][0], "99")
        self.assertEqual(parsed["asks"][0][0], "101")
        self.assertEqual(parsed["level_update_seconds"]["asks"][0][1], NOW_NS // source.SECOND)

    def test_duplicate_equivalent_price_crossed_empty_and_excess_depth_rejected(self):
        variants = []
        payload = spot_book()
        payload["result"]["XXBTZUSD"]["bids"].append(["99.0", "1", 0])
        variants.append(payload)
        for bids in ([], [["101", "1", 0]], [[str(100 - i / 1000), "1", 0] for i in range(101)]):
            payload = spot_book()
            payload["result"]["XXBTZUSD"]["bids"] = bids
            variants.append(payload)
        for payload in variants:
            with self.subTest(payload=payload), self.assertRaises(ValueError):
                paired_source.parse_spot_book(encode(payload))

    def test_invalid_numeric_and_level_timestamp_values_rejected(self):
        for column, values in ((0, (True, "0", "NaN", "1e1000")),
                               (1, (True, "-1", "0", "Infinity")),
                               (2, (True, -1, "100", 1.5))):
            for value in values:
                payload = spot_book()
                payload["result"]["XXBTZUSD"]["bids"][0][column] = value
                with self.subTest(column=column, value=value), self.assertRaises(ValueError):
                    paired_source.parse_spot_book(encode(payload))

    def test_wrong_identity_schema_error_and_malformed_raw_rejected(self):
        for raw in (b'{"error":[],"result":{"XBTUSD":{}}}',
                    b'{"error":["failed"],"result":{}}',
                    b'{"error":[],"error":[],"result":{}}',
                    b'{"error":[],"result":NaN}',
                    b'{"error":[],"result":{"XXBTZUSD":{"bids":1e999999999999999999999999}}}'):
            with self.subTest(raw=raw), self.assertRaises(ValueError):
                paired_source.parse_spot_book(raw)

    def test_metadata_reuses_identity_minima_and_retains_empty_fee_tables(self):
        parsed = paired_source.parse_spot_metadata(encode(metadata()))
        self.assertEqual(parsed["rules"]["qty_min"], "0.00006")
        self.assertEqual(parsed["rules"]["qty_increment"], "1E-8")
        self.assertEqual(parsed["published_fee_tables"], {"fees": [], "fees_maker": []})
        payload = metadata()
        payload["result"]["XXBTZUSD"]["fees"] = [[0, "0.80"], [2500, "0.60"]]
        self.assertEqual(paired_source.parse_spot_metadata(encode(payload))["published_fee_tables"]["fees"],
                         [["0", "0.80"], ["2500", "0.60"]])

    def test_metadata_offline_wrong_asset_and_invalid_fee_rows_rejected(self):
        for field, value in (("status", "cancel_only"), ("base", "XETH"),
                             ("fees", [[1]]), ("fees", True), ("fees", [[0, "-1"]])):
            payload = metadata()
            payload["result"]["XXBTZUSD"][field] = value
            with self.subTest(field=field), self.assertRaises(ValueError):
                paired_source.parse_spot_metadata(encode(payload))

    def test_spot_time_requires_integer_body_clock(self):
        parsed = paired_source.parse_spot_time(response("spot_time")["raw"])
        self.assertEqual(parsed["server_reported_second"], NOW_NS // source.SECOND)
        for value in (True, -1, "1", 1.2):
            with self.subTest(value=value), self.assertRaises(ValueError):
                paired_source.parse_spot_time(encode({"error": [], "result": {"unixtime": value}}))

    def test_http_date_bin_and_old_resting_levels_qualified(self):
        received = response("spot_book")
        parsed = paired_source.parse_spot_book(received["raw"])
        qualified = paired_source.qualify_receipt("spot_book", parsed, received)
        self.assertTrue(qualified["server_clock_qualified"])
        self.assertEqual(qualified["clock_kind"], "http_date_second_bin")
        self.assertTrue(qualified["second_bin_evidence"]["zero_offset_compatible"])

    def test_duplicate_missing_invalid_and_non_utc_http_date_rejected(self):
        for pairs in ([], [["Date", DATE], ["date", DATE]], [["Date", "nonsense"]],
                      [["Date", "Wed, 11 Nov 2026 20:30:00 +0200"]], [["Date"]]):
            received = response("spot_book")
            received["header_pairs"] = pairs
            with self.subTest(pairs=pairs), self.assertRaises(ValueError):
                paired_source.qualify_receipt("spot_book", paired_source.parse_spot_book(received["raw"]), received)

    def test_stale_future_level_and_discontinuous_local_clocks_unqualified(self):
        received = response("spot_book")
        parsed = paired_source.parse_spot_book(received["raw"])
        received["header_pairs"][0][1] = "Wed, 11 Nov 2026 20:29:00 GMT"
        self.assertFalse(paired_source.qualify_receipt("spot_book", parsed, received)["server_clock_qualified"])
        received = response("spot_book")
        parsed["level_update_seconds"]["asks"][0][1] += 10
        self.assertIn("future_spot_level_update",
                      paired_source.qualify_receipt("spot_book", parsed, received)["reasons"])
        received["after"]["wall_ns"] += 2 * source.SECOND
        self.assertIn("local_clock_discontinuity",
                      paired_source.qualify_receipt("spot_book", parsed, received)["reasons"])


class PairedCaptureTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.output = self.root / "paired"
        self.requested = []
        self.enterContext(mock.patch.object(socket, "create_connection", side_effect=AssertionError("network forbidden")))
        self.enterContext(mock.patch.object(socket.socket, "connect", side_effect=AssertionError("network forbidden")))

    def fetch(self, kind, **kwargs):
        received = response(kind, len(self.requested))
        self.requested.append(kind)
        return received

    def test_complete_pair_keeps_books_adjacent_and_all_raw_hashes(self):
        manifest = paired_capture.capture_paired(self.output, include_funding=True, fetcher=self.fetch)
        self.assertEqual(self.requested, ['spot_time', 'spot_metadata', 'perpetual_funding',
                                         'spot_book', 'perpetual_book', 'perpetual_ticker'])
        self.assertTrue(manifest["qualified"])
        self.assertTrue(manifest["current_funding_hour_unambiguous"])
        self.assertEqual(manifest["pair_clock"]["book_request_span_ns"], 200_000_000)
        self.assertEqual(manifest["pair_clock"]["book_response_completion_gap_ns"], 100_000_000)
        self.assertFalse(manifest["pair_clock"]["simultaneous_execution_verified"])
        self.assertEqual(json.loads((self.output / "manifest.json").read_bytes()), manifest)
        for record in manifest["sources"].values():
            for reference in (record["body"], record["receipt"]):
                path = self.output / reference["path"]
                self.assertEqual(hashlib.sha256(path.read_bytes()).hexdigest(), reference["sha256"])
                self.assertEqual(path.stat().st_size, reference["bytes"])
                self.assertEqual(path.stat().st_mode & 0o222, 0)
        self.assertEqual(self.output.stat().st_mode & 0o222, 0)

    def test_existing_directory_fails_before_any_request(self):
        self.output.mkdir()
        with self.assertRaises(FileExistsError):
            paired_capture.capture_paired(self.output, fetcher=self.fetch)
        self.assertEqual(self.requested, [])

    def test_invalid_option_fails_before_directory_creation(self):
        with self.assertRaises(ValueError):
            paired_capture.capture_paired(self.output, include_funding=1, fetcher=self.fetch)
        self.assertFalse(self.output.exists())

    def test_optional_marks_capture_with_precise_request_bounds(self):
        manifest = paired_capture.capture_paired(self.output, include_funding=True, fetcher=self.fetch,
                                                 mark_from_epoch=MARK_START, mark_to_epoch=MARK_START + 3600)
        self.assertEqual(self.requested, ['spot_time', 'spot_metadata', 'perpetual_funding',
                                         'perpetual_mark', 'spot_book', 'perpetual_book', 'perpetual_ticker'])
        self.assertTrue(manifest["qualified"])
        self.assertEqual(manifest["mark_window"], {"from_epoch": MARK_START,
                                                   "to_epoch_inclusive": MARK_START + 3600})
        parsed = manifest["sources"]["perpetual_mark"]["parsed"]
        self.assertTrue(parsed["requested_coverage_complete"])
        self.assertEqual(len(parsed["candles"]), 2)

    def test_slow_optional_history_finishes_before_fresh_entry_books(self):
        from research.kraken_perpetual_paper import observe
        elapsed = 0

        def clock():
            return {'wall_ns': NOW_NS + elapsed, 'monotonic_ns': source.SECOND + elapsed}

        def fetch(kind):
            nonlocal elapsed
            received = response(kind)
            received['before'] = clock()
            before = NOW_NS + elapsed
            payload = json.loads(received['raw'])
            seconds, nanos = divmod(before, source.SECOND)
            if 'serverTime' in payload:
                payload['serverTime'] = (datetime.fromtimestamp(seconds, timezone.utc).strftime('%Y-%m-%dT%H:%M:%S')
                                         + f'.{nanos:09d}Z')
            if kind == 'spot_time':
                payload['result']['unixtime'] = seconds
            elapsed += 10 * source.SECOND if kind == 'perpetual_funding' else source.SECOND // 10
            received['after'] = clock()
            raw = json.dumps(payload).encode()
            date = format_datetime(datetime.fromtimestamp(seconds, timezone.utc), usegmt=True)
            received.update(raw=raw, headers={'date': date, 'content-length': str(len(raw))},
                            header_pairs=[['Date', date], ['Content-Length', str(len(raw))]])
            return received

        manifest = paired_capture.capture_paired(self.output, include_funding=True, fetcher=fetch, clock=clock)
        self.assertFalse(manifest['sources']['perpetual_funding']['qualification']['server_clock_qualified'])
        self.assertEqual(observe.eligibility(manifest, {'max_book_age_ns': 5 * source.SECOND}), [])
        completed = manifest['completed']['wall_ns']
        for kind in ('spot_book', 'perpetual_book'):
            after = manifest['pair_clock']['book_request_wall_intervals_ns'][kind][1]
            self.assertLess(completed - after, source.SECOND)

    def test_invalid_mark_window_fails_before_requests_or_directory(self):
        with self.assertRaises(ValueError):
            paired_capture.capture_paired(self.output, mark_from_epoch=MARK_START, fetcher=self.fetch)
        self.assertFalse(self.output.exists())
        self.assertEqual(self.requested, [])

    def test_transport_or_parse_failures_retain_evidence(self):
        def fail(kind):
            received = self.fetch(kind)
            if kind == "spot_book":
                received.update(raw=b'{"error":["unavailable"]}', complete=False, failure="http_status", status=503)
            return received

        manifest = paired_capture.capture_paired(self.output, fetcher=fail)
        self.assertFalse(manifest["qualified"])
        self.assertEqual((self.output / "spot_book.body").read_bytes(), b'{"error":["unavailable"]}')
        self.assertIsNotNone(manifest["sources"]["spot_book"]["parse_error"])
        self.assertIsNotNone(manifest["sources"]["perpetual_book"]["parsed"])

    def test_unordered_pair_requests_make_qualification_false(self):
        def unordered(kind):
            received = self.fetch(kind)
            if kind == "perpetual_book":
                for stamp in (received["before"], received["after"]):
                    stamp["monotonic_ns"] -= source.SECOND
                    stamp["wall_ns"] -= source.SECOND
            return received

        manifest = paired_capture.capture_paired(self.output, fetcher=unordered)
        self.assertFalse(manifest["pair_clock"]["request_order_qualified"])
        self.assertFalse(manifest["qualified"])

    def test_malformed_clock_remains_durable_with_visible_pair_error(self):
        def malformed(kind):
            received = self.fetch(kind)
            if kind == "spot_book":
                received["after"]["monotonic_ns"] = "bad"
            return received

        manifest = paired_capture.capture_paired(self.output, fetcher=malformed)
        self.assertFalse(manifest["qualified"])
        self.assertIsNotNone(manifest["pair_clock_error"])
        self.assertTrue((self.output / "spot_book.receipt.json").exists())

    def test_fsync_before_manifest_publication_and_failed_publication(self):
        synced = set()
        real_sync, real_link = os.fsync, os.link

        def sync(fd):
            synced.add(os.fstat(fd).st_ino)
            real_sync(fd)

        def publish(*args, **kwargs):
            for path in self.output.iterdir():
                if path.is_file():
                    self.assertIn(path.stat().st_ino, synced)
            self.assertFalse((self.output / "manifest.json").exists())
            return real_link(*args, **kwargs)

        with mock.patch.object(capture.os, "fsync", side_effect=sync), mock.patch.object(capture.os, "link", side_effect=publish):
            paired_capture.capture_paired(self.output, fetcher=self.fetch)
        another = self.root / "failed"
        with mock.patch.object(paired_capture.os, "link", side_effect=OSError("publish failure")):
            with self.assertRaises(OSError):
                paired_capture.capture_paired(another, fetcher=self.fetch)
        self.assertFalse((another / "manifest.json").exists())
        self.assertTrue((another / "spot_book.body").exists())

    def test_fixed_public_routes_and_limits(self):
        with self.assertRaises(ValueError):
            paired_capture.fetch_public("accounts")
        self.assertEqual(paired_capture.MAX_BYTES["perpetual_funding"], 4 * 1024 * 1024)
        with mock.patch.object(paired_capture, "bounded_get", return_value={}) as fetch:
            paired_capture.fetch_public("spot_book")
        self.assertEqual(fetch.call_args.args, ("https://api.kraken.com/0/public/Depth?pair=XBTUSD&count=100",))
        self.assertIsNone(fetch.call_args.kwargs["retain_headers"])
        with mock.patch.object(paired_capture, "bounded_get", return_value={}) as fetch:
            paired_capture.fetch_public("perpetual_mark", mark_from_epoch=MARK_START, mark_to_epoch=MARK_START + 3600)
        self.assertEqual(fetch.call_args.args, (
            f"https://futures.kraken.com/api/charts/v1/mark/PF_XBTUSD/1h?from={MARK_START}&to={MARK_START + 3600}&count=500",))
        with self.assertRaises(ValueError):
            paired_capture.fetch_public("spot_book", mark_from_epoch=MARK_START, mark_to_epoch=MARK_START + 3600)

    def test_cli_uses_new_directory_and_reports_qualified_pair(self):
        output = io.StringIO()
        with mock.patch.object(paired_capture, "fetch_public", side_effect=self.fetch), redirect_stdout(output):
            code = paired_capture.main(["--output", str(self.output), "--funding"])
        self.assertEqual(code, 0)
        self.assertTrue(json.loads(output.getvalue())["qualified"])
        with redirect_stdout(io.StringIO()):
            self.assertEqual(paired_capture.main(["--output", str(self.output)]), 1)


if __name__ == "__main__":
    unittest.main()
