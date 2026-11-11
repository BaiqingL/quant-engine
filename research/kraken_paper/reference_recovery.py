"""Offline proof of an original durable reference whose final report was lost."""
from __future__ import annotations

from copy import deepcopy
import hashlib
from itertools import groupby
from pathlib import Path

from research.kraken_paper import execution as e, native_daily
from research.kraken_source.validate import metadata_pair, parse, read_file, server_clock_evidence

AMENDMENT = Path(__file__).with_name("accounting_recovery_amendment.json")


class RecoveryError(ValueError):
    pass


class _Selected(BaseException):
    pass


def require(value, reason):
    if not value:
        raise RecoveryError(reason)


def amendment_sha256():
    return hashlib.sha256(read_file(AMENDMENT, 65536)).hexdigest()


def _clock(row):
    return {"wall_ns": row["appended_ns"], "monotonic_ns": row["appended_monotonic_ns"]}


def _ack(ack, rows, enclosing):
    require(type(ack) is dict and type(ack.get("sequence")) is int, "ack_shape")
    row = rows.get(ack["sequence"])
    require(row is not None and row["sequence"] < enclosing["sequence"]
            and ack.get("durable") is True and ack.get("job_id") == row["job_id"] == enclosing["job_id"]
            and ack.get("chain_sha256") == row["sha256"]
            and ack.get("event_sha256") == e.event_sha256(row["payload"]), "ack_identity")
    at = e._clock(ack.get("persisted_at"))
    require(e._not_before(at, _clock(row)) and e._not_before(_clock(enclosing), at), "ack_clock")
    return row


def _one(rows, kind):
    found = [row for row in rows if row["payload"].get("kind") == kind]
    require(len(found) == 1, "unique_" + kind)
    return found[0]


