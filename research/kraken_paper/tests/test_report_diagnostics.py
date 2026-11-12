"""Synthetic report parity and immutable supplemental publication checks."""
from copy import deepcopy
from contextlib import redirect_stdout
import io
import json
import unittest
from unittest import mock

from research.kraken_paper import cli, report_diagnostics as diagnostics, storage
from research.kraken_paper.tests import test_cli as cli_fixtures


class DiagnosticExportTests(unittest.TestCase):
    def setUp(self):
        self.fixture = cli_fixtures.CliTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.fixture.register()
        self.root = self.fixture.root
        with self.fixture.make_store() as store:
            store.claim_job("day-000-execution")
            store.append({"kind": "job_failed", "job_id": "day-000-execution",
                          "error_type": "WorkerError", "reason": "synthetic finalization failure"})
        self.as_of = cli.utc_ns("2035-01-02T02:00:00Z")
        self.original = cli.report(self.fixture.registration, self.fixture.evidence,
                                   as_of="2035-01-02T02:00:00Z")
        self.original.pop("diagnostics")
        registration_sha = diagnostics.digest(self.fixture.registration.read_bytes())
        amendment = {"schema": "kraken-paper-source-amendment-v1", "created_at_ns": self.fixture.now,
            "registration_sha256": registration_sha, "reason": "diagnostic implementation",
            "source_pins": cli.source_pins()}
        self.report_amendment = self.root / "report-amendment.json"
        report_amendment_sha = self.write(self.report_amendment, amendment)
        self.collector_amendment = self.root / "collector-amendment.json"
        collector_amendment_sha = self.write(self.collector_amendment, {**amendment, "reason": "original collector"})
        self.original["source_amendment_sha256"] = collector_amendment_sha
        self.original_path = self.root / "original-report.json"
        self.output = self.root / "diagnostics.json"
        self.freeze = self.root / "freeze.json"
        freeze_sha = self.write(self.freeze, {"schema": "kraken-paper-diagnostic-source-freeze-v1",
            "collector_registration_sha256": registration_sha,
            "collector_source_amendment_sha256": collector_amendment_sha,
            "report_source_amendment_sha256": report_amendment_sha})
        self.arguments = {"registration_path": self.fixture.registration, "evidence_path": self.fixture.evidence,
            "collector_amendment_path": self.collector_amendment, "report_amendment_path": self.report_amendment,
            "freeze_path": self.freeze, "freeze_sha256": freeze_sha, "original_report_path": self.original_path,
            "original_report_sha256": self.write(self.original_path, self.original),
            "as_of_ns": self.as_of, "output_path": self.output}

    @staticmethod
    def write(path, value):
        raw = json.dumps(value, sort_keys=True).encode()
        path.write_bytes(raw)
        return diagnostics.digest(raw)

    def test_complete_export_binds_original_provenance_and_new_implementation(self):
        original_bytes = self.original_path.read_bytes()
        journal = self.fixture.evidence / "events.jsonl"
        journal_bytes = journal.read_bytes()
        result = diagnostics.export(**self.arguments)
        report = json.loads(self.output.read_bytes())
        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["output_sha256"], diagnostics.digest(self.output.read_bytes()))
        self.assertTrue(report["exact_report_parity"])
        self.assertEqual(report["collector_source_amendment_sha256"], self.original["source_amendment_sha256"])
        self.assertNotEqual(report["collector_source_amendment_sha256"], report["report_source_amendment_sha256"])
        self.assertEqual(report["report_source_pins"], cli.source_pins())
        self.assertEqual(report["original_report_sha256"], diagnostics.digest(original_bytes))
        self.assertEqual(report["diagnostics"]["jobs"][0]["events"][0]["payload"]["reason"],
                         "synthetic finalization failure")
        self.assertEqual(self.output.stat().st_mode & 0o777, 0o444)
        self.assertEqual(self.output.stat().st_nlink, 1)
        self.assertEqual(journal.read_bytes(), journal_bytes)
        self.assertEqual(self.original_path.read_bytes(), original_bytes)

    def test_command_line_exports_the_supplement(self):
        names = {"registration_path": "registration", "evidence_path": "evidence",
            "collector_amendment_path": "collector-amendment", "report_amendment_path": "report-amendment",
            "freeze_path": "freeze", "freeze_sha256": "freeze-sha256", "original_report_path": "original-report",
            "original_report_sha256": "original-report-sha256", "as_of_ns": "as-of-ns", "output_path": "output"}
        arguments = [argument for key, value in self.arguments.items() for argument in ("--" + names[key], str(value))]
        with redirect_stdout(io.StringIO()) as stdout:
            result = diagnostics.main(arguments)
        self.assertEqual(result, 0)
        self.assertEqual(json.loads(stdout.getvalue())["output_sha256"], diagnostics.digest(self.output.read_bytes()))

    def test_financial_coverage_recovery_and_json_type_mismatches_prevent_export(self):
        for field in ("models", "coverage", "recovered_references", "source_admission"):
            with self.subTest(field=field):
                changed = deepcopy(self.original)
                if field == "models":
                    changed[field]["cash/base"]["last_known_cash"] = "9999"
                elif field == "coverage":
                    changed[field]["reference_counts"]["missing"] = 0
                elif field == "recovered_references":
                    changed[field] = [{"price": "100"}]
                else:
                    changed[field] = 0  # JSON false and zero must remain distinct.
                self.arguments["original_report_sha256"] = self.write(self.original_path, changed)
                with self.assertRaisesRegex(ValueError, "original_report_parity_failed"):
                    diagnostics.export(**self.arguments)
                self.assertFalse(self.output.exists())

    def test_wrong_original_collector_binding_rejects_before_store_access(self):
        self.original["source_amendment_sha256"] = "0" * 64
        self.arguments["original_report_sha256"] = self.write(self.original_path, self.original)
        with mock.patch.object(storage, "read_store") as reader:
            with self.assertRaisesRegex(ValueError, "original_report_collector_binding"):
                diagnostics.export(**self.arguments)
            reader.assert_not_called()

    def test_changed_diagnostic_code_rejects_before_store_access(self):
        (self.fixture.repo / "research/kraken_paper/worker.py").write_text("changed implementation")
        with mock.patch.object(storage, "read_store") as reader:
            with self.assertRaisesRegex(cli.RegistrationError, "amended source inventory"):
                diagnostics.export(**self.arguments)
            reader.assert_not_called()

    def test_existing_output_is_preserved(self):
        diagnostics.export(**self.arguments)
        before = self.output.read_bytes()
        with self.assertRaises(FileExistsError):
            diagnostics.export(**self.arguments)
        self.assertEqual(self.output.read_bytes(), before)
        self.assertEqual(list(self.root.glob(".diagnostics-*")), [])


if __name__ == "__main__":
    unittest.main()
