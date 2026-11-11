from copy import deepcopy
import json
import unittest

from research.kraken_perpetual_paper import source


NOW = "2026-11-11T20:30:00.123456789Z"
NOW_NS = 1794429000123456789


def book():
    return {"result": "success", "serverTime": NOW,
            "orderBook": {"bids": [["99", "0.123456789123456789"], ["98", "2"]],
                          "asks": [["101", "1"], ["102", "3"]]}}


def ticker():
    return {"result": "success", "serverTime": NOW,
            "ticker": {"symbol": "PF_XBTUSD", "tag": "perpetual", "markPrice": "100.01",
                       "indexPrice": "100", "suspended": False, "postOnly": False,
                       "fundingRate": "-0.123456789123456789", "relativeFundingRate": "-0.00123456789123456789",
                       "fundingRatePrediction": "0.9", "relativeFundingRatePrediction": "0.009"}}


def funding():
    return {"result": "success", "serverTime": NOW, "rates": [
        {"timestamp": "2026-11-11T18:00:00Z", "fundingRate": "-0.123456789123456789",
         "relativeFundingRate": "-0.000001"},
        {"timestamp": "2026-11-11T20:00:00Z", "fundingRate": "0", "relativeFundingRate": "0"}]}


def encode(value):
    return json.dumps(value).encode()


