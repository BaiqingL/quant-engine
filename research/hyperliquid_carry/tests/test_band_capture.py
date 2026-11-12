from copy import deepcopy
from fractions import Fraction
import json
import unittest
from unittest import mock

from research.hyperliquid_carry import capture as c, source as s
from research.hyperliquid_carry.tests import test_capture as capture_fixtures
from research.hyperliquid_carry.tests.test_capture import FixtureFetcher, clock
from research.hyperliquid_carry.tests.test_hype_source_capture import hype_fetcher
from research.hyperliquid_carry.tests.test_source import HOUR, candle


def spot_rows(coin="@107"):
    return [dict(candle(hour * HOUR), s=coin) for hour in (799, 800)]


class BandCaptureTests(unittest.TestCase):
    setUp = capture_fixtures.CaptureTests.setUp
    tearDown = capture_fixtures.CaptureTests.tearDown

    def decision(self, name="decision", fetcher=None, **kwargs):
        return c.capture_decision(self.root / name, history_start_ms=799 * HOUR,
                                  market="HYPE", include_spot_candles=True,
                                  fetcher=fetcher or hype_fetcher({"spot_candles": spot_rows()}),
                                  clock=clock, **kwargs)

    def rewrite_request(self, transform, *, overrides=None):
        fixture = hype_fetcher({"spot_candles": spot_rows(), **(overrides or {})})

        def fetcher(directory, name, payload):
            reference = fixture(directory, name, payload)
            if name != "spot_candles":
                return reference
            response = s.read_pin(reference)
            request = s.read_pin(response["request"])
            transform(request["body"])
            response["request"] = c.write_record(directory, name + "-changed.request.json", request)
            return c.write_record(directory, name + "-changed.receipt.json", response)

        return fetcher

    def test_spot_capture_binds_native_pair_and_reloads_exact_values(self):
        fetcher = hype_fetcher({"spot_candles": spot_rows()})
        captured = self.decision(fetcher=fetcher)
        parsed = captured["records"]["spot_candles"]["parsed"]
        self.assertEqual(parsed["coin"], "@107")
        self.assertEqual(parsed["completed_rows"], [spot_rows()[0]])
        self.assertEqual(parsed["partial_rows"], [spot_rows()[1]])
        self.assertEqual(Fraction(parsed["completed_rows"][0]["c"]), Fraction(101))
        self.assertEqual(parsed["missing_completed_hours"], [])
        self.assertEqual(c.load_capture(self.root / "decision/manifest.json"), captured)
        self.assertTrue(captured["decision_references_qualified"])
        self.assertTrue(captured["responses_complete"])
        receipt = s.read_pin(captured["records"]["spot_candles"]["receipt"])
        self.assertEqual(receipt["after"]["wall_ns"], 800 * HOUR * s.MILLISECOND_NS + 2_000_000_100)
        self.assertEqual(s.read_pin(receipt["request"])["body"]["req"]["coin"], "@107")

    def test_spot_history_precedes_fresh_books_and_has_one_extra_request_bound(self):
        fetcher = hype_fetcher({"spot_candles": spot_rows()})
        captured = self.decision(fetcher=fetcher)
        names = [name for name, _ in fetcher.calls]
        self.assertEqual(names[-4:], ["spot_candles", "spot_book", "perpetual_book", "perpetual_context_after"])
        self.assertEqual(len(fetcher.calls), 8)
        options = s.read_pin(captured["plan"])["options"]
        self.assertTrue(options["include_spot_candles"])
        self.assertEqual(options["maximum_requests"], 9)
        self.assertEqual(dict(fetcher.calls)["spot_candles"]["req"], {
            "coin": "@107", "interval": "1h", "startTime": 799 * HOUR,
            "endTime": clock()["wall_ns"] // s.MILLISECOND_NS,
        })

    def test_default_capture_keeps_legacy_plan_and_request_shape(self):
        fetcher = hype_fetcher()
        captured = c.capture_decision(self.root / "legacy", history_start_ms=799 * HOUR,
                                      market="HYPE", fetcher=fetcher, clock=clock)
        options = s.read_pin(captured["plan"])["options"]
        self.assertNotIn("include_spot_candles", options)
        self.assertNotIn("spot_candles", captured["records"])
        self.assertEqual(options["maximum_requests"], 8)
        self.assertEqual(len(fetcher.calls), 7)
        self.assertEqual(c.load_capture(self.root / "legacy/manifest.json"), captured)

    def test_btc_spot_pair_uses_its_metadata_identity(self):
        captured = c.capture_decision(self.root / "btc", history_start_ms=799 * HOUR,
                                      include_spot_candles=True,
                                      fetcher=FixtureFetcher({"spot_candles": spot_rows("@142")}), clock=clock)
        self.assertEqual(captured["records"]["spot_candles"]["parsed"]["coin"], "@142")
        self.assertEqual(c.load_capture(self.root / "btc/manifest.json"), captured)

    def test_unknown_spot_identity_skips_request_and_preserves_other_sources(self):
        fetcher = hype_fetcher({"spot_metadata": []})
        captured = self.decision(fetcher=fetcher)
        self.assertNotIn("spot_candles", captured["records"])
        self.assertNotIn("spot_candles", dict(fetcher.calls))
        self.assertIsNotNone(captured["records"]["perpetual_candles"]["parsed"])
        self.assertIsNotNone(captured["records"]["perpetual_book"]["parsed"])
        loaded = c.load_capture(self.root / "decision/manifest.json")
        self.assertFalse(loaded["decision_references_qualified"])

    def test_spot_candle_transport_error_retains_qualified_execution_references(self):
        captured = self.decision(fetcher=hype_fetcher({"spot_candles": b"invalid JSON"}))
        self.assertTrue(captured["decision_references_qualified"])
        self.assertFalse(captured["responses_complete"])
        self.assertIsNone(captured["records"]["spot_candles"]["parsed"])
        loaded = c.load_capture(self.root / "decision/manifest.json")
        self.assertTrue(loaded["decision_references_qualified"])
        self.assertIsNone(loaded["records"]["spot_candles"]["parsed"])

    def test_wrong_row_identity_is_rejected_and_latest_close_stays_missing(self):
        captured = self.decision(fetcher=hype_fetcher({"spot_candles": spot_rows("HYPE")}))
        parsed = captured["records"]["spot_candles"]["parsed"]
        self.assertEqual(parsed["completed_rows"], [])
        self.assertEqual(len(parsed["rejected_rows"]), 2)
        self.assertEqual(parsed["missing_completed_hours"], [799 * HOUR])
        self.assertEqual(c.load_capture(self.root / "decision/manifest.json"), captured)

    def test_request_pair_is_rechecked_against_reparsed_metadata(self):
        fetcher = self.rewrite_request(lambda body: body["req"].update(coin="@142"),
                                       overrides={"spot_candles": spot_rows("@142")})
        self.decision(fetcher=fetcher)
        loaded = c.load_capture(self.root / "decision/manifest.json")
        self.assertIsNone(loaded["records"]["spot_candles"]["parsed"])
        self.assertEqual(loaded["records"]["spot_candles"]["error"], "spot_candle_instrument_mismatch")

    def test_request_time_range_and_interval_are_rechecked(self):
        cases = [("startTime", 798 * HOUR, "candle_request_range_mismatch"),
                 ("endTime", 801 * HOUR, "candle_request_range_mismatch"),
                 ("interval", "5m", "candle_request_instrument_mismatch")]
        for key, value, expected in cases:
            with self.subTest(key=key):
                self.decision(name=key, fetcher=self.rewrite_request(lambda body: body["req"].update({key: value})))
                loaded = c.load_capture(self.root / key / "manifest.json")
                self.assertIsNone(loaded["records"]["spot_candles"]["parsed"])
                self.assertEqual(loaded["records"]["spot_candles"]["error"], expected)

    def test_spot_candle_record_cannot_be_substituted_with_another_response_type(self):
        fetcher = self.rewrite_request(lambda body: body.update(type="l2Book", coin="@107"))
        self.decision(fetcher=fetcher)
        loaded = c.load_capture(self.root / "decision/manifest.json")
        self.assertEqual(loaded["records"]["spot_candles"]["error"], "candle_response_type_mismatch")

    def test_opt_in_is_required_when_reloading_spot_candles(self):
        captured = self.decision()
        plan = s.read_pin(captured["plan"])
        plan["options"].pop("include_spot_candles")
        altered = deepcopy(captured)
        altered["plan"] = c.write_record(self.root, "altered-plan.json", plan)
        reference = c.write_record(self.root, "altered-manifest.json", altered)
        loaded = c.load_capture(reference["path"])
        self.assertEqual(loaded["records"]["spot_candles"]["error"], "unregistered_spot_candle_response")

    def test_manifest_record_order_cannot_change_spot_metadata_binding(self):
        captured = self.decision()
        altered = deepcopy(captured)
        altered["records"] = {name: altered["records"][name] for name in reversed(altered["records"])}
        path = self.root / "reordered-manifest.json"
        path.write_text(json.dumps(s.native(altered), sort_keys=False))
        loaded = c.load_capture(path)
        self.assertEqual(loaded, captured)

    def test_spot_raw_body_pin_is_reverified(self):
        self.decision()
        path = self.root / "decision/spot_candles.body"
        path.chmod(0o644)
        path.write_text("[]")
        with self.assertRaisesRegex(ValueError, "source_pin_mismatch"):
            c.load_capture(self.root / "decision/manifest.json")

    def test_option_must_be_boolean_before_any_request(self):
        fetcher = hype_fetcher()
        for value in (1, "true", None):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, "invalid_spot_candle_option"):
                c.capture_decision(self.root / "invalid", include_spot_candles=value,
                                   fetcher=fetcher, clock=clock)
        self.assertEqual(fetcher.calls, [])
        self.assertFalse((self.root / "invalid").exists())

    def test_cli_propagates_opt_in(self):
        with mock.patch.object(c, "capture_decision", return_value={"failure": None, "decision_references_qualified": True}) as collect:
            with mock.patch("builtins.print"):
                self.assertEqual(c.main(["--output", str(self.root / "cli"), "--market", "HYPE", "--include-spot-candles"]), 0)
        self.assertTrue(collect.call_args.kwargs["include_spot_candles"])


