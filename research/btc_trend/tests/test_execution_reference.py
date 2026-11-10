import copy
import csv
from decimal import Decimal
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import zipfile

from research.btc_trend import backtest as b
from research.btc_trend import execution_reference as e


def original_row():
    return [str(e.TARGET * 1000), "100", "101", "99", "100", "10",
            "1628819999000", "1000", "2", "5", "500", "0"]


def minute_rows():
    return [[str(at * 1000), "100", "101", "99", "100", "10",
             str((at + 60) * 1000 - 1), "1000", "2", "5", "500", "0"]
            for at in range(e.DAY_START, e.DAY_START + b.DAY, 60)]


def zipped(rows):
    content, output = io.StringIO(), io.BytesIO()
    csv.writer(content).writerows(rows)
    with zipfile.ZipFile(output, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr(e.MEMBER, content.getvalue())
    return output.getvalue()


def reference():
    return {e.TARGET: dict(open=Decimal("100"), volume=Decimal("10"), trades=2,
                           amendment_sha256=e.AMENDMENT_SHA256)}


def bars():
    start = e.DAY_START - b.DAY
    return {at: dict(open=Decimal("100"), close=Decimal("100"), volume=Decimal("10"), trades=2)
            for at in range(start - 200 * b.DAY, start + 3 * b.DAY, b.HOUR)}


class MinuteValidationTests(unittest.TestCase):
    def test_exact_minute_and_equivalent_decimal_open_are_accepted(self):
        rows = minute_rows()
        rows[60][1] = "100.00000"
        refs, audit = e.validate_minute_archive(zipped(rows), original_row())
        self.assertEqual(refs, reference())
        self.assertTrue(audit["exact_open_equality"])
        self.assertFalse(audit["hourly_mark_repaired"])
        self.assertEqual(audit["missing_minute_epochs"], [])
        self.assertEqual(audit["non_target_row_defects"], [])
        self.assertEqual(audit["target_minute_open_ms"], 1628816400000)
        self.assertEqual(audit["target_minute_close_ms"], 1628816459999)
        self.assertNotIn("close", refs[e.TARGET])
        self.assertNotIn("high", refs[e.TARGET])

    def test_target_mismatch_clock_zero_activity_and_bad_ohlc_rejected(self):
        for field, value in ((1, "100.000000000000001"), (6, "1628816459000"),
                             (5, "0"), (8, "0"), (8, "2.1"), (3, "102"), (9, "NaN")):
            rows = minute_rows()
            rows[60][field] = value
            with self.subTest(field=field, value=value), self.assertRaises(ValueError):
                e.validate_minute_archive(zipped(rows), original_row())

    def test_only_exact_first_minute_can_satisfy_target(self):
        rows = minute_rows()
        rows.pop(60)
        with self.assertRaisesRegex(ValueError, "required_minute_absent"):
            e.validate_minute_archive(zipped(rows), original_row())

    def test_global_identity_errors_cannot_be_quarantined(self):
        for mode in ("duplicate", "wrong_units", "ambiguous", "outside_day"):
            rows = minute_rows()
            if mode == "duplicate":
                rows[11][0] = rows[10][0]
            elif mode == "wrong_units":
                rows[10][0] = str(int(rows[10][0]) * 1000)
            elif mode == "ambiguous":
                rows[10][0] = "unknown"
            else:
                rows[-1][0] = str((e.DAY_START + b.DAY) * 1000)
            with self.subTest(mode=mode), self.assertRaises(ValueError):
                e.validate_minute_archive(zipped(rows), original_row())

    def test_nontarget_defects_and_gaps_are_reported_without_prices(self):
        rows = minute_rows()
        rows[10][6] = "0"
        rows.pop(20)
        refs, audit = e.validate_minute_archive(zipped(rows), original_row())
        self.assertEqual(refs, reference())
        self.assertEqual(audit["missing_minute_epochs"], [e.DAY_START + 20 * 60])
        self.assertEqual(audit["non_target_row_defects"], [dict(row_number=11,
            minute_open_epoch=e.DAY_START + 10 * 60, reason="noncanonical_minute_close")])

    def test_minute_close_extreme_does_not_enter_execution_lookup(self):
        rows = minute_rows()
        refs, _ = e.validate_minute_archive(zipped(rows), original_row())
        rows[60][2], rows[60][4] = "100000", "90000"
        changed, _ = e.validate_minute_archive(zipped(rows), original_row())
        self.assertEqual(refs, changed)

    def test_original_hour_must_remain_exactly_quarantined_clock(self):
        original = original_row()
        original[6] = "1628819999999"
        with self.assertRaisesRegex(ValueError, "original_quarantined_row_identity"):
            e.validate_minute_archive(zipped(minute_rows()), original)


class AmendedLedgerTests(unittest.TestCase):
    def test_entry_exit_retained_long_cash_and_other_marks(self):
        start, end = e.DAY_START - b.DAY, e.DAY_START + 2 * b.DAY
        states = {"entry": ("100", "110", "100"), "exit": ("110", "90", "100"),
                  "retained_long": ("110", "120", "130"), "cash": ("100", "100", "100")}
        for state, closes in states.items():
            with self.subTest(state=state):
                full = bars()
                for day, close in enumerate(closes):
                    full[start + day * b.DAY - b.HOUR]["close"] = Decimal(close)
                other_gaps = [e.DAY_START + hour * b.HOUR for hour in (6, 7, 8, 9)]
                for gap in other_gaps:
                    del full[gap]
                sparse = copy.deepcopy(full)
                del sparse[e.TARGET]
                before = copy.deepcopy(sparse)
                baseline = b.simulate(full, start, end, "sma200", b.SLIPPAGE["base"])
                result = b.simulate(sparse, start, end, "sma200", b.SLIPPAGE["base"],
                    execution_references=reference(), gap_reasons={e.TARGET: "quarantined_invalid_row"})
                ledger = [{k: v for k, v in r.items() if k != "execution_reference_source"} for r in result["ledger"]]
                self.assertEqual(ledger, baseline["ledger"])
                self.assertEqual(result["daily_marks"], baseline["daily_marks"])
                self.assertEqual(result["signals"], baseline["signals"])
                self.assertEqual(result["fees_quote_units"], baseline["fees_quote_units"])
                self.assertEqual(result["exposed_hours"], baseline["exposed_hours"])
                self.assertEqual(result["final_quote_units"], baseline["final_quote_units"])
                self.assertEqual(sparse, before)
                target_gap = next(r for r in result["missing_hour_records"] if r["hour_open_epoch"] == e.TARGET)
                self.assertIsNone(target_gap["price"])
                self.assertEqual(target_gap["equity"] is None, state in {"entry", "retained_long"})
                self.assertEqual([r for r in result["missing_hour_records"] if r["hour_open_epoch"] != e.TARGET],
                                 baseline["missing_hour_records"])
                with self.assertRaisesRegex(ValueError, "required_coverage"):
                    b.simulate(sparse, start, end, "sma200", Decimal(0))

    def test_other_missing_execution_or_signal_reference_still_vetoes(self):
        start, end = e.DAY_START - b.DAY, e.DAY_START + 2 * b.DAY
        for missing in (start + b.HOUR, start - b.HOUR - 100 * b.DAY, end - b.HOUR):
            data = bars()
            del data[e.TARGET]
            del data[missing]
            with self.subTest(missing=missing), self.assertRaisesRegex(ValueError, "required_coverage"):
                b.simulate(data, start, end, "cash", Decimal(0), execution_references=reference())

    def test_arbitrary_or_repaired_hour_override_is_rejected(self):
        data = bars()
        with self.assertRaisesRegex(ValueError, "preserve_single_quarantined"):
            e.validate_lookup(data, reference())
        del data[e.TARGET]
        refs = reference()
        refs[e.TARGET + b.HOUR] = refs[e.TARGET]
        with self.assertRaisesRegex(ValueError, "preserve_single_quarantined"):
            e.validate_lookup(data, refs)

    def test_bad_override_activity_rejected_even_for_cash(self):
        data = bars()
        del data[e.TARGET]
        refs = reference()
        refs[e.TARGET]["trades"] = 0
        with self.assertRaisesRegex(ValueError, "invalid_execution_only_reference"):
            b.simulate(data, e.DAY_START - b.DAY, e.DAY_START + 2 * b.DAY, "cash", Decimal(0),
                       execution_references=refs)


class AmendmentFreezeTests(unittest.TestCase):
    def test_full_synthetic_provenance_chain_and_transport_rejections(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            hour_csv = io.StringIO()
            csv.writer(hour_csv).writerow(original_row())
            hour_bytes = hour_csv.getvalue().encode()
            hour_zip = io.BytesIO()
            with zipfile.ZipFile(hour_zip, "w", zipfile.ZIP_DEFLATED) as archive:
                archive.writestr("BTCUSDT-1h-2021-08.csv", hour_bytes)
            hour_path = root / "hour.zip"
            hour_path.write_bytes(hour_zip.getvalue())
            monthly_path = root / "monthly.json"
            monthly_path.write_text(json.dumps({"files": [{"month": "2021-08", "zip_path": str(hour_path)}]}))
            provenance = dict(manifest_sha256=b.sha(monthly_path.read_bytes()),
                registration_sha256=b.REGISTRATION_SHA256, source_missing_hour_epochs=[],
                quarantined_rows=[dict(month="2021-08", row_number=1, hour_open_epoch=e.TARGET,
                                       reason="noncanonical_close_clock")])
            coverage_path, recovery_path = root / "coverage.json", root / "recovery.json"
            coverage_path.write_text(json.dumps(dict(provenance=provenance, coverage={"passed": False})))
            recovery_path.write_text('{"recovery_succeeded":false}')
            plan = json.loads(Path(e.__file__).with_name("execution_reference_amendment.json").read_text())
            plan.update(original_monthly_manifest_sha256=provenance["manifest_sha256"],
                original_coverage_path=str(coverage_path), original_coverage_sha256=b.sha(coverage_path.read_bytes()),
                failed_daily_recovery_path=str(recovery_path), failed_daily_recovery_sha256=b.sha(recovery_path.read_bytes()))
            plan["target"].update(monthly_archive_sha256=b.sha(hour_path.read_bytes()),
                monthly_csv_sha256=b.sha(hour_bytes), original_row_sha256=e.row_hash(original_row()))
            plan_path = root / "amendment.json"
            plan_path.write_text(json.dumps(plan))
            synthetic_amendment_hash = b.sha(plan_path.read_bytes())
            minute_zip = zipped(minute_rows())
            zip_path, checksum_path = root / e.ZIP_NAME, root / (e.ZIP_NAME + ".CHECKSUM")
            zip_path.write_bytes(minute_zip)
            checksum_path.write_bytes((b.sha(minute_zip) + "  " + e.ZIP_NAME + "\n").encode())
            content = e.archive_content(minute_zip, e.MEMBER)
            minute_manifest = dict(schema="btc-minute-reference-fetch-v1", plan_sha256=synthetic_amendment_hash,
                reader_sha256=e.MINUTE_READER_SHA256, transport_sha256=e.TRANSPORT_SHA256,
                complete=True, failure=None, elapsed_seconds=1,
                actual_bytes=len(minute_zip) + checksum_path.stat().st_size,
                archive=dict(csv_member=e.MEMBER, csv_bytes=len(content), csv_sha256=b.sha(content)),
                requests=[dict(url=url, status=200, body_complete=True, failure=None, path=str(path),
                               bytes=path.stat().st_size, sha256=b.sha(path.read_bytes()))
                          for url, path in ((e.ZIP_URL + ".CHECKSUM", checksum_path), (e.ZIP_URL, zip_path))])
            minute_path = root / "minute.json"
            minute_path.write_text(json.dumps(minute_manifest))
            # The entire chain is fabricated; no historical archive enters this test.
            with patch.object(e, "AMENDMENT_SHA256", synthetic_amendment_hash):
                refs, audit = e.load_reference(plan_path, minute_path, monthly_path, {}, provenance)
                self.assertEqual(set(refs), {e.TARGET})
                self.assertTrue(audit["verified"])
                self.assertFalse(audit["original_v2_mandatory_coverage_passed"])
                changed_provenance = copy.deepcopy(provenance)
                changed_provenance["source_missing_hour_epochs"] = [e.TARGET + b.HOUR]
                with self.assertRaisesRegex(ValueError, "changed_hourly_gap_inventory"):
                    e.load_reference(plan_path, minute_path, monthly_path, {}, changed_provenance)
                for field, value in (("complete", False), ("reader_sha256", "unreviewed"),
                                     ("plan_sha256", "wrong"), ("elapsed_seconds", 61),
                                     ("actual_bytes", 1)):
                    changed = copy.deepcopy(minute_manifest)
                    changed[field] = value
                    minute_path.write_text(json.dumps(changed))
                    with self.subTest(field=field), self.assertRaises(ValueError):
                        e.load_reference(plan_path, minute_path, monthly_path, {}, provenance)
                for field, value in (("url", "https://elsewhere.invalid/"), ("status", 451),
                                     ("body_complete", False), ("sha256", "0" * 64)):
                    changed = copy.deepcopy(minute_manifest)
                    changed["requests"][1][field] = value
                    minute_path.write_text(json.dumps(changed))
                    with self.subTest(field=field), self.assertRaises(ValueError):
                        e.load_reference(plan_path, minute_path, monthly_path, {}, provenance)

    def test_optional_receipt_pins_both_inputs(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            receipt, monthly, minute = (root / name for name in ("freeze.json", "monthly.json", "minute.json"))
            monthly.write_text("{}")
            minute.write_text("{}")
            amendment = Path(e.__file__).with_name("execution_reference_amendment.json")
            registration = Path(e.__file__).with_name("registration.json")
            value = dict(schema="btcusdt-sma200-source-freeze-v1", plan_sha256=b.REGISTRATION_SHA256,
                source_sha256=b.source_hashes(), manifest_sha256=b.sha(monthly.read_bytes()),
                execution_reference_amendment_sha256=e.AMENDMENT_SHA256,
                minute_manifest_sha256=b.sha(minute.read_bytes()),
                independent_review_passed=True, synthetic_tests_passed=True)
            receipt.write_text(json.dumps(value))
            b.verify_freeze(receipt, registration, monthly, execution_reference_amendment=amendment,
                            minute_manifest=minute)
            with self.assertRaisesRegex(ValueError, "both_execution"):
                b.verify_freeze(receipt, registration, monthly, execution_reference_amendment=amendment)
            minute.write_text('{"changed":true}')
            with self.assertRaisesRegex(ValueError, "stale_freeze"):
                b.verify_freeze(receipt, registration, monthly, execution_reference_amendment=amendment,
                                minute_manifest=minute)
            with self.assertRaisesRegex(ValueError, "stale_freeze"):
                b.verify_freeze(receipt, registration, monthly)


if __name__ == "__main__":
    unittest.main()
