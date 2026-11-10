import calendar
import copy
import csv
from decimal import Decimal, localcontext
import io
import json
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import zipfile

from research.btc_trend import backtest as b

START = 1704067200  # 2024-01-01, Monday UTC


def bars(start=START, days=3):
    return {at: dict(open=Decimal("100"), high=Decimal("100000"), low=Decimal("0.1"),
                     close=Decimal("100"), volume=Decimal("100"), trades=10)
            for at in range(start - b.LOOKBACK * b.DAY, start + days * b.DAY, b.HOUR)}


def qualify(data, decision=START, value="110"):
    data[decision - b.HOUR]["close"] = Decimal(value)


def archive_rows(month):
    year, month_number = map(int, month.split("-"))
    start = calendar.timegm((year, month_number, 1, 0, 0, 0))
    unit = 1_000_000 if start >= b.MICROSECOND_START else 1000
    return [[str((start + i * b.HOUR) * unit), "100", "101", "99", "100", "10",
             str((start + (i + 1) * b.HOUR) * unit - 1), "1000", "2", "5", "500", "0"]
            for i in range(calendar.monthrange(year, month_number)[1] * 24)]


def zipped(rows, month="2024-12", extra=False):
    out, content = io.BytesIO(), io.StringIO()
    csv.writer(content).writerows(rows)
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr(f"BTCUSDT-1h-{month}.csv", content.getvalue())
        if extra:
            archive.writestr("extra.csv", "unexpected")
    return out.getvalue()


