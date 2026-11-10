"""Fabricated inputs and independent Fraction accounting expectations only."""
from copy import deepcopy
from decimal import Decimal, localcontext
from fractions import Fraction
import unittest

from research.kraken_paper.ledger import (
    DAY, HOUR, MINUTE, SECOND, LedgerError, build_report,
)

S = 1_893_456_000 * SECOND  # 2030-01-01 UTC, entirely fabricated observations.
T = S + 89 * DAY + 23 * HOUR
END = T + MINUTE


def facts(targets=None):
    targets = targets or {}
    events = []
    for day in range(90):
        d = S + day * DAY
        events.append(dict(kind="decision", evidence_id=f"d{day}", recorded_at_ns=d + 10 * SECOND,
                           day_start_ns=d, target_long=targets.get(day, False), valid=True))
        events.append(dict(kind="reference", evidence_id=f"r{day}", recorded_at_ns=d + HOUR + 2 * SECOND,
                           window_start_ns=d + HOUR, observed_at_ns=d + HOUR + SECOND,
                           price="100", valid=True, coverage_valid=True))
        if day:
            events.append(dict(kind="daily_mark", evidence_id=f"m{day}", recorded_at_ns=d + 5 * SECOND,
                               period_end_ns=d, observed_at_ns=d + SECOND, close="100", valid=True))
    events.append(dict(kind="reference", evidence_id="terminal", recorded_at_ns=T + 2 * SECOND,
                       window_start_ns=T, observed_at_ns=T + SECOND, price="120", valid=True, coverage_valid=True))
    return sorted(events, key=lambda e: e["recorded_at_ns"])


def event(events, identity):
    return next(e for e in events if e["evidence_id"] == identity)


def ordered(events):
    return sorted(events, key=lambda e: e["recorded_at_ns"])


def report(events, as_of=END):
    return build_report(ordered(events), study_start_ns=S, as_of_ns=as_of)


def exact_roundtrip(buy, sell, bps):
    fee, slip = Fraction(80, 10000), Fraction(bps, 10000)
    quantity = Fraction(10000) / (Fraction(buy) * (1 + slip) * (1 + fee))
    buy_fee = quantity * Fraction(buy) * (1 + slip) * fee
    gross = quantity * Fraction(sell) * (1 - slip)
    sell_fee = gross * fee
    return quantity, gross - sell_fee, buy_fee + sell_fee


