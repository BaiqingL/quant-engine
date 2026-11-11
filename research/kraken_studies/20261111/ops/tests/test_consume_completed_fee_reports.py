"""Synthetic normal-entry publication, provenance and interrupted-run tests."""
from contextlib import redirect_stdout
import fcntl
import importlib
import io
import json
import multiprocessing
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from research.kraken_fee_replay import replay as fee
from research.kraken_fee_replay.tests.test_replay import source_report


consumer = importlib.import_module("research.kraken_studies.20261111.ops.consume_completed_fee_reports")
checkpoint = importlib.import_module("research.kraken_studies.20261111.ops.report_checkpoint_accounting_20261111")
FREEZE = Path(fee.__file__).with_name("source_freeze.json")


def write_json(path, value):
    path.write_bytes(consumer.serialized(value))


def fixture(directory, label="daily-2026-11-12", *, missing=()):
    scheduled = consumer.scheduled_ns(label)
    source = source_report({0: True}, as_of=scheduled, missing=missing)
    source["collector_source_amendment_sha256"] = "a" * 64
    raw = consumer.serialized(source)
    report = directory / (label + "-forward-report.json")
    report.write_bytes(raw)
    receipt = {
        "checkpoint": label, "scheduled_as_of": consumer.SCHEDULES[label],
        "registration_sha256": fee.COLLECTOR_SHA256, "source_amendment_sha256": "a" * 64,
        "forward_report_exit_code": 0, "forward_report_sha256": fee.digest(raw),
        "report_exit_code": 0, "report_sha256": "b" * 64,
        "clean_planned_stop": True, "restart_requested": label != "final",
        "source_admission": False, "live_orders": False,
        "finished_at_ns": scheduled + 2 * fee.SECOND,
    }
    receipt_path = directory / (label + "-receipt.json")
    write_json(receipt_path, receipt)
    return source, receipt, report, receipt_path, scheduled + 3 * fee.SECOND


def child_scan(directory, now, queue, ready=None):
    if ready is not None:
        ready.wait()
    with mock.patch("time.time_ns", return_value=now):
        queue.put(consumer.scan(directory, FREEZE))


class CompletedFeeConsumerTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.directory = Path(self.temporary.name)
        self.addCleanup(self.temporary.cleanup)

    def scan(self, now):
        with mock.patch("time.time_ns", return_value=now):
            return consumer.scan(self.directory, FREEZE)

    def outputs(self, label="daily-2026-11-12"):
        return (self.directory / (label + "-fee-report.json"),
                self.directory / (label + "-fee-receipt.json"))

    def test_normal_cli_preserves_source_as_of_coverage_and_unresolved_models(self):
        source, receipt, _, _, now = fixture(self.directory, missing=("r0",))
        with mock.patch("time.time_ns", return_value=now), redirect_stdout(io.StringIO()) as stdout:
            code = consumer.main(["--reports-dir", str(self.directory), "--fee-freeze", str(FREEZE)])
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(stdout.getvalue())["status"], "completed")
        output, output_receipt = self.outputs()
        report = json.loads(output.read_bytes())
        completed = json.loads(output_receipt.read_bytes())
        self.assertEqual(report["as_of_ns"], source["as_of_ns"])
        self.assertEqual(report["coverage"], source["coverage"])
        self.assertFalse(report["source_admission"])
        self.assertEqual(report["models"]["sma200/base"]["state"], "unresolved")
        self.assertEqual(completed["forward_report_sha256"], receipt["forward_report_sha256"])
        self.assertEqual(completed["fee_report_sha256"], fee.digest(output.read_bytes()))
        self.assertEqual(output.stat().st_nlink, 1)
        self.assertEqual(output.stat().st_mode & 0o777, 0o444)

    def test_idempotent_exact_rerun_preserves_both_bytes_and_syncs_directory(self):
        *_, now = fixture(self.directory)
        self.assertEqual(self.scan(now)["processed"][0]["disposition"], "created")
        paths = self.outputs()
        originals = [path.read_bytes() for path in paths]
        with mock.patch.object(consumer, "sync_directory", wraps=consumer.sync_directory) as sync:
            result = self.scan(now + 10 * fee.SECOND)
        self.assertEqual(result["processed"][0]["disposition"], "already_complete")
        self.assertEqual([path.read_bytes() for path in paths], originals)
        sync.assert_called_once_with(self.directory)

    def test_valid_historical_consumer_hash_is_preserved(self):
        *_, now = fixture(self.directory)
        self.scan(now)
        _, receipt_path = self.outputs()
        old = json.loads(receipt_path.read_bytes())
        old["consumer_source_sha256"] = "c" * 64
        receipt_path.chmod(0o600)
        write_json(receipt_path, old)
        original = receipt_path.read_bytes()
        self.assertEqual(self.scan(now + fee.SECOND)["status"], "completed")
        self.assertEqual(receipt_path.read_bytes(), original)

    def test_original_report_and_restart_failure_do_not_block_completed_forward(self):
        _, receipt, _, receipt_path, now = fixture(self.directory)
        receipt.update(report_exit_code=1, clean_planned_stop=False, restart_requested=False,
                       restart_error_type="RuntimeError", report_error_type="OSError")
        write_json(receipt_path, receipt)
        self.assertEqual(self.scan(now)["status"], "completed")
        result = json.loads(self.outputs()[1].read_bytes())
        self.assertEqual(result["checkpoint_operational_outcomes"]["report_exit_code"], 1)
        self.assertEqual(result["checkpoint_operational_outcomes"]["restart_error_type"], "RuntimeError")
        self.assertEqual(result["checkpoint_receipt_sha256"], fee.digest(receipt_path.read_bytes()))

    def test_final_inactive_worker_is_valid(self):
        _, receipt, _, receipt_path, now = fixture(self.directory, "final")
        receipt["clean_planned_stop"] = False
        write_json(receipt_path, receipt)
        self.assertEqual(self.scan(now)["status"], "completed")
        self.assertTrue(self.outputs("final")[0].exists())

    def test_report_before_receipt_crash_recovers_original_timestamp(self):
        *_, now = fixture(self.directory)
        publish = consumer.publish

        def interrupt_receipt(path, raw):
            if path.name.endswith("-fee-receipt.json"):
                raise OSError("synthetic interruption")
            return publish(path, raw)

        with mock.patch.object(consumer, "publish", side_effect=interrupt_receipt):
            self.assertEqual(self.scan(now)["status"], "failed")
        report_path, receipt_path = self.outputs()
        original = report_path.read_bytes()
        self.assertFalse(receipt_path.exists())
        result = self.scan(now + fee.SECOND)
        self.assertEqual(result["processed"][0]["disposition"], "recovered_receipt")
        self.assertEqual(report_path.read_bytes(), original)

    def test_receipt_rename_then_directory_sync_failure_retries_sync(self):
        *_, now = fixture(self.directory)
        sync = consumer.sync_directory
        calls = 0

        def fail_second(directory):
            nonlocal calls
            calls += 1
            if calls == 2:
                raise OSError("synthetic directory sync failure")
            return sync(directory)

        with mock.patch.object(consumer, "sync_directory", side_effect=fail_second):
            self.assertEqual(self.scan(now)["status"], "failed")
        self.assertTrue(all(path.exists() for path in self.outputs()))
        with mock.patch.object(consumer, "sync_directory", wraps=sync) as retried:
            self.assertEqual(self.scan(now + fee.SECOND)["status"], "completed")
        retried.assert_called_once_with(self.directory)

    def test_partial_and_conflicting_existing_report_are_preserved(self):
        *_, now = fixture(self.directory)
        report_path, receipt_path = self.outputs()
        for raw in (b'{"partial":', b'{"schema":"different"}\n'):
            report_path.write_bytes(raw)
            self.assertEqual(self.scan(now)["status"], "failed")
            self.assertEqual(report_path.read_bytes(), raw)
            self.assertFalse(receipt_path.exists())
            report_path.unlink()

    def test_conflicting_fee_receipt_and_receipt_only_are_rejected(self):
        *_, now = fixture(self.directory)
        self.scan(now)
        report_path, receipt_path = self.outputs()
        value = json.loads(receipt_path.read_bytes())
        value["forward_report_sha256"] = "d" * 64
        receipt_path.chmod(0o600)
        write_json(receipt_path, value)
        original = receipt_path.read_bytes()
        self.assertEqual(self.scan(now + fee.SECOND)["status"], "failed")
        self.assertEqual(receipt_path.read_bytes(), original)
        report_path.unlink()
        self.assertEqual(self.scan(now + fee.SECOND)["status"], "failed")
        self.assertFalse(report_path.exists())

    def test_typed_conflict_bool_does_not_equal_integer(self):
        *_, now = fixture(self.directory)
        self.scan(now)
        report_path, receipt_path = self.outputs()
        value = json.loads(report_path.read_bytes())
        value["source_admission"] = 0
        report_path.chmod(0o600)
        write_json(report_path, value)
        receipt_path.unlink()
        self.assertEqual(self.scan(now + fee.SECOND)["status"], "failed")
        self.assertFalse(receipt_path.exists())

    def test_failed_or_boolean_forward_exit_is_rejected(self):
        _, receipt, _, receipt_path, now = fixture(self.directory)
        for code in (1, None, False, "0"):
            receipt["forward_report_exit_code"] = code
            write_json(receipt_path, receipt)
            self.assertEqual(self.scan(now)["status"], "failed")
            self.assertFalse(self.outputs()[0].exists())

    def test_receipt_hash_schedule_registration_and_amendment_bindings(self):
        _, receipt, _, receipt_path, now = fixture(self.directory)
        modifications = (("checkpoint", "day30"), ("scheduled_as_of", "2026-11-12T03:00:00Z"),
                         ("registration_sha256", "f" * 64), ("source_amendment_sha256", "f" * 64),
                         ("forward_report_sha256", "f" * 64))
        for key, value in modifications:
            with self.subTest(key=key):
                modified = {**receipt, key: value}
                write_json(receipt_path, modified)
                self.assertEqual(self.scan(now)["status"], "failed")
                self.assertFalse(self.outputs()[0].exists())

    def test_invalid_source_object_does_not_block_other_completed_label(self):
        _, receipt, report_path, receipt_path, _ = fixture(self.directory)
        raw = b"[]"
        report_path.write_bytes(raw)
        receipt["forward_report_sha256"] = fee.digest(raw)
        write_json(receipt_path, receipt)
        *_, now = fixture(self.directory, "daily-2026-11-13")
        result = self.scan(now)
        self.assertEqual(result["status"], "failed")
        self.assertEqual(len(result["errors"]), 1)
        self.assertEqual(result["processed"][0]["checkpoint"], "daily-2026-11-13")

    def test_all_checkpoint_clock_orderings(self):
        source, receipt, report_path, receipt_path, now = fixture(self.directory)
        future = {**receipt, "finished_at_ns": now + 1}
        write_json(receipt_path, future)
        self.assertEqual(self.scan(now)["status"], "failed")
        write_json(receipt_path, receipt)
        source["computed_at_ns"] = receipt["finished_at_ns"] + 1
        raw = consumer.serialized(source)
        report_path.write_bytes(raw)
        receipt["forward_report_sha256"] = fee.digest(raw)
        write_json(receipt_path, receipt)
        self.assertEqual(self.scan(now)["status"], "failed")
        self.assertFalse(self.outputs()[0].exists())

    def test_malformed_nested_model_does_not_block_next_valid_checkpoint(self):
        source, receipt, report_path, receipt_path, _ = fixture(self.directory)
        source["models"]["sma200/base"] = []
        raw = consumer.serialized(source)
        report_path.write_bytes(raw)
        receipt["forward_report_sha256"] = fee.digest(raw)
        write_json(receipt_path, receipt)
        *_, now = fixture(self.directory, "daily-2026-11-13")
        result = self.scan(now)
        self.assertEqual(result["status"], "failed")
        self.assertEqual(len(result["errors"]), 1)
        self.assertEqual(result["errors"][0]["error_type"], "AttributeError")
        self.assertEqual(result["processed"][0]["checkpoint"], "daily-2026-11-13")
        self.assertFalse(self.outputs()[0].exists())

    def test_fee_computation_before_checkpoint_completion_rejects(self):
        *_, now = fixture(self.directory)
        evaluate = fee.evaluate

        def early_result(*args):
            result = evaluate(*args)
            result["computed_at_ns"] -= 2 * fee.SECOND
            return result

        with mock.patch.object(fee, "evaluate", side_effect=early_result):
            self.assertEqual(self.scan(now)["status"], "failed")
        self.assertFalse(self.outputs()[0].exists())

    def test_known_schedules_match_checkpoint_and_own_receipts_are_ignored(self):
        self.assertEqual(len(consumer.SCHEDULES), 89)
        for label in consumer.SCHEDULES:
            mode = "daily" if label.startswith("daily-") else label
            selected = checkpoint.checkpoint(mode, consumer.scheduled_ns(label))
            self.assertEqual(selected, (label, consumer.SCHEDULES[label]))
        for label in ("daily-2026-12-11", "daily-2027-02-08", "daily-2026-11-11", "unrelated"):
            (self.directory / (label + "-receipt.json")).write_text("not json")
        *_, now = fixture(self.directory)
        self.scan(now)
        result = self.scan(now + fee.SECOND)
        self.assertEqual(result["status"], "completed")
        self.assertEqual(len(result["processed"]), 1)
        self.assertEqual(len(result["ignored"]), 5)
        self.assertFalse(list(self.directory.glob("*-fee-fee-*")))

    def test_wrong_freeze_and_source_dependency_are_rejected_even_when_empty(self):
        wrong = self.directory / "freeze.json"
        wrong.write_text("{}")
        with self.assertRaises(ValueError):
            consumer.scan(self.directory, wrong)
        with mock.patch.object(fee, "source_hashes", return_value={}):
            with self.assertRaisesRegex(ValueError, "source_changed"):
                consumer.scan(self.directory, FREEZE)

    def test_atomic_publication_never_overwrites(self):
        path = self.directory / "published.json"
        consumer.publish(path, b"first")
        with self.assertRaises(FileExistsError):
            consumer.publish(path, b"second")
        self.assertEqual(path.read_bytes(), b"first")
        self.assertEqual(list(self.directory.glob(".fee-publication-*")), [])

    def test_real_concurrent_scanners_publish_one_consistent_pair(self):
        *_, now = fixture(self.directory)
        context = multiprocessing.get_context("fork")
        queue, ready = context.Queue(), context.Event()
        children = [context.Process(target=child_scan, args=(self.directory, now, queue, ready)) for _ in range(2)]
        for child in children:
            child.start()
        ready.set()
        results = [queue.get(timeout=10) for _ in children]
        for child in children:
            child.join(10)
            self.assertEqual(child.exitcode, 0)
        self.assertTrue(any(result["status"] == "completed" for result in results))
        self.assertTrue(all(result["status"] in ("completed", "busy") for result in results))
        self.assertEqual(sum(row["disposition"] == "created" for result in results for row in result["processed"]), 1)
        self.assertEqual(self.scan(now + fee.SECOND)["processed"][0]["disposition"], "already_complete")

    def test_busy_lock_has_no_output_side_effects(self):
        *_, now = fixture(self.directory)
        with (self.directory / consumer.LOCK_NAME).open("a") as handle:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.assertEqual(self.scan(now)["status"], "busy")
        self.assertFalse(self.outputs()[0].exists())

    def test_symlink_source_and_output_are_rejected(self):
        _, _, report_path, _, now = fixture(self.directory)
        target = self.directory / "original.json"
        report_path.rename(target)
        report_path.symlink_to(target)
        self.assertEqual(self.scan(now)["status"], "failed")
        report_path.unlink()
        target.rename(report_path)
        self.outputs()[0].symlink_to(report_path)
        self.assertEqual(self.scan(now)["status"], "failed")


if __name__ == "__main__":
    unittest.main()
