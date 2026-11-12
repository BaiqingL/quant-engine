"""Mocked service lifecycle checks for supplemental offline diagnostics."""
import contextlib
import hashlib
import importlib
import io
import json
from pathlib import Path
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

from research.kraken_paper import cli


checkpoint = importlib.import_module("research.kraken_studies.20261111.ops.report_checkpoint_accounting_20261111")


class CheckpointDiagnosticTests(unittest.TestCase):
    def setUp(self):
        temporary = self.enterContext(tempfile.TemporaryDirectory())
        self.root = Path(temporary)
        (self.root / "reports").mkdir()
        self.amendment = self.root / "amendment.json"
        self.amendment.write_text("{}")
        for name, value in {"ROOT": self.root, "REGISTRATION": self.root / "registration.json",
            "AMENDMENT": self.amendment, "SOURCE": self.root / "original-source",
            "PYTHON": self.root / "runtime/bin/python", "FORWARD_FREEZE": self.root / "forward-freeze.json"}.items():
            self.enterContext(mock.patch.object(checkpoint, name, value))
        self.enterContext(mock.patch.object(checkpoint.sys, "path", list(checkpoint.sys.path)))
        self.as_of = checkpoint.stamp_ns("2026-11-12T02:00:00Z")
        self.enterContext(mock.patch.object(checkpoint.time, "time_ns", return_value=self.as_of + 1))
        self.enterContext(mock.patch.object(cli, "load_registration", return_value=({}, "a" * 64)))
        active = {"ActiveState": "active", "SubState": "running", "MainPID": "100", "InvocationID": "old",
            "ExecMainPID": "100", "ExecMainStartTimestampMonotonic": "10", "Result": "success",
            "ExecMainCode": "0", "ExecMainStatus": "0"}
        stopped = {**active, "ActiveState": "inactive", "SubState": "dead", "MainPID": "0",
                   "ExecMainCode": "2", "ExecMainStatus": "15"}
        resumed = {**active, "MainPID": "200", "ExecMainPID": "200", "InvocationID": "new"}
        self.enterContext(mock.patch.object(checkpoint, "state", side_effect=[active, stopped, stopped, resumed]))
        self.commands = []
        self.original_exit_code = 0
        self.enterContext(mock.patch.object(checkpoint.subprocess, "run", side_effect=self.run_command))

    def run_command(self, command, **kwargs):
        self.commands.append(command)
        if "research.kraken_paper.cli" in command:
            kwargs["stdout"].write(b'{"original": true}\n')
            return SimpleNamespace(returncode=self.original_exit_code)
        if "research.btc_cost_band_forward.forward" in command:
            Path(command[command.index("--output") + 1]).write_text('{"forward": true}\n')
        return SimpleNamespace(returncode=0)

    def run_checkpoint(self):
        with contextlib.redirect_stdout(io.StringIO()):
            checkpoint.main("daily", diagnostics_config=self.root / "config.json",
                            diagnostics_config_sha256="b" * 64)

    def receipt(self):
        return json.loads((self.root / "reports/daily-2026-11-12-receipt.json").read_bytes())

    def assert_normal_commands_and_restart(self):
        self.assertEqual(self.commands[0], ["systemctl", "--user", "stop", checkpoint.UNIT])
        self.assertIn("research.kraken_paper.cli", self.commands[1])
        self.assertIn("research.btc_cost_band_forward.forward", self.commands[2])
        self.assertEqual(self.commands[-1], ["systemctl", "--user", "start", checkpoint.UNIT])
        self.assertTrue(self.receipt()["restart_requested"])
        self.assertEqual(self.receipt()["post_worker_state"]["MainPID"], "200")

    def test_supplement_is_called_with_original_report_hash_then_worker_restarts(self):
        with mock.patch.object(checkpoint, "diagnostic_supplement", return_value={"status": "completed"}) as export:
            self.run_checkpoint()
        report = self.root / "reports/daily-2026-11-12-report.json"
        arguments = export.call_args.args
        self.assertEqual(arguments[2:5], ("daily-2026-11-12", self.as_of, report))
        self.assertEqual(arguments[5], hashlib.sha256(report.read_bytes()).hexdigest())
        self.assertEqual(self.receipt()["diagnostic_supplement"]["status"], "completed")
        self.assert_normal_commands_and_restart()

    def test_supplement_timeout_preserves_original_success_and_restart(self):
        error = subprocess.TimeoutExpired("synthetic diagnostic exporter", 90)
        with mock.patch.object(checkpoint, "diagnostic_supplement", side_effect=error):
            self.run_checkpoint()
        self.assertEqual(self.receipt()["diagnostic_supplement"],
                         {"status": "failed", "error_type": "TimeoutExpired"})
        self.assertEqual(self.receipt()["report_exit_code"], 0)
        self.assertEqual(self.receipt()["forward_report_exit_code"], 0)
        self.assert_normal_commands_and_restart()

    def test_original_failure_skips_supplement_and_preserves_restart(self):
        self.original_exit_code = 1
        with mock.patch.object(checkpoint, "diagnostic_supplement") as export:
            with self.assertRaisesRegex(RuntimeError, "checkpoint report"):
                self.run_checkpoint()
            export.assert_not_called()
        self.assertEqual(self.receipt()["diagnostic_supplement"]["status"], "skipped_original_report_failed")
        self.assert_normal_commands_and_restart()

    def test_configured_export_uses_diagnostic_source_and_binds_original_inputs(self):
        config = {"schema": "kraken-paper-diagnostic-checkpoint-config-v1",
            "source_directory": str(self.root / "diagnostic-source"),
            "source_amendment": str(self.root / "diagnostic-amendment.json"),
            "source_freeze": str(self.root / "diagnostic-freeze.json"), "source_freeze_sha256": "c" * 64}
        config_path = self.root / "config.json"
        raw = json.dumps(config).encode()
        config_path.write_bytes(raw)
        config_sha = hashlib.sha256(raw).hexdigest()
        output = self.root / "reports/daily-2026-11-12-diagnostics.json"
        output.write_text('{"status": "completed"}\n')
        summary = {"status": "completed", "original_report_sha256": "d" * 64,
                   "output_sha256": hashlib.sha256(output.read_bytes()).hexdigest()}
        with mock.patch.object(checkpoint.subprocess, "run", return_value=SimpleNamespace(
                returncode=0, stdout=json.dumps(summary))) as process:
            result = checkpoint.diagnostic_supplement(config_path, config_sha, "daily-2026-11-12",
                self.as_of, self.root / "original.json", "d" * 64)
        command = process.call_args.args[0]
        self.assertEqual(process.call_args.kwargs["cwd"], config["source_directory"])
        self.assertEqual(command[command.index("--collector-amendment") + 1], str(self.amendment))
        self.assertEqual(command[command.index("--report-amendment") + 1], config["source_amendment"])
        self.assertEqual(result["config_sha256"], config_sha)


if __name__ == "__main__":
    unittest.main()