class SpotCandleParserTests(unittest.TestCase):
    def test_request_and_receipt_completion_cutoffs_preserve_partial_candles(self):
        row = dict(candle(HOUR), s="@107")
        result = s.parse_spot_candles([row], HOUR, 2 * HOUR - 100,
                                      (2 * HOUR + 100) * s.MILLISECOND_NS, "@107")
        self.assertEqual(result["completed_rows"], [])
        self.assertEqual(result["partial_rows"], [row])
        result = s.parse_spot_candles([row], HOUR, 2 * HOUR + 100,
                                      (2 * HOUR - 100) * s.MILLISECOND_NS, "@107")
        self.assertEqual(result["completed_rows"], [])

    def test_conflicts_and_zero_activity_remain_explicit(self):
        first = dict(candle(HOUR), s="@107")
        revised = dict(first, c="100")
        empty = dict(candle(2 * HOUR), s="@107", v="0", n=0)
        result = s.parse_spot_candles([first, revised, empty], HOUR, 3 * HOUR,
                                      3 * HOUR * s.MILLISECOND_NS, "@107")
        self.assertEqual(result["conflicting_hours"], [HOUR])
        self.assertEqual(result["missing_completed_hours"], [HOUR])
        self.assertEqual(result["zero_activity_hours"], [2 * HOUR])
        self.assertEqual(result["completed_rows"], [empty])

    def test_spot_coin_must_use_native_pair_syntax(self):
        for coin in ("HYPE", "@", "@0107", "@-1", "@١٠٧", None, 107):
            with self.subTest(coin=coin), self.assertRaisesRegex(ValueError, "invalid_spot_candle_coin"):
                s.parse_spot_candles([], HOUR, 2 * HOUR, 2 * HOUR * s.MILLISECOND_NS, coin)


if __name__ == "__main__":
    unittest.main()