class LedgerTests(unittest.TestCase):
    def assertFraction(self, actual, expected):
        self.assertIsNotNone(actual)
        with localcontext() as context:
            context.prec = 100
            wanted = Decimal(expected.numerator) / Decimal(expected.denominator)
            self.assertLess(abs(Decimal(actual) - wanted), Decimal("1e-65"))

    def test_six_funded_models_and_fraction_fees(self):
        result = report(facts({i: True for i in range(90)}))
        self.assertEqual(len(result["models"]), 6)
        self.assertTrue(result["coverage"]["complete"])
        self.assertFalse(result["contemporaneous_validation"])
        for scenario, bps in (("base", 5), ("stress", 25)):
            quantity, cash, fees = exact_roundtrip(100, 120, bps)
            for policy in ("sma200", "buy_hold"):
                model = result["models"][f"{policy}/{scenario}"]
                self.assertFraction(model["terminal_net_cash"], cash)
                self.assertFraction(model["net_pnl"], cash - 10000)
                self.assertFraction(model["fees_paid"], fees)
                self.assertFraction(model["fills"][0]["quantity"], quantity)
                self.assertEqual((model["entries"], model["exits"], model["terminal_exits"]), (1, 1, 1))
                self.assertEqual(model["last_known_units"], "0")
            cash_model = result["models"][f"cash/{scenario}"]
            self.assertEqual(cash_model["terminal_net_cash"], "10000")
            self.assertEqual(cash_model["fees_paid"], "0")

    def test_natural_exit_retains_units_without_daily_rebalance(self):
        events = facts({0: True, 1: True})
        event(events, "r1")["price"] = "1000"
        event(events, "r2")["price"] = "150"
        model = report(events)["models"]["sma200/base"]
        quantity, cash, fees = exact_roundtrip(100, 150, 5)
        self.assertFraction(model["terminal_net_cash"], cash)
        self.assertFraction(model["fees_paid"], fees)
        self.assertEqual(len(model["fills"]), 2)
        self.assertEqual(model["fills"][0]["quantity"], model["fills"][1]["quantity"])
        self.assertEqual(model["terminal_exits"], 0)

    def test_multiple_roundtrips_compound_funded_cash(self):
        events = facts({0: True, 2: True})
        event(events, "r1")["price"] = "110"
        event(events, "r2")["price"] = "80"
        event(events, "r3")["price"] = "90"
        model = report(events)["models"]["sma200/stress"]
        first_cash = exact_roundtrip(100, 110, 25)[1]
        multiplier = exact_roundtrip(80, 90, 25)[1] / 10000
        self.assertFraction(model["terminal_net_cash"], first_cash * multiplier)
        self.assertEqual((model["entries"], model["exits"]), (2, 2))

    def test_missing_decision_unknown_even_when_last_known_cash(self):
        events = [e for e in facts() if e["evidence_id"] != "d1"]
        result = report(events)
        model = result["models"]["sma200/base"]
        self.assertEqual(model["unresolved_since_ns"], S + DAY + HOUR)
        self.assertEqual(model["last_known_cash"], "10000")
        self.assertIsNone(model["terminal_net_cash"])
        self.assertIsNone(model["valuation"]["samples"][2]["equity"])
        self.assertTrue(result["models"]["buy_hold/base"]["financial_state_known"])
        self.assertEqual(result["models"]["cash/base"]["net_pnl"], "0")

    def test_missing_unused_reference_preserves_flat_cash(self):
        events = [e for e in facts() if e["kind"] != "reference"]
        result = report(events)
        self.assertFalse(result["coverage"]["complete"])
        self.assertEqual(result["models"]["sma200/base"]["terminal_net_cash"], "10000")
        self.assertEqual(result["models"]["cash/base"]["terminal_net_cash"], "10000")
        self.assertIsNone(result["models"]["buy_hold/base"]["terminal_net_cash"])

    def test_missing_retained_long_reference_is_coverage_only(self):
        events = [e for e in facts({i: True for i in range(90)}) if e["evidence_id"] != "r1"]
        result = report(events)
        self.assertFalse(result["coverage"]["complete"])
        self.assertFraction(result["models"]["sma200/base"]["terminal_net_cash"], exact_roundtrip(100, 120, 5)[1])

    def test_missing_terminal_preserves_open_units_and_null_result(self):
        events = [e for e in facts({i: True for i in range(90)}) if e["evidence_id"] != "terminal"]
        result = report(events)
        model = result["models"]["sma200/base"]
        self.assertIsNone(model["terminal_net_cash"])
        self.assertEqual(model["unresolved_since_ns"], T)
        self.assertGreater(Decimal(model["last_known_units"]), 0)
        self.assertEqual(model["last_known_cash"], "0")
        self.assertEqual(result["models"]["cash/base"]["terminal_net_cash"], "10000")

    def test_late_mark_values_inventory_at_source_close(self):
        events = facts({0: True, 1: True})
        mark = event(events, "m1")
        mark.update(close="110", observed_at_ns=S + 3 * DAY, recorded_at_ns=S + 3 * DAY + SECOND)
        event(events, "r2")["price"] = "150"
        slot = report(events)["models"]["sma200/base"]["valuation"]["samples"][1]
        self.assertTrue(slot["late"])
        self.assertFalse(slot["price_available_by_deadline"])
        self.assertFraction(slot["equity"], exact_roundtrip(100, 150, 5)[0] * 110)

    def test_revised_mark_retains_first_evidence_but_effective_held_null(self):
        events = facts({0: True})
        revision = deepcopy(event(events, "m1"))
        revision.update(evidence_id="m1-revision", recorded_at_ns=S + 2 * DAY, observed_at_ns=S + 2 * DAY, close="101")
        events.append(revision)
        result = report(events)
        slot = result["models"]["sma200/base"]["valuation"]["samples"][1]
        self.assertTrue(slot["revised"])
        self.assertIsNone(slot["equity"])
        self.assertEqual(slot["first_evidence_id"], "m1")
        self.assertFraction(slot["first_observed_equity"], exact_roundtrip(100, 100, 5)[0] * 100)
        self.assertEqual(result["models"]["cash/base"]["valuation"]["samples"][1]["equity"], "10000")
        self.assertIsNotNone(result["models"]["sma200/base"]["total_return"])

    def test_invalid_first_mark_cannot_repair_and_duplicate_keeps_clock(self):
        events = facts({0: True})
        mark = event(events, "m1")
        correction = deepcopy(mark)
        correction.update(evidence_id="m1-later", recorded_at_ns=S + DAY + 20 * SECOND, close="100.00")
        events.append(correction)
        slot = report(events)["models"]["sma200/base"]["valuation"]["samples"][1]
        self.assertFalse(slot["revised"])
        self.assertEqual(slot["first_recorded_at_ns"], S + DAY + 5 * SECOND)
        mark.update(valid=False, close=None)
        slot = report(events)["models"]["sma200/base"]["valuation"]["samples"][1]
        self.assertIsNone(slot["equity"])
        self.assertIsNone(slot["first_observed_equity"])

    def test_missing_held_mark_no_forwardfill_or_adjacent_gap_bridge(self):
        events = [e for e in facts({i: True for i in range(90)}) if e["evidence_id"] != "m1"]
        valuation = report(events)["models"]["sma200/base"]["valuation"]
        self.assertIsNone(valuation["samples"][1]["equity"])
        self.assertIsNone(valuation["samples"][1]["return_from_previous_sample"])
        self.assertIsNone(valuation["samples"][2]["return_from_previous_sample"])
        self.assertEqual(valuation["unknown_samples"], 1)
        self.assertFalse(valuation["all_matured_samples_known"])

    def test_later_source_fault_preserves_prior_valid_fill(self):
        events = facts({0: True})
        event(events, "r0")["coverage_valid"] = False
        result = report(events)
        self.assertFalse(result["coverage"]["complete"])
        self.assertTrue(result["models"]["sma200/base"]["financial_state_known"])
        self.assertEqual(result["models"]["sma200/base"]["entries"], 1)

    def test_exact_ack_deadline_invalid_and_no_replacement(self):
        events = facts({0: True})
        event(events, "r0")["recorded_at_ns"] = S + HOUR + MINUTE
        model = report(events)["models"]["sma200/base"]
        self.assertEqual(model["unresolved_reason"], "invalid_execution_reference")
        self.assertEqual(model["fills"], [])
        duplicate = deepcopy(event(events, "r0"))
        duplicate.update(evidence_id="preferred-later", recorded_at_ns=S + HOUR + MINUTE + SECOND)
        with self.assertRaises(LedgerError):
            report(events + [duplicate])

    def test_late_decision_cannot_repair_schedule(self):
        events = facts({0: True})
        event(events, "d0")["recorded_at_ns"] = S + MINUTE
        model = report(events)["models"]["sma200/base"]
        self.assertEqual(model["unresolved_reason"], "invalid_decision")
        self.assertEqual(model["unresolved_since_ns"], S + HOUR)

    def test_pending_slots_do_not_count_as_missing(self):
        events = [e for e in facts() if e["recorded_at_ns"] <= S + DAY]
        result = report(events, S + DAY)
        self.assertEqual(result["coverage"]["decision_counts"]["missing"], 0)
        self.assertEqual(result["coverage"]["reference_counts"]["pending"], 90)
        sample = result["models"]["sma200/base"]["valuation"]["samples"][1]
        self.assertEqual(sample["price_status"], "awaiting_receipt")
        self.assertIsNone(sample["price_available_by_deadline"])
        self.assertEqual(result["models"]["sma200/base"]["valuation"]["pending_samples"], 89)

    def test_earliest_unresolved_and_before_failure_marks_remain_known(self):
        events = [e for e in facts({0: True}) if e["evidence_id"] not in ("r0", "d1")]
        model = report(events)["models"]["sma200/base"]
        self.assertEqual(model["unresolved_since_ns"], S + HOUR)
        self.assertEqual(model["unresolved_reason"], "missing_execution_reference")
        self.assertEqual(model["valuation"]["samples"][0]["equity"], "10000")

    def test_sampled_drawdown_matches_fraction_known_low(self):
        events = facts({0: True})
        event(events, "m1")["close"] = "80"
        model = report(events)["models"]["sma200/base"]
        quantity = exact_roundtrip(100, 100, 5)[0]
        expected = 1 - quantity * 80 / 10000
        self.assertFraction(model["valuation"]["sampled_drawdown"], expected)
        self.assertTrue(model["valuation"]["all_matured_samples_known"])

    def test_weekly_unknown_endpoint_does_not_bridge_and_year_split_is_exact(self):
        events = [e for e in facts({i: True for i in range(90)}) if e["evidence_id"] != "m7"]
        valuation = report(events)["models"]["sma200/base"]["valuation"]
        self.assertIsNone(valuation["weekly_returns"][0]["return"])
        self.assertIsNone(valuation["weekly_returns"][1]["return"])
        self.assertIsNotNone(valuation["weekly_returns"][2]["return"])
        # Move the fabricated whole study to 2029-12-01, crossing Jan1 exactly.
        shift = -31 * DAY
        for item in events:
            for key in ("recorded_at_ns", "day_start_ns", "window_start_ns", "observed_at_ns", "period_end_ns"):
                if key in item:
                    item[key] += shift
        model = build_report(ordered(events), study_start_ns=S + shift, as_of_ns=END + shift)["models"]["sma200/base"]
        intervals = model["valuation"]["calendar_year_returns"]
        self.assertEqual([(x["start_ns"], x["end_ns"]) for x in intervals], [(S + shift, S), (S, T + shift)])
        self.assertTrue(all(x["return"] is not None for x in intervals))

    def test_structural_rejection_and_detached_results(self):
        events = facts()
        original = deepcopy(events)
        result = report(events)
        self.assertEqual(events, original)
        result["models"]["cash/base"]["fills"].append({"invented": True})
        self.assertEqual(report(events)["models"]["cash/base"]["fills"], [])
        with self.assertRaises(LedgerError):
            build_report(list(reversed(events)), study_start_ns=S, as_of_ns=END)
        bad = deepcopy(events)
        bad[0]["evidence_id"] = bad[1]["evidence_id"]
        with self.assertRaises(LedgerError):
            report(bad)
        bad = deepcopy(events)
        event(bad, "r0")["price"] = "NaN"
        with self.assertRaises(LedgerError):
            report(bad)

    def test_terminal_partial_day_not_replaced_by_later_close(self):
        events = facts({i: True for i in range(90)})
        boundary = S + 90 * DAY
        events.append(dict(kind="daily_mark", evidence_id="postterminal", recorded_at_ns=boundary + SECOND,
                           period_end_ns=boundary, observed_at_ns=boundary, close="999999", valid=True))
        model = report(events, boundary + SECOND)["models"]["sma200/base"]
        self.assertFraction(model["terminal_net_cash"], exact_roundtrip(100, 120, 5)[1])
        self.assertEqual(len(model["valuation"]["samples"]), 91)
        self.assertEqual(model["valuation"]["samples"][-1]["boundary_ns"], T)


if __name__ == "__main__":
    unittest.main()
