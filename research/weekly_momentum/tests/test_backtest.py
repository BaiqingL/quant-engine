import calendar
import copy
import csv
from decimal import Decimal, localcontext
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
import zipfile

from research.weekly_momentum import backtest as b

MONDAY = 1704067200  # 2024-01-01


def bars(start=MONDAY, weeks=3):
    return {at: dict(open=Decimal("100"), close=Decimal("100"), high=Decimal("100"),
                     low=Decimal("100"), volume=Decimal("10000"))
            for at in range(start-b.WEEK-2*b.HOUR, start+weeks*b.WEEK, b.HOUR)}


def qualifying(data, decision=MONDAY):
    data[decision-b.HOUR]["close"] = Decimal("110")


def archive_rows(month):
    year, number = map(int, month.split("-"))
    at = calendar.timegm((year, number, 1, 0, 0, 0))
    multiplier = 1_000_000 if at >= b.MICROSECOND_START else 1000
    return [[str((at+i*b.HOUR)*multiplier), "100", "101", "99", "100", "10",
             str((at+(i+1)*b.HOUR)*multiplier-1), "1000", "2", "5", "500", "0"]
            for i in range(calendar.monthrange(year, number)[1]*24)]


def zipped(rows, month="2024-12", extra=False):
    out, text = io.BytesIO(), io.StringIO()
    csv.writer(text).writerows(rows)
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr(f"SOLUSDT-1h-{month}.csv", text.getvalue())
        if extra:
            archive.writestr("unexpected.txt", "extra")
    return out.getvalue()


