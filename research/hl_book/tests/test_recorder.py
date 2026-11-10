import contextlib
import hashlib
import io
import json
from pathlib import Path
import signal
import tempfile
import unittest
from unittest import mock

from research.hl_book.recorder import (
    FOOTER_RESERVE_BYTES, MAX_INPUT_BYTES, Tracker, Writer, canonical,
    decode_mirror, main, strict_json,
)


def mirror():
    return {
        "updated_at_epoch": 100.4,
        "books": {"SOL": {"coin": "SOL", "time": 100000,
            "levels": [[{"px": "100.000", "sz": "2.000000", "n": 2}],
                       [{"px": "100.001", "sz": "3.000000", "n": 1}]]}},
    }


class RecorderTests(unittest.TestCase):
    def test_exact_decimal_levels_and_distinct_clock_provenance(self):
        receipt, book = decode_mirror(canonical(mirror()))
        self.assertEqual(book["levels"][0][0]["px"], "100.000")
        self.assertEqual(book["levels"][1][0]["sz"], "3.000000")
        row = Tracker(0.25).observe(receipt, book, 100.6, 0.1)
        self.assertAlmostEqual(row["source_to_mirror_seconds"], 0.4)
        self.assertAlmostEqual(row["mirror_to_collector_seconds"], 0.2)
        self.assertEqual(row["book_source_time_ms"], 100000)
        self.assertEqual(row["source_sha256"], hashlib.sha256(canonical(book)).hexdigest())

    def test_duplicate_references_book_but_preserves_each_observation_clock(self):
        receipt, book = decode_mirror(canonical(mirror()))
        tracker = Tracker(0.25)
        first = tracker.observe(receipt, book, 100.6, 0.1)
        duplicate = tracker.observe(receipt, book, 100.85, 0.35)
        self.assertEqual(duplicate["kind"], "duplicate_book")
        self.assertNotIn("book", duplicate)
        self.assertEqual(first["source_sha256"], duplicate["source_sha256"])
        self.assertGreater(duplicate["source_age_seconds"], first["source_age_seconds"])
        self.assertEqual(len(tracker.seen_fingerprints), 1)

    def test_regression_cannot_lower_watermarks_and_hide_later_regression(self):
        receipt, book = decode_mirror(canonical(mirror()))
        tracker = Tracker(0.25)
        tracker.observe(receipt, book, 100.6, 0.1)
        for stamp, receipt in [(99000, 99.4), (99500, 99.9)]:
            book["time"] = stamp
            row = tracker.observe(receipt, book, 100.85, 0.35)
            self.assertIn("source_time_regressed", row["flags"])
            self.assertIn("mirror_receipt_regressed", row["flags"])
        self.assertEqual(tracker.last_good_source, 100.0)
        self.assertEqual(tracker.last_good_receipt, 100.4)

    def test_source_collision_staleness_and_gap_are_visible_not_inferred_fills(self):
        receipt, book = decode_mirror(canonical(mirror()))
        tracker = Tracker(0.25)
        tracker.observe(receipt, book, 100.6, 0.1)
        book["levels"][0][0]["sz"] = "1.0"
        collision = tracker.observe(receipt, book, 100.8, 0.35)
        self.assertIn("same_source_time_changed_book", collision["flags"])
        stale = tracker.observe(receipt, book, 102.0, 1.55)
        self.assertIn("source_age_above_1p5s_diagnostic", stale["flags"])
        book["time"] = 103000
        later = tracker.observe(103.4, book, 103.6, 3.15)
        self.assertIn("source_observation_gap_above_1p5s_diagnostic", later["flags"])
        self.assertIn("collector_poll_delayed", later["flags"])
        self.assertNotIn("fill", later)

    def test_future_clocks_and_broken_book_are_retained_with_flags(self):
        _, book = decode_mirror(canonical(mirror()))
        book["levels"][0][0]["px"] = "101"
        row = Tracker(0.25).observe(99.0, book, 98.0, 0)
        self.assertIn("publisher_clock_ahead_of_mirror_receipt", row["flags"])
        self.assertIn("mirror_receipt_ahead_of_collector_clock", row["flags"])
        self.assertIn("locked_or_crossed_book", row["flags"])
        book["levels"][1] = []
        self.assertIn("empty_book_side", Tracker(0.25).observe(100.4, book, 100.6, 0)["flags"])

    def test_error_polls_preserve_real_poll_cadence_and_clock_regressions(self):
        receipt, book = decode_mirror(canonical(mirror()))
        tracker = Tracker(0.25)
        tracker.observe(receipt, book, 100.6, 0.1)
        error = tracker.observe_failure("source_missing", 100.85, 0.35)
        self.assertAlmostEqual(error["collector_poll_gap_seconds"], 0.25)
        self.assertNotIn("collector_poll_delayed", error["flags"])
        error = tracker.observe_failure("invalid_source_payload", 100.7, 0.6)
        self.assertIn("collector_wall_clock_regressed", error["flags"])
        recovered = tracker.observe(receipt, book, 101.1, 0.85)
        self.assertAlmostEqual(recovered["collector_poll_gap_seconds"], 0.25)
        self.assertNotIn("collector_poll_delayed", recovered["flags"])
        self.assertEqual(tracker.last_good_source, 100.0)

    def test_untrusted_payload_fails_closed_without_echoing_content(self):
        for raw in (b'{"private-api-key":NaN}', b'{"private-api-key":1,"private-api-key":2}'):
            with self.assertRaises(ValueError) as caught:
                strict_json(raw)
            self.assertNotIn("private-api-key", str(caught.exception))
        with self.assertRaisesRegex(ValueError, "source_file_oversized"):
            decode_mirror(b" " * (MAX_INPUT_BYTES + 1))
        for path, value in [("px", "NaN"), ("px", "0"), ("sz", "-1"), ("n", True), ("px", 100)]:
            obj = mirror()
            obj["books"]["SOL"]["levels"][0][0][path] = value
            with self.subTest(path=path, value=value), self.assertRaises(ValueError):
                decode_mirror(canonical(obj))

    def test_output_is_exclusive_private_and_reserves_footer_capacity(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "capture.jsonl"
            writer = Writer(path, FOOTER_RESERVE_BYTES + 50)
            self.assertTrue(writer.emit({"kind": "start"}))
            before = path.read_bytes()
            self.assertFalse(writer.emit({"payload": "x" * 100}))
            self.assertEqual(path.read_bytes(), before)
            with self.assertRaises(FileExistsError):
                Writer(path, 10000)
            self.assertTrue(writer.emit({"kind": "complete"}, footer=True))
            writer.close()
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)

    def test_bounded_cli_capture_footer_verifies_written_prefix_integrity(self):
        with tempfile.TemporaryDirectory() as directory:
            source, output = [Path(directory) / name for name in ("mirror.json", "capture.jsonl")]
            source.write_bytes(canonical(mirror()))
            original = source.read_bytes()
            handlers = {sig: signal.getsignal(sig) for sig in (signal.SIGINT, signal.SIGTERM)}
            try:
                with contextlib.redirect_stdout(io.StringIO()):
                    main(["--source", str(source), "--output", str(output),
                          "--duration-seconds", "0.01", "--poll-seconds", "0.1"])
            finally:
                for sig, handler in handlers.items():
                    signal.signal(sig, handler)
            lines = output.read_bytes().splitlines(keepends=True)
            footer = json.loads(lines[-1])
            self.assertEqual(footer["stop_reason"], "duration_complete")
            self.assertEqual(footer["records_before_footer"], len(lines) - 1)
            prefix = b"".join(lines[:-1])
            self.assertEqual(footer["bytes_before_footer"], len(prefix))
            self.assertEqual(footer["sha256_before_footer"], hashlib.sha256(prefix).hexdigest())
            self.assertEqual(footer["written_polls"], len(lines) - 2)
            self.assertEqual(footer["written_polls"], footer["attempted_polls"])
            self.assertEqual(footer["counters_scope"], "attempted_polls")
            self.assertIsNone(footer["unwritten_final_poll"])
            self.assertFalse(footer["collection_guarantees_every_publisher_update"])
            self.assertIsNone(footer["exact_unobserved_publisher_update_count"])
            self.assertEqual(source.read_bytes(), original)

    def test_recursion_error_is_recorded_and_capture_completes(self):
        with tempfile.TemporaryDirectory() as directory:
            source, output = [Path(directory) / name for name in ("mirror.json", "capture.jsonl")]
            source.write_bytes(canonical(mirror()))
            handlers = {sig: signal.getsignal(sig) for sig in (signal.SIGINT, signal.SIGTERM)}
            try:
                with mock.patch("research.hl_book.recorder.decode_mirror", side_effect=RecursionError("private-api-key")), contextlib.redirect_stdout(io.StringIO()):
                    main(["--source", str(source), "--output", str(output),
                          "--duration-seconds", "0.01", "--poll-seconds", "0.1"])
            finally:
                for sig, handler in handlers.items():
                    signal.signal(sig, handler)
            records = [json.loads(line) for line in output.read_text().splitlines()]
            self.assertEqual(records[1]["kind"], "invalid_source_payload")
            self.assertEqual(records[1]["reason_code"], "invalid_source_payload")
            self.assertNotIn("private-api-key", output.read_text())
            self.assertEqual(records[-1]["stop_reason"], "duration_complete")

    def test_size_rejected_poll_is_explicit_without_claiming_a_written_row(self):
        with tempfile.TemporaryDirectory() as directory:
            source, output = [Path(directory) / name for name in ("mirror.json", "capture.jsonl")]
            source.write_bytes(canonical(mirror()))
            emit = Writer.emit
            def reject_poll(writer, record, footer=False):
                return False if "poll_sequence" in record else emit(writer, record, footer)
            handlers = {sig: signal.getsignal(sig) for sig in (signal.SIGINT, signal.SIGTERM)}
            try:
                with mock.patch.object(Writer, "emit", reject_poll), contextlib.redirect_stdout(io.StringIO()):
                    main(["--source", str(source), "--output", str(output),
                          "--duration-seconds", "0.01", "--poll-seconds", "0.1"])
            finally:
                for sig, handler in handlers.items():
                    signal.signal(sig, handler)
            records = [json.loads(line) for line in output.read_text().splitlines()]
            self.assertEqual(len(records), 2)
            footer = records[-1]
            self.assertEqual(footer["stop_reason"], "output_size_limit")
            self.assertEqual(footer["written_polls"], 0)
            self.assertEqual(footer["attempted_polls"], 1)
            self.assertEqual(footer["unwritten_final_poll"]["poll_sequence"], 0)
            self.assertEqual(footer["unwritten_final_poll"]["kind"], "book_observation")
            self.assertEqual(footer["counters"]["book_observation"], 1)


if __name__ == "__main__":
    unittest.main()
