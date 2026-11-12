from fractions import Fraction as F
import unittest

from research.hyperliquid_carry.ledger import (
    HOUR_NS, FundingEvent, Ledger, Trade, funding_summary,
)
from research.hyperliquid_carry.risk import risk_summary


HOUR = HOUR_NS
ENTRY = HOUR + 100


def candle(hour=HOUR, high="110", low="90"):
    return {"t": hour // 1_000_000, "s": "BTC", "i": "1h", "l": low, "h": high}


def payment(stamp=HOUR + 10, rate="0", lower="100", upper="100", available=None, error="0"):
    return FundingEvent(stamp, F(rate), None if lower is None else F(lower),
                        None if upper is None else F(upper),
                        stamp if available is None else available, F(error))


def trade(operation, side, stamp, quantity="1", price="100", mark="100"):
    return Trade(operation, "perpetual", side, stamp, F(quantity), F(price),
                 F(price), F(0), None if mark is None else F(mark))


def portfolio(extra_trades=(), payments=None, entry=ENTRY):
    spot = Trade("spot", "spot", "buy", entry - 1, F(2), F(100), F(100), F(0))
    opening = trade("open", "sell", entry)
    return Ledger(trades=(spot, opening) + extra_trades,
                  funding_events=(payment(),) if payments is None else payments)


class RiskTests(unittest.TestCase):
    def test_exact_completed_hour_headroom(self):
        result = risk_summary(portfolio(), [candle()], 2 * HOUR - 1, 2 * HOUR)
        self.assertTrue(result["conditional_survival_supported"])
        self.assertEqual(result["minimum_equity_lower"], F(4990))
        self.assertEqual(result["minimum_maintenance_headroom_lower"], F(39909, 8))
        self.assertEqual(result["held_hour_count"], 1)

    def test_funding_at_cover_timestamp_precedes_cover(self):
        stamp = 2 * HOUR + 20
        ledger = portfolio((trade("close", "buy", stamp),),
                           (payment(), payment(stamp, "-0.01")))
        result = risk_summary(ledger, [candle(high="100"), candle(2 * HOUR, "100")],
                              stamp + 100, 3 * HOUR)
        checks = [row for row in result["completed_hour_checks"] if row["timestamp_ns"] == stamp]
        before = next(row for row in checks if row["phase"] == "before_funding")
        after = next(row for row in checks if row["phase"] == "after_funding_before_fills")
        self.assertEqual(before["funding_cash_lower"], F(0))
        self.assertEqual(after["funding_cash_lower"], F(-1))
        self.assertEqual(after["short_quantity"], F(1))
        self.assertEqual(after["maintenance_headroom_lower"], F(19991, 4))
        self.assertFalse(any(row["phase"] == "after_fill" for row in checks))
        self.assertEqual(result["current_short_quantity"], 0)

    def test_opening_at_funding_timestamp_receives_no_payment(self):
        ledger = portfolio(payments=(payment(ENTRY, "-0.5"),))
        result = risk_summary(ledger, [candle()], 2 * HOUR - 1, 2 * HOUR)
        self.assertTrue(result["conditional_survival_supported"])
        self.assertTrue(all(row["funding_cash_lower"] == 0
                            for row in result["completed_hour_checks"]))

    def test_same_timestamp_trade_prefixes_keep_original_funding_quantity(self):
        stamp = 2 * HOUR + 20
        ledger = portfolio((trade("partial", "buy", stamp, "0.5"),
                            trade("add", "sell", stamp, "0.25")),
                           (payment(), payment(stamp, "-0.01")))
        result = risk_summary(ledger, [candle(), candle(2 * HOUR)],
                              stamp + 100, 3 * HOUR)
        after = [row for row in result["completed_hour_checks"]
                 if row["timestamp_ns"] == stamp and row["phase"] == "after_fill"]
        self.assertEqual([row["short_quantity"] for row in after], [F("0.5"), F("0.75")])
        self.assertEqual([row["funding_cash_lower"] for row in after], [F(-1), F(-1)])

    def test_prior_crossing_survives_recovery_and_position_close(self):
        close = 3 * HOUR + 20
        ledger = portfolio((trade("close", "buy", close),),
                           tuple(payment(hour + 10) for hour in (HOUR, 2 * HOUR, 3 * HOUR)))
        result = risk_summary(ledger, [candle(high="6000"), candle(2 * HOUR), candle(3 * HOUR)],
                              close + 100, 4 * HOUR, mark=F(100))
        self.assertFalse(result["conditional_survival_supported"])
        self.assertEqual(result["current_short_quantity"], 0)
        self.assertEqual(result["minimum_maintenance_headroom_lower"], F(-975))
        self.assertTrue(any(row.get("hour_ns") == HOUR for row in result["lower_bound_crossings"]))
        self.assertNotIn("liquidated", result)

    def test_pre_fill_mark_crossing_retained_after_cover(self):
        close = HOUR + 200
        ledger = portfolio((trade("close", "buy", close, mark="6000"),))
        result = risk_summary(ledger, [candle()], 2 * HOUR - 1, 2 * HOUR, mark=F(100))
        sample = next(row for row in result["lower_bound_crossings"]
                      if row["origin"] == "trade_mark_sample")
        self.assertEqual(sample["phase"], "before_fill")
        self.assertEqual(sample["short_quantity"], F(1))
        self.assertFalse(result["conditional_survival_supported"])

    def test_retained_hourly_mark_crossing_survives_later_recovery(self):
        ledger = portfolio(payments=(payment(), payment(2 * HOUR + 10)))
        samples = ((HOUR + 200, F(6000), HOUR + 201),
                   (2 * HOUR + 200, F(100), 2 * HOUR + 201))
        result = risk_summary(ledger, [candle(), candle(2 * HOUR)],
                              3 * HOUR - 1, 3 * HOUR, mark=F(100),
                              mark_observations=samples)
        crossing = next(row for row in result["lower_bound_crossings"]
                        if row["origin"] == "retained_mark_sample")
        self.assertEqual(crossing["timestamp_ns"], HOUR + 200)
        self.assertEqual(crossing["mark"], 6000)
        self.assertGreater(result["current_mark_sample"]["maintenance_headroom_lower"], 0)
        self.assertFalse(result["conditional_survival_supported"])
        self.assertTrue(result["mark_envelope_violations"])

    def test_retained_mark_availability_and_valuation_cutoff(self):
        samples = ((HOUR + 200, F(6000), 3 * HOUR),
                   (3 * HOUR + 200, F(7000), 3 * HOUR + 200))
        before = risk_summary(portfolio(), [candle()], 2 * HOUR - 1, 2 * HOUR,
                              mark_observations=samples)
        later = risk_summary(portfolio(), [candle()], 2 * HOUR - 1, 3 * HOUR,
                             mark_observations=samples)
        self.assertEqual(before["retained_mark_samples"], [])
        self.assertTrue(before["conditional_survival_supported"])
        self.assertTrue(later["retained_mark_samples"])
        self.assertTrue(all(row["mark"] == 6000 for row in later["retained_mark_samples"]))
        self.assertFalse(later["conditional_survival_supported"])

    def test_observed_mark_can_invalidate_envelope_before_margin_crosses(self):
        result = risk_summary(portfolio(), [candle()], 2 * HOUR - 1, 2 * HOUR,
                              mark_observations=((HOUR + 200, F(120), HOUR + 200),))
        self.assertEqual(result["lower_bound_crossings"], [])
        self.assertTrue(result["mark_envelope_violations"])
        self.assertFalse(result["conditional_survival_supported"])

    def test_missing_earlier_hour_remains_unresolved_with_current_mark(self):
        ledger = portfolio(payments=(payment(), payment(2 * HOUR + 10)))
        result = risk_summary(ledger, [candle(2 * HOUR)], 3 * HOUR - 1, 3 * HOUR, mark=F(100))
        self.assertFalse(result["conditional_survival_supported"])
        self.assertGreater(result["current_mark_sample"]["maintenance_headroom_lower"], 0)
        self.assertIn({"hour_ns": HOUR, "through_ns": 2 * HOUR - 1,
                       "reason": "missing_completed_candle"}, result["unknown_intervals"])

    def test_partial_hour_waits_for_completed_evidence(self):
        at = HOUR + HOUR // 2
        pending = risk_summary(portfolio(), [candle()], at, at, mark=F(100))
        self.assertEqual(pending["unknown_intervals"][0]["reason"], "incomplete_hour")
        self.assertFalse(pending["conditional_survival_supported"])
        later = risk_summary(portfolio(), [candle()], at, 2 * HOUR)
        self.assertTrue(later["conditional_survival_supported"])

    def test_positive_pending_oracle_retains_finite_lower_bound(self):
        ledger = portfolio(payments=(payment(HOUR + 200, "0.01", None, None, error="2"),))
        result = risk_summary(ledger, [candle()], 2 * HOUR - 1, 2 * HOUR)
        self.assertTrue(result["conditional_survival_supported"])
        self.assertEqual(result["minimum_maintenance_headroom_lower"], F(39893, 8))
        self.assertEqual(result["funding_unknown_hours"][0]["reason"], "missing_oracle")

    def test_negative_pending_oracle_leaves_survival_unresolved(self):
        ledger = portfolio(payments=(payment(HOUR + 200, "-0.01", None, None),))
        result = risk_summary(ledger, [candle()], 2 * HOUR - 1, 2 * HOUR)
        self.assertFalse(result["conditional_survival_supported"])
        self.assertTrue(any(row["reason"] == "funding_lower_bound_unresolved"
                            for row in result["unknown_intervals"]))

    def test_later_funding_evidence_resolves_earlier_valuation(self):
        ledger = portfolio(payments=(payment(HOUR + 200, "-0.01", available=3 * HOUR),))
        earlier = risk_summary(ledger, [candle()], 2 * HOUR - 1, 2 * HOUR)
        later = risk_summary(ledger, [candle()], 2 * HOUR - 1, 3 * HOUR)
        self.assertFalse(earlier["conditional_survival_supported"])
        self.assertTrue(later["conditional_survival_supported"])

    def test_eta_affects_hour_envelope_and_preserves_observed_mark(self):
        result = risk_summary(portfolio(), [candle(high="100")], 2 * HOUR - 1,
                              2 * HOUR, mark=F(100), mark_eta=F("0.2"))
        self.assertTrue(all(row["mark"] == 120 for row in result["completed_hour_checks"]))
        self.assertEqual(result["current_mark_sample"]["mark"], F(100))
        self.assertEqual(result["minimum_maintenance_headroom_lower"], F("4978.5"))

    def test_conflicting_and_invalid_candles_are_visible(self):
        result = risk_summary(portfolio(), [candle(), candle(high="120"), candle(2 * HOUR, 120.0)],
                              2 * HOUR - 1, 3 * HOUR)
        self.assertEqual(result["conflicting_candle_hours"], [HOUR])
        self.assertEqual(result["unknown_intervals"][0]["reason"], "conflicting_candle")
        self.assertEqual(len(result["rejected_candles"]), 1)

    def test_maintenance_equality_is_supported(self):
        result = risk_summary(portfolio(), [candle(high=str(F(408000, 81)))],
                              2 * HOUR - 1, 2 * HOUR)
        self.assertEqual(result["minimum_maintenance_headroom_lower"], 0)
        self.assertTrue(result["conditional_survival_supported"])

    def test_above_current_first_tier_is_explicit(self):
        result = risk_summary(portfolio(), [candle(high="150000000")],
                              2 * HOUR - 1, 2 * HOUR)
        self.assertTrue(result["margin_tier_qualification_failures"])
        self.assertFalse(result["conditional_survival_supported"])

    def test_empty_exposure_needs_no_candles_or_funding(self):
        result = risk_summary(Ledger(), [], 2 * HOUR, 2 * HOUR)
        self.assertTrue(result["conditional_survival_supported"])
        self.assertEqual(result["held_hour_count"], 0)
        self.assertEqual(result["unknown_intervals"], [])

    def test_known_funding_prefixes_match_ledger_summary(self):
        events = (payment(), payment(2 * HOUR + 20, "-0.01", "95", "105"),
                  payment(3 * HOUR + 20, "0.02", "95", "105"))
        ledger = portfolio(payments=events)
        result = risk_summary(ledger, [candle(hour) for hour in (HOUR, 2 * HOUR, 3 * HOUR)],
                              4 * HOUR - 1, 4 * HOUR)
        for check in result["completed_hour_checks"]:
            cutoff = check["timestamp_ns"] - (check["phase"] == "before_funding")
            expected = funding_summary(ledger, cutoff, 4 * HOUR)["cash_lower"]
            self.assertEqual(check["funding_cash_lower"], expected)

    def test_invalid_times_and_inexact_risk_parameters_rejected(self):
        for options in ({"evidence_at_ns": HOUR}, {"mark": 100.0},
                        {"mark_eta": -F(1)}, {"mark_eta": 0.1}):
            values = {"at_ns": 2 * HOUR, "evidence_at_ns": 2 * HOUR, **options}
            with self.subTest(options=options), self.assertRaises(ValueError):
                risk_summary(portfolio(), [], **values)


if __name__ == "__main__":
    unittest.main()
