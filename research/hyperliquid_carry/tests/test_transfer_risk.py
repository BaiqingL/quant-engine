from dataclasses import replace
from fractions import Fraction as F
import unittest

from research.hyperliquid_carry import ledger as l
from research.hyperliquid_carry.risk import risk_summary
from research.hyperliquid_carry.tests.test_transfers import entered, fill, transfer


HOUR = l.HOUR_NS


def candle(hour, high):
    return {"t": hour // 1_000_000, "s": "HYPE", "i": "1h", "l": "1", "h": str(high)}


def fund(ledger, *hours):
    return l.merge_funding(ledger, tuple(l.FundingEvent(hour + 1, F(0), None, None,
                                                       hour + 2, market="HYPE")
                                         for hour in hours))


class TransferRiskTests(unittest.TestCase):
    def test_transfer_mark_checks_cover_both_cash_states(self):
        ledger = fund(entered(), 2 * HOUR)
        stamp = 2 * HOUR + 20
        ledger = l.apply_transfer(ledger, transfer("withdraw", stamp, 5000))
        result = risk_summary(ledger, [candle(HOUR, 50), candle(2 * HOUR, 25)],
                              3 * HOUR - 1, 3 * HOUR, mark=F(25))
        samples = result["transfer_mark_samples"]
        self.assertEqual([row["phase"] for row in samples], ["before_transfer", "after_transfer"])
        self.assertEqual([row["equity_lower"] for row in samples], [7500, 2500])
        self.assertEqual([row["maintenance_headroom_lower"] for row in samples], [7375, 2375])
        self.assertTrue(result["conditional_survival_supported"])
        self.assertEqual(result["minimum_maintenance_headroom_lower"], 2375)

    def test_future_transfer_does_not_change_prior_trade_states(self):
        ledger = fund(entered(), 2 * HOUR)
        ledger = l.apply_transfer(ledger, transfer("withdraw", 2 * HOUR + 20, 5000))
        result = risk_summary(ledger, [candle(HOUR, 50), candle(2 * HOUR, 25)],
                              3 * HOUR - 1, 3 * HOUR)
        opening = next(row for row in result["trade_mark_samples"]
                       if row["operation_id"] == "short" and row["phase"] == "after_fill")
        self.assertEqual(opening["equity_lower"], 5000)
        before_transfer = risk_summary(ledger, [candle(HOUR, 50)], 2 * HOUR - 1, 3 * HOUR)
        self.assertEqual(before_transfer["transfer_mark_samples"], [])
        self.assertEqual(before_transfer["minimum_maintenance_headroom_lower"], 4750)

    def test_transfer_before_later_trade_is_present_in_its_prefix(self):
        ledger = entered()
        ledger = l.apply_transfer(ledger, transfer("withdraw", HOUR + 20, 2500))
        ledger = l.apply_trade(ledger, fill("new-spot", "spot", "buy", HOUR + 21, 100, 25))
        ledger = l.apply_trade(ledger, fill("new-short", "perpetual", "sell", HOUR + 22, 100, 25, 25))
        result = risk_summary(ledger, [candle(HOUR, 50)], 2 * HOUR - 1, 2 * HOUR)
        samples = [row for row in result["trade_mark_samples"] if row["operation_id"] == "new-short"]
        self.assertEqual([row["equity_lower"] for row in samples], [5000, 5000])
        self.assertEqual([row["short_quantity"] for row in samples], [100, 200])

    def test_later_deposit_does_not_erase_an_earlier_margin_crossing(self):
        ledger = fund(entered(), 2 * HOUR, 3 * HOUR)
        ledger = l.apply_transfer(ledger, transfer("withdraw", 2 * HOUR + 20, 5000))
        ledger = l.apply_transfer(ledger, transfer("deposit", 3 * HOUR + 20, 4500,
                                                  direction="spot_to_derivative"))
        result = risk_summary(ledger, [candle(HOUR, 50), candle(2 * HOUR, 60),
                                      candle(3 * HOUR, 25)], 4 * HOUR - 1, 4 * HOUR, mark=F(25))
        self.assertEqual(result["minimum_maintenance_headroom_lower"], -1300)
        self.assertGreater(result["current_mark_sample"]["maintenance_headroom_lower"], 0)
        self.assertFalse(result["conditional_survival_supported"])
        self.assertTrue(any(row.get("hour_ns") == 2 * HOUR for row in result["lower_bound_crossings"]))

    def test_funding_precedes_transfer_at_equal_native_timestamp(self):
        stamp = 2 * HOUR + 20
        ledger = l.merge_funding(entered(), (l.FundingEvent(stamp, F("-0.04"), F(25), F(25),
                                                           stamp, market="HYPE"),))
        ledger = l.apply_transfer(ledger, transfer("withdraw", stamp, 4900))
        result = risk_summary(ledger, [candle(HOUR, 50), candle(2 * HOUR, 25)],
                              3 * HOUR - 1, 3 * HOUR)
        rows = [row for row in result["completed_hour_checks"] if row["timestamp_ns"] == stamp]
        self.assertEqual([row["phase"] for row in rows],
                         ["before_funding", "after_funding_before_fills", "after_transfer"])
        self.assertEqual([row["funding_cash_lower"] for row in rows], [0, -100, -100])
        self.assertEqual([row["equity_lower"] for row in rows], [7500, 7400, 2500])

    def test_fully_closed_at_boundary_uses_only_boundary_mark_for_new_mode(self):
        ledger = fund(entered(), 2 * HOUR)
        ledger = l.apply_trade(ledger, fill("cover", "perpetual", "buy", 2 * HOUR, 100, 50, 50))
        result = risk_summary(ledger, [candle(HOUR, 50), candle(2 * HOUR, 1000000)],
                              3 * HOUR - 1, 3 * HOUR)
        self.assertEqual(result["held_hour_count"], 1)
        self.assertTrue(result["conditional_survival_supported"])
        self.assertTrue(any(row["operation_id"] == "cover" for row in result["trade_mark_samples"]))
        self.assertFalse(any(row.get("hour_ns") == 2 * HOUR for row in result["completed_hour_checks"]))
        legacy = risk_summary(replace(ledger, margin_mode=l.LEGACY_MARGIN),
                              [candle(HOUR, 50), candle(2 * HOUR, 1000000)],
                              3 * HOUR - 1, 3 * HOUR)
        self.assertEqual(legacy["held_hour_count"], 2)

    def test_unmarked_deposit_has_hourly_check_and_no_invented_mark_sample(self):
        ledger = l.apply_transfer(entered(), transfer("withdraw", HOUR + 20, 100))
        ledger = l.apply_transfer(ledger, transfer("deposit", HOUR + 21, 100, mark=None,
                                                  direction="spot_to_derivative"))
        result = risk_summary(ledger, [candle(HOUR, 50)], 2 * HOUR - 1, 2 * HOUR)
        self.assertTrue(any(row["operation_id"] == "deposit" and row["phase"] == "after_transfer"
                            for row in result["completed_hour_checks"]))
        self.assertTrue(all(row["operation_id"] != "deposit" for row in result["transfer_mark_samples"]))

    def test_boundary_cover_retains_pre_funding_point_risk(self):
        ledger = l.merge_funding(entered(), (l.FundingEvent(2 * HOUR, F("0.04"), F(50), F(50),
                                                           2 * HOUR, market="HYPE"),))
        ledger = l.apply_trade(ledger, fill("cover", "perpetual", "buy", 2 * HOUR, 100, 50, 50))
        result = risk_summary(ledger, [candle(HOUR, 50)], 2 * HOUR, 3 * HOUR)
        boundary = [row for row in result["trade_mark_samples"] if row["operation_id"] == "cover"]
        self.assertEqual([row["phase"] for row in boundary], ["before_funding", "before_fill"])
        self.assertEqual([row["funding_cash_lower"] for row in boundary], [0, 200])
        self.assertEqual([row["equity_lower"] for row in boundary], [5000, 5200])
        self.assertTrue(result["conditional_survival_supported"])

    def test_unmarked_boundary_cover_keeps_conservative_hour_envelope(self):
        ledger = fund(entered(), 2 * HOUR)
        ledger = l.apply_trade(ledger, fill("cover", "perpetual", "buy", 2 * HOUR, 100, 50))
        result = risk_summary(ledger, [candle(HOUR, 50), candle(2 * HOUR, 1000000)],
                              3 * HOUR - 1, 3 * HOUR)
        self.assertEqual(result["held_hour_count"], 2)
        self.assertFalse(result["conditional_survival_supported"])


if __name__ == "__main__":
    unittest.main()