class SignalAndLedgerTests(unittest.TestCase):
    def test_equality_is_cash_and_control_buys(self):
        data = bars()
        result = b.simulate(data, START, START + b.DAY, "sma200", b.SLIPPAGE["base"])
        self.assertEqual(result["final_quote_units"], "10000")
        self.assertEqual(result["fill_assumptions"], 0)
        self.assertFalse(result["signals"][0]["target_long"])
        control = b.simulate(data, START, START + b.DAY, "buy_hold", b.SLIPPAGE["base"])
        self.assertEqual(control["fill_assumptions"], 2)

    def test_strict_comparison_preserves_sub_ledger_precision_signal(self):
        data = bars()
        qualify(data, value="100." + "0" * 60 + "1")
        self.assertTrue(b.signal(data, START)["signal_target_long"])

    def test_exact_200_references_including_latest_and_oldest(self):
        data = bars()
        qualify(data)
        result = b.signal(data, START)
        self.assertEqual(result["reference_count"], 200)
        self.assertEqual(result["oldest_reference_hour_epoch"], START - b.HOUR - 199 * b.DAY)
        self.assertEqual(Decimal(result["sum_daily_closes"]), Decimal("20010"))
        data[START - b.HOUR - 200 * b.DAY] = dict(close=Decimal("100000"))
        self.assertEqual(b.signal(data, START), result)
        data[START - b.HOUR - 199 * b.DAY]["close"] = Decimal("100000")
        self.assertFalse(b.signal(data, START)["signal_target_long"])

    def test_causal_signal_ignores_next_day_intraday_prices(self):
        data = bars()
        qualify(data)
        changed = copy.deepcopy(data)
        changed[START]["close"] = Decimal("1")
        changed[START + b.HOUR]["close"] = Decimal("9000")
        original = b.simulate(data, START, START + b.DAY, "sma200", Decimal(0))
        altered = b.simulate(changed, START, START + b.DAY, "sma200", Decimal(0))
        self.assertEqual(original["signals"], altered["signals"])
        self.assertEqual(original["ledger"], altered["ledger"])

    def test_execution_is_delayed_hour_open_and_terminal_open(self):
        data = bars()
        qualify(data)
        data[START]["open"] = Decimal("1")
        data[START + b.HOUR]["open"] = Decimal("125")
        terminal = START + b.DAY - b.HOUR
        data[terminal]["open"], data[terminal]["close"] = Decimal("150"), Decimal("1")
        result = b.simulate(data, START, START + b.DAY, "sma200", Decimal(0), Decimal(0))
        self.assertEqual(result["ledger"][0]["epoch"], START + b.HOUR)
        self.assertEqual(result["ledger"][0]["quantity"], "80")
        self.assertEqual(result["ledger"][-1]["epoch"], terminal)
        self.assertEqual(result["final_quote_units"], "12000")
        self.assertEqual(result["daily_marks"][-1]["equity"], "12000")
        self.assertEqual(result["exposed_hours"], 22)
        self.assertEqual(result["modeled_hours"], 23)
        self.assertEqual(len(result["signals"]), 1)

    def test_roundtrip_fees_match_independent_hand_formula(self):
        data = bars()
        qualify(data)
        result = b.simulate(data, START, START + b.DAY, "sma200", b.SLIPPAGE["base"])
        with localcontext() as ctx:
            ctx.prec = 60
            expected = b.CAPITAL * (1 - b.SLIPPAGE["base"]) * (1 - b.FEE) / ((1 + b.SLIPPAGE["base"]) * (1 + b.FEE))
        self.assertAlmostEqual(Decimal(result["final_quote_units"]), expected, places=40)
        self.assertEqual(result["closed_roundtrips"], 1)
        self.assertEqual(result["terminal_units"], "0")
        with localcontext() as ctx:
            ctx.prec = 50
            self.assertEqual(sum(Decimal(r["fee"]) for r in result["ledger"]), Decimal(result["fees_quote_units"]))
            self.assertEqual(sum(Decimal(r["notional"]) for r in result["ledger"]), Decimal(result["gross_traded_notional"]))

    def test_repeated_long_target_retains_identical_units(self):
        data = bars()
        for day, value in enumerate(("110", "120", "130")):
            qualify(data, START + day * b.DAY, value)
        result = b.simulate(data, START, START + 3 * b.DAY, "sma200", b.SLIPPAGE["base"])
        self.assertEqual([r["action"] for r in result["signals"]], ["buy", "hold_units", "hold_units"])
        self.assertEqual(len({r["units_after"] for r in result["signals"]}), 1)
        self.assertEqual(result["fill_assumptions"], 2)

    def test_return_to_cash_and_reentry_charge_every_transition(self):
        data = bars()
        qualify(data)
        qualify(data, START + 2 * b.DAY, "120")
        result = b.simulate(data, START, START + 3 * b.DAY, "sma200", b.SLIPPAGE["base"])
        self.assertEqual([r["action"] for r in result["signals"]], ["buy", "sell", "buy"])
        self.assertEqual(result["fill_assumptions"], 4)
        self.assertEqual(result["closed_roundtrips"], 2)
        self.assertTrue(all(Decimal(r["fee"]) > 0 for r in result["ledger"]))

    def test_controls_share_clock_costs_and_capital(self):
        data = bars()
        qualify(data)
        target = b.simulate(data, START, START + b.DAY, "sma200", b.SLIPPAGE["stress"])
        control = b.simulate(data, START, START + b.DAY, "buy_hold", b.SLIPPAGE["stress"])
        self.assertEqual(target["ledger"], control["ledger"])
        base = b.simulate(data, START, START + b.DAY, "sma200", b.SLIPPAGE["base"])
        self.assertLess(Decimal(target["final_quote_units"]), Decimal(base["final_quote_units"]))

    def test_final_day_decision_is_included(self):
        data = bars()
        qualify(data, START + 2 * b.DAY)
        result = b.simulate(data, START, START + 3 * b.DAY, "sma200", Decimal(0))
        self.assertEqual(result["ledger"][0]["epoch"], START + 2 * b.DAY + b.HOUR)
        self.assertEqual(result["ledger"][-1]["epoch"], START + 3 * b.DAY - b.HOUR)
        self.assertEqual(len(result["signals"]), 3)

    def test_annual_and_week_boundaries_are_completed_closes(self):
        start = calendar.timegm((2023, 12, 31, 0, 0, 0))
        data = bars(start, days=9)
        data[start + 23 * b.HOUR]["close"] = Decimal("120")
        result = b.simulate(data, start, start + 9 * b.DAY, "buy_hold", Decimal(0), Decimal(0))
        self.assertEqual([r["year"] for r in result["calendar_years"]], [2023, 2024])
        self.assertEqual(result["calendar_years"][0]["ending_equity"], "12000")
        self.assertEqual(result["calendar_years"][1]["starting_equity"], "12000")
        self.assertTrue(any(r["complete_calendar_week"] for r in result["weekly_return_intervals"]))
        self.assertFalse(result["calendar_years"][-1]["complete_calendar_year"])


