from contextlib import contextmanager
from decimal import Decimal
import hashlib
import json
from pathlib import Path
import socket
import tempfile
import unittest
from unittest import mock

from research.kraken_paper import worker as w, storage, lifecycle
from research.kraken_paper.tests.test_execution import EXPECTED, book, trades, trade
from research.kraken_paper.tests.test_lifecycle import Connection

START = 22000 * w.DAY


class Clock:
    def __init__(self, now=START):
        self.now, self.end = now, None
    def __call__(self):
        return {"wall_ns": self.now, "monotonic_ns": self.now - 1000}
    def advance(self, value):
        self.now += value
        if self.end is not None and self.now - 1000 >= self.end:
            raise lifecycle.EmergencyDeadline("test_deadline")
    def sleep(self, seconds):
        self.advance(round(seconds * w.SECOND))
    @contextmanager
    def guard(self, end):
        if self.end is not None:
            raise AssertionError("nested alarm")
        self.end = end
        if self.now - 1000 >= end:
            self.end = None
            raise lifecycle.EmergencyDeadline("test_deadline")
        try:
            yield
        finally:
            self.end = None


def ohlc(day, *, changed=None):
    rows = []
    for i in range(201):
        at = day // w.SECOND - (200 - i) * 86400
        price = "101" if at == START // w.SECOND - 86400 else "100"
        row = [at, price, price, price, price, price, "5", 2]
        if changed == at:
            row[6] = "6"  # Revised activity with unchanged close must taint mark.
        rows.append(row)
    return {"XXBTZUSD": rows, "last": day // w.SECOND}


class WorkerTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(mock.patch.object(socket.socket, "connect", side_effect=AssertionError("network forbidden")))
        self.enterContext(mock.patch.object(socket, "create_connection", side_effect=AssertionError("network forbidden")))
        self.tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.path = Path(self.tmp) / "evidence"
        self.clock = Clock()
        self.store = self.enterContext(storage.EvidenceStore.create(self.path, protocol_sha256=w.protocol_sha256(),
            source_mode="synthetic", study_start_ms=START // 1_000_000, clock=self.clock))
        self.requests = []
        self.bad_time = False
        self.changed = None
        self.worker = w.Worker(self.store, clock=self.clock, sleep=self.clock.sleep,
            fetch=self.fetch, guard=self.clock.guard)

    def fetch(self, kind, day, **_kwargs):
        self.requests.append(kind)
        before = self.clock()
        if kind == "time":
            result = {"unixtime": before["wall_ns"] // w.SECOND + (10 if self.bad_time else 0)}
        elif kind == "metadata":
            result = {"XXBTZUSD": {"base": "XXBT", "quote": "ZUSD", "altname": "XBTUSD",
                "wsname": "XBT/USD", "aclass_base": "currency", "aclass_quote": "currency",
                "lot": "unit", "lot_multiplier": 1, "status": "online", "lot_decimals": 8,
                "pair_decimals": 1, "ordermin": "0.0001", "costmin": "0.5", "tick_size": "0.1"}}
        else:
            result = ohlc(day, changed=self.changed)
        self.clock.advance(10_000_000)
        # Give durable local processing a real captured time after receipt.
        after = self.clock()
        self.clock.advance(2_000_000)
        return {"kind": kind, "url": "synthetic", "before": before, "after": after, "status": 200,
                "headers": {}, "raw": json.dumps({"error": [], "result": result}).encode(),
                "complete": True, "failure": None, "possible_unrecorded_bytes": False}

    def daily(self, index=0):
        job = self.worker.jobs[2 * index]
        self.clock.now = job.scheduled_ns
        return self.worker.run_job(job)

    def test_schedule_has_exact_fixed_daily_and_terminal_windows(self):
        jobs = w.schedule(START)
        self.assertEqual(len(jobs), 181)
        self.assertEqual(len(set(j.job_id for j in jobs)), 181)
        self.assertEqual(jobs[-1].window_start_ns, START + 89*w.DAY + 23*w.HOUR)
        self.assertTrue(all(jobs[i].scheduled_ns < jobs[i+1].scheduled_ns for i in range(180)))

    def test_daily_persisted_before_decision_and_replay_exact(self):
        result = self.daily()
        self.assertTrue(result["valid"], result)
        self.assertTrue(result["target_long"])
        self.assertEqual(self.requests, ["time", "metadata", "ohlc"])
        facts = w.normalized_facts(self.store, as_of_ns=self.clock.now)
        self.assertEqual(len(facts), 1)
        self.assertTrue(facts[0]["valid"])
        events = list(self.store.iter_events())
        kinds = [r["payload"].get("kind") for r in events if r["record_type"] == "event"]
        self.assertLess(kinds.index("native_input"), kinds.index("daily_decision"))
        restored = w.Worker(self.store, clock=self.clock)
        self.assertEqual(restored.decider.snapshot(), self.worker.decider.snapshot())
        self.assertFalse(restored._qualified)

    def test_late_claim_is_consumed_without_io_or_retry(self):
        job = self.worker.jobs[0]
        self.clock.now = job.scheduled_ns + w.SECOND
        self.assertEqual(self.worker.run_job(job)["status"], "missed")
        self.assertFalse(self.requests)
        with self.assertRaises(storage.JobAlreadyClaimed):
            self.worker.run_job(job)

    def test_time_failure_stops_fixed_chain_and_records_invalid_decision(self):
        self.bad_time = True
        result = self.daily()
        self.assertFalse(result["valid"])
        self.assertIsNone(result["target_long"])
        self.assertEqual(self.requests, ["time"])
        self.assertFalse(self.worker._qualified)

    def test_clock_step_is_rejected_before_io(self):
        # Separate wall and monotonic movement breaks the anchored mapping.
        raw = self.clock()
        self.worker.clock.validate(raw)
        with self.assertRaisesRegex(w.WorkerError, "clock_step"):
            self.worker.clock.validate({"wall_ns": raw["wall_ns"] + w.SECOND, "monotonic_ns": raw["monotonic_ns"]})
        with self.assertRaisesRegex(w.WorkerError, "poisoned"):
            self.worker.clock.validate(raw)
        self.assertFalse(self.requests)

    def test_restart_cannot_reuse_prior_process_clock_qualification(self):
        self.daily()
        self.store.close()
        self.store = self.enterContext(storage.EvidenceStore.open(self.path, protocol_sha256=w.protocol_sha256(),
            source_mode="synthetic", clock=self.clock))
        restored = w.Worker(self.store, clock=self.clock, connection_factory=mock.Mock())
        job = restored.jobs[1]
        self.clock.now = job.scheduled_ns
        self.assertEqual(restored.run_job(job)["status"], "failed")
        restored.connection_factory.assert_not_called()

    def test_report_exports_job_failure_and_respects_append_time_cutoff(self):
        self.daily()
        job = self.worker.jobs[1]
        self.clock.now = job.scheduled_ns
        append = self.worker._append

        def delayed_failure(event):
            if event["kind"] == "job_failed":
                self.clock.advance(w.SECOND)
            return append(event)

        with mock.patch.object(self.worker, "_append", side_effect=delayed_failure):
            result = self.worker.run_job(job)
        self.assertEqual(result["status"], "failed")
        failed = list(self.store.iter_events())[-1]
        before = w.build_report(self.store, as_of_ns=failed["appended_ns"] - 1)
        prior_job = before["diagnostics"]["jobs"][-1]
        self.assertEqual(prior_job["job_id"], job.job_id)
        self.assertEqual(prior_job["status"], "claimed")
        self.assertEqual(prior_job["events"], [])
        report = w.build_report(self.store, as_of_ns=failed["appended_ns"])
        diagnostic = report["diagnostics"]["jobs"][-1]
        self.assertEqual(diagnostic["status"], "failed")
        self.assertEqual(diagnostic["events"], [{"sequence": failed["sequence"],
            "sha256": failed["sha256"], "appended_ns": failed["appended_ns"],
            "payload": failed["payload"]}])
        self.assertEqual(diagnostic["events"][0]["payload"]["reason"], "public_transport_not_enabled")
        due = w.build_report(self.store, as_of_ns=job.window_start_ns + w.MINUTE)
        reference = due["diagnostics"]["references"][0]
        self.assertEqual(reference["financial_reference_status"], "unqualified")
        self.assertEqual(reference["full_window_coverage_status"], "missing")
        self.assertIsNone(reference["qualification_method"])

    def test_uncompleted_report_does_not_hide_late_marks_after_restart(self):
        self.daily()
        append = self.worker._append
        def interrupt(event):
            if event["kind"] == "job_finished":
                raise KeyboardInterrupt("synthetic crash before completion link")
            return append(event)
        with mock.patch.object(self.worker, "_append", side_effect=interrupt), self.assertRaises(KeyboardInterrupt):
            self.daily(1)
        before = w.normalized_facts(self.store, as_of_ns=self.clock.now)
        self.assertFalse(any(f["kind"] == "daily_mark" for f in before))
        self.store.close()
        self.store = self.enterContext(storage.EvidenceStore.open(self.path, protocol_sha256=w.protocol_sha256(),
            source_mode="synthetic", clock=self.clock))
        self.worker = w.Worker(self.store, clock=self.clock, sleep=self.clock.sleep, fetch=self.fetch, guard=self.clock.guard)
        self.daily(2)
        facts = w.normalized_facts(self.store, as_of_ns=self.clock.now)
        self.assertFalse(any(f["kind"] == "decision" and f["day_start_ns"] == START + w.DAY for f in facts))
        marks = [f for f in facts if f["kind"] == "daily_mark"]
        self.assertEqual([f["period_end_ns"] for f in marks], [START + w.DAY, START + 2*w.DAY])
        self.assertLess(marks[0]["observed_at_ns"], marks[0]["recorded_at_ns"])

    def test_revised_row_same_close_invalidates_prior_daily_mark(self):
        self.daily()
        self.daily(1)
        self.changed = START // w.SECOND
        self.daily(2)
        marks = [f for f in w.normalized_facts(self.store, as_of_ns=self.clock.now)
                 if f["kind"] == "daily_mark" and f["period_end_ns"] == START + w.DAY]
        self.assertEqual([mark["valid"] for mark in marks], [True, False])
        self.assertEqual(marks[0]["close"], "100")
        report = w.build_report(self.store, as_of_ns=self.clock.now)
        self.assertFalse(report["source_admission"])

    def execution_connection(self, job):
        window = job.window_start_ns
        self.clock.now = job.scheduled_ns
        events = []
        for req, channel in ((1, "instrument"), (2, "book"), (3, "trade")):
            result = {"channel": channel, "snapshot": req != 3}
            if req != 1:
                result["symbol"] = "BTC/USD"
            if req == 2:
                result["depth"] = 10
            events.append((self.clock.now, json.dumps({"method": "subscribe", "req_id": req, "success": True, "result": result})))
        events.append((self.clock.now, json.dumps({"channel": "instrument", "type": "snapshot", "data": {
            "pairs": [{"symbol": "BTC/USD", "base": "BTC", "quote": "USD", "status": "online", **EXPECTED}]}})))
        events.append((window - 59*w.SECOND, json.dumps(book(window - 59*w.SECOND))))
        events.append((window, json.dumps(book(window, kind="update"))))
        events.append((window, json.dumps(trades(trade(window)))))
        connection = Connection(self.clock, events)
        self.worker.connection_factory = lambda _limits: connection
        return connection

    def test_integrated_real_lifecycle_observer_store_and_accounting(self):
        self.worker.storage_limits_amendment = True
        self.daily()
        job = self.worker.jobs[1]
        window = job.window_start_ns
        self.execution_connection(job)
        result = self.worker.run_job(job)
        self.assertEqual(result["kind"], "execution_report", result)
        self.assertTrue(result["report"]["candidate"]["valid"], result)
        self.assertTrue(result["report"]["coverage_valid"], result)
        facts = w.normalized_facts(self.store, as_of_ns=self.clock.now)
        reference = [f for f in facts if f["kind"] == "reference"][0]
        self.assertLess(reference["recorded_at_ns"], window + w.MINUTE)
        self.assertEqual(reference["price"], "100.0")
        report = w.build_report(self.store, as_of_ns=self.clock.now)
        self.assertEqual(report["models"]["sma200/base"]["entries"], 1)
        self.assertEqual(report["models"]["buy_hold/base"]["entries"], 1)
        self.assertEqual(report["models"]["cash/base"]["entries"], 0)
        self.assertFalse(report["contemporaneous_validation"])
        diagnostics = report["diagnostics"]
        self.assertEqual(diagnostics["financial_reference_counts"],
                         {"qualified": 1, "unqualified": 0, "pending": 90})
        self.assertEqual(diagnostics["full_window_coverage_counts"], report["coverage"]["reference_counts"])
        reference = diagnostics["references"][0]
        self.assertEqual(reference["financial_reference_status"], "qualified")
        self.assertEqual(reference["qualification_method"], "completed_execution_report")
        self.assertEqual(reference["full_window_coverage_status"], "valid")
        job_diagnostic = diagnostics["jobs"][-1]
        self.assertEqual(job_diagnostic["job_id"], job.job_id)
        self.assertEqual(job_diagnostic["status"], "finished")
        retained = next(event for event in job_diagnostic["events"]
                        if event["payload"]["kind"] == "lifecycle_report")
        self.assertEqual(retained["payload"]["report"]["status"],
                         "lifecycle_complete_pending_source_validation")

    def test_budget_stop_preserves_valid_candidate_and_completed_failed_coverage(self):
        self.worker.storage_limits_amendment = True
        self.daily()
        job = self.worker.jobs[1]
        connection = self.execution_connection(job)
        original_check = self.store.check_collection_budget
        stop_at = job.window_start_ns + w.SECOND
        stopped_calls = []

        def fill_budget_before_next_receive():
            if self.clock.now >= stop_at:
                used = self.store._metadata[job.job_id]
                soft = storage.AMENDED_METADATA_BYTES - storage.FINALIZATION_METADATA_BYTES
                self.store.append({"synthetic_padding": "x" * (soft - used - 4096)})
                stopped_calls.append(len(connection.recv_calls))
            original_check()

        with mock.patch.object(self.store, "check_collection_budget", side_effect=fill_budget_before_next_receive):
            result = self.worker.run_job(job)
        self.assertEqual(result["kind"], "execution_report", result)
        self.assertTrue(result["report"]["candidate"]["valid"])
        self.assertFalse(result["report"]["coverage_valid"])
        self.assertEqual(len(connection.recv_calls), stopped_calls[0])
        rows = list(self.store.iter_events())
        events = [row["payload"] for row in rows if row["job_id"] == job.job_id and row["record_type"] == "event"]
        lifecycle_report = next(event["report"] for event in events if event.get("kind") == "lifecycle_report")
        self.assertEqual(lifecycle_report["failures"][0]["type"], "CollectionBudgetExceeded")
        self.assertEqual(events[-1]["kind"], "job_finished")
        facts = w.normalized_facts(self.store, as_of_ns=self.clock.now)
        reference = next(fact for fact in facts if fact["kind"] == "reference")
        self.assertTrue(reference["valid"])
        self.assertFalse(reference["coverage_valid"])
        self.assertIn(job.job_id, self.store.snapshot()["finalizing_jobs"])
        transition = next(row["sequence"] for row in rows
                          if row["job_id"] == job.job_id and row["record_type"] == "finalize_job")
        final_bytes = sum(len(storage._encode(row)) + 1 for row in rows if row["sequence"] >= transition)
        self.assertLess(final_bytes, 128 * 1024)
        report = w.build_report(self.store, as_of_ns=job.window_start_ns + w.MINUTE)
        reference_diagnostic = report["diagnostics"]["references"][0]
        self.assertEqual(reference_diagnostic["financial_reference_status"], "qualified")
        self.assertEqual(reference_diagnostic["full_window_coverage_status"], "invalid")
        diagnostic_events = report["diagnostics"]["jobs"][-1]["events"]
        retained = next(event for event in diagnostic_events if event["payload"]["kind"] == "lifecycle_report")
        self.assertEqual(retained["payload"]["report"], lifecycle_report)

    def test_budget_failure_between_blob_and_receipt_salvages_existing_blob_once(self):
        self.worker.storage_limits_amendment = True
        self.daily()
        job = self.worker.jobs[1]
        connection = self.execution_connection(job)
        original_append = self.store.append
        interrupted = []

        def stop_companion_receipt(event):
            if event.get("kind") == "websocket_receipt" and not interrupted:
                interrupted.append(event["raw_reference"])
                used = self.store._metadata[job.job_id]
                soft = storage.AMENDED_METADATA_BYTES - storage.FINALIZATION_METADATA_BYTES
                original_append({"synthetic_padding": "x" * (soft - used - 512)})
            return original_append(event)

        with mock.patch.object(self.store, "append", side_effect=stop_companion_receipt):
            result = self.worker.run_job(job)
        self.assertEqual(result["kind"], "execution_report", result)
        self.assertFalse(result["report"]["coverage_valid"])
        self.assertIsNone(result["report"]["candidate"])
        self.assertEqual(len(connection.recv_calls), 1)
        rows = [row for row in self.store.iter_events() if row["job_id"] == job.job_id]
        blobs = [row for row in rows if row["record_type"] == "blob"]
        self.assertEqual(len(blobs), 1)
        self.assertEqual(blobs[0]["payload"]["path"], interrupted[0]["path"])
        salvage = next(row["payload"] for row in rows if row["payload"].get("kind") == "interrupted_websocket_receipt")
        self.assertEqual(salvage["raw_reference"], interrupted[0])
        self.assertEqual(rows[-1]["payload"]["kind"], "job_finished")
        transition = next(row["sequence"] for row in rows if row["record_type"] == "finalize_job")
        self.assertLess(sum(len(storage._encode(row)) + 1 for row in rows
                            if row["sequence"] >= transition), 128 * 1024)

    def test_large_ordinary_failure_uses_reserved_finalization(self):
        self.worker.storage_limits_amendment = True
        job = self.worker.jobs[0]
        self.clock.now = job.scheduled_ns

        def exhaust(_job):
            soft = storage.AMENDED_METADATA_BYTES - storage.FINALIZATION_METADATA_BYTES
            self.store.append({"synthetic_padding": "x" * (soft - 2048)})
            self.store.append({"too_large": "x" * 4096})

        with mock.patch.object(self.worker, "_daily", side_effect=exhaust):
            result = self.worker.run_job(job)
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["error"], "CollectionBudgetExceeded")
        rows = list(self.store.iter_events())
        self.assertEqual(rows[-2]["record_type"], "finalize_job")
        self.assertEqual(rows[-1]["payload"]["kind"], "job_failed")
        self.assertFalse(self.requests)

    def test_fresh_claim_at_global_soft_limit_records_failure_without_source_io(self):
        hard_cap = storage.FINALIZATION_STUDY_BYTES
        with mock.patch.object(storage, "MAX_STUDY_BYTES", hard_cap):
            self.store.close()
            self.store = self.enterContext(storage.EvidenceStore.create(Path(self.tmp) / "global-boundary",
                protocol_sha256=w.protocol_sha256(), source_mode="synthetic",
                study_start_ms=START // 1_000_000, clock=self.clock))
            connection_factory = mock.Mock(side_effect=AssertionError("no source connection"))
            self.worker = w.Worker(self.store, clock=self.clock, sleep=self.clock.sleep,
                fetch=self.fetch, connection_factory=connection_factory, guard=self.clock.guard,
                storage_limits_amendment=True)
            job = self.worker.jobs[0]
            self.clock.now = job.scheduled_ns
            result = self.worker.run_job(job)
            self.assertEqual(result["status"], "failed")
            self.assertEqual(result["error"], "CollectionBudgetExceeded")
            self.assertFalse(self.requests)
            connection_factory.assert_not_called()
            rows = list(self.store.iter_events())
            self.assertEqual([row["record_type"] for row in rows], ["claim_job", "finalize_job", "event"])
            self.assertEqual(rows[-1]["payload"]["kind"], "job_failed")
            self.assertIn(job.job_id, self.store.claimed_jobs)
            self.assertLess(self.store.snapshot()["study_bytes"], hard_cap)
            with self.assertRaises(storage.JobAlreadyClaimed):
                self.worker.run_job(job)

    def test_truly_full_study_cannot_claim_or_start_source_io(self):
        self.worker.storage_limits_amendment = True
        self.clock.now = self.worker.jobs[0].scheduled_ns
        prefix = (self.path / "events.jsonl").read_bytes()
        with mock.patch.object(storage, "MAX_STUDY_BYTES", len(prefix)):
            with self.assertRaises(storage.StorageLimitExceeded):
                self.worker.run_job(self.worker.jobs[0])
        self.assertEqual((self.path / "events.jsonl").read_bytes(), prefix)
        self.assertFalse(self.store.claimed_jobs)
        self.assertFalse(self.requests)


if __name__ == "__main__":
    unittest.main()