def _daily(rows, store, decider):
    """A rejected signal can still have a qualified, durably acknowledged attempt."""
    indexed = {row["sequence"]: row for row in rows}
    inputs = [row for row in rows if row["payload"].get("kind") == "native_input"]
    replayed = None
    for row in inputs:
        event = row["payload"]
        blob = _ack(event["raw_reference"], indexed, row)
        require(blob["record_type"] == "blob" and blob["payload"]["kind"] == "rest-ohlc", "native_blob")
        responses = [item for item in rows if item["payload"].get("kind") == "rest_response"
                     and item["payload"]["response"].get("kind") == "ohlc"]
        require(len(responses) == 1 and responses[0]["sequence"] < row["sequence"], "native_response")
        response = responses[0]["payload"]["response"]
        require(response["raw_reference"] == event["raw_reference"]
                and _ack(response["raw_reference"], indexed, responses[0]) == blob
                and response["complete"] is True and response["status"] == 200
                and response["failure"] is None and response["possible_unrecorded_bytes"] is False
                and response["after"]["wall_ns"] // 1_000_000 == event["received_at_ms"]
                and event["decision_tick_ms"] <= row["appended_ns"] // 1_000_000, "native_receipt_binding")
        replayed = decider.decide(store.read_blob(event["raw_reference"]), **{key: event[key]
            for key in ("day_start_ms", "received_at_ms", "decision_tick_ms")})
    report_row = _one(rows, "daily_report")
    finished = _one(rows, "job_finished")
    require(_ack(finished["payload"]["report_ack"], indexed, finished) == report_row, "daily_completion")
    report = report_row["payload"]
    index = (report["day_start_ns"] - store.header["study_start_ms"] * 1_000_000) // e.DAY
    require(rows[0]["record_type"] == "claim_job" and rows[0]["job_id"] == f"day-{index:03d}-rest"
            and 0 <= index < 90, "daily_job_identity")
    ack = report["decision_ack"]
    decision = _ack(ack, indexed, report_row)
    link = _ack(ack["linked_ack"], indexed, report_row)
    require(decision["payload"]["kind"] == "daily_decision"
            and link["payload"]["kind"] == "decision_acknowledgement"
            and link["payload"]["acknowledgement"] == {key: value for key, value in ack.items() if key != "linked_ack"}
            and _ack(link["payload"]["acknowledgement"], indexed, link) == decision, "daily_binding")
    day = report["day_start_ns"]
    require(decision["payload"]["day_start_ns"] == day and link["payload"]["deadline_ns"] == day + e.MINUTE
            and day <= ack["linked_ack"]["persisted_at"]["wall_ns"] < day + e.MINUTE
            and decision["payload"]["candidate"] == replayed, "daily_attempt")
    responses = [row for row in rows if row["payload"].get("kind") == "rest_response"]
    checks = {}
    for row in responses:
        record = row["payload"]["response"]
        kind = record["kind"]
        require(kind not in checks, "duplicate_rest_response")
        checks[kind] = record
        if kind not in ("time", "metadata"):
            continue
        blob = _ack(record["raw_reference"], indexed, row)
        require(blob["record_type"] == "blob" and blob["payload"]["kind"] == "rest-" + kind
                and record["complete"] is True and record["status"] == 200
                and record["failure"] is None and record["possible_unrecorded_bytes"] is False, "rest_transport")
        payload = parse(store.read_blob(record["raw_reference"]))
        require(type(payload) is dict and set(payload) == {"error", "result"} and payload["error"] == [], "rest_envelope")
        if kind == "time":
            at = payload["result"]["unixtime"]
            require(type(at) is int and at >= 0, "server_time")
            evidence = server_clock_evidence(at, record)
            require(evidence == report["clock_evidence"] and evidence["zero_offset_compatible"]
                    and 0 <= record["after"]["monotonic_ns"] - record["before"]["monotonic_ns"] <= e.SECOND,
                    "clock_qualification")
        else:
            _, metadata = metadata_pair(payload["result"])
            require(e._jsonable(metadata) == report["metadata"], "metadata_mismatch")
    require("time" in checks and "metadata" in checks, "missing_rest_qualification")
    return {"report": report, "row": report_row, "clock_anchor": checks["time"]["before"]}


def _completion(rows, indexed, reference, link):
    """Prefer retained exact receipts, otherwise bound by the next receive's storage."""
    for row in rows:
        event = row["payload"]
        candidate = None
        if event.get("kind") == "execution_finish":
            candidate = event.get("candidate")
        elif event.get("kind") == "execution_report":
            candidate = event["report"].get("candidate")
        if not candidate or not candidate.get("linked_ack"):
            continue
        require(candidate["valid"] is True and not candidate["errors"], "retained_invalid_candidate")
        require(_ack(candidate["ack"], indexed, row) == reference
                and _ack(candidate["linked_ack"], indexed, row) == link, "retained_candidate_ack")
        for key in ("raw_sequence", "raw_sha256", "row_index", "observed_at_ns", "source_time_ns", "price", "trade_id"):
            require(candidate[key] == reference["payload"]["candidate"][key], "retained_candidate_changed")
        return {"kind": "exact_retained_ack", "actual_link_post_fsync_ns": candidate["linked_ack"]["persisted_at"]["wall_ns"],
            "completion_lower_bound_ns": link["appended_ns"],
            "completion_upper_bound_ns": candidate["linked_ack"]["persisted_at"]["wall_ns"],
            "proof_sequences": [row["sequence"]], "exact_ack": candidate["linked_ack"]}
    followers = [row for row in rows if row["sequence"] > link["sequence"] and row["record_type"] == "blob"]
    require(followers, "missing_completion_bound")
    blob = followers[0]
    require(blob["payload"]["kind"] == "websocket" and blob["job_id"] == link["job_id"], "follower_identity")
    receipts = [row for row in rows if row["payload"].get("kind") == "websocket_receipt"
                and row["payload"]["raw_reference"].get("sequence") == blob["sequence"]]
    require(len(receipts) == 1, "follower_receipt")
    receipt = receipts[0]
    require(_ack(receipt["payload"]["raw_reference"], indexed, receipt) == blob, "follower_ack")
    record = receipt["payload"]["record"]
    before, after, stored = e._clock(record["before"]), e._clock(record["after"]), e._clock(blob["payload"]["stored_at"])
    require(record["complete"] is True and record["truncated"] is False
            and record["sequence"] > reference["payload"]["candidate"]["raw_sequence"]
            and record["sha256"] == blob["payload"]["sha256"] and record["bytes"] == blob["payload"]["bytes"]
            and e._not_before(before, _clock(link)) and e._not_before(after, before)
            and e._not_before(stored, after) and e._not_before(_clock(blob), stored), "follower_clock_or_shape")
    return {"kind": "storage_owned_completion_upper_bound", "actual_link_post_fsync_ns": None,
        "completion_lower_bound_ns": link["appended_ns"], "completion_upper_bound_ns": stored["wall_ns"],
        "proof_sequences": [blob["sequence"], receipt["sequence"]]}


class _ProofObserver(e.ExecutionObserver):
    """Reuse source semantics while checking stored events, without simulated fsync receipts."""
    def __init__(self, rows, reference, completion, **kwargs):
        super().__init__(event_sink=lambda _event: None, **kwargs)
        self.rows = {row["sequence"]: row for row in rows}
        self.derived = iter(row for row in rows if row["sequence"] <= reference["sequence"] + 1
                            and row["payload"].get("schema") == "kraken-paper-execution-event-v1")
        self.reference, self.completion = reference, completion
        self.last_emitted = None

    def _emit(self, kind, **payload):
        row = next(self.derived)
        expected = {"schema": "kraken-paper-execution-event-v1", "kind": kind,
            "contract_sha256": e.CONTRACT_SHA256, "source_mode": self.mode,
            "venue": "kraken_spot", "symbol": "BTC/USD", "execution_venue": "international",
            "window_start_ns": self.start, "window_end_ns": self.end, **deepcopy(payload)}
        require(row["payload"] == expected, "derived_event_mismatch")
        self._advance(_clock(row))  # This remains an append clock, with no receipt claim.
        self.last_emitted = row
        return row

    def _critical(self, kind, payload, deadline):
        row = self._emit(kind, **payload)
        link = self.rows.get(row["sequence"] + 1)
        require(link is not None and link["payload"].get("kind") == "execution_acknowledgement", "missing_critical_link")
        ack = link["payload"]["acknowledgement"]
        require(_ack(ack, self.rows, link) == row, "critical_ack")
        self._accept_ack(ack, hash_field="event_sha256", expected=e.event_sha256(row["payload"]))
        self._emit("execution_acknowledgement", acknowledged_kind=kind, acknowledgement=ack, deadline_ns=deadline)
        if kind == "execution_arm":
            linked = self.reference["payload"]["arm_linked_ack"]
            require(_ack(linked, self.rows, self.reference) == link, "arm_link_ack")
            self._accept_ack(linked, hash_field="event_sha256", expected=e.event_sha256(link["payload"]))
            return ack, linked, linked["persisted_at"]["wall_ns"] < deadline
        require(row == self.reference, "different_selected_reference")
        # The observer needs a completion object, not an invented historical receipt.
        return ack, deepcopy(self.completion), self.completion["completion_upper_bound_ns"] < deadline

    def _trade(self, row, index, ref):
        super()._trade(row, index, ref)
        if self.candidate is not None and self.candidate["valid"]:
            raise _Selected()  # Stop before processing any later row in the same batch.


def _recover(rows, context, store):
    reference = _one(rows, "execution_reference")
    event = reference["payload"]
    window = event["window_start_ns"]
    start = store.header["study_start_ms"] * 1_000_000
    day_index, hour = divmod(window - start, e.DAY)
    job = "terminal-execution" if day_index == 89 and hour == 23 * 3600 * e.SECOND else f"day-{day_index:03d}-execution"
    require(0 <= day_index < 90 and (hour == 3600 * e.SECOND or job == "terminal-execution")
            and rows[0]["record_type"] == "claim_job" and rows[0]["job_id"] == job, "execution_job_identity")
    indexed = {row["sequence"]: row for row in rows}
    link = indexed.get(reference["sequence"] + 1)
    require(link is not None and event["validation_passed"] is True, "unproved_reference")
    completion = _completion(rows, indexed, reference, link)
    require(window <= completion["completion_lower_bound_ns"] <= completion["completion_upper_bound_ns"] < window + e.MINUTE,
            "late_completion")
    anchor = context["clock_anchor"]
    previous = context["report"]["decision_ack"]["linked_ack"]["persisted_at"]
    for row in rows:
        at = _clock(row)
        require(e._not_before(at, previous), "journal_clock_order")
        require(abs(at["wall_ns"] - anchor["wall_ns"] - at["monotonic_ns"] + anchor["monotonic_ns"]) <= 250_000_000,
                "clock_qualification_lost")
        previous = at
        if row["sequence"] >= link["sequence"]:
            break
    completion_clock = (completion["exact_ack"]["persisted_at"] if "exact_ack" in completion
                        else indexed[completion["proof_sequences"][0]]["payload"]["stored_at"])
    require(abs(completion_clock["wall_ns"] - anchor["wall_ns"]
                - completion_clock["monotonic_ns"] + anchor["monotonic_ns"]) <= 250_000_000,
            "completion_clock_unqualified")
    observer = _ProofObserver(rows, reference, completion, window_start_ns=window,
        expected_instrument=context["report"]["metadata"], decision_ack=context["report"]["decision_ack"],
        source_mode=store.header["source_mode"])
    consumed_blobs, blobs = set(), set()
    for row in rows:
        if row["sequence"] > reference["sequence"]:
            break
        payload = row["payload"]
        if row["record_type"] == "blob":
            require(payload["kind"] == "websocket", "ambiguous_preselection_blob")
            blobs.add(row["sequence"])
        elif payload.get("kind") == "websocket_receipt":
            blob = _ack(payload["raw_reference"], indexed, row)
            require(blob["sequence"] not in consumed_blobs and blob["record_type"] == "blob"
                    and blob["payload"]["kind"] == "websocket", "raw_receipt_identity")
            consumed_blobs.add(blob["sequence"])
            try:
                observer.consume({**payload["record"], "raw": store.read_blob(payload["raw_reference"]),
                                  "raw_ack": payload["raw_reference"]})
            except _Selected:
                break
            if observer.candidate is not None:
                break  # The original first candidate consumes the opportunity.
        elif payload.get("kind") == "execution_arm":
            observer.tick(payload["tick"])
        elif payload.get("kind") in ("execution_failure", "job_failed", "interrupted_websocket_receipt"):
            raise RecoveryError("preselection_failure")
    candidate = observer.candidate
    require(blobs == consumed_blobs and candidate is not None and candidate["valid"] is True
            and candidate["raw_sequence"] == event["candidate"]["raw_sequence"]
            and observer.last_emitted == link and next(observer.derived, None) is None, "incomplete_selected_prefix")
    audit = {"window_start_ns": window, "job_id": reference["job_id"], "reference_sequence": reference["sequence"],
        "reference_sha256": reference["sha256"], "link_sequence": link["sequence"], "link_sha256": link["sha256"],
        "raw_sequence": candidate["raw_sequence"], "raw_sha256": candidate["raw_sha256"], "row_index": candidate["row_index"],
        "price": candidate["price"], "source_time_ns": candidate["source_time_ns"],
        "observed_at_ns": candidate["observed_at_ns"], "coverage_valid": False,
        "daily_report_sha256": context["row"]["sha256"], **completion}
    audit.pop("exact_ack", None)
    audit["proof_append_cutoff_ns"] = max(indexed[seq]["appended_ns"] for seq in completion["proof_sequences"])
    fact = {"kind": "reference", "evidence_id": reference["sha256"], "window_start_ns": window,
        "observed_at_ns": candidate["observed_at_ns"], "recorded_at_ns": completion["completion_upper_bound_ns"],
        "price": candidate["price"], "valid": True, "coverage_valid": False}
    return fact, audit


def recover_references(store, *, as_of_ns, completed_windows=()):
    """Return proved fallback facts and explicit receipt/bound audits from an intact store."""
    require(type(as_of_ns) is int and as_of_ns >= 0, "invalid_as_of")
    facts, audits, contexts = [], [], {}
    covered = set(completed_windows)
    decider = native_daily.NativeDailyDecider(source_mode=store.header["source_mode"])
    for _job, group in groupby(store.iter_events(), key=lambda row: row["job_id"]):
        rows = [row for row in group if row["appended_ns"] <= as_of_ns]
        if not rows:
            continue
        try:
            if any(row["payload"].get("kind") in ("daily_report", "native_input") for row in rows):
                context = _daily(rows, store, decider)
                contexts[context["report"]["day_start_ns"]] = context
                continue
            references = [row for row in rows if row["payload"].get("kind") == "execution_reference"]
            if not references:
                continue
            window = references[0]["payload"]["window_start_ns"]
            if window in covered or any(row["payload"].get("kind") == "job_finished" for row in rows):
                continue
            day = window - window % e.DAY
            require(day in contexts, "missing_prior_daily_proof")
            fact, audit = _recover(rows, contexts[day], store)
            facts.append(fact)
            audits.append(audit)
            covered.add(window)
        except (ValueError, KeyError, TypeError, StopIteration, ArithmeticError):
            continue  # Incomplete or invalid proof supplies no financial fact.
    return facts, audits