class CoverageTests(unittest.TestCase):
    def test_first_frozen_reference_and_all_period_decision_counts(self):
        first = b.PERIODS["historical_development"][0]
        oldest = first - b.HOUR - 199 * b.DAY
        self.assertEqual(oldest, calendar.timegm((2018, 6, 15, 23, 0, 0)))
        report = b.preflight({})
        self.assertFalse(report["passed"])
        self.assertEqual(report["periods"]["historical_development"]["theoretical_decision_count"], 1096)
        self.assertEqual(report["periods"]["later_historical_validation"]["theoretical_decision_count"], 1765)
        self.assertNotIn("signals", report)

    def test_missing_potential_execution_rejects_even_cash(self):
        data = bars()
        del data[START + b.HOUR]
        for policy in ("sma200", "buy_hold", "cash"):
            with self.subTest(policy=policy), self.assertRaisesRegex(ValueError, "required_coverage"):
                b.simulate(data, START, START + b.DAY, policy, Decimal(0))

    def test_missing_any_of_200_closes_or_daily_mark_or_terminal_rejects(self):
        for at in (START - b.HOUR - 137 * b.DAY, START + 23 * b.HOUR, START + 3 * b.DAY - b.HOUR):
            data = bars()
            del data[at]
            with self.subTest(at=at), self.assertRaisesRegex(ValueError, "required_coverage"):
                b.simulate(data, START, START + 3 * b.DAY, "cash", Decimal(0))

    def test_zero_volume_or_trade_count_rejects_all_potential_activity(self):
        for at in (START - b.HOUR - 199 * b.DAY, START + b.HOUR, START + b.DAY - b.HOUR):
            for field in ("volume", "trades"):
                data = bars()
                data[at][field] = 0
                with self.subTest(at=at, field=field):
                    self.assertFalse(b.preflight_period(data, START, START + b.DAY)["passed"])

    def test_noncritical_gap_retains_units_exposure_and_unknown_equity(self):
        data = bars()
        qualify(data)
        full = b.simulate(data, START, START + b.DAY, "sma200", b.SLIPPAGE["base"])
        gap = START + 12 * b.HOUR
        del data[gap]
        sparse = b.simulate(data, START, START + b.DAY, "sma200", b.SLIPPAGE["base"],
                            gap_reasons={gap: "quarantined_invalid_row"})
        self.assertEqual(full["ledger"], sparse["ledger"])
        self.assertEqual(full["exposed_hours"], sparse["exposed_hours"])
        self.assertEqual(sparse["unknown_equity_hours"], 1)
        self.assertIsNone(sparse["missing_hour_records"][0]["equity"])
        self.assertIsNone(sparse["missing_hour_records"][0]["price"])
        self.assertFalse(sparse["calendar_years"][0]["equity_path_complete"])
        self.assertEqual(sparse["missing_price_hours_by_kind"], {"quarantined_invalid_row": 1})
        self.assertEqual(sparse["usable_price_mark_hours"] + sparse["missing_price_hours"], sparse["modeled_hours"])

    def test_noncritical_cash_gap_is_known_equity_not_known_price(self):
        data = bars()
        del data[START + 12 * b.HOUR]
        result = b.simulate(data, START, START + b.DAY, "cash", Decimal(0))
        self.assertEqual(result["missing_hour_records"][0]["equity"], "10000")
        self.assertIsNone(result["missing_hour_records"][0]["price"])
        self.assertEqual(result["unknown_equity_hours"], 0)
        self.assertEqual(result["known_cash_gap_hours"], 1)
        self.assertEqual(result["exposed_hours"], 0)
        self.assertTrue(result["calendar_years"][0]["equity_path_complete"])
        self.assertFalse(result["calendar_years"][0]["hourly_price_path_complete"])

    def test_global_preflight_fails_before_any_signal(self):
        with patch.object(b, "signal", side_effect=AssertionError("signal must not run")):
            with self.assertRaisesRegex(ValueError, "required_coverage"):
                b.analyze({}, {"registration_sha256": b.REGISTRATION_SHA256})

    def test_all_twelve_frozen_cases_on_full_synthetic_grid(self):
        template = dict(open=Decimal("100"), close=Decimal("100"), volume=Decimal("10"), trades=1)
        data = {at: template for at in range(b.ARCHIVE_START, b.ARCHIVE_END, b.HOUR)}
        provenance = dict(registration_sha256=b.REGISTRATION_SHA256,
                          source_missing_hour_epochs=[], quarantined_rows=[])
        report = b.analyze(data, provenance)
        self.assertEqual(sum(len(s["policies"]) for p in report["periods"].values() for s in p.values()), 12)
        self.assertFalse(report["later_period_positive_in_both_scenarios"])
        for name, costs in report["periods"].items():
            expected_days = len(b.schedule(*b.PERIODS[name]))
            for scenario in costs.values():
                self.assertEqual(scenario["policies"]["sma200"]["final_quote_units"], "10000")
                self.assertEqual(scenario["policies"]["cash"]["final_quote_units"], "10000")
                self.assertEqual(scenario["policies"]["buy_hold"]["closed_roundtrips"], 1)
                self.assertLess(Decimal(scenario["policies"]["buy_hold"]["final_quote_units"]), b.CAPITAL)
                self.assertEqual(len(scenario["policies"]["sma200"]["signals"]), expected_days)


