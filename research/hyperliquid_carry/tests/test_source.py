from copy import deepcopy
from fractions import Fraction
import unittest

from research.hyperliquid_carry import source as s


HOUR = s.HOUR_MS
NOW_MS = 800 * HOUR + 1000


def receipt(wall_ms=NOW_MS):
    return {"before": {"wall_ns": wall_ms * s.MILLISECOND_NS, "monotonic_ns": 100},
            "after": {"wall_ns": wall_ms * s.MILLISECOND_NS + 100, "monotonic_ns": 200}}


def spot_metadata():
    return [{"tokens": [
        {"name": "USDC", "index": 0, "tokenId": s.USDC_TOKEN_ID, "szDecimals": 2, "weiDecimals": 8},
        {"name": "UBTC", "index": 197, "tokenId": s.UBTC_TOKEN_ID, "szDecimals": 5, "weiDecimals": 10}],
        "universe": [{"name": "@142", "index": 142, "tokens": [197, 0]}]},
        [{"coin": "@999", "markPx": "1"}, {"coin": "@142", "markPx": "100"}]]


def perpetual_metadata():
    return [{"universe": [{"name": "BTC", "szDecimals": 5, "marginTableId": 56}],
             "marginTables": [[56, {"marginTiers": [{"lowerBound": "0", "maxLeverage": 40},
                                                    {"lowerBound": "150000000", "maxLeverage": 20}]}]]},
            [{"markPx": "100", "oraclePx": "99", "funding": "0.00001"}]]


def book(coin="BTC", stamp=NOW_MS):
    return {"coin": coin, "time": stamp,
            "levels": [[{"px": "99", "sz": "10"}, {"px": "98", "sz": "20"}],
                       [{"px": "101", "sz": "12"}, {"px": "102", "sz": "30"}]]}


def funding(stamp, rate="0.00001"):
    return {"coin": "BTC", "time": stamp, "fundingRate": rate, "premium": "0"}


def candle(stamp):
    return {"t": stamp, "T": stamp + HOUR - 1, "s": "BTC", "i": "1h",
            "o": "99", "c": "101", "h": "102", "l": "98", "v": "4", "n": 10}


