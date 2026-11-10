import contextlib
from collections import Counter
import hashlib
import io
import json
import os
import signal
import time
from pathlib import Path
import tempfile
import unittest

from research.hl_book.analyzer import (METHOD, analyze, benchmark, book_values, canonical,
                                       load_capture, main, quoted_return, validate_footer_semantics)


def event(at, sequence=0, *, bid="100", ask="100.01", bid_q="10", ask_q="5", source=None):
    source = at if source is None else source
    book = dict(coin="SOL", time=source*1000,
                levels=[[dict(px=bid, sz=bid_q, n=2)], [dict(px=ask, sz=ask_q, n=1)]])
    return dict(kind="book_observation", poll_sequence=sequence, collector_received_at_epoch=at,
                elapsed_monotonic_seconds=at-3601.0, mirror_received_at_epoch=at,
                book_source_time_ms=book["time"], source_sha256=hashlib.sha256(canonical(book)).hexdigest(),
                flags=[], book=book)


def fixture_events(count=140):
    return [event(3601.0+index*.5, index) for index in range(count)]


def raw_capture(events, complete=True):
    header = dict(kind="capture_start", version="existing-hl-book-capture-v1", capture_started_at_epoch=3601.0,
                  duration_limit_seconds=max(.01, max((row["elapsed_monotonic_seconds"] for row in events), default=0)) if complete else 3600.0)
    raw = b"".join(canonical(row)+b"\n" for row in [header]+events)
    if complete:
        counters = Counter(event["kind"] for event in events)
        for row in events:
            counters.update(row.get("flags", []))
        footer = dict(kind="capture_complete", version=header["version"],
                      capture_finished_at_epoch=events[-1]["collector_received_at_epoch"] if events else 3601.0,
                      records_before_footer=len(events)+1, bytes_before_footer=len(raw),
                      sha256_before_footer=hashlib.sha256(raw).hexdigest(), stop_reason="duration_complete",
                      elapsed_monotonic_seconds=header["duration_limit_seconds"],
                      counters=dict(counters), attempted_polls=len(events),
                      distinct_observed_book_fingerprints=len({row["source_sha256"] for row in events if "source_sha256" in row}))
        raw += canonical(footer)+b"\n"
    return raw


class AnalyzerTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.path = Path(self.directory.name)/"capture.jsonl"

    def load(self, events=None, complete=True, allow_incomplete=False):
        self.path.write_bytes(raw_capture(fixture_events() if events is None else events, complete))
        return load_capture(self.path, allow_incomplete)

    def test_prefix_requires_explicit_flag(self):
        self.path.write_bytes(raw_capture(fixture_events(2), complete=False))
        with self.assertRaisesRegex(ValueError, "explicit_flag"):
            load_capture(self.path)
        self.assertFalse(load_capture(self.path, allow_incomplete=True)["capture_complete"])

    def test_corrupt_footer_never_accepted_as_prefix(self):
        raw = raw_capture(fixture_events(2))
        lines = raw.splitlines()
        footer = json.loads(lines[-1])
        footer["bytes_before_footer"] += 1
        self.path.write_bytes(b"\n".join(lines[:-1]+[canonical(footer)])+b"\n")
        for allow in (False, True):
            with self.subTest(allow=allow), self.assertRaisesRegex(ValueError, "corrupt_capture_footer"):
                load_capture(self.path, allow)

    def test_v2_size_rejected_attempt_counted_but_never_becomes_book(self):
        events = fixture_events(2)
        header = dict(version="existing-hl-book-capture-v2", duration_limit_seconds=3600.0)
        extra = event(3602.0, 2)
        footer = dict(stop_reason="output_size_limit", attempted_polls=3, written_polls=2,
                      elapsed_monotonic_seconds=1.0,
                      counters_scope="attempted_polls", counters=dict(book_observation=3, output_record_rejected_by_size_limit=1),
                      distinct_observed_book_fingerprints=3,
                      unwritten_final_poll={key: extra[key] for key in ("kind", "poll_sequence", "flags", "source_sha256")})
        validate_footer_semantics(header, footer, events)
        for change in (dict(written_polls=3), dict(attempted_polls=2), dict(unwritten_final_poll=None), dict(counters=dict(book_observation=2))):
            with self.subTest(change=change), self.assertRaises(ValueError):
                validate_footer_semantics(header, dict(footer, **change), events)

    def test_v1_size_rejection_is_bounded_and_explicitly_unverifiable(self):
        events = fixture_events(2)
        header = dict(version="existing-hl-book-capture-v1", duration_limit_seconds=3600.0)
        footer = dict(stop_reason="output_size_limit", attempted_polls=3,
                      elapsed_monotonic_seconds=1.0,
                      counters=dict(book_observation=3, output_record_rejected_by_size_limit=1),
                      distinct_observed_book_fingerprints=3)
        validate_footer_semantics(header, footer, events)
        footer["counters"]["book_observation"] = 4
        with self.assertRaisesRegex(ValueError, "legacy_rejected"):
            validate_footer_semantics(header, footer, events)

    def test_v2_error_poll_flags_participate_in_footer_accounting(self):
        events = [dict(kind="source_missing", flags=["collector_wall_clock_regressed"], elapsed_monotonic_seconds=0.0)]
        footer = dict(stop_reason="duration_complete", attempted_polls=1, written_polls=1,
                      elapsed_monotonic_seconds=1.0,
                      counters_scope="attempted_polls", unwritten_final_poll=None,
                      counters=dict(source_missing=1, collector_wall_clock_regressed=1),
                      distinct_observed_book_fingerprints=0)
        validate_footer_semantics(dict(version="existing-hl-book-capture-v2", duration_limit_seconds=1.0), footer, events)
        footer["counters"].pop("collector_wall_clock_regressed")
        with self.assertRaisesRegex(ValueError, "counter_mismatch"):
            validate_footer_semantics(dict(version="existing-hl-book-capture-v2", duration_limit_seconds=1.0), footer, events)

    def test_finished_footer_cannot_claim_unobserved_hour(self):
        events = fixture_events(2)
        footer = json.loads(raw_capture(events).splitlines()[-1])
        header = dict(version="existing-hl-book-capture-v1", duration_limit_seconds=3600.0)
        with self.assertRaisesRegex(ValueError, "premature_duration_complete"):
            validate_footer_semantics(header, footer, events)
        for reason in ("signal_requested_stop", "unexpected_failure"):
            validate_footer_semantics(header, dict(footer, stop_reason=reason), events)
        for value in (None, -1.0, float("inf"), .1):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, "footer_duration"):
                validate_footer_semantics(header, dict(footer, elapsed_monotonic_seconds=value), events)

    def test_real_v2_recorder_output_passes_complete_contract(self):
        from research.hl_book.recorder import main as record
        source = Path(self.directory.name)/"mirror.json"
        now = time.time()
        source.write_bytes(canonical(dict(updated_at_epoch=now, books={"SOL": event(now)["book"]})))
        handlers = {sig: signal.getsignal(sig) for sig in (signal.SIGINT, signal.SIGTERM)}
        try:
            with contextlib.redirect_stdout(io.StringIO()):
                record(["--source", str(source), "--output", str(self.path), "--duration-seconds", "0.01", "--poll-seconds", "0.1"])
        finally:
            for sig, handler in handlers.items():
                signal.signal(sig, handler)
        capture = load_capture(self.path)
        self.assertTrue(capture["capture_complete"])
        self.assertEqual(capture["header"]["version"], "existing-hl-book-capture-v2")

    def test_changed_book_hash_is_rejected(self):
        events = fixture_events(2)
        events[0]["book"]["levels"][0][0]["px"] = "99"
        with self.assertRaisesRegex(ValueError, "book_hash_mismatch"):
            self.load(events)

    def test_missing_or_reordered_poll_sequence_is_rejected(self):
        events = fixture_events(3)
        del events[1]
        with self.assertRaisesRegex(ValueError, "poll_sequence"):
            self.load(events)

    def test_duplicate_resolves_previous_book_without_adding_decision(self):
        events = fixture_events(2)
        events[1] = dict(events[0], kind="duplicate_book", poll_sequence=1,
                         collector_received_at_epoch=3601.5, elapsed_monotonic_seconds=.5)
        del events[1]["book"]
        capture = self.load(events)
        self.assertEqual(len(capture["books"]), 1)
        events[1]["source_sha256"] = "bad"
        with self.assertRaisesRegex(ValueError, "duplicate_reference"):
            self.load(events)

    def test_nonfinite_and_duplicate_json_keys_fail(self):
        for raw in (b'{"kind":NaN}\n', b'{"kind":"a","kind":"b"}\n'):
            with self.subTest(raw=raw):
                self.path.write_bytes(raw)
                with self.assertRaises(ValueError):
                    load_capture(self.path, True)

    def test_unterminated_prefix_is_not_silently_trimmed(self):
        self.path.write_bytes(raw_capture(fixture_events(2), False)[:-1])
        with self.assertRaisesRegex(ValueError, "unterminated"):
            load_capture(self.path, True)

    def test_device_and_fifo_inputs_rejected_without_blocking(self):
        with self.assertRaisesRegex(ValueError, "regular_file"):
            load_capture("/dev/zero", True)
        fifo = Path(self.directory.name)/"fifo"
        os.mkfifo(fifo)
        with self.assertRaisesRegex(ValueError, "regular_file"):
            load_capture(fifo, True)

    def test_huge_header_duration_and_future_wall_clock_rejected(self):
        self.path.write_bytes(raw_capture(fixture_events(2), False).replace(b'"duration_limit_seconds":3600.0', b'"duration_limit_seconds":1e100'))
        with self.assertRaisesRegex(ValueError, "capture_duration"):
            load_capture(self.path, True)
        events = fixture_events(2)
        events[1]["collector_received_at_epoch"] = 1e100
        with self.assertRaisesRegex(ValueError, "bounded_capture"):
            self.load(events)

    def test_excessive_json_nesting_has_controlled_error(self):
        self.path.write_bytes(b'{"kind":'+b'['*2000+b'0'+b']'*2000+b'}\n')
        with self.assertRaisesRegex(ValueError, "json_nesting"):
            load_capture(self.path, True)

    def test_entry_and_exit_honor_observation_time_and_outbound_delay(self):
        events = [event(3601.0+index*.5, index, source=3600.6+index*.5) for index in range(140)]
        capture = self.load(events)
        row = next(r for r in benchmark(capture) if r["grid_index"] == 0 and r["horizon_seconds"] == 1 and r["scenario"] == "always_long")
        self.assertEqual(row["status"], "labeled")
        self.assertGreaterEqual(row["entry_source_epoch"], row["decision_observed_epoch"]+1)
        self.assertGreaterEqual(row["exit_source_epoch"], row["entry_observed_epoch"]+1+1)
        self.assertEqual(row["entry_poll"], 3)
        self.assertEqual(row["exit_poll"], 8)

    def test_flat_market_loses_both_spread_and_each_side_fee(self):
        capture = self.load()
        entry = capture["books"][0]
        long = quoted_return(entry, entry, 1)
        short = quoted_return(entry, entry, -1)
        self.assertLess(long["net_quoted_return_bps"], -9)
        self.assertLess(short["net_quoted_return_bps"], -9)
        self.assertNotEqual(long["fees_per_100"], short["fees_per_100"])
        self.assertGreater(len(long["net_quoted_change_per_100"]), 8)

    def test_short_uses_bid_entry_ask_exit_and_exit_notional_fee(self):
        capture = self.load([event(3601.0), event(3601.5, 1, bid="90", ask="90.01")])
        result = quoted_return(capture["books"][0], capture["books"][1], -1)
        self.assertEqual(result["entry_price"], "100")
        self.assertEqual(result["exit_price"], "90.01")
        self.assertAlmostEqual(result["gross_quoted_return_bps"], 999.0)
        self.assertAlmostEqual(result["fee_bps_of_entry_notional"], 8.55045)

    def test_invalid_first_entry_book_is_not_skipped(self):
        events = fixture_events()
        events[2] = event(3602.0, 2, bid="101", ask="100")
        rows = benchmark(self.load(events))
        self.assertTrue(all(row["status"] == "entry_invalid" for row in rows if row["grid_index"] == 0))

    def test_invalid_first_exit_book_is_not_skipped(self):
        events = fixture_events()
        events[6] = event(3604.0, 6, bid="101", ask="100")
        rows = benchmark(self.load(events))
        selected = [row for row in rows if row["grid_index"] == 0 and row["horizon_seconds"] == 1]
        self.assertTrue(all(row["status"] == "exit_invalid" for row in selected))

    def test_read_error_between_entry_and_exit_censors_path(self):
        events = fixture_events()
        events[4] = dict(kind="source_missing", poll_sequence=4, collector_received_at_epoch=3603.0,
                         elapsed_monotonic_seconds=2)
        rows = benchmark(self.load(events))
        self.assertTrue(all(row["status"] == "exit_coverage_gap" for row in rows if row["grid_index"] == 0))

    def test_read_error_at_grid_cannot_be_skipped_for_later_decision(self):
        events = fixture_events()
        events[0] = dict(kind="source_missing", poll_sequence=0, collector_received_at_epoch=3601.0,
                         elapsed_monotonic_seconds=0)
        rows = benchmark(self.load(events))
        self.assertTrue(all(row["status"] == "decision_coverage_gap" for row in rows if row["grid_index"] == 0))

    def test_error_break_preserves_controlled_identity_and_clock_provenance(self):
        events = fixture_events(3)
        events[1] = dict(kind="invalid_source_payload", poll_sequence=1, collector_received_at_epoch=3600.9,
                         elapsed_monotonic_seconds=.5, reason_code="invalid_book_source_identity")
        capture = self.load(events)
        reasons = capture["quality_breaks"][0]["reasons"]
        self.assertIn("collector_clock_regressed", reasons)
        self.assertIn("invalid_book_source_identity", reasons)
        self.assertIn("invalid_source_payload", reasons)

    def test_tiny_decimal_invalidates_first_endpoint_without_underflow(self):
        events = fixture_events()
        events[2] = event(3602.0, 2, ask_q="1e-999999999", bid_q="1e-999999999")
        rows = benchmark(self.load(events))
        self.assertTrue(all(row["status"] == "entry_invalid" for row in rows if row["grid_index"] == 0))

    def test_huge_integer_clock_is_controlled_invalid_input(self):
        events = fixture_events(2)
        events[1]["collector_received_at_epoch"] = 10**1000
        with self.assertRaisesRegex(ValueError, "invalid_collector_clock"):
            self.load(events, complete=False, allow_incomplete=True)

    def test_missing_tail_retained_for_all_horizons_and_scenarios(self):
        rows = benchmark(self.load(fixture_events(6), complete=False, allow_incomplete=True))
        self.assertEqual(len(rows), 16)
        self.assertEqual({row["status"] for row in rows}, {"exit_missing"})

    def test_zero_signal_remains_explicit_not_removed(self):
        events = [event(3601.0+index*.5, index, bid_q="5", ask_q="5") for index in range(140)]
        rows = benchmark(self.load(events))
        imbalance = [row for row in rows if "imbalance" in row["scenario"]]
        self.assertTrue(imbalance)
        self.assertEqual({row["status"] for row in imbalance}, {"zero_imbalance_no_signal"})

    def test_funding_boundary_unknown_not_zero(self):
        capture = self.load()
        offset = 3590.0
        capture["header"]["capture_started_at_epoch"] += offset
        capture["observed_until_epoch"] += offset
        for book in capture["books"]:
            for key in ("observed", "source", "receipt"):
                book[key] += offset
        rows = benchmark(capture)
        selected = [row for row in rows if row["grid_index"] == 0 and row["horizon_seconds"] == 30]
        self.assertEqual({row["status"] for row in selected}, {"funding_unknown"})

    def test_capacity_uses_exit_quantity_not_initial_100_notional(self):
        entry = dict(values=book_values(event(3601.0, bid="100", ask="100.01")["book"]))
        exit_book = dict(values=book_values(event(3602.0, bid="200", ask="200.01", bid_q=".75")["book"]))
        # Exit best bid holds $150, but cannot liquidate the original ~1 SOL.
        result = quoted_return(entry, exit_book, 1)
        self.assertEqual(result["status"], "exit_best_level_capacity_insufficient")

    def test_insufficient_entry_capacity_known_before_missing_exit(self):
        events = fixture_events(6)
        events[2] = event(3602.0, 2, ask_q="0.1")
        rows = benchmark(self.load(events, complete=False, allow_incomplete=True))
        selected = [row for row in rows if row["scenario"] == "always_long"]
        self.assertEqual({row["status"] for row in selected}, {"entry_best_level_capacity_insufficient"})

    def test_clock_regression_breaks_continuity_and_cannot_restart_clock(self):
        events = fixture_events()
        events[4] = event(3602.4, 4)
        capture = self.load(events)
        self.assertFalse(capture["books"][4]["valid"])
        rows = benchmark(capture)
        self.assertTrue(all(row["status"] == "exit_coverage_gap" for row in rows if row["grid_index"] == 0))
        self.assertEqual({row["scheduled_at_epoch"] for row in rows}, {3601.0, 3661.0})

    def test_source_gap_invalidates_first_recovery_frame(self):
        events = fixture_events()
        for index in range(3, len(events)):
            events[index] = event(3603.0+index*.5, index)
        capture = self.load(events)
        self.assertIn("source_gap_above_1p5s", capture["books"][3]["invalid_reasons"])
        self.assertGreater(capture["books"][4]["segment"], capture["books"][2]["segment"])

    def test_summary_retains_every_declared_case_with_hashes(self):
        result = analyze(self.load())
        self.assertEqual(len(result["summary"]), 16)
        self.assertEqual(result["method_sha256"], "70f559676a873613312d09b5bc183627e3134283402256d2942e52bb1985726a")
        self.assertEqual(len(result["analyzer_sha256"]), 64)
        self.assertIn("no actual or passive fills", result["interpretation"])

    def test_output_cannot_overwrite_input_or_prior_artifact(self):
        capture = self.load()
        before = self.path.read_bytes()
        self.assertEqual(main([capture["path"], "--output", str(self.path)]), 2)
        self.assertEqual(self.path.read_bytes(), before)


if __name__ == "__main__":
    unittest.main()
