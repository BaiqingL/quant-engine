import contextlib
import hashlib
import io
import json
import os
from pathlib import Path
import socket
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

from research.kraken_paper import cli as c, storage


START = "2035-01-02T00:00:00Z"
RUNTIME = {"python": "synthetic exact Python runtime", "implementation": "CPython", "websockets": "17.4"}


class CliTests(unittest.TestCase):
    def setUp(self):
        self.tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.root = Path(self.tmp)
        self.repo = self.root / "repo"
        self.registration, self.evidence = self.root / "registration.json", self.root / "evidence"
        # The full fixture inventory exists before registration. Never edit real
        # source files or create a persistent dated study in these tests.
        paths = [str(path.relative_to(c.ROOT)) for path in (c.ROOT / "research/kraken_paper").rglob("*")
                 if path.is_file() and path.suffix in (".py", ".json")]
        for name in paths + list(c.TRANSITIVE):
            path = self.repo / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(("synthetic pinned file: " + name + "\n").encode())
        self.enterContext(mock.patch.object(c, "ROOT", self.repo))
        self.runtime = self.enterContext(mock.patch.object(c, "runtime", return_value=dict(RUNTIME)))
        self.now = c.utc_ns("2035-01-01T12:00:00Z")
        self.enterContext(mock.patch.object(c, "time", SimpleNamespace(time_ns=lambda: self.now)))
        self.enterContext(mock.patch.object(socket.socket, "connect", side_effect=AssertionError("network forbidden")))
        self.enterContext(mock.patch.object(socket, "create_connection", side_effect=AssertionError("network forbidden")))

    def register(self):
        return c.register(START, self.registration)

    def make_store(self, *, start_delta=0):
        registration, digest = c.load_registration(self.registration)
        return storage.EvidenceStore.create(self.evidence, protocol_sha256=digest,
            source_mode="unverified_external", study_start_ms=registration["study_start_ns"] // 1_000_000 + start_delta)

    def invoke(self, args):
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            status = c.main(args)
        return status, json.loads(output.getvalue())

    def test_register_freezes_full_inventory_runtime_and_fixed_dates(self):
        with mock.patch.object(c.worker, "Worker") as worker, mock.patch.object(c.http, "fetch") as fetch:
            status, result = self.invoke(["register", "--start", START, "--output", str(self.registration)])
            worker.assert_not_called(); fetch.assert_not_called()
        self.assertEqual(status, 0)
        registered, digest = c.load_registration(self.registration)
        self.assertEqual(digest, result["registration_sha256"])
        self.assertEqual(digest, hashlib.sha256(self.registration.read_bytes()).hexdigest())
        self.assertEqual(registered["runtime"], RUNTIME)
        self.assertEqual(registered["study_end_exclusive_ns"], registered["study_start_ns"] + 90*c.DAY)
        self.assertEqual(registered["terminal_window_start_ns"], registered["study_start_ns"] + 89*c.DAY + 23*c.DAY//24)
        for name in (*c.TRANSITIVE, "research/kraken_paper/cli.py", "research/kraken_paper/tests/test_cli.py",
                     "research/kraken_paper/worker_protocol.json"):
            self.assertIn(name, registered["source_pins"])
        self.assertFalse(result["source_admission"])
        self.assertFalse(result["contemporaneous_validation"])
        self.assertFalse(result["live_orders"])

    def test_registration_is_exclusive_and_fsynced_file_then_parent(self):
        real_sync, seen = os.fsync, []

        def sync(fd):
            seen.append(os.fstat(fd).st_ino)
            real_sync(fd)

        with mock.patch.object(c.os, "fsync", side_effect=sync):
            self.register()
        self.assertEqual(seen, [self.registration.stat().st_ino, self.root.stat().st_ino])
        before = self.registration.read_bytes()
        with self.assertRaises(FileExistsError):
            self.register()
        self.assertEqual(self.registration.read_bytes(), before)

    def test_invalid_nonfuture_nonmidnight_or_nonutc_start_does_not_write(self):
        for text in ("2035-01-01T00:00:00Z", "2035-01-02T00:00:01Z", "2035-01-02",
                     "2035-01-02T00:00:00-08:00", "2035-01-02T00:00:00.0000001Z"):
            with self.subTest(text=text), self.assertRaises(ValueError):
                c.register(text, self.registration)
            self.assertFalse(self.registration.exists())

    def test_registration_cannot_be_written_inside_source_inventory(self):
        with self.assertRaises(c.RegistrationError):
            c.register(START, self.repo / "research/kraken_paper/registration.json")

    def test_changed_source_or_inventory_rejected_before_activation(self):
        self.register()
        changed = self.repo / "research/kraken_source/validate.py"
        original = changed.read_bytes()
        changed.write_bytes(original + b"changed")
        with mock.patch.object(c.worker, "Worker") as worker, self.assertRaises(c.RegistrationError):
            c.run(self.registration, self.evidence, collect_public_data=True)
        worker.assert_not_called()
        self.assertFalse(self.evidence.exists())
        changed.write_bytes(original)
        (self.repo / "research/kraken_paper/extra.py").write_bytes(b"new source")
        with self.assertRaises(c.RegistrationError):
            c.load_registration(self.registration)

    def test_runtime_mismatch_rejects_registration(self):
        self.register()
        self.runtime.return_value = {**RUNTIME, "python": "different exact runtime"}
        with self.assertRaises(c.RegistrationError):
            c.load_registration(self.registration)

    def amendment(self):
        value = {"schema": "kraken-paper-source-amendment-v1",
                 "registration_sha256": hashlib.sha256(self.registration.read_bytes()).hexdigest(),
                 "created_at_ns": self.now, "reason": "Synthetic storage-capacity fix",
                 "source_pins": c.source_pins()}
        path = self.root / "source-amendment.json"
        path.write_text(json.dumps(value))
        return path, value

    def test_explicit_source_amendment_preserves_store_identity_and_claims(self):
        self.register()
        with self.make_store() as store:
            store.claim_job("previously-consumed")
        before = (self.evidence / "events.jsonl").read_bytes()
        changed = self.repo / "research/kraken_paper/storage.py"
        changed.write_bytes(changed.read_bytes() + b"capacity fix")
        amendment, _ = self.amendment()
        with self.assertRaises(c.RegistrationError):
            c.load_registration(self.registration)
        with mock.patch.object(c.worker, "Worker") as worker:
            result = c.run(self.registration, self.evidence, collect_public_data=True,
                           source_amendment=amendment)
            worker.return_value.run.assert_called_once()
        self.assertEqual(result["source_amendment_sha256"], hashlib.sha256(amendment.read_bytes()).hexdigest())
        self.assertEqual((self.evidence / "events.jsonl").read_bytes(), before)
        with storage.read_store(self.evidence) as store:
            self.assertIn("previously-consumed", store.claimed_jobs)
            self.assertEqual(store.header["protocol_sha256"], result["registration_sha256"])
        status, report = self.invoke(["report", "--registration", str(self.registration),
            "--evidence", str(self.evidence), "--as-of", START, "--source-amendment", str(amendment)])
        self.assertEqual(status, 0)
        self.assertEqual(report["source_amendment_sha256"], result["source_amendment_sha256"])

    def test_source_amendment_rejects_wrong_parent_clock_shape_and_inventory(self):
        self.register()
        amendment, value = self.amendment()
        invalid = [dict(value, registration_sha256="0" * 64),
                   dict(value, created_at_ns=self.now + 1),
                   dict(value, created_at_ns=True), dict(value, reason=" "),
                   dict(value, source_pins={}), dict(value, extra=True)]
        for supplied in invalid:
            with self.subTest(supplied=supplied.keys()):
                amendment.write_text(json.dumps(supplied))
                with mock.patch.object(c.worker, "Worker") as worker, self.assertRaises(c.RegistrationError):
                    c.run(self.registration, self.evidence, collect_public_data=True,
                          source_amendment=amendment)
                worker.assert_not_called()
                self.assertFalse(self.evidence.exists())

    def test_source_amendment_does_not_override_runtime_or_store_binding(self):
        self.register()
        with self.make_store(start_delta=86_400_000):
            pass
        amendment, _ = self.amendment()
        with mock.patch.object(c.worker, "Worker") as worker, self.assertRaises(c.RegistrationError):
            c.run(self.registration, self.evidence, collect_public_data=True, source_amendment=amendment)
        worker.assert_not_called()
        self.runtime.return_value = {**RUNTIME, "python": "changed runtime"}
        with self.assertRaises(c.RegistrationError):
            c.load_registration(self.registration, source_amendment=amendment)

    def test_executed_parent_initializer_and_required_crc_fixture_changes_reject(self):
        self.register()
        for name in ("research/__init__.py", "research/btc_paper/__init__.py",
                     "research/kraken_source/tests/fixtures/kraken_book_crc_reference.json"):
            with self.subTest(name=name):
                path = self.repo / name
                before = path.read_bytes()
                path.write_bytes(before + b"changed synthetic fixture")
                with self.assertRaises(c.RegistrationError):
                    c.load_registration(self.registration)
                path.write_bytes(before)
        c.load_registration(self.registration)

    def test_adding_previously_absent_source_initializer_rejects_registration(self):
        self.register()
        initializer = self.repo / "research/kraken_source/__init__.py"
        self.assertFalse(initializer.exists())
        initializer.write_bytes(b"# synthetic newly executed initializer\n")
        with self.assertRaises(c.RegistrationError):
            c.load_registration(self.registration)

    def test_run_without_explicit_flag_has_no_store_or_worker_side_effect(self):
        with mock.patch.object(c.storage.EvidenceStore, "create") as create, mock.patch.object(c.worker, "Worker") as worker:
            status, output = self.invoke(["run", "--registration", str(self.registration), "--evidence", str(self.evidence)])
            create.assert_not_called(); worker.assert_not_called()
        self.assertEqual(status, 1)
        self.assertIn("--collect-public-data", output["reason"])
        self.assertFalse(output["source_admission"])
        self.assertFalse(self.evidence.exists())

    def test_explicit_run_wires_public_transports_and_preserves_claims_on_later_reopen(self):
        self.register()
        with mock.patch.object(c.worker, "Worker") as worker:
            result = c.run(self.registration, self.evidence, collect_public_data=True)
            self.assertEqual(result["status"], "worker_returned")
            self.assertIs(worker.call_args.kwargs["fetch"], c.http.fetch)
            self.assertIs(worker.call_args.kwargs["connection_factory"], c.lifecycle.public_connection_factory)
            worker.return_value.run.assert_called_once()
        _, digest = c.load_registration(self.registration)
        with storage.EvidenceStore.open(self.evidence, protocol_sha256=digest, source_mode="unverified_external") as store:
            store.claim_job("consumed-job")
        self.now = c.utc_ns(START) + 2*c.DAY  # Future-at-creation check must not reject a restart.
        with mock.patch.object(c.worker, "Worker") as worker:
            c.run(self.registration, self.evidence, collect_public_data=True)
            worker.return_value.run.assert_called_once()
        with storage.read_store(self.evidence) as store:
            self.assertIn("consumed-job", store.claimed_jobs)

    def test_existing_store_start_binding_rejected_without_worker(self):
        self.register()
        with self.make_store(start_delta=86_400_000):
            pass
        with mock.patch.object(c.worker, "Worker") as worker, self.assertRaises(c.RegistrationError):
            c.run(self.registration, self.evidence, collect_public_data=True)
        worker.assert_not_called()

    def test_report_is_offline_readonly_and_binds_actual_or_explicit_asof(self):
        self.register()
        with self.make_store():
            pass
        before = (self.evidence / "events.jsonl").read_bytes()
        with mock.patch.object(c.worker, "Worker") as worker, \
             mock.patch.object(c.worker, "build_report", return_value={"report": "synthetic"}) as report:
            status, result = self.invoke(["report", "--registration", str(self.registration), "--evidence", str(self.evidence)])
            self.assertEqual(report.call_args.kwargs["as_of_ns"], self.now)
            self.assertFalse(result["source_admission"])
            self.assertEqual(status, 0)
            c.report(self.registration, self.evidence, as_of="2035-01-02T01:00:00Z")
            self.assertEqual(report.call_args.kwargs["as_of_ns"], c.utc_ns("2035-01-02T01:00:00Z"))
            worker.assert_not_called()
        self.assertEqual((self.evidence / "events.jsonl").read_bytes(), before)

    def test_checkpoint_cli_report_exports_readonly_job_diagnostics(self):
        self.register()
        with self.make_store() as store:
            store.claim_job("day-000-execution")
            failure = {"kind": "job_failed", "job_id": "day-000-execution",
                       "error_type": "WorkerError", "reason": "synthetic finalization failure"}
            store.append(failure)
        before = (self.evidence / "events.jsonl").read_bytes()
        status, report = self.invoke(["report", "--registration", str(self.registration),
            "--evidence", str(self.evidence), "--as-of", "2035-01-02T02:00:00Z"])
        self.assertEqual(status, 0)
        diagnostics = report["diagnostics"]
        self.assertEqual(diagnostics["schema"], "kraken-paper-report-diagnostics-v1")
        self.assertEqual(diagnostics["jobs"][0]["status"], "failed")
        self.assertEqual(diagnostics["jobs"][0]["events"][0]["payload"], failure)
        self.assertEqual(diagnostics["financial_reference_counts"],
                         {"qualified": 0, "unqualified": 1, "pending": 90})
        self.assertEqual((self.evidence / "events.jsonl").read_bytes(), before)

    def test_changed_registration_raw_hash_cannot_rebind_existing_evidence(self):
        self.register()
        with self.make_store():
            pass
        self.registration.chmod(0o600)
        self.registration.write_bytes(self.registration.read_bytes() + b"\n")
        with mock.patch.object(c.worker, "build_report") as report, self.assertRaises(c.RegistrationError):
            c.report(self.registration, self.evidence)
        report.assert_not_called()

    def test_registration_claiming_start_not_future_when_created_is_rejected(self):
        self.register()
        value = json.loads(self.registration.read_bytes())
        value["created_at_ns"] = value["study_start_ns"]
        self.registration.chmod(0o600)
        self.registration.write_text(json.dumps(value))
        with self.assertRaises(c.RegistrationError):
            c.load_registration(self.registration)

    def test_registration_reader_rejects_fifo_without_blocking_and_symlink(self):
        self.register()
        alias = self.root / "alias.json"
        alias.symlink_to(self.registration)
        with self.assertRaises(OSError):
            c.load_registration(alias)
        fifo = self.root / "fifo"
        os.mkfifo(fifo)
        with self.assertRaises(ValueError):
            c.load_registration(fifo)


class RuntimeTests(unittest.TestCase):
    def test_runtime_pins_exact_python_and_requires_17_4(self):
        with mock.patch.object(c.importlib.metadata, "version", return_value="17.4"):
            value = c.runtime()
        self.assertEqual(value["python"], c.sys.version)
        with mock.patch.object(c.importlib.metadata, "version", return_value="17.3"), self.assertRaises(c.RegistrationError):
            c.runtime()


if __name__ == "__main__":
    unittest.main()
