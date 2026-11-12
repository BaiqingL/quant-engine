"""Single-attempt scheduled research worker. No strategy tuning or orders.

Public transports are opt-in injections. Construction/replay/reporting never
connect to a service. A process restart consumes past claims and loses that
process's clock qualification; it cannot replay a missed execution window.
"""
from __future__ import annotations

from dataclasses import dataclass
from contextlib import nullcontext
from decimal import Decimal
import hashlib
import json
from pathlib import Path
import time

from research.kraken_paper import execution, http, ledger, lifecycle, native_daily, storage, reference_recovery
from research.kraken_source.validate import parse, metadata_pair, server_clock_evidence

SECOND = 1_000_000_000
MINUTE = 60 * SECOND
HOUR = 3600 * SECOND
DAY = 24 * HOUR
PROTOCOL_FILE = Path(__file__).with_name("worker_protocol.json")


class WorkerError(ValueError):
    pass


def digest(raw):
    return hashlib.sha256(raw).hexdigest()


def protocol_sha256():
    return digest(PROTOCOL_FILE.read_bytes())


def plain(value):
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, dict):
        return {key: plain(item) for key, item in value.items()}
    if isinstance(value, (tuple, list)):
        return [plain(item) for item in value]
    return value


@dataclass(frozen=True)
class Job:
    job_id: str
    kind: str
    day_start_ns: int
    scheduled_ns: int
    window_start_ns: int | None = None


def schedule(study_start_ns):
    if type(study_start_ns) is not int or study_start_ns < 201 * DAY or study_start_ns % DAY:
        raise WorkerError("invalid_study_start")
    jobs = []
    for index in range(90):
        day = study_start_ns + index * DAY
        jobs.append(Job(f"day-{index:03d}-rest", "rest", day, day + 5 * SECOND))
        jobs.append(Job(f"day-{index:03d}-execution", "execution", day, day + HOUR - 75 * SECOND, day + HOUR))
    day = study_start_ns + 89 * DAY
    jobs.append(Job("terminal-execution", "execution", day, day + 23 * HOUR - 75 * SECOND, day + 23 * HOUR))
    return tuple(jobs)


class ClockMonitor:
    def __init__(self, clock):
        self.clock = clock
        self.anchor = self.previous = None
        self.failed = False

    def validate(self, value):
        if self.failed:
            raise WorkerError("clock_monitor_poisoned")
        if (type(value) is not dict or set(value) != {"wall_ns", "monotonic_ns"}
                or any(type(item) is not int or item < 0 for item in value.values())):
            self.failed = True
            raise WorkerError("invalid_clock")
        if self.anchor is None:
            self.anchor = dict(value)
        if self.previous and any(value[key] < self.previous[key] for key in value):
            self.failed = True
            raise WorkerError("reversed_clock")
        delta = value["wall_ns"] - self.anchor["wall_ns"] - (value["monotonic_ns"] - self.anchor["monotonic_ns"])
        if abs(delta) > 250_000_000:
            self.failed = True
            raise WorkerError("wall_monotonic_clock_step")
        self.previous = dict(value)
        return dict(value)

    def __call__(self):
        return self.validate(self.clock())

    def monotonic_for(self, wall_ns):
        current = self()
        return current["monotonic_ns"] + wall_ns - current["wall_ns"]


def _rest_payload(record):
    if not record["complete"] or record["status"] != 200 or record["failure"]:
        raise WorkerError("incomplete_rest_response")
    payload = parse(record["raw"])
    if type(payload) is not dict or set(payload) != {"error", "result"} or payload["error"] != []:
        raise WorkerError("invalid_rest_envelope")
    return payload["result"]