class AccountingTests(unittest.TestCase):
    def test_flat_prices_roundtrip_matches_hand_calculation(self):
        data = bars()
        qualifying(data)
        result = b.simulate(data, MONDAY, MONDAY+b.WEEK, "momentum", b.SLIPPAGE["base"])
        with localcontext() as ctx:
            ctx.prec = 40
            expected = b.CAPITAL * (1-b.SLIPPAGE["base"])*(1-b.FEE)/((1+b.SLIPPAGE["base"])*(1+b.FEE))
        self.assertAlmostEqual(Decimal(result["final_quote_units"]), expected, places=30)
        self.assertEqual(result["fill_assumptions"], 2)
        self.assertEqual(result["terminal_units"], "0")
        self.assertEqual(result["ledger"][-1]["epoch"], MONDAY+b.WEEK-b.HOUR)

    def test_zero_signal_stays_cash_but_control_buys(self):
        data = bars()
        result = b.simulate(data, MONDAY, MONDAY+b.WEEK, "momentum", b.SLIPPAGE["base"])
        control = b.simulate(data, MONDAY, MONDAY+b.WEEK, "buy_hold", b.SLIPPAGE["base"])
        self.assertEqual(result["final_quote_units"], "10000")
        self.assertEqual(result["fill_assumptions"], 0)
        self.assertEqual(control["fill_assumptions"], 2)

    def test_negative_signal_is_cash_not_short(self):
        data = bars()
        data[MONDAY-b.HOUR]["close"] = Decimal("90")
        result = b.simulate(data, MONDAY, MONDAY+b.WEEK, "momentum", Decimal(0))
        self.assertFalse(result["signals"][0]["target_long"])
        self.assertEqual(result["exposed_hours"], 0)

    def test_positive_weeks_retain_exact_units_without_turnover(self):
        data = bars()
        for i, price in enumerate(("110", "120", "130")):
            data[MONDAY+i*b.WEEK-b.HOUR]["close"] = Decimal(price)
        result = b.simulate(data, MONDAY, MONDAY+3*b.WEEK, "momentum", b.SLIPPAGE["base"])
        self.assertEqual(result["fill_assumptions"], 2)
        self.assertEqual([row["action"] for row in result["signals"]], ["buy", "hold_units", "hold_units"])
        self.assertEqual(len({row["units_after"] for row in result["signals"]}), 1)

    def test_negative_following_week_exits_then_stays_cash(self):
        data = bars()
        qualifying(data)
        result = b.simulate(data, MONDAY, MONDAY+3*b.WEEK, "momentum", b.SLIPPAGE["base"])
        self.assertEqual(result["ledger"][-1]["epoch"], MONDAY+b.WEEK+b.HOUR)
        self.assertEqual(result["ledger"][-1]["reason"], "weekly_target_cash")
        self.assertEqual(result["fill_assumptions"], 2)

    def test_signal_uses_only_closed_past_week(self):
        data = bars()
        qualifying(data)
        changed = copy.deepcopy(data)
        changed[MONDAY]["close"] = Decimal("1")
        changed[MONDAY+b.HOUR]["close"] = Decimal("10000")
        a = b.simulate(data, MONDAY, MONDAY+b.WEEK, "momentum", Decimal(0))
        c = b.simulate(changed, MONDAY, MONDAY+b.WEEK, "momentum", Decimal(0))
        self.assertEqual(a["signals"], c["signals"])
        self.assertEqual(a["ledger"], c["ledger"])

    def test_execution_uses_next_hour_open_not_decision_open(self):
        data = bars()
        qualifying(data)
        data[MONDAY]["open"] = Decimal("1")
        data[MONDAY+b.HOUR]["open"] = Decimal("125")
        result = b.simulate(data, MONDAY, MONDAY+b.WEEK, "momentum", Decimal(0), Decimal(0))
        self.assertEqual(result["ledger"][0]["assumed_price"], "125")
        self.assertEqual(result["ledger"][0]["quantity"], "80")
        self.assertEqual(result["ledger"][0]["epoch"], MONDAY+b.HOUR)

    def test_terminal_open_ignores_final_bar_close(self):
        data = bars()
        qualifying(data)
        end = MONDAY+b.WEEK
        data[end-b.HOUR]["open"] = Decimal("120")
        data[end-b.HOUR]["close"] = Decimal("1")
        result = b.simulate(data, MONDAY, end, "momentum", Decimal(0), Decimal(0))
        self.assertEqual(result["final_quote_units"], "12000")
        self.assertEqual(result["daily_marks"][-1]["equity"], "12000")

    def test_controls_share_entry_terminal_and_costs(self):
        data = bars()
        qualifying(data)
        a = b.simulate(data, MONDAY, MONDAY+b.WEEK, "momentum", b.SLIPPAGE["stress"])
        c = b.simulate(data, MONDAY, MONDAY+b.WEEK, "buy_hold", b.SLIPPAGE["stress"])
        self.assertEqual(a["ledger"], c["ledger"])
        self.assertEqual(a["final_quote_units"], c["final_quote_units"])

    def test_stress_costs_reduce_cash_and_charge_each_side(self):
        data = bars()
        qualifying(data)
        base = b.simulate(data, MONDAY, MONDAY+b.WEEK, "momentum", b.SLIPPAGE["base"])
        stress = b.simulate(data, MONDAY, MONDAY+b.WEEK, "momentum", b.SLIPPAGE["stress"])
        self.assertLess(Decimal(stress["final_quote_units"]), Decimal(base["final_quote_units"]))
        self.assertTrue(all(Decimal(row["fee"]) > 0 for row in stress["ledger"]))
        self.assertAlmostEqual(sum(Decimal(row["fee"]) for row in stress["ledger"]), Decimal(stress["fees_quote_units"]), places=20)

    def test_missing_held_hour_rejected_without_zero_imputation(self):
        data = bars()
        qualifying(data)
        del data[MONDAY+20*b.HOUR]
        with self.assertRaisesRegex(ValueError, "missing_required_bar"):
            b.simulate(data, MONDAY, MONDAY+b.WEEK, "momentum", Decimal(0))

    def test_missing_reference_cannot_create_signal(self):
        data = bars()
        del data[MONDAY-b.HOUR-b.WEEK]
        with self.assertRaisesRegex(ValueError, "missing_required_bar"):
            b.simulate(data, MONDAY, MONDAY+b.WEEK, "momentum", Decimal(0))

    def test_zero_volume_open_cannot_be_used_for_execution(self):
        data = bars()
        qualifying(data)
        data[MONDAY+b.HOUR]["volume"] = Decimal(0)
        with self.assertRaisesRegex(ValueError, "execution_bar_has_no_trades"):
            b.simulate(data, MONDAY, MONDAY+b.WEEK, "momentum", Decimal(0))

    def test_period_starts_flat_and_waits_for_first_monday(self):
        friday = MONDAY-3*b.DAY
        data = bars(friday)
        qualifying(data)
        result = b.simulate(data, friday, MONDAY+b.WEEK, "momentum", Decimal(0))
        self.assertEqual(result["signals"][0]["decision_epoch"], MONDAY)
        self.assertEqual(result["ledger"][0]["epoch"], MONDAY+b.HOUR)
        self.assertEqual(result["daily_marks"][0]["equity"], "10000")

    def test_cash_metrics_complete_partial_week_and_annual_boundaries(self):
        data = bars()
        result = b.simulate(data, MONDAY, MONDAY+2*b.WEEK, "cash", Decimal(0))
        self.assertEqual(result["worst_calendar_week_return_fraction"], "0")
        self.assertTrue(result["weekly_return_intervals"][0]["complete_calendar_week"])
        self.assertFalse(result["weekly_return_intervals"][-1]["complete_calendar_week"])
        self.assertEqual(result["calendar_years"][0]["year"], 2024)
        self.assertFalse(result["calendar_years"][0]["complete_calendar_year"])
        self.assertEqual(result["daily_marked_max_drawdown_fraction"], "0")

    def test_fee_losses_appear_in_drawdown(self):
        data = bars()
        result = b.simulate(data, MONDAY, MONDAY+b.WEEK, "buy_hold", b.SLIPPAGE["base"])
        self.assertEqual(Decimal(result["sampled_max_drawdown_fraction"]), Decimal(result["total_return_fraction"]))

    def test_registration_mismatch_rejected_before_analysis(self):
        with self.assertRaisesRegex(ValueError, "registration_manifest_mismatch"):
            b.analyze({}, {"registration_sha256": "changed"}, "changed")

    def test_amended_interior_gap_preserves_inventory_and_exposure(self):
        data = bars()
        qualifying(data)
        full = b.simulate(data, MONDAY, MONDAY+b.WEEK, "momentum", b.SLIPPAGE["base"])
        del data[MONDAY+20*b.HOUR]
        sparse = b.simulate(data, MONDAY, MONDAY+b.WEEK, "momentum", b.SLIPPAGE["base"], allow_missing_marks=True)
        self.assertEqual(full["ledger"], sparse["ledger"])
        self.assertEqual(full["exposed_hours"], sparse["exposed_hours"])
        self.assertEqual(sparse["unknown_equity_hours"], 1)
        self.assertIsNone(sparse["missing_hour_records"][0]["equity"])
        self.assertIsNone(sparse["missing_hour_records"][0]["price"])
        self.assertFalse(sparse["hourly_price_path_complete"])

    def test_amended_cash_gap_has_known_equity_but_no_invented_price(self):
        data = bars()
        del data[MONDAY+20*b.HOUR]
        result = b.simulate(data, MONDAY, MONDAY+b.WEEK, "cash", Decimal(0), allow_missing_marks=True)
        self.assertEqual(result["missing_price_hours"], 1)
        self.assertEqual(result["unknown_equity_hours"], 0)
        self.assertEqual(result["missing_hour_records"][0]["equity"], "10000")
        self.assertIsNone(result["missing_hour_records"][0]["price"])

    def test_amended_coverage_records_reason_and_cash_vs_held_counts(self):
        data = bars()
        qualifying(data)
        missing, invalid = MONDAY+20*b.HOUR, MONDAY+21*b.HOUR
        del data[missing]
        del data[invalid]
        provenance = dict(source_missing_hour_epochs=[missing], quarantined_invalid_clock_hour_epochs=[invalid])
        for policy, unknown in (("momentum", 2), ("cash", 0)):
            result = b.annotate_coverage(b.simulate(data, MONDAY, MONDAY+b.WEEK, policy, Decimal(0), allow_missing_marks=True), provenance)
            self.assertEqual(result["missing_price_hours_by_kind"], dict(source_missing=1, quarantined_invalid_close_clock=1))
            self.assertEqual(result["unknown_equity_hours"], unknown)
            self.assertEqual(result["known_cash_gap_hours"], 2-unknown)
            self.assertEqual(result["usable_price_mark_hours"]+result["missing_price_hours"], result["modeled_hours"])
            self.assertEqual(result["equity_path_complete"], unknown == 0)
            self.assertEqual([row["reason"] for row in result["missing_hour_records"]], ["source_missing", "quarantined_invalid_close_clock"])

    def test_amended_missing_daily_mark_is_still_rejected(self):
        data = bars()
        del data[MONDAY+23*b.HOUR]
        with self.assertRaisesRegex(ValueError, "missing_required_bar"):
            b.simulate(data, MONDAY, MONDAY+b.WEEK, "cash", Decimal(0), allow_missing_marks=True)

    def test_amended_potential_execution_required_even_when_signal_cash(self):
        data = bars()
        del data[MONDAY+b.HOUR]
        with self.assertRaisesRegex(ValueError, "missing_required_bar"):
            b.simulate(data, MONDAY, MONDAY+b.WEEK, "momentum", Decimal(0), allow_missing_marks=True)

    def test_amended_signal_reference_and_terminal_remain_required(self):
        for stamp in (MONDAY-b.HOUR-b.WEEK, MONDAY+b.WEEK-b.HOUR):
            data = bars()
            del data[stamp]
            with self.subTest(stamp=stamp), self.assertRaisesRegex(ValueError, "missing_required_bar"):
                b.simulate(data, MONDAY, MONDAY+b.WEEK, "momentum", Decimal(0), allow_missing_marks=True)