class SourceTests(unittest.TestCase):
    def test_exact_rejects_float_bool_nonfinite_and_zero_denominator(self):
        for value in (True, 0.1, "nan", "Infinity", "1/0"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                s.exact(value, "number")
        self.assertEqual(s.exact("0.01", "number"), Fraction(1, 100))

    def test_spot_context_matches_native_coin_instead_of_array_position(self):
        parsed = s.parse_spot_metadata(spot_metadata())
        self.assertEqual(parsed["context"]["coin"], "@142")
        self.assertEqual(parsed["base"]["tokenId"], s.UBTC_TOKEN_ID)
        self.assertFalse(parsed["source_age_known"])

    def test_spot_symbol_does_not_override_wrong_token_identity(self):
        body = spot_metadata()
        body[0]["tokens"][1]["tokenId"] = "other-token"
        with self.assertRaisesRegex(ValueError, "ubtc_identity"):
            s.parse_spot_metadata(body)

    def test_duplicate_spot_context_rejected(self):
        body = spot_metadata()
        body[1].append(deepcopy(body[1][1]))
        with self.assertRaisesRegex(ValueError, "ubtc_context"):
            s.parse_spot_metadata(body)

    def test_perpetual_context_keeps_current_estimate_separate_from_source_age(self):
        parsed = s.parse_perpetual_metadata(perpetual_metadata(), receipt())
        self.assertEqual(parsed["mark"], Fraction(100))
        self.assertEqual(parsed["funding_estimate"], Fraction(1, 100000))
        self.assertFalse(parsed["source_age_known"])
        self.assertIsNone(parsed["source_time_ns"])

    def test_perpetual_metadata_rejects_alignment_and_bad_margin(self):
        body = perpetual_metadata()
        body[1].append(body[1][0])
        with self.assertRaisesRegex(ValueError, "alignment"):
            s.parse_perpetual_metadata(body, receipt())
        body = perpetual_metadata()
        body[0]["marginTables"][0][1]["marginTiers"][0]["maxLeverage"] = 0
        with self.assertRaisesRegex(ValueError, "zero_maximum"):
            s.parse_perpetual_metadata(body, receipt())

    def test_book_exact_values_native_timestamp_and_empty_depth(self):
        parsed = s.parse_book(book(), "BTC", receipt())
        self.assertEqual(parsed["bids"][0], (Fraction(99), Fraction(10)))
        self.assertEqual(parsed["source_time_ms"], NOW_MS)
        self.assertEqual(parsed["source_age_at_receipt_ns_interval"], [-999900, 100])
        body = book()
        body["levels"] = [[], []]
        self.assertEqual(s.parse_book(body, "BTC", receipt())["asks"], [])

    def test_book_rejects_wrong_coin_future_crossed_unordered_and_zero_depth(self):
        variants = []
        body = book("OTHER")
        variants.append(body)
        body = book(stamp=NOW_MS + 1)
        variants.append(body)
        body = book()
        body["levels"][1][0]["px"] = "99"
        variants.append(body)
        body = book()
        body["levels"][0].reverse()
        variants.append(body)
        body = book()
        body["levels"][0][0]["sz"] = "0"
        variants.append(body)
        for body in variants:
            with self.subTest(body=body), self.assertRaises(ValueError):
                s.parse_book(body, "BTC", receipt())

    def test_regressing_clock_rejected(self):
        clocks = receipt()
        clocks["after"]["monotonic_ns"] = 99
        with self.assertRaisesRegex(ValueError, "clock_regressed"):
            s.parse_book(book(), "BTC", clocks)

    def test_funding_overlap_deduplicates_and_preserves_native_event_time(self):
        row = funding(HOUR + 17, "-0.00002")
        result = s.funding_coverage([[row], [deepcopy(row), funding(2 * HOUR + 9)]], HOUR, 3 * HOUR)
        self.assertEqual(result["identical_duplicates"], 1)
        self.assertEqual(result["rows"][0]["time"], HOUR + 17)
        self.assertEqual(result["complete_requested_hour_buckets"], [HOUR, 2 * HOUR])
        self.assertEqual(result["missing_or_ambiguous_full_hour_buckets"], [])

    def test_conflicting_funding_and_multiple_events_in_same_hour_are_explicit(self):
        rows = [funding(HOUR), funding(HOUR, "0.1"), funding(2 * HOUR), funding(2 * HOUR + 1)]
        result = s.funding_coverage([rows], HOUR, 4 * HOUR - 1)
        self.assertEqual(result["rows"], [])
        self.assertEqual(result["ambiguous_hour_buckets"], [HOUR, 2 * HOUR])
        self.assertEqual(result["missing_or_ambiguous_full_hour_buckets"], [HOUR, 2 * HOUR, 3 * HOUR])

    def test_partial_request_does_not_claim_complete_first_or_latest_hour(self):
        result = s.funding_coverage([[funding(HOUR + 200), funding(2 * HOUR), funding(3 * HOUR)]],
                                   HOUR + 100, 3 * HOUR + 100)
        self.assertEqual(result["complete_requested_hour_buckets"], [2 * HOUR])
        self.assertEqual(result["observed_hour_buckets"], [HOUR, 2 * HOUR, 3 * HOUR])

    def test_invalid_funding_rows_remain_visible(self):
        rows = [funding(HOUR), funding(0), {"time": HOUR + 1}, funding(2 * HOUR, 0.1)]
        result = s.funding_coverage([rows], HOUR, 3 * HOUR)
        self.assertEqual(len(result["rows"]), 1)
        self.assertEqual(len(result["rejected_rows"]), 3)

    def test_completed_and_partial_candles_are_separate(self):
        result = s.parse_candles([candle(HOUR), candle(2 * HOUR)], HOUR, 2 * HOUR + 100,
                                 (2 * HOUR + 200) * s.MILLISECOND_NS)
        self.assertEqual([r["t"] for r in result["completed_rows"]], [HOUR])
        self.assertEqual([r["t"] for r in result["partial_rows"]], [2 * HOUR])

    def test_cross_hour_receipt_cannot_complete_pre_boundary_request(self):
        result = s.parse_candles([candle(HOUR)], HOUR, 2 * HOUR - 100,
                                 (2 * HOUR + 100) * s.MILLISECOND_NS)
        self.assertEqual(result["completed_rows"], [])
        self.assertEqual(result["partial_rows"], [candle(HOUR)])
        self.assertEqual(result["completion_cutoff_ms"], HOUR)

    def test_conflicted_rejected_missing_and_zero_activity_candles_visible(self):
        original, revised, invalid, empty = candle(HOUR), candle(HOUR), candle(2 * HOUR), candle(3 * HOUR)
        revised["c"] = "100"
        invalid["h"] = "90"
        empty.update(v="0", n=0)
        result = s.parse_candles([original, revised, invalid, empty], HOUR, 4 * HOUR,
                                 4 * HOUR * s.MILLISECOND_NS)
        self.assertEqual(result["conflicting_hours"], [HOUR])
        self.assertEqual(len(result["rejected_rows"]), 1)
        self.assertEqual(result["missing_completed_hours"], [HOUR, 2 * HOUR])
        self.assertEqual(result["zero_activity_hours"], [3 * HOUR])

    def test_valid_candle_revisions_support_exact_conservative_union(self):
        original = candle(HOUR)
        revised = dict(original, l="97.12345", h="103.54321")
        invalid = dict(original, l="105")
        result = s.parse_candles([original, revised, invalid], HOUR, 2 * HOUR,
                                 2 * HOUR * s.MILLISECOND_NS)
        self.assertEqual(result["completed_rows"], [])
        self.assertEqual(result["conflicting_rows"][HOUR], [original, revised])
        self.assertEqual(len(result["rejected_rows"]), 1)
        candidates = result["conflicting_rows"][HOUR]
        low = min(s.exact(row["l"], "low") for row in candidates)
        high = max(s.exact(row["h"], "high") for row in candidates)
        self.assertEqual((low, high), (Fraction("97.12345"), Fraction("103.54321")))
        self.assertTrue(all(row["t"] + HOUR <= result["completion_cutoff_ms"] for row in candidates))


if __name__ == "__main__":
    unittest.main()
