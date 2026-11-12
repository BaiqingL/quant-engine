from copy import deepcopy
from fractions import Fraction
import unittest

from research.hyperliquid_carry import capture as c, source as s
from research.hyperliquid_carry.tests import test_capture as capture_fixtures
from research.hyperliquid_carry.tests.test_capture import FixtureFetcher, clock
from research.hyperliquid_carry.tests.test_source import (
    HOUR, book, candle, funding, perpetual_metadata, receipt, spot_metadata,
)


HYPE_TOKEN_ID = "0x0d01dc56dcaaca66ad901c959b4011ec"


def mixed_spot_metadata():
    body = spot_metadata()
    body[0]["tokens"].append({"name": "HYPE", "index": 150, "tokenId": HYPE_TOKEN_ID,
                              "szDecimals": 2, "weiDecimals": 8})
    body[0]["universe"].insert(0, {"name": "@107", "index": 107, "tokens": [150, 0]})
    body[1].append({"coin": "@107", "markPx": "70"})
    return body


def mixed_perpetual_metadata():
    body = perpetual_metadata()
    body[0]["universe"].append({"name": "HYPE", "szDecimals": 2, "marginTableId": 54})
    body[0]["marginTables"].append([54, {"marginTiers": [
        {"lowerBound": "0", "maxLeverage": 10},
        {"lowerBound": "20000000", "maxLeverage": 5}]}])
    body[1].append({"markPx": "70.123", "oraclePx": "70.111", "funding": "-0.00002"})
    return body


def hype_fetcher(overrides=None):
    fixtures = {
        "spot_metadata": mixed_spot_metadata(),
        "perpetual_metadata": mixed_perpetual_metadata(),
        "perpetual_context_after": mixed_perpetual_metadata(),
        "context_before": mixed_perpetual_metadata(),
        "context_between": mixed_perpetual_metadata(),
        "funding_00": [dict(funding(799 * HOUR), coin="HYPE")],
        "perpetual_candles": [dict(candle(hour * HOUR), s="HYPE") for hour in (799, 800)],
    }
    fixtures.update(overrides or {})
    return FixtureFetcher(fixtures)


class HypeSourceTests(unittest.TestCase):
    def test_exact_token_identity_selects_hype_with_unordered_contexts(self):
        parsed = s.parse_spot_metadata(mixed_spot_metadata(), market="HYPE")
        self.assertEqual(parsed["base"]["tokenId"], HYPE_TOKEN_ID)
        self.assertEqual(parsed["pair"]["name"], "@107")
        self.assertEqual(parsed["context"]["coin"], "@107")
        self.assertEqual(parsed["base"]["szDecimals"], 2)
        self.assertEqual(parsed["quote"]["tokenId"], s.USDC_TOKEN_ID)
        self.assertEqual(s.parse_spot_metadata(mixed_spot_metadata())["pair"]["name"], "@142")

    def test_hype_symbol_cannot_substitute_for_native_token_identity(self):
        body = mixed_spot_metadata()
        body[0]["tokens"][-1]["tokenId"] = "another-token"
        with self.assertRaisesRegex(ValueError, "hype_identity"):
            s.parse_spot_metadata(body, "HYPE")

    def test_duplicate_hype_context_is_rejected(self):
        body = mixed_spot_metadata()
        body[1].append(deepcopy(body[1][-1]))
        with self.assertRaisesRegex(ValueError, "hype_context"):
            s.parse_spot_metadata(body, "HYPE")

    def test_perpetual_context_and_margin_follow_selected_universe_index(self):
        parsed = s.parse_perpetual_metadata(mixed_perpetual_metadata(), receipt(), "HYPE")
        self.assertEqual(parsed["instrument"]["name"], "HYPE")
        self.assertEqual(parsed["mark"], Fraction("70.123"))
        self.assertEqual(parsed["oracle"], Fraction("70.111"))
        self.assertEqual(parsed["funding_estimate"], Fraction("-0.00002"))
        self.assertEqual(parsed["margin_table"]["marginTiers"][0]["maxLeverage"], 10)
        self.assertFalse(parsed["source_age_known"])

    def test_hype_perpetual_requires_selected_instrument(self):
        with self.assertRaisesRegex(ValueError, "hype_perpetual"):
            s.parse_perpetual_metadata(perpetual_metadata(), receipt(), "HYPE")

    def test_hype_funding_keeps_wrong_market_rows_rejected(self):
        valid = dict(funding(HOUR + 17, "-0.00002"), coin="HYPE")
        result = s.funding_coverage([[valid, funding(2 * HOUR + 1)]], HOUR, 3 * HOUR, "HYPE")
        self.assertEqual(result["rows"], [valid])
        self.assertEqual(len(result["rejected_rows"]), 1)
        self.assertEqual(result["missing_or_ambiguous_full_hour_buckets"], [2 * HOUR])

    def test_hype_candles_keep_wrong_market_rows_rejected(self):
        valid = dict(candle(HOUR), s="HYPE")
        result = s.parse_candles([valid, candle(2 * HOUR)], HOUR, 3 * HOUR,
                                 3 * HOUR * s.MILLISECOND_NS, "HYPE")
        self.assertEqual(result["completed_rows"], [valid])
        self.assertEqual(len(result["rejected_rows"]), 1)
        self.assertEqual(result["missing_completed_hours"], [2 * HOUR])

    def test_unknown_market_fails_before_parsing(self):
        with self.assertRaises(ValueError):
            s.parse_spot_metadata(mixed_spot_metadata(), "ETH")
        with self.assertRaises(ValueError):
            s.funding_coverage([], 0, HOUR, "ETH")


