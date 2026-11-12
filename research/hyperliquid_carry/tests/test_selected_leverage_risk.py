from dataclasses import replace
from fractions import Fraction as F
import unittest

from research.hyperliquid_carry import ledger as l
from research.hyperliquid_carry.risk import risk_summary
from research.hyperliquid_carry.tests.test_selected_leverage import entered, fill, withdrawal


HOUR = l.HOUR_NS


def candle(hour, high):
    return {"t": hour // 1_000_000, "s": "HYPE", "i": "1h", "l": "1", "h": str(high)}


def funded(ledger, stamp=2 * HOUR, rate=F(0), oracle=None):
    return l.merge_funding(ledger, (l.FundingEvent(stamp, rate, oracle, oracle, stamp,
                                                 market="HYPE"),))


class SelectedLeverageRiskTests(unittest.TestCase):
    def test_existing_below_initial_margin_remains_maintenance_qualified(self):
        ledger = entered()
        result = risk_summary(ledger, [candle(HOUR, 60)], 2 * HOUR - 1, 2 * HOUR, mark=F(60))
        current = result["current_mark_sample"]
        self.assertEqual(current["equity_lower"], 1500)
        self.assertEqual(current["maintenance_required"], 300)
        self.assertEqual(current["maintenance_headroom_lower"], 1200)
        self.assertTrue(result["conditional_survival_supported"])
        self.assertEqual(result["assumptions"]["maintenance_fraction"], F(1, 20))
        self.assertEqual(result["assumptions"]["selected_leverage"], 2)
        self.assertEqual(result["assumptions"]["initial_margin_fraction"], F(1, 2))
        self.assertEqual(result["assumptions"]["transfer_margin_fraction"], F(1, 2))

    def test_selected_leverage_does_not_change_maintenance_checks(self):
        ledger = entered()
        args = ([candle(HOUR, 60)], 2 * HOUR - 1, 2 * HOUR)
        two = risk_summary(ledger, *args)
        one = risk_summary(replace(ledger, selected_leverage=1), *args)
        for key in two:
            if key != "assumptions":
                self.assertEqual(two[key], one[key], key)

    def test_boundary_cover_uses_point_mark_and_preserves_pre_funding_state(self):
        ledger = funded(entered(), rate=F("0.04"), oracle=F(50))
        ledger = l.apply_trade(ledger, fill("cover", "perpetual", "buy", 2 * HOUR, 100, 50, 50))
        result = risk_summary(ledger, [candle(HOUR, 50), candle(2 * HOUR, 1000000)],
                              3 * HOUR - 1, 3 * HOUR)
        self.assertEqual(result["held_hour_count"], 1)
        self.assertTrue(result["conditional_survival_supported"])
        boundary = [row for row in result["trade_mark_samples"] if row["operation_id"] == "cover"]
        self.assertEqual([row["phase"] for row in boundary], ["before_funding", "before_fill"])
        self.assertEqual([row["funding_cash_lower"] for row in boundary], [0, 200])
        self.assertEqual([row["equity_lower"] for row in boundary], [2500, 2700])
        self.assertFalse(any(row["hour_ns"] == 2 * HOUR for row in result["completed_hour_checks"]))

    def test_boundary_reduction_high_applies_only_to_remaining_inventory(self):
        ledger = funded(entered())
        ledger = l.apply_trade(ledger, fill("cover", "perpetual", "buy", 2 * HOUR, 50, 60, 60))
        result = risk_summary(ledger, [candle(HOUR, 60), candle(2 * HOUR, 80)],
                              3 * HOUR - 1, 3 * HOUR)
        rows = [row for row in result["completed_hour_checks"] if row["hour_ns"] == 2 * HOUR]
        self.assertTrue(rows)
        self.assertTrue(all(row["short_quantity"] == 50 for row in rows))
        self.assertEqual(min(row["maintenance_headroom_lower"] for row in rows), 300)
        self.assertTrue(result["conditional_survival_supported"])

    def test_boundary_cover_without_mark_keeps_conservative_envelope(self):
        ledger = funded(entered())
        ledger = l.apply_trade(ledger, fill("cover", "perpetual", "buy", 2 * HOUR, 100, 50))
        result = risk_summary(ledger, [candle(HOUR, 50), candle(2 * HOUR, 1000000)],
                              3 * HOUR - 1, 3 * HOUR)
        self.assertEqual(result["held_hour_count"], 2)
        self.assertFalse(result["conditional_survival_supported"])

    def test_boundary_transfer_retains_funding_and_both_equity_states(self):
        ledger = funded(entered(), rate=F("-0.01"), oracle=F(50))
        ledger = l.apply_transfer(ledger, withdrawal("withdraw", 2 * HOUR, 3700))
        result = risk_summary(ledger, [candle(HOUR, 50), candle(2 * HOUR, 25)],
                              3 * HOUR - 1, 3 * HOUR)
        rows = result["transfer_mark_samples"]
        self.assertEqual([row["phase"] for row in rows],
                         ["before_funding", "before_transfer", "after_transfer"])
        self.assertEqual([row["funding_cash_lower"] for row in rows], [0, -50, -50])
        self.assertEqual([row["equity_lower"] for row in rows], [5000, 4950, 1250])
        self.assertEqual([row["maintenance_headroom_lower"] for row in rows], [4875, 4825, 1125])
        self.assertTrue(result["conditional_survival_supported"])

    def test_negative_pending_funding_leaves_risk_unresolved(self):
        ledger = funded(entered(), rate=F("-0.01"))
        result = risk_summary(ledger, [candle(HOUR, 50), candle(2 * HOUR, 50)],
                              3 * HOUR - 1, 3 * HOUR, mark=F(50))
        self.assertIsNone(result["current_mark_sample"]["equity_lower"])
        self.assertFalse(result["conditional_survival_supported"])

    def test_maintenance_crossing_is_retained_after_later_cover(self):
        ledger = funded(entered())
        ledger = l.apply_trade(ledger, fill("cover", "perpetual", "buy", 2 * HOUR, 100, 50, 50))
        result = risk_summary(ledger, [candle(HOUR, 80)], 2 * HOUR, 3 * HOUR)
        self.assertEqual(result["minimum_maintenance_headroom_lower"], -900)
        self.assertFalse(result["conditional_survival_supported"])
        self.assertEqual(l.balances(ledger).short_quantity, 0)
        self.assertEqual(len(ledger.trades), 3)


if __name__ == "__main__":
    unittest.main()