def receipt():
    return {"before": {"wall_ns": NOW_NS - source.SECOND // 2, "monotonic_ns": 1_000_000_000},
            "after": {"wall_ns": NOW_NS + source.SECOND // 2, "monotonic_ns": 2_000_000_000},
            "status": 200, "complete": True, "failure": None}


class SourceTests(unittest.TestCase):
    def test_timestamp_preserves_all_nine_digits(self):
        self.assertEqual(source.timestamp_ns(NOW), NOW_NS)
        self.assertEqual(source.timestamp_ns("2026-11-11T20:30:00Z"), NOW_NS - 123456789)
        for value in ("2026-11-11T20:30:00.1234567890Z", "2026-11-11T20:30:00+00:00", True):
            with self.subTest(value=value), self.assertRaises(ValueError):
                source.timestamp_ns(value)

    def test_book_normalizes_side_order_and_preserves_exact_full_depth(self):
        payload = book()
        payload["orderBook"]["bids"].reverse()
        payload["orderBook"]["asks"].reverse()
        payload["orderBook"]["asks"] += [[str(price), "0.01"] for price in range(103, 150)]
        parsed = source.parse_book(encode(payload))
        self.assertEqual(parsed["bids"][0], ["99", "0.123456789123456789"])
        self.assertEqual(parsed["asks"][0], ["101", "1"])
        self.assertEqual(len(parsed["asks"]), 49)
        self.assertTrue(parsed["all_returned_levels_retained"])

    def test_duplicate_equivalent_price_is_rejected(self):
        payload = book()
        payload["orderBook"]["bids"].append(["99.0", "1"])
        with self.assertRaisesRegex(ValueError, "duplicate_book_price"):
            source.parse_book(encode(payload))

    def test_book_rejects_nonfinite_boolean_zero_negative_and_wrong_shapes(self):
        for value in ("NaN", "Infinity", True, "0", "-1", "1e1000"):
            for column in (0, 1):
                payload = book()
                payload["orderBook"]["bids"][0][column] = value
                with self.subTest(value=value, column=column), self.assertRaises(ValueError):
                    source.parse_book(encode(payload))
        for invalid in ([], [["1"]], [["1", "2", "3"]]):
            payload = book()
            payload["orderBook"]["bids"] = invalid
            with self.assertRaises(ValueError):
                source.parse_book(encode(payload))

    def test_raw_json_nan_and_duplicate_keys_are_rejected(self):
        for raw in (b'{"result":"success","result":"success"}',
                    b'{"result":"success","serverTime":NaN}'):
            with self.assertRaises(ValueError):
                source.parse_book(raw)

    def test_numeric_json_fraction_stays_exact(self):
        raw = encode(book()).replace(b'"0.123456789123456789"', b'0.123456789123456789')
        self.assertEqual(source.parse_book(raw)["bids"][0][1], "0.123456789123456789")

    def test_crossed_or_locked_book_rejected(self):
        for price in ("101", "102"):
            payload = book()
            payload["orderBook"]["bids"][0][0] = price
            with self.assertRaisesRegex(ValueError, "crossed_or_locked"):
                source.parse_book(encode(payload))

    def test_current_funding_and_prediction_remain_separate(self):
        parsed = source.parse_ticker(encode(ticker()))
        self.assertEqual(parsed["current_funding"]["absolute_rate_usd_per_btc_hour"], "-0.123456789123456789")
        self.assertEqual(parsed["funding_prediction"]["absolute_rate_usd_per_btc_hour"], "0.9")
        self.assertNotIn("candidate_period_start_ns", parsed["funding_prediction"])

    def test_prediction_cannot_substitute_for_missing_current_rate(self):
        payload = ticker()
        del payload["ticker"]["fundingRate"]
        with self.assertRaises(ValueError):
            source.parse_ticker(encode(payload))

    def test_ticker_relative_and_prediction_fields_are_independently_optional(self):
        optional = ("relativeFundingRate", "fundingRatePrediction", "relativeFundingRatePrediction")
        for mask in range(8):
            payload = ticker()
            for index, field in enumerate(optional):
                if mask & (1 << index):
                    del payload["ticker"][field]
            parsed = source.parse_ticker(encode(payload))
            self.assertEqual(parsed["current_funding"]["absolute_rate_usd_per_btc_hour"], "-0.123456789123456789")
            self.assertEqual(parsed["current_funding"]["relative_rate_per_hour"] is None, bool(mask & 1))
            if mask & 6 == 6:
                self.assertIsNone(parsed["funding_prediction"])
            else:
                self.assertEqual(parsed["funding_prediction"]["absolute_rate_usd_per_btc_hour"] is None, bool(mask & 2))
                self.assertEqual(parsed["funding_prediction"]["relative_rate_per_hour"] is None, bool(mask & 4))

    def test_extreme_numeric_json_becomes_value_error(self):
        raw = encode(book()).replace(b'"0.123456789123456789"', b'1e999999999999999999999999999')
        with self.assertRaises(ValueError):
            source.parse_book(raw)

    def test_funding_preserves_signed_absolute_units_and_gap(self):
        parsed = source.parse_funding(encode(funding()))
        self.assertEqual(parsed["rows"][0]["absolute_rate_usd_per_btc_hour"], "-0.123456789123456789")
        self.assertEqual(parsed["missing_periods"], [{"start_ns": source.timestamp_ns("2026-11-11T19:00:00Z"),
                                                    "end_exclusive_ns": source.timestamp_ns("2026-11-11T20:00:00Z"), "hours": 1}])
        self.assertEqual(parsed["timestamp_semantics"], "start_of_effective_hour")

    def test_funding_rejects_off_hour_duplicate_reordered_and_future_periods(self):
        payload = funding()
        variants = []
        for stamp in ("2026-11-11T18:00:00.000000001Z", "2026-11-11T18:00:01Z", "2026-11-11T21:00:00Z"):
            case = deepcopy(payload)
            case["rates"][0]["timestamp"] = stamp
            variants.append(case)
        variants += [{**payload, "rates": payload["rates"] * 2},
                     {**payload, "rates": list(reversed(payload["rates"]))}]
        for case in variants:
            with self.assertRaises(ValueError):
                source.parse_funding(encode(case))

    def test_receipt_qualifies_current_hour_with_exact_clock(self):
        result = source.qualify_receipt(source.parse_ticker(encode(ticker())), receipt())
        self.assertTrue(result["server_clock_qualified"])
        self.assertFalse(result["cross_hour_ambiguous"])
        self.assertEqual(result["current_funding_period_start_ns"], source.timestamp_ns("2026-11-11T20:00:00Z"))

    def test_stale_future_and_discontinuous_clocks_fail_qualification(self):
        for offset, reason in ((-60 * source.SECOND, "stale_server_clock"),
                               (60 * source.SECOND, "future_server_clock")):
            parsed = source.parse_ticker(encode(ticker()))
            parsed["server_time_ns"] += offset
            result = source.qualify_receipt(parsed, receipt())
            self.assertFalse(result["server_clock_qualified"])
            self.assertIn(reason, result["reasons"])
            self.assertIsNone(result["current_funding_period_start_ns"])
        received = receipt()
        received["after"]["monotonic_ns"] += 5 * source.SECOND
        self.assertIn("local_clock_discontinuity", source.qualify_receipt(source.parse_ticker(encode(ticker())), received)["reasons"])

    def test_cross_hour_receipt_preserves_ambiguity(self):
        boundary = source.timestamp_ns("2026-11-11T20:00:00Z")
        parsed = source.parse_ticker(encode(ticker()))
        parsed["server_time_ns"] = boundary
        received = receipt()
        received["before"]["wall_ns"] = boundary - source.SECOND // 2
        received["after"]["wall_ns"] = boundary + source.SECOND // 2
        result = source.qualify_receipt(parsed, received)
        self.assertTrue(result["server_clock_qualified"])
        self.assertTrue(result["cross_hour_ambiguous"])
        self.assertIsNone(result["current_funding_period_start_ns"])


if __name__ == "__main__":
    unittest.main()
