from contextlib import nullcontext
from email.message import Message
import http.client
import json
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from research.hyperliquid_carry import capture as c, source as s
from research.hyperliquid_carry.tests.test_source import (
    HOUR, NOW_MS, book, candle, funding, perpetual_metadata, receipt, spot_metadata,
)


def clock():
    return {"wall_ns": (NOW_MS + 1000) * s.MILLISECOND_NS, "monotonic_ns": 1000}


class FixtureFetcher:
    def __init__(self, overrides=None):
        self.overrides = overrides or {}
        self.calls = []

    def __call__(self, directory, name, payload):
        self.calls.append((name, payload))
        request = c.write_record(directory, name + ".request.json", {"url": c.ENDPOINT, "body": payload})
        if name in self.overrides:
            body = self.overrides[name]
            if isinstance(body, BaseException):
                raise body
        elif payload["type"] == "spotMetaAndAssetCtxs":
            body = spot_metadata()
        elif payload["type"] == "metaAndAssetCtxs":
            body = perpetual_metadata()
        elif payload["type"] == "fundingHistory":
            body = [funding(799 * HOUR)]
        elif payload["type"] == "candleSnapshot":
            body = [candle(799 * HOUR), candle(800 * HOUR)]
        else:
            body = book(payload["coin"])
        body_pin = c.write_record(directory, name + ".body", body)
        response = dict(receipt(NOW_MS + 1000), request=request, body=body_pin, status=200,
                        complete=True, error=None)
        return c.write_record(directory, name + ".receipt.json", response)


class Response:
    def __init__(self, body=b"{}", *, failure=None, lengths=()):
        self.body, self.failure = body, failure
        self.status = 200
        self.headers = Message()
        for length in lengths:
            self.headers.add_header("Content-Length", length)

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def read(self, size):
        if self.failure:
            raise self.failure
        result, self.body = self.body[:size], self.body[size:]
        return result


class CaptureTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)

    def tearDown(self):
        for path in self.root.rglob("*"):
            if path.is_dir():
                path.chmod(0o700)
        self.temporary.cleanup()

    def decision(self, name="decision", fetcher=None, **kwargs):
        return c.capture_decision(self.root / name, history_start_ms=799 * HOUR,
                                  fetcher=fetcher or FixtureFetcher(), clock=clock, **kwargs)

    def test_normal_capture_reloads_exact_values_and_immutable_records(self):
        result = self.decision()
        self.assertTrue(result["decision_references_qualified"])
        self.assertTrue(result["responses_complete"])
        loaded = c.load_capture(self.root / "decision/manifest.json")
        self.assertEqual(loaded, result)
        self.assertEqual((self.root / "decision").stat().st_mode & 0o777, 0o555)
        for path in (self.root / "decision").iterdir():
            self.assertEqual(path.stat().st_mode & 0o777, 0o444)

    def test_existing_attempt_directory_rejected_before_any_request(self):
        self.decision()
        fetcher = FixtureFetcher()
        with self.assertRaises(FileExistsError):
            self.decision(fetcher=fetcher)
        self.assertEqual(fetcher.calls, [])

    def test_funding_pagination_keeps_overlap_and_continuation(self):
        rows = [funding(index * HOUR) for index in range(1, 501)]
        fetcher = FixtureFetcher({"funding_00": rows, "funding_01": [rows[-1], funding(501 * HOUR)]})
        result = c.capture_decision(self.root / "paged", history_start_ms=HOUR,
                                    fetcher=fetcher, clock=clock)
        self.assertEqual(result["funding"]["identical_duplicates"], 1)
        self.assertTrue(result["funding"]["pagination_exhausted"])
        self.assertEqual(fetcher.calls[3][1]["startTime"], 500 * HOUR)
        fetcher = FixtureFetcher({"funding_00": rows})
        limited = c.capture_decision(self.root / "limited", history_start_ms=HOUR,
                                     max_funding_pages=1, fetcher=fetcher, clock=clock)
        self.assertFalse(limited["funding"]["pagination_exhausted"])
        self.assertEqual(limited["funding"]["next_start_ms"], 500 * HOUR)

    def test_early_failed_decision_can_be_reloaded(self):
        result = self.decision(fetcher=FixtureFetcher({"spot_metadata": OSError("disk write") }))
        self.assertFalse(result["decision_references_qualified"])
        self.assertIn("OSError", result["failure"])
        loaded = c.load_capture(self.root / "decision/manifest.json")
        self.assertEqual(loaded["funding"]["rows"], [])
        self.assertFalse(loaded["decision_references_qualified"])

    def test_full_page_pagination_errors_preserve_current_quote_capture(self):
        malformed = [funding(index * HOUR) for index in range(1, 500)] + [{"time": "bad"}]
        nonadvancing = [funding(HOUR)] * 500
        outside_request = [funding(index * HOUR) for index in range(1, 500)] + [funding(NOW_MS + HOUR)]
        for name, rows in (("malformed", malformed), ("nonadvancing", nonadvancing),
                           ("outside-request", outside_request)):
            with self.subTest(name=name):
                fetcher = FixtureFetcher({"funding_00": rows})
                result = c.capture_decision(self.root / name, history_start_ms=HOUR,
                                            fetcher=fetcher, clock=clock)
                self.assertIsNone(result["failure"])
                self.assertTrue(result["decision_references_qualified"])
                self.assertIsNotNone(result["funding"]["pagination_error"])
                self.assertFalse(result["funding"]["pagination_exhausted"])
                self.assertEqual(result["funding"]["next_start_ms"], HOUR)
                self.assertNotIn("funding_01", [name for name, _ in fetcher.calls])
                self.assertEqual(fetcher.calls[-1][0], "perpetual_context_after")
                loaded = c.load_capture(self.root / name / "manifest.json")
                self.assertTrue(loaded["decision_references_qualified"])
                self.assertEqual(loaded["funding"]["pagination_error"], result["funding"]["pagination_error"])

    def test_row_coverage_failure_visible_without_new_entry_gate(self):
        fetcher = FixtureFetcher({"funding_00": [{"time": 799 * HOUR}],
                                  "perpetual_candles": [dict(candle(799 * HOUR), h="1")]})
        result = self.decision(fetcher=fetcher)
        self.assertTrue(result["decision_references_qualified"])
        self.assertEqual(len(result["funding"]["rejected_rows"]), 1)
        self.assertEqual(len(result["records"]["perpetual_candles"]["parsed"]["rejected_rows"]), 1)

    def test_spot_first_callback_is_durable_and_precedes_hedge_sources(self):
        self.decision()
        fetcher = FixtureFetcher()
        synced = []
        original_sync = c.sync_directory

        def sync(path):
            original_sync(path)
            synced.append(tuple(sorted(p.name for p in Path(path).iterdir())))

        def callback(first, manifest):
            self.assertEqual([name for name, _ in fetcher.calls], ["context_before", "first_book"])
            self.assertEqual(first["parsed"]["coin"], "@142")
            self.assertTrue(any("first_book.receipt.json" in names for names in synced))
            self.assertEqual(s.read_pin(first["receipt"])["complete"], True)
            self.assertNotIn("second_book", manifest["records"])
            return {"operation_id": "entry-first", "event_sha256": "example"}

        with mock.patch.object(c, "sync_directory", side_effect=sync):
            result = c.capture_execution(self.root / "execution", self.root / "decision/manifest.json",
                                         leg_order="spot_first", on_first_leg=callback, fetcher=fetcher, clock=clock)
        self.assertIsNone(result["failure"])
        self.assertEqual([name for name, _ in fetcher.calls],
                         ["context_before", "first_book", "context_between", "second_book"])
        self.assertTrue(result["first_leg_callback_completed"])
        self.assertEqual(result["records"]["second_book"]["parsed"]["coin"], "BTC")
        self.assertEqual(c.load_capture(self.root / "execution/manifest.json"), result)

    def test_failed_callback_stops_execution_and_retains_first_reference(self):
        self.decision()
        fetcher = FixtureFetcher()

        def callback(first, manifest):
            raise ValueError("paper event rejected")

        result = c.capture_execution(self.root / "execution", self.root / "decision/manifest.json",
                                     leg_order="spot_first", on_first_leg=callback, fetcher=fetcher, clock=clock)
        self.assertIn("paper event rejected", result["failure"])
        self.assertEqual(len(fetcher.calls), 2)
        self.assertIsNotNone(result["records"]["first_book"]["parsed"])
        self.assertFalse(result["first_leg_callback_completed"])

    def test_second_leg_failure_retains_first_published_event_reference(self):
        self.decision()
        fetcher = FixtureFetcher({"second_book": c.EmergencyDeadline("deadline")})
        result = c.capture_execution(self.root / "execution", self.root / "decision/manifest.json",
                                     leg_order="spot_first", on_first_leg=lambda first, manifest: {"event": "persisted"},
                                     fetcher=fetcher, clock=clock)
        self.assertIn("EmergencyDeadline", result["failure"])
        self.assertEqual(result["first_leg_callback_result"], {"event": "persisted"})
        self.assertTrue(result["first_leg_callback_completed"])
        self.assertEqual(c.load_capture(self.root / "execution/manifest.json")["first_leg_callback_result"], {"event": "persisted"})

    def test_perpetual_first_exit_preserves_leg_order(self):
        self.decision()
        result = c.capture_execution(self.root / "execution", self.root / "decision/manifest.json",
                                     leg_order="perpetual_first", fetcher=FixtureFetcher(), clock=clock)
        self.assertEqual(result["records"]["first_book"]["parsed"]["coin"], "BTC")
        self.assertEqual(result["records"]["second_book"]["parsed"]["coin"], "@142")

    def test_tampered_body_pin_rejected_on_reload(self):
        self.decision()
        path = self.root / "decision/spot_book.body"
        path.chmod(0o644)
        path.write_text("{}")
        with self.assertRaisesRegex(ValueError, "source_pin_mismatch"):
            c.load_capture(self.root / "decision/manifest.json")

    def test_malformed_json_body_preserves_other_decision_sources_on_reload(self):
        result = self.decision(fetcher=FixtureFetcher({"funding_00": b"malformed JSON"}))
        self.assertTrue(result["decision_references_qualified"])
        self.assertIsNotNone(result["records"]["funding_00"]["error"])
        loaded = c.load_capture(self.root / "decision/manifest.json")
        self.assertTrue(loaded["decision_references_qualified"])
        self.assertIsNotNone(loaded["records"]["funding_00"]["error"])
        self.assertFalse(loaded["responses_complete"])

    def test_wrong_json_shape_is_a_retained_source_error(self):
        result = self.decision(fetcher=FixtureFetcher({"spot_book": []}))
        self.assertIsNone(result["failure"])
        self.assertFalse(result["decision_references_qualified"])
        self.assertIsNotNone(result["records"]["spot_book"]["error"])
        loaded = c.load_capture(self.root / "decision/manifest.json")
        self.assertIsNone(loaded["failure"])
        self.assertIsNotNone(loaded["records"]["spot_book"]["error"])

    def test_failed_http_body_pin_is_still_verified_on_reload(self):
        fixture_fetcher = FixtureFetcher()

        def fetcher(directory, name, payload):
            reference = fixture_fetcher(directory, name, payload)
            if name != "funding_00":
                return reference
            response = s.read_pin(reference)
            response.update(status=503, complete=False, error="http_status")
            return c.write_record(directory, "failed_funding_receipt.json", response)

        self.decision(fetcher=fetcher)
        loaded = c.load_capture(self.root / "decision/manifest.json")
        self.assertEqual(loaded["records"]["funding_00"]["error"], "incomplete_public_response")
        path = self.root / "decision/funding_00.body"
        path.chmod(0o644)
        path.write_text("altered failed response")
        with self.assertRaisesRegex(ValueError, "source_pin_mismatch"):
            c.load_capture(self.root / "decision/manifest.json")

    def test_transport_emergency_deadline_is_retained(self):
        opener = mock.Mock()
        opener.open.side_effect = c.EmergencyDeadline("deadline")
        pin = c.fetch_public(self.root, "request", {"type": "metaAndAssetCtxs"}, clock=clock,
                             opener=opener, guard=lambda deadline: nullcontext())
        saved = s.read_pin(pin)
        self.assertFalse(saved["complete"])
        self.assertEqual(saved["error"], "EmergencyDeadline")
        self.assertEqual(saved["body"]["bytes"], 0)

    def test_transport_partial_read_bytes_are_retained(self):
        response = Response(failure=http.client.IncompleteRead(b"partial", 20))
        opener = mock.Mock(open=mock.Mock(return_value=response))
        pin = c.fetch_public(self.root, "request", {"type": "metaAndAssetCtxs"}, clock=clock,
                             opener=opener, guard=lambda deadline: nullcontext())
        saved = s.read_pin(pin)
        self.assertFalse(saved["complete"])
        self.assertEqual(saved["error"], "IncompleteRead")
        self.assertEqual(Path(saved["body"]["path"]).read_bytes(), b"partial")

    def test_transport_body_and_content_length_limits(self):
        cases = [(Response(b"0123456789"), "body_limit"),
                 (Response(b"{}", lengths=["3"]), "content_length_mismatch"),
                 (Response(b"{}", lengths=["2", "2"]), "content_length_mismatch")]
        for index, (response, expected) in enumerate(cases):
            opener = mock.Mock(open=mock.Mock(return_value=response))
            with mock.patch.object(c, "MAX_BYTES", 8):
                pin = c.fetch_public(self.root, str(index), {"type": "metaAndAssetCtxs"}, clock=clock,
                                     opener=opener, guard=lambda deadline: nullcontext())
            saved = s.read_pin(pin)
            self.assertFalse(saved["complete"])
            self.assertEqual(saved["error"], expected)
            self.assertLessEqual(saved["body"]["bytes"], 9)


if __name__ == "__main__":
    unittest.main()
