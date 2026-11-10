import contextlib
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from research.btc_paper import __main__ as cli
from research.btc_paper.journal import Journal, read_journal


class OfflineCliTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.journal = self.root / "events.jsonl"

    def run_cli(self, *args):
        stdout, stderr = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            code = cli.main(list(map(str, args)))
        return code, stdout.getvalue(), stderr.getvalue()

    def initialize(self, mode="synthetic"):
        code, _, error = self.run_cli("init", "--journal", self.journal,
                                      "--start-utc", "2030-01-01", "--source-mode", mode)
        self.assertEqual(code, 0, error)

    def test_init_binds_start_and_source_without_overwrite(self):
        self.initialize()
        before = self.journal.read_bytes()
        header = read_journal(self.journal)["header"]
        self.assertEqual(header["study_start_ms"], cli.utc_start("2030-01-01"))
        self.assertEqual(header["source_mode"], "synthetic")
        code, _, _ = self.run_cli("init", "--journal", self.journal,
                                  "--start-utc", "2031-01-01", "--source-mode", "unverified_external")
        self.assertEqual(code, 2)
        self.assertEqual(self.journal.read_bytes(), before)

    def test_append_retains_assertion_separately_from_storage_clock(self):
        self.initialize("unverified_external")
        event = self.root / "event.json"
        payload = {"kind": "tick", "event_id": "asserted", "observed_at_ms": 1}
        event.write_text(json.dumps(payload))
        code, output, error = self.run_cli("append", "--journal", self.journal, "--event-json", event)
        self.assertEqual(code, 0, error)
        self.assertEqual(json.loads(output)["status"], "retained_not_market_validated")
        row = read_journal(self.journal)["records"][0]
        self.assertEqual(row["payload"], payload)
        self.assertGreater(row["appended_ns"], 1_000_000)

    def test_invalid_json_and_symlink_inputs_do_not_append(self):
        self.initialize()
        event = self.root / "event.json"
        event.write_text('{"kind":"tick","kind":"trade"}')
        before = self.journal.read_bytes()
        for path in (event, self.root / "link.json"):
            if path != event:
                path.symlink_to(event)
            self.assertEqual(self.run_cli("append", "--journal", self.journal,
                                          "--event-json", path)[0], 2)
        self.assertEqual(self.journal.read_bytes(), before)

    def test_protocol_change_rejected_before_journal_creation(self):
        with patch.object(cli, "PROTOCOL_SHA256", "0" * 64):
            code, _, _ = self.run_cli("init", "--journal", self.journal,
                                      "--start-utc", "2030-01-01", "--source-mode", "synthetic")
        self.assertEqual(code, 2)
        self.assertFalse(self.journal.exists())

    def test_report_from_late_start_never_becomes_live_evidence(self):
        self.initialize()
        event = self.root / "tick.json"
        event.write_text(json.dumps({"kind": "tick", "event_id": "late-start",
                                    "observed_at_ms": cli.utc_start("2030-04-01")}))
        self.assertEqual(self.run_cli("append", "--journal", self.journal, "--event-json", event)[0], 0)
        output = self.root / "report.json"
        code, _, error = self.run_cli("report", "--journal", self.journal, "--output", output)
        self.assertEqual(code, 0, error)
        result = json.loads(output.read_text())
        self.assertFalse(result["contemporaneous_validation"])
        self.assertFalse(result["daily_path_computed"])
        self.assertEqual(result["source_mode"], "synthetic")
        self.assertEqual(result["journal_evidence"]["event_count"], 1)
        self.assertEqual(result["protocol_sha256"], cli.PROTOCOL_SHA256)
        self.assertEqual(len(result["models"]), 6)
        prior = output.read_bytes()
        self.assertEqual(self.run_cli("report", "--journal", self.journal, "--output", output)[0], 2)
        self.assertEqual(output.read_bytes(), prior)

    def test_report_rejects_changed_journal_before_creating_output(self):
        self.initialize()
        with self.journal.open("ab") as out:
            out.write(b'{"unfinished":')
        output = self.root / "report.json"
        code, _, _ = self.run_cli("report", "--journal", self.journal, "--output", output)
        self.assertEqual(code, 2)
        self.assertFalse(output.exists())

    def test_optional_valuation_wrapper_preserves_same_core_financial_fields(self):
        from research.btc_paper.tests.test_replay import START, fixture
        with Journal.create(self.journal, protocol_sha256=cli.PROTOCOL_SHA256,
                            source_mode="synthetic", study_start_ms=START) as writer:
            for event in fixture(90).ordered():
                writer.append(event)
        base, extended = self.root / "base.json", self.root / "values.json"
        self.assertEqual(self.run_cli("report", "--journal", self.journal, "--output", base)[0], 0)
        code, _, error = self.run_cli("report", "--journal", self.journal,
                                      "--output", extended, "--with-valuations")
        self.assertEqual(code, 0, error)
        original = json.loads(base.read_text())
        result = json.loads(extended.read_text())
        self.assertEqual(result["core_replay"], original)
        self.assertFalse(result["contemporaneous_validation"])
        self.assertTrue(result["daily_path_computed"])
        self.assertFalse(result["core_replay"]["daily_path_computed"])
        self.assertEqual(result["valuation_protocol_sha256"], cli.VALUATION_PROTOCOL_SHA256)
        self.assertTrue(result["valuation"]["daily_path_computed"])

    def test_valuation_binding_failure_preserves_default_v1_compatibility(self):
        self.initialize()
        output = self.root / "with-values.json"
        with patch.object(cli, "VALUATION_PROTOCOL_SHA256", "0" * 64):
            code, _, _ = self.run_cli("report", "--journal", self.journal,
                                      "--output", output, "--with-valuations")
            self.assertEqual(code, 2)
            self.assertFalse(output.exists())
            self.assertEqual(self.run_cli("report", "--journal", self.journal,
                                          "--output", self.root / "base.json")[0], 0)


if __name__ == "__main__":
    unittest.main()
