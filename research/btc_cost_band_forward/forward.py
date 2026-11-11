"""Replay a fixed forward comparison from an intact offline evidence snapshot."""
from __future__ import annotations

import argparse
from datetime import datetime
from decimal import Decimal
from fractions import Fraction
import hashlib
import json
import os
from pathlib import Path
import time

from research.kraken_paper import ledger, native_daily, storage, reference_recovery
from research.kraken_source.validate import parse, read_file

ROOT = Path(__file__).resolve().parents[2]
REGISTRATION = Path(__file__).with_name("forward_registration.json")
REGISTRATION_SHA256 = "c31031a81e50b7488747297f67e0bf644f50dc6c04166fd5a109921ccda48118"
COLLECTOR_SHA256 = "680aca6167dc768580d8a389cf58b80c011bbca120f61adf2d0559cecd222ed0"
SOURCE_START = 1794355200000000000
START = SOURCE_START + ledger.DAY
DAYS = 89
END = START + DAYS * ledger.DAY
TERMINAL = END - ledger.HOUR
POLICY = "sma200_symmetric_80bps"


class ForwardError(ValueError):
    pass


def require(condition, reason):
    if not condition:
        raise ForwardError(reason)


def digest(value):
    return hashlib.sha256(value).hexdigest()


def event_hash(value):
    return digest(json.dumps(value, sort_keys=True, separators=(",", ":"),
                             ensure_ascii=False, allow_nan=False).encode())


def registration():
    raw = read_file(REGISTRATION, 65536)
    require(digest(raw) == REGISTRATION_SHA256, "forward_registration_changed")
    value = parse(raw)
    created = datetime.fromisoformat(value["created_at_utc"])
    require(created.tzinfo is not None and int(created.timestamp() * 1_000_000_000) < START
            and value["study_start_ns"] == START and value["duration_days"] == DAYS
            and value["study_end_exclusive_ns"] == END
            and value["terminal_window_start_ns"] == TERMINAL, "forward_schedule_mismatch")
    return value


def source_hashes():
    paths = set(Path(__file__).parent.rglob("*.py"))
    paths.update(ROOT / name for name in (
        "research/__init__.py", "research/btc_paper/__init__.py", "research/btc_paper/journal.py",
        "research/kraken_paper/ledger.py", "research/kraken_paper/storage.py",
        "research/kraken_paper/native_daily.py", "research/kraken_paper/execution.py",
        "research/kraken_paper/reference_recovery.py", "research/kraken_paper/accounting_recovery_amendment.json",
        "research/kraken_paper/tests/test_reference_recovery.py", "research/kraken_source/validate.py"))
    for folder in ("kraken_paper", "kraken_source"):
        optional = ROOT / "research" / folder / "__init__.py"
        if optional.exists():
            paths.add(optional)
    return {str(path.relative_to(ROOT)): digest(read_file(path, 2 * 1024 * 1024)) for path in sorted(paths)}


def _ack(ack, rows, enclosing):
    """Link a post-fsync receipt to its exact earlier journal record."""
    require(type(ack) is dict and type(ack.get("sequence")) is int, "invalid_ack_shape")
    row = rows.get(ack["sequence"])
    require(row is not None and row["sequence"] < enclosing["sequence"]
            and ack.get("durable") is True and ack.get("job_id") == row["job_id"] == enclosing["job_id"]
            and ack.get("chain_sha256") == row["sha256"]
            and ack.get("event_sha256") == event_hash(row["payload"]), "ack_record_mismatch")
    clock = ack.get("persisted_at")
    require(type(clock) is dict and set(clock) == {"wall_ns", "monotonic_ns"}
            and all(type(value) is int and value >= 0 for value in clock.values()), "invalid_ack_clock")
    require(row["appended_ns"] <= clock["wall_ns"] <= enclosing["appended_ns"]
            and row["appended_monotonic_ns"] <= clock["monotonic_ns"] <= enclosing["appended_monotonic_ns"],
            "ack_clock_outside_records")
    return row


def _native(row, rows, store, decider):
    event = row["payload"]
    raw_ack = event["raw_reference"]
    blob = _ack(raw_ack, rows, row)
    require(blob["record_type"] == "blob" and blob["payload"]["kind"] == "rest-ohlc",
            "native_blob_identity")
    response = [item["payload"]["response"] for item in rows.values()
                if item["payload"].get("kind") == "rest_response"
                and item["payload"]["response"].get("kind") == "ohlc"]
    require(len(response) == 1 and response[0]["raw_reference"] == raw_ack
            and response[0]["complete"] is True and response[0]["status"] == 200
            and response[0]["failure"] is None and response[0]["possible_unrecorded_bytes"] is False
            and response[0]["after"]["wall_ns"] // 1_000_000 == event["received_at_ms"]
            and event["decision_tick_ms"] <= row["appended_ns"] // 1_000_000,
            "native_receipt_identity")
    return decider.decide(store.read_blob(raw_ack), day_start_ms=event["day_start_ms"],
        received_at_ms=event["received_at_ms"], decision_tick_ms=event["decision_tick_ms"])


