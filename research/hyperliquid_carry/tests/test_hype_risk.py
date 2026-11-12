from fractions import Fraction as F
import unittest

from research.hyperliquid_carry.ledger import HOUR_NS, FundingEvent, Ledger, Trade
from research.hyperliquid_carry.risk import risk_summary


HOUR = HOUR_NS
ENTRY = HOUR + 100


def hype_portfolio():
    spot = Trade("spot", "spot", "buy", ENTRY - 1, F(25), F(100), F(100),
                 F(0), market="HYPE")
    short = Trade("short", "perpetual", "sell", ENTRY, F(25), F(100), F(100),
                  F(0), F(100), market="HYPE")
    payment = FundingEvent(HOUR + 10, F(0), F(100), F(100), HOUR + 10,
                           market="HYPE")
    return Ledger(F(2500), F(7500), (spot, short), (payment,), market="HYPE")


def hype_candle(high="110"):
    return {"t": HOUR // 1_000_000, "s": "HYPE", "i": "1h", "l": "90", "h": high}


class HypeRiskTests(unittest.TestCase):
    def test_hype_margin_and_capital_are_exact(self):
        result = risk_summary(hype_portfolio(), [hype_candle()], 2 * HOUR - 1, 2 * HOUR,
                              mark=F(110))
        self.assertTrue(result["conditional_survival_supported"])
        self.assertEqual(result["minimum_equity_lower"], F(7250))
        self.assertEqual(result["minimum_maintenance_headroom_lower"], F("7112.5"))
        self.assertEqual(result["current_mark_sample"]["maintenance_required"], F("137.5"))
        self.assertEqual(result["assumptions"]["maintenance_fraction"], F(1, 20))
        self.assertEqual(result["assumptions"]["current_first_tier_limit_usdc"], F(20_000_000))
        self.assertIn("Current 5%", result["assumptions"]["margin_schedule"])
        self.assertIn("native HYPE", result["assumptions"]["historical_mark_envelope"])
        self.assertNotIn("BTC", str(result["assumptions"]))

    def test_hype_larger_collateral_survives_three_and_half_times_price(self):
        result = risk_summary(hype_portfolio(), [hype_candle("350")],
                              2 * HOUR - 1, 2 * HOUR)
        self.assertTrue(result["conditional_survival_supported"])
        self.assertEqual(result["minimum_maintenance_headroom_lower"], F("812.5"))

    def test_hype_first_tier_boundary_is_qualified(self):
        result = risk_summary(hype_portfolio(), [hype_candle("800000")],
                              2 * HOUR - 1, 2 * HOUR)
        self.assertFalse(result["conditional_survival_supported"])
        self.assertTrue(result["margin_tier_qualification_failures"])
        self.assertEqual(result["assumptions"]["current_first_tier_limit_usdc"], F(20_000_000))

    def test_btc_and_unlabelled_candles_cannot_qualify_hype_history(self):
        for symbol in ("BTC", None):
            row = hype_candle()
            if symbol is None:
                row.pop("s")
            else:
                row["s"] = symbol
            with self.subTest(symbol=symbol):
                result = risk_summary(hype_portfolio(), [row], 2 * HOUR - 1, 2 * HOUR,
                                      mark=F(100))
                self.assertFalse(result["conditional_survival_supported"])
                self.assertEqual(result["held_hour_count"], 1)
                self.assertEqual(result["completed_hour_checks"], [])
                self.assertEqual(result["rejected_candles"][0]["reason"], "wrong_candle_identity")

    def test_partial_hour_remains_unresolved_with_hype_mark_sample(self):
        result = risk_summary(hype_portfolio(), [hype_candle()], ENTRY, ENTRY, mark=F(100))
        self.assertFalse(result["conditional_survival_supported"])
        self.assertEqual(result["unknown_intervals"][0]["reason"], "incomplete_hour")
        self.assertEqual(result["current_mark_sample"]["maintenance_headroom_lower"], F(7375))

    def test_hype_retained_sample_uses_hype_maintenance(self):
        result = risk_summary(hype_portfolio(), [hype_candle("350")], 2 * HOUR - 1, 2 * HOUR,
                              mark_observations=((ENTRY + 10, F(400), ENTRY + 10),))
        self.assertFalse(result["conditional_survival_supported"])
        self.assertTrue(result["mark_envelope_violations"])
        sample = result["retained_mark_samples"][0]
        self.assertEqual(sample["maintenance_required"], F(500))
        self.assertEqual(sample["maintenance_headroom_lower"], F(-500))
        self.assertTrue(result["lower_bound_crossings"])


if __name__ == "__main__":
    unittest.main()