class HypeCaptureTests(unittest.TestCase):
    setUp = capture_fixtures.CaptureTests.setUp
    tearDown = capture_fixtures.CaptureTests.tearDown

    def decision(self, name="decision", fetcher=None, **kwargs):
        return c.capture_decision(self.root / name, history_start_ms=799 * HOUR,
                                  market="HYPE", fetcher=fetcher or hype_fetcher(), clock=clock, **kwargs)

    def rewrite_capture(self, name, manifest, options, *, market=None):
        plan = s.read_pin(manifest["plan"])
        plan["options"] = options
        changed = deepcopy(manifest)
        changed["plan"] = c.write_record(self.root, name + "-plan.json", plan)
        if market is None:
            changed.pop("market", None)
        else:
            changed["market"] = market
        reference = c.write_record(self.root, name + "-manifest.json", changed)
        return reference["path"]

    def test_hype_decision_uses_bound_coin_for_requests_and_replay(self):
        fetcher = hype_fetcher()
        result = self.decision(fetcher=fetcher)
        self.assertEqual(result["market"], "HYPE")
        self.assertTrue(result["responses_complete"])
        self.assertTrue(result["decision_references_qualified"])
        calls = dict(fetcher.calls)
        self.assertEqual(calls["funding_00"]["coin"], "HYPE")
        self.assertEqual(calls["perpetual_candles"]["req"]["coin"], "HYPE")
        self.assertEqual(calls["perpetual_book"]["coin"], "HYPE")
        self.assertEqual(calls["spot_book"]["coin"], "@107")
        plan = s.read_pin(result["plan"])
        self.assertEqual(plan["options"]["market"], "HYPE")
        self.assertEqual(plan["options"]["maximum_requests"], 8)
        self.assertEqual(len(fetcher.calls), 7)
        self.assertEqual(c.load_capture(self.root / "decision/manifest.json"), result)

    def test_execution_derives_market_and_keeps_sequential_first_leg_callback(self):
        self.decision()
        fetcher = hype_fetcher()

        def callback(first, manifest):
            self.assertEqual(manifest["market"], "HYPE")
            self.assertEqual([name for name, _ in fetcher.calls], ["context_before", "first_book"])
            self.assertEqual(first["parsed"]["coin"], "@107")
            return {"operation_id": "hype-spot-fill"}

        result = c.capture_execution(self.root / "execution", self.root / "decision/manifest.json",
                                     leg_order="spot_first", on_first_leg=callback,
                                     fetcher=fetcher, clock=clock)
        self.assertIsNone(result["failure"])
        self.assertTrue(result["first_leg_callback_completed"])
        self.assertEqual(result["records"]["second_book"]["parsed"]["coin"], "HYPE")
        self.assertEqual(result["records"]["context_between"]["parsed"]["mark"], Fraction("70.123"))
        self.assertEqual(c.load_capture(self.root / "execution/manifest.json"), result)

    def test_hype_exit_requests_perpetual_before_spot(self):
        self.decision()
        result = c.capture_execution(self.root / "execution", self.root / "decision/manifest.json",
                                     market="HYPE", leg_order="perpetual_first", fetcher=hype_fetcher(), clock=clock)
        self.assertEqual(result["records"]["first_book"]["parsed"]["coin"], "HYPE")
        self.assertEqual(result["records"]["second_book"]["parsed"]["coin"], "@107")
        self.assertEqual(c.load_capture(self.root / "execution/manifest.json"), result)

    def test_explicit_execution_market_mismatch_stops_before_requests(self):
        self.decision()
        fetcher = hype_fetcher()
        with self.assertRaisesRegex(ValueError, "execution_decision_market_mismatch"):
            c.capture_execution(self.root / "execution", self.root / "decision/manifest.json",
                                 market="BTC", leg_order="spot_first", fetcher=fetcher, clock=clock)
        self.assertEqual(fetcher.calls, [])
        self.assertFalse((self.root / "execution").exists())

    def test_wrong_perpetual_book_coin_is_retained_failure(self):
        result = self.decision(fetcher=hype_fetcher({"perpetual_book": book("BTC")}))
        self.assertFalse(result["decision_references_qualified"])
        self.assertEqual(result["records"]["perpetual_book"]["error"], "book_coin_mismatch")
        loaded = c.load_capture(self.root / "decision/manifest.json")
        self.assertFalse(loaded["decision_references_qualified"])

    def test_legacy_missing_market_defaults_to_btc(self):
        result = c.capture_decision(self.root / "decision", history_start_ms=799 * HOUR,
                                    fetcher=FixtureFetcher(), clock=clock)
        options = dict(s.read_pin(result["plan"])["options"])
        options.pop("market")
        legacy_path = self.rewrite_capture("legacy-btc", result, options)
        loaded = c.load_capture(legacy_path)
        self.assertEqual(loaded["market"], "BTC")
        self.assertTrue(loaded["decision_references_qualified"])
        result = c.capture_execution(self.root / "execution", legacy_path, leg_order="spot_first",
                                     fetcher=FixtureFetcher(), clock=clock)
        execution_options = dict(s.read_pin(result["plan"])["options"])
        execution_options.pop("market")
        legacy_execution = self.rewrite_capture("legacy-execution", result, execution_options)
        self.assertEqual(c.load_capture(legacy_execution)["market"], "BTC")

    def test_manifest_and_plan_market_mismatch_is_rejected(self):
        result = self.decision()
        options = dict(s.read_pin(result["plan"])["options"])
        changed_path = self.rewrite_capture("market-mismatch", result, options, market="BTC")
        with self.assertRaisesRegex(ValueError, "capture_market_mismatch"):
            c.load_capture(changed_path)

    def test_execution_plan_must_match_decision_market_and_spot_coin(self):
        self.decision()
        result = c.capture_execution(self.root / "execution", self.root / "decision/manifest.json",
                                     leg_order="spot_first", fetcher=hype_fetcher(), clock=clock)
        options = dict(s.read_pin(result["plan"])["options"])
        bad_market = dict(options, market="BTC")
        market_path = self.rewrite_capture("wrong-execution-market", result, bad_market, market="BTC")
        with self.assertRaisesRegex(ValueError, "execution_decision_market_mismatch"):
            c.load_capture(market_path)
        bad_spot = dict(options, spot_coin="@142")
        spot_path = self.rewrite_capture("wrong-execution-spot", result, bad_spot, market="HYPE")
        with self.assertRaisesRegex(ValueError, "execution_decision_spot_mismatch"):
            c.load_capture(spot_path)

    def test_execution_reload_rechecks_nested_decision_raw_pin(self):
        self.decision()
        c.capture_execution(self.root / "execution", self.root / "decision/manifest.json",
                            leg_order="spot_first", fetcher=hype_fetcher(), clock=clock)
        path = self.root / "decision/spot_metadata.body"
        path.chmod(0o644)
        path.write_text("{}")
        with self.assertRaisesRegex(ValueError, "source_pin_mismatch"):
            c.load_capture(self.root / "execution/manifest.json")

    def test_history_requests_reject_cross_market_identity_on_reload(self):
        fixture = hype_fetcher()

        def fetcher(directory, name, payload):
            reference = fixture(directory, name, payload)
            if name not in ("funding_00", "perpetual_candles"):
                return reference
            response = s.read_pin(reference)
            request = s.read_pin(response["request"])
            if name == "funding_00":
                request["body"]["coin"] = "BTC"
            else:
                request["body"]["req"]["coin"] = "BTC"
            response["request"] = c.write_record(directory, name + "-changed.request.json", request)
            return c.write_record(directory, name + "-changed.receipt.json", response)

        result = self.decision(fetcher=fetcher)
        self.assertTrue(result["decision_references_qualified"])
        loaded = c.load_capture(self.root / "decision/manifest.json")
        self.assertTrue(loaded["decision_references_qualified"])
        self.assertEqual(loaded["records"]["funding_00"]["error"], "funding_request_instrument_mismatch")
        self.assertEqual(loaded["records"]["perpetual_candles"]["error"], "candle_request_instrument_mismatch")
        self.assertEqual(loaded["funding"]["rows"], [])

    def test_unsupported_market_rejected_before_requests_or_directory_creation(self):
        fetcher = hype_fetcher()
        with self.assertRaises(ValueError):
            c.capture_decision(self.root / "unsupported", market="ETH", fetcher=fetcher, clock=clock)
        self.assertEqual(fetcher.calls, [])
        self.assertFalse((self.root / "unsupported").exists())


if __name__ == "__main__":
    unittest.main()