class ArchiveTests(unittest.TestCase):
    def test_millisecond_and_microsecond_months(self):
        for month in ("2024-12", "2025-01"):
            result = b.decode_archive(zipped(archive_rows(month), month), month)
            self.assertEqual(len(result), 31*24)
            self.assertEqual(next(iter(result.values()))["open"], Decimal("100"))

    def test_wrong_timestamp_unit_rejected(self):
        rows = archive_rows("2025-01")
        rows[0][0] = str(int(rows[0][0])//1000)
        with self.assertRaisesRegex(ValueError, "unit_mismatch"):
            b.decode_archive(zipped(rows, "2025-01"), "2025-01")

    def test_duplicate_or_reordered_hour_rejected(self):
        rows = archive_rows("2024-12")
        rows[20] = rows[19]
        with self.assertRaisesRegex(ValueError, "clock_gap"):
            b.decode_archive(zipped(rows), "2024-12")

    def test_missing_hour_rejected(self):
        rows = archive_rows("2024-12")
        rows.pop(100)
        with self.assertRaisesRegex(ValueError, "incomplete_month"):
            b.decode_archive(zipped(rows), "2024-12")

    def test_amended_exact_missing_and_invalid_clock_inventory(self):
        rows = archive_rows("2024-12")
        bad_stamp = int(rows[10][0])//1000
        missing_stamp = int(rows[20][0])//1000
        rows[10][6] = str(int(rows[10][6])+476)
        rows.pop(20)
        result = b.decode_archive(zipped(rows), "2024-12", [missing_stamp], [bad_stamp])
        self.assertEqual(len(result), 31*24-2)
        self.assertNotIn(bad_stamp, result)
        self.assertNotIn(missing_stamp, result)
        with self.assertRaises(ValueError):
            b.decode_archive(zipped(rows), "2024-12", [missing_stamp], [])

    def test_quarantined_clock_cannot_be_silently_repaired(self):
        rows = archive_rows("2024-12")
        stamp = int(rows[10][0])//1000
        with self.assertRaisesRegex(ValueError, "changed_quarantine"):
            b.decode_archive(zipped(rows), "2024-12", [], [stamp])

    def test_extra_gap_is_not_admitted_by_amendment(self):
        rows = archive_rows("2024-12")
        stamp = int(rows[10][0])//1000
        rows.pop(10)
        rows.pop(20)
        with self.assertRaisesRegex(ValueError, "incomplete_month"):
            b.decode_archive(zipped(rows), "2024-12", [stamp], [])

    def test_invalid_ohlc_rejected(self):
        rows = archive_rows("2024-12")
        rows[0][3] = "1000"
        with self.assertRaisesRegex(ValueError, "ohlc_order"):
            b.decode_archive(zipped(rows), "2024-12")

    def test_no_extra_zip_members(self):
        with self.assertRaisesRegex(ValueError, "archive_members"):
            b.decode_archive(zipped(archive_rows("2024-12"), extra=True), "2024-12")

    def test_bounded_finite_decimals(self):
        for value in ("NaN", "Infinity", "-1", "1e-999999999", "1e999999999", "0"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                b.number(value, positive=True)
        self.assertEqual(b.number("0e-999999999"), Decimal(0))

    def test_nonblocking_reader_rejects_fifo(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)/"fifo"
            os.mkfifo(path)
            with self.assertRaisesRegex(ValueError, "invalid_input_file"):
                b.read_regular(path, 1024)

    def test_manifest_must_retain_full_month_inventory(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)/"manifest.json"
            path.write_text(json.dumps(dict(schema="solusdt-hourly-archives-v1", files=[],
                                           complete=True, status="complete", symbol="SOLUSDT", market="spot",
                                           interval="1h", registration_sha256=b.REGISTRATION_SHA256)))
            with self.assertRaisesRegex(ValueError, "month_inventory"):
                b.load_manifest(path)


if __name__ == "__main__":
    unittest.main()