def _daily(report_row, rows, replayed):
    report = report_row["payload"]
    day = report["day_start_ns"]
    ack = report["decision_ack"]
    decision_row = _ack(ack, rows, report_row)
    link_row = _ack(ack["linked_ack"], rows, report_row)
    link, decision = link_row["payload"], decision_row["payload"]
    require(decision.get("kind") == "daily_decision" and decision["day_start_ns"] == day
            and link.get("kind") == "decision_acknowledgement"
            and link["acknowledgement"] == {k: v for k, v in ack.items() if k != "linked_ack"}
            and link["deadline_ns"] == day + ledger.MINUTE, "daily_ack_identity")
    _ack(link["acknowledgement"], rows, link_row)
    require(decision["candidate"] == replayed, "native_candidate_replay_mismatch")
    recorded = ack["linked_ack"]["persisted_at"]["wall_ns"]
    require(type(report["valid"]) is bool and type(decision["valid_candidate"]) is bool,
            "invalid_daily_validity")
    expected_valid = decision["valid_candidate"] and day <= recorded < day + ledger.MINUTE
    require(report["valid"] == expected_valid, "daily_validity_mismatch")
    aggregate = None
    if report["valid"]:
        require(replayed is not None and replayed["status"] == "candidate_ready"
                and report["target_long"] == replayed["target_long"], "invalid_ready_candidate")
        references = replayed["references"]
        require(len(references) == 200 and [item["day_start_ms"] for item in references]
                == list(range(day // 1_000_000 - 200 * native_daily.DAY,
                              day // 1_000_000, native_daily.DAY)), "native_reference_inventory")
        closes = [Fraction(Decimal(item["normalized_row"][4])) for item in references]
        total = sum(closes, Fraction())
        require(Fraction(Decimal(replayed["sum_closes"])) == total, "native_sum_mismatch")
        aggregate = {"latest_daily_close": references[-1]["normalized_row"][4],
                     "sum_closes": replayed["sum_closes"], "reference_count": 200,
                     "unbuffered_target_long": replayed["target_long"],
                     "source_decision_sequence": decision_row["sequence"],
                     "source_decision_sha256": decision_row["sha256"],
                     "source_acknowledged_at_ns": recorded, "body_sha256": replayed["body_sha256"]}
    else:
        require(report["target_long"] is None, "invalid_daily_target")
    identity = report_row["sha256"]
    facts = [{"kind": "decision", "evidence_id": identity + "-decision", "recorded_at_ns": recorded,
              "day_start_ns": day, "target_long": report["target_long"], "valid": report["valid"]}]
    for mark in report["marks"]:
        facts.append({"kind": "daily_mark", "evidence_id": identity + "-" + str(mark["period_end_ns"]),
            "recorded_at_ns": recorded, **{key: mark[key] for key in ("period_end_ns", "observed_at_ns", "close", "valid")}})
    return facts, aggregate


def _reference(report_row, rows):
    report = report_row["payload"]["report"]
    candidate = report["candidate"]
    if candidate is None or candidate.get("linked_ack") is None:
        return []
    selected = _ack(candidate["ack"], rows, report_row)
    linked = _ack(candidate["linked_ack"], rows, report_row)
    event, link = selected["payload"], linked["payload"]
    require(event.get("kind") == "execution_reference"
            and link.get("kind") == "execution_acknowledgement"
            and link["acknowledged_kind"] == "execution_reference"
            and link["acknowledgement"] == candidate["ack"], "reference_ack_identity")
    _ack(link["acknowledgement"], rows, linked)
    for key in ("raw_sequence", "raw_sha256", "row_index", "observed_at_ns", "source_time_ns", "price"):
        require(candidate.get(key) == event["candidate"].get(key), "selected_reference_changed")
    receipts = [item for item in rows.values() if item["payload"].get("kind") == "websocket_receipt"
                and item["payload"]["record"].get("sequence") == candidate["raw_sequence"]]
    require(len(receipts) == 1, "selected_raw_receipt_missing")
    raw_receipt = receipts[0]["payload"]
    blob = _ack(raw_receipt["raw_reference"], rows, receipts[0])
    require(blob["record_type"] == "blob"
            and raw_receipt["raw_reference"]["sha256"] == candidate["raw_sha256"]
            and raw_receipt["record"]["after"]["wall_ns"] == candidate["observed_at_ns"],
            "selected_raw_receipt_mismatch")
    window = report["window_start_ns"]
    recorded = candidate["linked_ack"]["persisted_at"]["wall_ns"]
    require(link["deadline_ns"] == window + ledger.MINUTE
            and type(candidate["valid"]) is bool and type(report["coverage_valid"]) is bool,
            "invalid_reference_validity")
    if candidate["valid"]:
        require(event["validation_passed"] is True and not candidate["errors"]
                and window <= candidate["observed_at_ns"] <= recorded < window + ledger.MINUTE,
                "invalid_reference_timing")
    return [{"kind": "reference", "evidence_id": report_row["sha256"], "recorded_at_ns": recorded,
             "window_start_ns": window, "observed_at_ns": candidate["observed_at_ns"],
             "price": candidate["price"] if candidate["valid"] else None,
             "valid": candidate["valid"], "coverage_valid": report["coverage_valid"]}]


def extract(store, *, as_of_ns):
    """Replay prior native history and retain only complete source reports."""
    header = store.header
    require(header["protocol_sha256"] == COLLECTOR_SHA256 and header["market"] == storage.MARKET
            and header["study_start_ms"] * 1_000_000 == SOURCE_START, "collector_binding_mismatch")
    require(type(as_of_ns) is int and as_of_ns >= SOURCE_START, "invalid_as_of")
    decider = native_daily.NativeDailyDecider(source_mode=header["source_mode"])
    facts, aggregates, rows = [], {}, {}
    replayed, finished, prior_wall = None, False, -1
    completed_windows = set()
    head = as_of_head = header["sha256"]
    for row in store.iter_events():
        head = row["sha256"]
        require(row["appended_ns"] >= prior_wall, "source_journal_wall_clock_reversed")
        prior_wall = row["appended_ns"]
        if row["appended_ns"] > as_of_ns:
            continue
        as_of_head = head
        if row["record_type"] == "claim_job":
            rows, replayed, finished = {}, None, False
        rows[row["sequence"]] = row
        if row["record_type"] != "event":
            continue
        event = row["payload"]
        if event.get("kind") == "native_input":
            require(replayed is None, "duplicate_native_input")
            replayed = _native(row, rows, store, decider)
        elif event.get("kind") == "job_finished":
            require(not finished, "duplicate_job_completion")
            finished = True
            report_row = _ack(event["report_ack"], rows, row)
            kind = report_row["payload"].get("kind")
            if kind == "daily_report":
                additions, aggregate = _daily(report_row, rows, replayed)
                facts.extend(additions)
                day = report_row["payload"]["day_start_ns"]
                if aggregate is not None:
                    aggregates[day] = aggregate
            elif kind == "execution_report":
                completed_windows.add(report_row["payload"]["report"]["window_start_ns"])
                facts.extend(_reference(report_row, rows))
            else:
                raise ForwardError("unexpected_completed_report")
    recovered, audit = reference_recovery.recover_references(store, as_of_ns=as_of_ns,
                                                           completed_windows=completed_windows)
    facts.extend(recovered)
    facts.sort(key=lambda fact: fact["recorded_at_ns"])
    selected = []
    for fact in facts:
        key = {"decision": "day_start_ns", "reference": "window_start_ns", "daily_mark": "period_end_ns"}[fact["kind"]]
        value = fact[key]
        if START <= value < END and (fact["kind"] != "daily_mark" or START < value):
            selected.append(fact)
    return selected, {day: value for day, value in aggregates.items() if START <= day < END}, {
        "header": header, "snapshot_chain_sha256": head, "as_of_chain_sha256": as_of_head,
        "recovered_references": [entry for entry in audit if START <= entry["window_start_ns"] < END]}


def band_target(aggregate, held):
    require(type(held) is bool and aggregate["reference_count"] == 200, "invalid_band_input")
    current = Fraction(Decimal(aggregate["latest_daily_close"]))
    total = Fraction(Decimal(aggregate["sum_closes"]))
    return 200000 * current >= 992 * total if held else 200000 * current > 1008 * total


def build_report(store, *, as_of_ns, clock=time.time_ns):
    definition = registration()
    facts, aggregates, snapshot = extract(store, as_of_ns=as_of_ns)
    computed = clock()
    require(type(computed) is int and computed >= as_of_ns, "computed_clock_before_as_of")
    result = {"schema": "kraken-btc-cost-band-forward-report-v1", "registration_sha256": REGISTRATION_SHA256,
        "collector_registration_sha256": COLLECTOR_SHA256, "source_sha256": source_hashes(),
        "study_start_ns": START, "study_end_exclusive_ns": END, "duration_days": DAYS,
        "terminal_window_start_ns": TERMINAL, "as_of_ns": as_of_ns, "computed_at_ns": computed,
        "initial_cash_each_model": "10000", "cash_currency": "USD", "model_count": 8,
        "dependent_models_share_source_evidence": True, "costs": definition["costs"],
        "snapshot": snapshot, "source_mode": store.header["source_mode"],
        "recovered_references": snapshot["recovered_references"],
        "accounting_recovery_amendment_sha256": reference_recovery.amendment_sha256(),
        "source_admission": False, "contemporaneous_validation": False, "live_orders": False,
        "interpretation": definition["clocks"],
        "accounting_reuse": {"base_protocol_sha256": ledger.PROTOCOL_SHA256,
            "scope": "Inherited funded accounting and missing-data rules with the separately registered 89-day horizon and candidate signal policy."}}
    if as_of_ns < START:
        result.update(status="awaiting_comparison_start", candidate_decisions=[],
            coverage=ledger._coverage({}, {}, {}, START, as_of_ns, DAYS),
            models={f"{policy}/{scenario}": {"policy": policy, "scenario": scenario,
                "status": "pending", "declared_initial_cash": "10000"}
                for policy in definition["policies"] for scenario in ledger.SLIPPAGE})
        return result
    common = {"study_start_ns": START, "as_of_ns": as_of_ns, "duration_days": DAYS}
    original = ledger.build_report(facts, **common)
    audit = {}
    def policy(day, held):
        target = band_target(aggregates[day], held)
        entry = {"day_start_ns": day, "previous_long": held, "target_long": target, **aggregates[day]}
        require(day not in audit or audit[day] == entry, "cost_scenario_changed_candidate_state")
        audit[day] = entry
        return target
    candidate = ledger.build_report(facts, **common, signal_policy=policy, signal_policy_label=POLICY)
    models = dict(original["models"])
    for scenario in ledger.SLIPPAGE:
        key = f"{POLICY}/{scenario}"
        models[key] = candidate["models"][key]
    result.update(status="prefix" if as_of_ns < TERMINAL + ledger.MINUTE else "terminal",
                  coverage=original["coverage"], candidate_decisions=list(audit.values()), models=models)
    return result


def evaluate(snapshot_path, freeze_path, *, as_of_ns, clock=time.time_ns):
    freeze_raw = read_file(freeze_path, 1024 * 1024)
    freeze = parse(freeze_raw)
    require(freeze.get("schema") == "btc-cost-band-forward-source-freeze-v1"
            and freeze.get("registration_sha256") == REGISTRATION_SHA256
            and freeze.get("source_sha256") == source_hashes()
            and freeze.get("independent_review_passed") is True
            and freeze.get("synthetic_tests_passed") is True
            and type(freeze.get("frozen_at_ns")) is int and 0 <= freeze["frozen_at_ns"] < START,
            "forward_source_freeze_required")
    amendment_hash = freeze.get("collector_source_amendment_sha256")
    amendment_path = freeze.get("collector_source_amendment_path")
    if amendment_hash is not None or amendment_path is not None:
        require(isinstance(amendment_hash, str) and isinstance(amendment_path, str)
                and digest(read_file(amendment_path, 1024 * 1024)) == amendment_hash,
                "collector_source_amendment_mismatch")
    with storage.read_store(snapshot_path) as store:
        require(store.header["source_mode"] == "unverified_external"
                and store.header["clock_source"] == "system", "external_snapshot_required")
        result = build_report(store, as_of_ns=as_of_ns, clock=clock)
    result["freeze_receipt_sha256"] = digest(freeze_raw)
    result["collector_source_amendment_sha256"] = amendment_hash
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--snapshot", type=Path, required=True)
    parser.add_argument("--freeze", type=Path, required=True)
    parser.add_argument("--as-of-ns", type=int, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args(argv)
    result = evaluate(args.snapshot, args.freeze, as_of_ns=args.as_of_ns)
    raw = (json.dumps(result, indent=2, sort_keys=True, allow_nan=False) + "\n").encode()
    with args.output.open("xb") as handle:
        handle.write(raw)
        handle.flush()
        os.fsync(handle.fileno())
    print(json.dumps({"output": str(args.output.resolve()), "sha256": digest(raw), "model_count": 8,
                      "source_admission": False, "live_orders": False}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