class Worker:
    def __init__(self, store, *, clock=lifecycle.system_clock, sleep=time.sleep,
                 fetch=None, connection_factory=None, collect=lifecycle.collect,
                 guard=lifecycle.absolute_deadline, storage_limits_amendment=False):
        if type(storage_limits_amendment) is not bool:
            raise WorkerError("invalid_storage_limits_amendment")
        self.storage_limits_amendment = storage_limits_amendment
        self.store, self.clock, self.sleep = store, ClockMonitor(clock), sleep
        self.fetch, self.connection_factory = fetch, connection_factory
        self.collect, self.guard = collect, guard
        self.start = store.header["study_start_ms"] * 1_000_000
        self.mode = store.header["source_mode"]
        self.jobs = schedule(self.start)
        self.decider = native_daily.NativeDailyDecider(source_mode=self.mode)
        self.daily_reports, self._mark_versions, self._qualified = {}, {}, set()
        self._report_ack = None
        self._job_deadline_ns = None
        self._inside_collection = False
        self._restore()
        self.clock()

    def _restore(self):
        # Fully consume the authenticated stream before any write. No network or
        # decision repair; replay uses original raw bytes and original clocks.
        for row in self.store.iter_events():
            if row["record_type"] != "event":
                continue
            event = row["payload"]
            if event.get("kind") == "native_input":
                self.decider.decide(self.store.read_blob(event["raw_reference"]),
                    day_start_ms=event["day_start_ms"], received_at_ms=event["received_at_ms"],
                    decision_tick_ms=event["decision_tick_ms"])
            elif event.get("kind") == "daily_report":
                self.daily_reports[event["day_start_ns"]] = event
        for row in _completed_reports(self.store, as_of_ns=2**63 - 1):
            event = row["payload"]
            if event.get("kind") == "daily_report":
                self._mark_versions.update({str(mark["period_end_ns"]): mark["version"] for mark in event["marks"]})

    def _append(self, event):
        with self._storage_guard():
            ack = self.store.append(plain(event))
        self.clock.validate(ack["persisted_at"])
        return ack

    def _raw(self, raw, kind):
        with self._storage_guard():
            ack = self.store.store_blob(raw, kind)
        self.clock.validate(ack["persisted_at"])
        return ack

    def _storage_guard(self):
        if self._inside_collection or self._job_deadline_ns is None:
            return nullcontext()
        return self.guard(self._job_deadline_ns)

    def _finalize_storage(self):
        if self.storage_limits_amendment:
            with self._storage_guard():
                ack = self.store.begin_finalization()
            if ack is not None:
                self.clock.validate(ack["persisted_at"])

    def _wait(self, until):
        while True:
            now = self.clock()
            if now["wall_ns"] >= until:
                return now
            self.sleep(min(1.0, (until - now["wall_ns"]) / SECOND))

    def run_job(self, job):
        if job not in self.jobs:
            raise WorkerError("unregistered_job")
        now = self.clock()
        if now["wall_ns"] < job.scheduled_ns:
            raise WorkerError("job_not_due")
        wall_deadline = (job.day_start_ns + 65 * SECOND if job.kind == "rest"
                         else job.window_start_ns + 67 * SECOND)
        if now["wall_ns"] >= job.scheduled_ns + SECOND:
            wall_deadline = now["wall_ns"] + 5 * SECOND  # Missed-job metadata only.
        self._job_deadline_ns = now["monotonic_ns"] + wall_deadline - now["wall_ns"]
        with self._storage_guard():
            claim = self.store.claim_job(job.job_id, storage_policy=
                storage.STORAGE_POLICY if self.storage_limits_amendment else None)
        self.clock.validate(claim["persisted_at"])
        if self.clock()["wall_ns"] >= job.scheduled_ns + SECOND:
            self._finalize_storage()
            self._append({"kind": "job_missed", "job_id": job.job_id, "scheduled_ns": job.scheduled_ns})
            return {"status": "missed", "job_id": job.job_id}
        try:
            self._report_ack = None
            if self.storage_limits_amendment:
                self.store.check_collection_budget()
            report = self._daily(job) if job.kind == "rest" else self._execution(job)
        except Exception as error:
            # Storage failure poisons the writer: this append then also fails,
            # leaving the original claim consumed. There is no repair path.
            self._finalize_storage()
            self._append({"kind": "job_failed", "job_id": job.job_id, "error_type": type(error).__name__,
                          "reason": str(error)[:512]})
            return {"status": "failed", "job_id": job.job_id, "error": type(error).__name__}
        self._finalize_storage()
        self._append({"kind": "job_finished", "job_id": job.job_id, "report_ack": self._report_ack})
        return report

    def run(self):
        for job in self.jobs:
            if job.job_id in self.store.claimed_jobs:
                continue
            self._wait(job.scheduled_ns)
            self.run_job(job)

    def _daily(self, job):
        if self.fetch is None:
            raise WorkerError("public_transport_not_enabled")
        requests, errors, metadata, clock_evidence = [], [], None, None
        candidate, native_input = None, None
        for kind in ("time", "metadata", "ohlc"):
            if self.clock()["wall_ns"] >= job.day_start_ns + MINUTE:
                errors.append("decision_deadline_before_request")
                break
            if requests:
                self._wait(requests[-1]["after"]["wall_ns"] + SECOND)
            if self.clock()["wall_ns"] >= job.day_start_ns + MINUTE:
                errors.append("decision_deadline_after_spacing")
                break
            request_cutoff = self._job_deadline_ns - 5 * SECOND
            record = self.fetch(kind, job.day_start_ns, clock=self.clock,
                                guard=lambda end: self.guard(min(end, request_cutoff)))
            raw_ack = self._raw(record["raw"], "rest-" + kind)
            retained = {key: value for key, value in record.items() if key != "raw"}
            retained["raw_reference"] = raw_ack
            retained["absolute_request_cutoff_ns"] = request_cutoff
            self._append({"kind": "rest_response", "response": retained})
            requests.append(retained)
            try:
                payload = _rest_payload(record)
                if kind == "time":
                    if type(payload) is not dict or type(payload.get("unixtime")) is not int or payload["unixtime"] < 0:
                        raise WorkerError("invalid_server_time")
                    clock_evidence = server_clock_evidence(payload["unixtime"], record)
                    rtt = record["after"]["monotonic_ns"] - record["before"]["monotonic_ns"]
                    if not clock_evidence["zero_offset_compatible"] or not 0 <= rtt <= SECOND:
                        raise WorkerError("clock_not_qualified")
                    self._qualified.add(job.day_start_ns)
                elif kind == "metadata":
                    _pair, metadata = metadata_pair(payload)
                    metadata = plain(metadata)
                else:
                    rows = payload.get("XXBTZUSD") if type(payload) is dict else None
                    if (not isinstance(rows, list) or any(not isinstance(row, list) or not row
                        or type(row[0]) is not int or row[0] * SECOND > job.day_start_ns for row in rows)):
                        raise WorkerError("future_or_invalid_native_identity")
                    native_input = {"kind": "native_input", "raw_reference": raw_ack,
                        "day_start_ms": job.day_start_ns // 1_000_000,
                        "received_at_ms": record["after"]["wall_ns"] // 1_000_000,
                        "decision_tick_ms": self.clock()["wall_ns"] // 1_000_000}
                    self._append(native_input)
                    candidate = self.decider.decide(record["raw"], **{key: native_input[key]
                        for key in ("day_start_ms", "received_at_ms", "decision_tick_ms")})
            except (ValueError, KeyError, TypeError) as error:
                errors.append(f"{kind}:{type(error).__name__}:{str(error)[:160]}")
                # Preserve one fixed attempt. Failure in Time/metadata ends the
                # chain, never adding an adaptive fourth request.
                break
        valid = bool(candidate and candidate["status"] == "candidate_ready" and not errors
                     and job.day_start_ns in self._qualified and metadata is not None)
        decision = {"kind": "daily_decision", "day_start_ns": job.day_start_ns,
                    "candidate": candidate, "valid_candidate": valid, "errors": errors}
        ack = self._append(decision)
        linked = self._append({"kind": "decision_acknowledgement", "acknowledgement": ack,
                               "deadline_ns": job.day_start_ns + MINUTE})
        timely = job.day_start_ns <= linked["persisted_at"]["wall_ns"] < job.day_start_ns + MINUTE
        marks = []
        for observation in self.decider.snapshot()["observations"]:
            boundary = observation["period_end_exclusive_ms"] * 1_000_000
            if not self.start < boundary < self.start + 90 * DAY:
                continue
            version = digest(json.dumps(observation, sort_keys=True, separators=(",", ":")).encode())
            if self._mark_versions.get(str(boundary)) == version:
                continue
            good = observation["valid"] and not observation["revised"]
            marks.append({"period_end_ns": boundary, "version": version,
                "observed_at_ns": observation["first_received_at_ms"] * 1_000_000,
                "close": observation["normalized_row"][4] if good else None, "valid": good})
            self._mark_versions[str(boundary)] = version
        report = {"kind": "daily_report", "day_start_ns": job.day_start_ns,
                  "valid": valid and timely, "target_long": candidate["target_long"] if valid and timely else None,
                  "decision_ack": {**ack, "linked_ack": linked}, "marks": marks,
                  "metadata": metadata, "clock_evidence": clock_evidence, "errors": errors,
                  "source_mode": self.mode, "source_admission": False}
        self._report_ack = self._append(report)
        self.daily_reports[job.day_start_ns] = report
        return report

    def _execution(self, job):
        report = self.daily_reports.get(job.day_start_ns)
        if (report is None or report["metadata"] is None or job.day_start_ns not in self._qualified):
            raise WorkerError("missing_same_process_daily_metadata_or_clock_qualification")
        if self.connection_factory is None:
            raise WorkerError("public_transport_not_enabled")
        observer = execution.ExecutionObserver(window_start_ns=job.window_start_ns,
            expected_instrument=report["metadata"], decision_ack=report["decision_ack"],
            event_sink=self._append, source_mode=self.mode)
        cutoff = job.window_start_ns + MINUTE
        limits = lifecycle.Limits(observation_ns=135 * SECOND, cleanup_ns=5 * SECOND,
            max_payload_bytes=16 * 1024 * 1024, max_messages=20_000)
        persisted_sequences = set()
        raw_acknowledgements = {}

        def on_tick(clock):
            if self.storage_limits_amendment:
                self.store.check_collection_budget()
            observer.tick(clock)

        def on_record(record):
            raw_ack = self._raw(record["raw"], "websocket")
            raw_acknowledgements[record["sequence"]] = raw_ack
            metadata = {key: value for key, value in record.items() if key != "raw"}
            self._append({"kind": "websocket_receipt", "record": metadata, "raw_reference": raw_ack})
            persisted_sequences.add(record["sequence"])
            observer.consume({**record, "raw_ack": raw_ack})

        self._inside_collection = True
        try:
            receipt = self.collect(self.connection_factory, limits=limits, clock=self.clock, guard=self.guard,
                observation_cutoff_ns=self.clock.monotonic_for(cutoff), subscriptions=execution.SUBSCRIPTIONS,
                on_tick=on_tick, on_record=on_record)
        finally:
            self._inside_collection = False
        self._job_deadline_ns = min(self._job_deadline_ns, receipt["emergency_deadline_ns"] + 2 * SECOND)
        self._finalize_storage()
        # A hard interruption can retain an incomplete frame without invoking
        # the callback. Preserve those bytes too, without source interpretation.
        for record in receipt["records"]:
            if record["sequence"] not in persisted_sequences:
                raw_ack = raw_acknowledgements.get(record["sequence"])
                if raw_ack is None:
                    raw_ack = self._raw(record["raw"], "interrupted-websocket")
                self._append({"kind": "interrupted_websocket_receipt",
                    "record": {key: value for key, value in record.items() if key != "raw"}, "raw_reference": raw_ack})
        lifecycle_summary = {key: value for key, value in receipt.items() if key != "records"}
        self._append({"kind": "lifecycle_report", "report": lifecycle_summary})
        result = observer.finish(self.clock(), lifecycle_complete=
            receipt["status"] == "lifecycle_complete_pending_source_validation")
        result = {"kind": "execution_report", "report": result}
        self._report_ack = self._append(result)
        return result


def _completed_reports(store, *, as_of_ns):
    pending = {}
    for row in store.iter_events():
        if row["record_type"] != "event" or row["appended_ns"] > as_of_ns:
            continue
        if row["payload"].get("kind") in ("daily_report", "execution_report"):
            pending[row["sequence"]] = row
            continue
        if row["payload"].get("kind") != "job_finished":
            continue
        ack = row["payload"].get("report_ack")
        if not ack or ack["persisted_at"]["wall_ns"] > as_of_ns:
            continue
        report_row = pending.pop(ack["sequence"], None)
        if (report_row is None or report_row["job_id"] != row["job_id"]
                or ack["durable"] is not True
                or ack["event_sha256"] != execution.event_sha256(report_row["payload"])
                or ack["persisted_at"]["wall_ns"] > row["appended_ns"]):
            raise WorkerError("invalid_report_completion_link")
        yield report_row


def _facts_and_recovery(store, *, as_of_ns):
    facts = []
    reports = list(_completed_reports(store, as_of_ns=as_of_ns))
    for row in reports:
        payload, identity = row["payload"], row["sha256"]
        if payload.get("kind") == "daily_report":
            recorded = payload["decision_ack"]["linked_ack"]["persisted_at"]["wall_ns"]
            facts.append({"kind": "decision", "evidence_id": identity + "-decision", "recorded_at_ns": recorded,
                "day_start_ns": payload["day_start_ns"], "target_long": payload["target_long"], "valid": payload["valid"]})
            for mark in payload["marks"]:
                facts.append({"kind": "daily_mark", "evidence_id": identity + "-" + str(mark["period_end_ns"]),
                    "recorded_at_ns": recorded, **{key: mark[key] for key in ("period_end_ns", "observed_at_ns", "close", "valid")}})
        elif payload.get("kind") == "execution_report":
            report = payload["report"]
            candidate = report["candidate"]
            if candidate is None or candidate.get("linked_ack") is None:
                continue
            facts.append({"kind": "reference", "evidence_id": identity,
                "recorded_at_ns": candidate["linked_ack"]["persisted_at"]["wall_ns"],
                "window_start_ns": report["window_start_ns"], "observed_at_ns": candidate["observed_at_ns"],
                "price": candidate["price"] if candidate["valid"] else None,
                "valid": candidate["valid"], "coverage_valid": report["coverage_valid"]})
    completed_windows = {row["payload"]["report"]["window_start_ns"] for row in reports
                         if row["payload"].get("kind") == "execution_report"}
    recovered, audit = reference_recovery.recover_references(store, as_of_ns=as_of_ns,
                                                           completed_windows=completed_windows)
    return sorted(facts + recovered, key=lambda fact: fact["recorded_at_ns"]), audit


def normalized_facts(store, *, as_of_ns):
    """Prefer completed reports, with separately audited original-reference recovery."""
    return _facts_and_recovery(store, as_of_ns=as_of_ns)[0]


def _report_diagnostics(store, coverage, recovered, *, as_of_ns):
    """Describe financial qualification and retained job outcomes at the report cutoff."""
    start = store.header["study_start_ms"] * 1_000_000
    execution_jobs = {job.window_start_ns: job.job_id for job in schedule(start)
                      if job.kind == "execution"}
    recovery_by_window = {item["window_start_ns"]: item for item in recovered}
    financial_counts = {"qualified": 0, "unqualified": 0, "pending": 0}
    references = []
    for reference in coverage["references"]:
        window = reference["window_start_ns"]
        financial_valid = reference["financial_reference_valid"]
        if financial_valid:
            financial_status = "qualified"
            method = recovery_by_window.get(window, {}).get("kind", "completed_execution_report")
        else:
            financial_status = "pending" if reference["status"] == "pending" else "unqualified"
            method = None
        financial_counts[financial_status] += 1
        references.append({"job_id": execution_jobs[window], "window_start_ns": window,
            "financial_reference_status": financial_status,
            "financial_reference_valid": financial_valid, "qualification_method": method,
            "full_window_coverage_status": reference["status"]})

    jobs = {}
    terminal_status = {"job_finished": "finished", "job_failed": "failed", "job_missed": "missed"}
    diagnostic_kinds = {"lifecycle_report", "execution_failure", *terminal_status}
    for row in store.iter_events():
        if row["appended_ns"] > as_of_ns:
            continue
        job_id = row["job_id"]
        if row["record_type"] == "claim_job":
            jobs[job_id] = {"job_id": job_id, "status": "claimed", "claim_sequence": row["sequence"],
                "claim_sha256": row["sha256"], "claim_appended_ns": row["appended_ns"], "events": []}
            continue
        event = row["payload"]
        kind = event.get("kind")
        if row["record_type"] != "event" or kind not in diagnostic_kinds:
            continue
        job = jobs[job_id]
        job["events"].append({"sequence": row["sequence"], "sha256": row["sha256"],
            "appended_ns": row["appended_ns"], "payload": event})
        if kind in terminal_status:
            job["status"] = terminal_status[kind]
    return {"schema": "kraken-paper-report-diagnostics-v1",
        "as_of_semantics": "Retained job events use the journal append-time prefix and are examined offline. "
            "Financial qualification follows the completed-report and recovered-reference proofs.",
        "financial_reference_counts": financial_counts,
        "full_window_coverage_counts": dict(coverage["reference_counts"]),
        "references": references, "jobs": list(jobs.values())}


def build_report(store, *, as_of_ns):
    facts, recovered = _facts_and_recovery(store, as_of_ns=as_of_ns)
    report = ledger.build_report(facts,
        study_start_ns=store.header["study_start_ms"] * 1_000_000, as_of_ns=as_of_ns)
    report.update(source_mode=store.header["source_mode"], source_admission=False,
                  contemporaneous_validation=False, worker_protocol_sha256=protocol_sha256(),
                  accounting_recovery_amendment_sha256=reference_recovery.amendment_sha256(),
                  recovered_references=recovered,
                  diagnostics=_report_diagnostics(store, report["coverage"], recovered, as_of_ns=as_of_ns))
    return report
