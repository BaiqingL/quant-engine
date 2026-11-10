import copy
from decimal import Decimal
import hashlib
import json
from pathlib import Path
import unittest
from unittest.mock import patch

from research.kraken_paper import native_daily as n


START = 22_000 * n.DAY


def response(day=START, prices=None):
    prices = prices or {}
    rows = []
    for source_day in range(day - 200 * n.DAY, day + n.DAY, n.DAY):
        price = prices.get(source_day, "100")
        rows.append([source_day // 1000, price, price, price, price, price, "1", 1])
    return {"error": [], "result": {"XXBTZUSD": rows, "last": day // 1000}}


def encode(value):
    return json.dumps(value, separators=(",", ":")).encode()


class NativeDailyTests(unittest.TestCase):
    def setUp(self):
        self.decider = n.NativeDailyDecider(source_mode="synthetic")

    def run_day(self, data=None, day=START, received=None, tick=None):
        return self.decider.decide(encode(data if data is not None else response(day)),
                                  day_start_ms=day,
                                  received_at_ms=day + 5000 if received is None else received,
                                  decision_tick_ms=day + 6000 if tick is None else tick)

    def test_protocol_pin_and_exact_equality(self):
        raw = (Path(n.__file__).parent / "native_daily_protocol.json").read_bytes()
        self.assertEqual(hashlib.sha256(raw).hexdigest(), n.PROTOCOL_SHA256)
        result = self.run_day()
        self.assertEqual(result["status"], "candidate_ready")
        self.assertFalse(result["target_long"])
        self.assertEqual(Decimal(result["sum_closes"]), 20000)
        self.assertFalse(result["decision_committed"])
        self.assertFalse(result["contemporaneous_validation"])

    def test_exact_signal_above_and_below_with_tiny_difference(self):
        for last, target in (("100.000000000000000000000000000000000000000000000000001", True),
                             ("99.999999999999999999999999999999999999999999999999999", False)):
            self.decider = n.NativeDailyDecider(source_mode="synthetic")
            result = self.run_day(response(prices={START - n.DAY: last}))
            self.assertIs(result["target_long"], target)

    def test_final_row_never_changes_signal_or_seeds_history(self):
        data = response()
        data["result"]["XXBTZUSD"][-1][1:7] = ["1e100000"] * 6
        result = self.run_day(data)
        self.assertFalse(result["target_long"])
        self.assertEqual(len(self.decider.snapshot()["observations"]), 200)
        self.assertNotIn(START, [row["day_start_ms"] for row in result["references"]])

    def test_final_old_row_excluded_despite_completed_calendar_time(self):
        data = response()
        data["result"]["XXBTZUSD"].pop()
        result = self.run_day(data)
        self.assertEqual(result["missing_days"], [START - n.DAY])
        self.assertIsNone(result["target_long"])

    def test_extra_old_day_cannot_fill_calendar_gap(self):
        data = response()
        rows = data["result"]["XXBTZUSD"]
        missing = rows.pop(80)[0] * 1000
        rows.insert(0, [(START - 201 * n.DAY) // 1000, *(["100"] * 5), "1", 1])
        result = self.run_day(data)
        self.assertEqual(result["missing_days"], [missing])
        self.assertEqual(result["excluded_counts"],
                         {"final": 1, "nonfinal_current_or_future": 0, "older_nonrequired": 1})
        self.assertIsNone(result["target_long"])

    def test_invalid_first_cannot_be_repaired(self):
        data = response()
        bad = data["result"]["XXBTZUSD"][-2]
        bad[6] = "0"
        first = self.run_day(data)
        saved = copy.deepcopy(first)
        second = self.run_day(day=START + n.DAY)
        self.assertIn(START - n.DAY, second["invalid_days"])
        self.assertIsNone(second["target_long"])
        self.assertEqual(first, saved)

    def test_revision_and_reversion_keep_first_evidence_and_previous_output(self):
        first = self.run_day()
        saved = copy.deepcopy(first)
        revised_day = START - n.DAY
        second = self.run_day(response(START + n.DAY, {revised_day: "101"}), START + n.DAY)
        third = self.run_day(day=START + 2 * n.DAY)
        for result in (second, third):
            self.assertIn(revised_day, result["revised_days"])
            ref = next(r for r in result["references"] if r["day_start_ms"] == revised_day)
            self.assertEqual(ref["raw_row"][4], "100")
            self.assertEqual(ref["source_sha256"], first["body_sha256"])
        self.assertEqual(first, saved)

    def test_numeric_format_duplicates_do_not_refresh_first_receipt(self):
        first = self.run_day()
        data = response(START + n.DAY)
        for row in data["result"]["XXBTZUSD"]:
            row[1:6] = ["1.000e2"] * 5
            row[6] = "1.00"
        result = self.run_day(data, START + n.DAY)
        self.assertEqual(result["status"], "candidate_ready")
        overlap = result["references"][0]
        self.assertEqual(overlap["source_sha256"], first["body_sha256"])
        self.assertEqual(overlap["first_received_at_ms"], START + 5000)

    def test_late_mature_evidence_can_serve_future_but_not_failed_day(self):
        result = self.run_day(received=START + 60000, tick=START + 60001)
        self.assertIsNone(result["target_long"])
        self.assertEqual(len(self.decider.snapshot()["observations"]), 200)
        self.assertEqual(self.run_day(day=START + n.DAY)["status"], "candidate_ready")

    def test_early_future_ended_row_never_seeds_future_ready_candidate(self):
        first = self.run_day(received=START - 2, tick=START - 1)
        self.assertIn(START - n.DAY, first["invalid_days"])
        second = self.run_day(day=START + n.DAY)
        self.assertIsNone(second["target_long"])
        self.assertIn(START - n.DAY, second["invalid_days"])

    def test_equal_or_reversed_local_clocks_consume_attempt_without_history(self):
        for received, tick in ((START + 5, START + 5), (START + 10, START + 5)):
            self.decider = n.NativeDailyDecider(source_mode="synthetic")
            result = self.run_day(received=received, tick=tick)
            self.assertIsNone(result["target_long"])
            self.assertEqual(self.decider.snapshot()["observations"], [])
            before = self.decider.snapshot()
            with self.assertRaises(n.NativeDailyError):
                self.run_day()
            self.assertEqual(self.decider.snapshot(), before)

    def test_backwards_receipt_after_bad_clock_call_is_structural(self):
        self.run_day(received=START + 10, tick=START + 5)
        before = self.decider.snapshot()
        with self.assertRaises(n.NativeDailyError):
            self.run_day(day=START + n.DAY, received=START + 8, tick=START + 11)
        self.assertEqual(self.decider.snapshot(), before)

    def test_malformed_envelope_and_row_identity_leave_no_close_history(self):
        variants = []
        wrong = response(); wrong["result"]["BTCUSDT"] = wrong["result"].pop("XXBTZUSD")
        variants.append(wrong)
        duplicate = response(); duplicate["result"]["XXBTZUSD"][1][0] = duplicate["result"]["XXBTZUSD"][0][0]
        variants.append(duplicate)
        cursor = response(); cursor["result"]["last"] = True
        variants.append(cursor)
        for data in variants:
            self.decider = n.NativeDailyDecider(source_mode="synthetic")
            result = self.run_day(data)
            self.assertIn("invalid_response", result["reasons"])
            self.assertEqual(self.decider.snapshot()["observations"], [])
            self.assertEqual(self.decider.snapshot()["attempted_days"], [START])

    def test_invalid_numeric_literal_lexeme_is_retained_without_float_rounding(self):
        body = encode(response()).replace(b'"100"', b'100.00000000000000000001', 1)
        result = self.decider.decide(body, day_start_ms=START, received_at_ms=START + 1,
                                     decision_tick_ms=START + 2)
        self.assertIsNone(result["target_long"])
        self.assertEqual(result["references"][0]["raw_row"][1],
                         {"json_number_lexeme": "100.00000000000000000001"})
        json.dumps(result, allow_nan=False)

    def test_state_bounds_and_input_bounds_are_atomic(self):
        before = self.decider.snapshot()
        with patch.object(n, "MAX_IDENTITIES", 199):
            with self.assertRaises(n.NativeDailyError):
                self.run_day()
        self.assertEqual(self.decider.snapshot(), before)
        with patch.object(n, "MAX_ATTEMPTS", 0):
            with self.assertRaises(n.NativeDailyError):
                self.run_day()
        with self.assertRaises(n.NativeDailyError):
            self.decider.decide(b"x" * (n.MAX_BYTES + 1), day_start_ms=START,
                                received_at_ms=START + 1, decision_tick_ms=START + 2)
        self.assertEqual(self.decider.snapshot(), before)

    def test_returned_evidence_and_snapshots_cannot_mutate_state(self):
        result = self.run_day()
        original = self.decider.snapshot()
        result["references"][0]["raw_row"][4] = "999"
        state = self.decider.snapshot()
        state["observations"][0]["raw_row"][4] = "777"
        self.assertEqual(self.decider.snapshot(), original)


if __name__ == "__main__":
    unittest.main()