class ArchiveAndFreezeTests(unittest.TestCase):
    def test_both_timestamp_units(self):
        for month in ("2024-12", "2025-01"):
            data, audit = b.decode_archive(zipped(archive_rows(month), month), month)
            self.assertEqual(len(data), 31 * 24)
            self.assertEqual(audit["quarantined_rows"], [])
            self.assertEqual(audit["missing_hour_epochs"], [])

    def test_missing_and_quarantined_rows_have_distinct_complete_inventory(self):
        rows = archive_rows("2024-12")
        missing, invalid = int(rows[20][0]) // 1000, int(rows[10][0]) // 1000
        rows[10][6] = str(int(rows[10][6]) + 1)
        rows.pop(20)
        data, audit = b.decode_archive(zipped(rows), "2024-12")
        self.assertEqual(audit["missing_hour_epochs"], [missing])
        self.assertEqual(audit["quarantined_rows"], [dict(month="2024-12", row_number=11,
                         hour_open_epoch=invalid, reason="noncanonical_close_clock")])
        self.assertNotIn(missing, data)
        self.assertNotIn(invalid, data)

    def test_bad_values_quarantined_without_prices_in_audit(self):
        for index, value in ((1, "NaN"), (3, "110"), (5, "-1"), (8, "2.5"), (9, "Infinity")):
            rows = archive_rows("2024-12")
            rows[5][index] = value
            _, audit = b.decode_archive(zipped(rows), "2024-12")
            self.assertEqual(len(audit["quarantined_rows"]), 1)
            self.assertNotIn("NaN", json.dumps(audit))
        rows[5] = rows[5][:3]
        _, audit = b.decode_archive(zipped(rows), "2024-12")
        self.assertEqual(audit["quarantined_rows"][0]["reason"], "invalid_column_count")

    def test_wrong_units_duplicates_reordering_and_ambiguous_identity_fail_globally(self):
        for mode in ("units", "duplicate", "reorder", "ambiguous"):
            rows = archive_rows("2025-01")
            if mode == "units":
                rows[0][0] = str(int(rows[0][0]) // 1000)
            elif mode == "duplicate":
                rows[10] = rows[9]
            elif mode == "reorder":
                rows[10], rows[11] = rows[11], rows[10]
            else:
                rows[10][0] = "not-a-clock"
            with self.subTest(mode=mode), self.assertRaises(ValueError):
                b.decode_archive(zipped(rows, "2025-01"), "2025-01")

    def test_duplicate_after_quarantine_is_still_global_failure(self):
        rows = archive_rows("2024-12")
        rows[10][6] = "0"
        rows[11][0] = rows[10][0]
        with self.assertRaisesRegex(ValueError, "duplicate"):
            b.decode_archive(zipped(rows), "2024-12")

    def test_extra_archive_member_rejected(self):
        with self.assertRaisesRegex(ValueError, "archive_members"):
            b.decode_archive(zipped(archive_rows("2024-12"), extra=True), "2024-12")

    def test_partial_manifest_rejected_before_file_reads(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "manifest.json"
            path.write_text(json.dumps(dict(schema=b.SCHEMA, complete=False, status="failed")))
            with self.assertRaisesRegex(ValueError, "incomplete_or_mismatched"):
                b.load_manifest(path)

    def test_receipt_required_and_pins_source_manifest_registration(self):
        with self.assertRaisesRegex(ValueError, "reviewed_freeze_required"):
            b.verify_freeze(None, None, None)
        with tempfile.TemporaryDirectory() as directory:
            receipt = Path(directory) / "freeze.json"
            manifest = Path(directory) / "manifest.json"
            manifest.write_text("{}")
            registration = Path(b.__file__).with_name("registration.json")
            value = dict(schema="btcusdt-sma200-source-freeze-v1", plan_sha256=b.REGISTRATION_SHA256,
                         source_sha256=b.source_hashes(), manifest_sha256=b.sha(manifest.read_bytes()),
                         independent_review_passed=True, synthetic_tests_passed=True)
            receipt.write_text(json.dumps(value))
            b.verify_freeze(receipt, registration, manifest)
            manifest.write_text('{"changed":true}')
            with self.assertRaisesRegex(ValueError, "stale_freeze"):
                b.verify_freeze(receipt, registration, manifest)
            manifest.write_text("{}")
            value["source_sha256"] = {}
            receipt.write_text(json.dumps(value))
            with self.assertRaisesRegex(ValueError, "stale_freeze"):
                b.verify_freeze(receipt, registration, manifest)

    def test_strict_json_and_bounded_file_reader(self):
        for raw in ('{"a":1,"a":2}', '{"a":NaN}'):
            with self.assertRaises(ValueError):
                b.strict_json(raw)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "fifo"
            os.mkfifo(path)
            with self.assertRaisesRegex(ValueError, "invalid_input_file"):
                b.read_regular(path, 1024)

    def test_file_reader_refuses_symlink(self):
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "target"
            target.write_bytes(b"verified contents")
            link = Path(directory) / "link"
            link.symlink_to(target)
            with self.assertRaises(OSError):
                b.read_regular(link, 1024)

    def test_file_reader_detects_same_length_change_with_restored_mtime(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "data"
            path.write_bytes(b"same length")
            before = path.stat()
            fields = {name: getattr(before, name) for name in
                      ("st_mode", "st_dev", "st_ino", "st_size", "st_mtime_ns", "st_ctime_ns")}
            fields["st_ctime_ns"] += 1
            # A write can preserve length and restore mtime, but cannot restore ctime.
            with patch.object(b.os, "fstat", side_effect=[before, SimpleNamespace(**fields)]):
                with self.assertRaisesRegex(ValueError, "input_changed"):
                    b.read_regular(path, 1024)

    def test_file_reader_detects_final_path_replacement(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "data"
            path.write_bytes(b"same length")
            before = path.stat()
            fields = {name: getattr(before, name) for name in
                      ("st_dev", "st_ino", "st_size", "st_mtime_ns", "st_ctime_ns")}
            fields["st_ino"] += 1
            with patch.object(Path, "lstat", return_value=SimpleNamespace(**fields)):
                with self.assertRaisesRegex(ValueError, "input_changed"):
                    b.read_regular(path, 1024)


if __name__ == "__main__":
    unittest.main()
