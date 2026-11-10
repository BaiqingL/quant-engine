"""Resolve only frozen, unmatured A endpoints using a completed B capture.

The original reports and both standalone experiments remain unchanged. This
module never creates entries or sums the overlapping alternatives into a
portfolio. The CLI requires the independently pinned final B file hash.
"""
from __future__ import annotations

import argparse
from copy import deepcopy
from decimal import Decimal, localcontext
import hashlib
import json
import math
import os
from pathlib import Path
import stat
import sys

from research.hl_book.analyzer import MAX_FILE_BYTES, canonical, load_capture, strict_json
from research.hl_book.momentum import FAULT_REASONS, outcome_summary, paired_summary

DESIGN_SHA256 = "744466f3e6be19308f7bdd9389c6cab84c243765d81fe3510df4d7f1d80f6722"
ALTERNATIVES = ("candidate", "broad_long_control")
ENTRY_KEYS = ("entered_quote_benchmark", "entry_poll", "entry_source_epoch", "entry_observed_epoch",
              "entry_price", "hypothetical_unrounded_quantity", "entry_notional_quote_currency",
              "entry_fee_quote_currency", "exit_intent_epoch", "exit_deadline_epoch")


def digest(value):
    return hashlib.sha256(canonical(value)).hexdigest()


def read_immutable(path, maximum=8*1024*1024):
    """Read bounded regular-file bytes and reject replacement or concurrent writes."""
    path = Path(path)
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NONBLOCK), "rb") as handle:
        before = os.fstat(handle.fileno())
        if not stat.S_ISREG(before.st_mode) or before.st_size > maximum:
            raise ValueError("input_not_bounded_regular_file")
        raw = handle.read(maximum+1)
        after = os.fstat(handle.fileno())
    def identity(info):
        return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)
    if (identity(before) != identity(after) or identity(after) != identity(path.stat())
            or len(raw) != after.st_size or len(raw) > maximum):
        raise ValueError("input_changed_during_read")
    return raw


def complete_capture(path, expected_sha256):
    capture = load_capture(path)  # Incomplete-prefix mode is deliberately unavailable.
    if capture["input_sha256"] != expected_sha256:
        raise ValueError("capture_hash_mismatch")
    if capture["stop_reason"] != "duration_complete":
        raise ValueError("capture_did_not_complete_duration")
    raw = read_immutable(path, MAX_FILE_BYTES)
    if hashlib.sha256(raw).hexdigest() != expected_sha256:
        raise ValueError("capture_changed_after_validation")
    # The frozen loader omits per-poll hashes and duplicate receipt clocks from
    # its book view. Preserve the validated raw records for boundary evidence.
    capture["raw_events"] = [strict_json(line) for line in raw.splitlines()[1:-1]]
    capture["header_line_sha256"] = hashlib.sha256(raw.splitlines(keepends=True)[0]).hexdigest()
    return capture


def validate_inventory(design, report, capture_a):
    rows = report["rows"]
    if len({row["grid_index"] for row in rows}) != len(rows):
        raise ValueError("duplicate_A_grid")
    if digest(rows) != design["inputs"]["all_A_rows_sha256"]:
        raise ValueError("frozen_A_rows_changed")
    finish = capture_a["footer"]["capture_finished_at_epoch"]
    if finish != design["inventory"]["A_capture_finished_at_epoch"]:
        raise ValueError("A_inventory_finish_mismatch")
    eligible = {}
    for row in rows:
        selected = [name for name in ALTERNATIVES
                    if row[name]["entered_quote_benchmark"] is True
                    and row[name]["status"] == "exit_unresolved_missing"
                    and row[name]["exit_deadline_epoch"] > finish]
        if selected:
            eligible[row["grid_index"]] = selected
    targets = design["frozen_targets"]
    declared = {target["grid_index"]: target["affected_alternatives"] for target in targets}
    if len(declared) != len(targets) or declared != eligible:
        raise ValueError("frozen_tail_inventory_incomplete_or_ineligible")
    inventory = design["inventory"]
    if (inventory["affected_grid_indices"] != list(eligible)
            or inventory["distinct_grid_rows"] != len(eligible)
            or inventory["broad_control_tail_count"] != sum("broad_long_control" in v for v in eligible.values())
            or inventory["candidate_tail_count"] != sum("candidate" in v for v in eligible.values())
            or inventory["alternative_endpoint_records_in_scope"] != sum(map(len, eligible.values()))):
        raise ValueError("frozen_inventory_counts_mismatch")
    by_grid = {row["grid_index"]: row for row in rows}
    for target in targets:
        row = by_grid[target["grid_index"]]
        if (row != target["frozen_original_row"]
                or digest(row) != target["frozen_original_row_sha256"]):
            raise ValueError("frozen_target_row_changed")
        for name in target["affected_alternatives"]:
            item = row[name]
            if (item["exit_intent_epoch"] != item["entry_observed_epoch"]+900
                    or item["exit_deadline_epoch"] != item["exit_intent_epoch"]+1
                    or item["entry_fee_quote_currency"] != "0.045"
                    or item["entry_notional_quote_currency"] != "100"):
                raise ValueError("frozen_entry_contract_mismatch")
    paired_summary(rows)
    return eligible


def boundary_evidence(capture_a, capture_b):
    events_a, events_b = capture_a["raw_events"], capture_b["raw_events"]
    a_books = [event for event in events_a if "source_sha256" in event]
    b_books = [event for event in events_b if "source_sha256" in event]
    faults, duplicate_polls = [], []
    same_source = (isinstance(capture_a["header"].get("source_path"), str)
                   and capture_a["header"]["source_path"] == capture_b["header"].get("source_path"))
    if not same_source or not a_books or not b_books:
        faults.append(dict(poll_sequence=-1, observed=capture_b["header"]["capture_started_at_epoch"],
                           reasons=["invalid_book_source_identity"]))
    high_source = max((e["book_source_time_ms"]/1000 for e in a_books), default=None)
    high_receipt = max((e["mirror_received_at_epoch"] for e in a_books), default=None)
    high_wall = max((e["collector_received_at_epoch"] for e in events_a), default=None)
    high_hashes = {e["source_sha256"] for e in a_books if e["book_source_time_ms"]/1000 == high_source}
    last_hash = a_books[-1]["source_sha256"] if a_books else None
    for event in events_b:
        reasons = []
        if high_wall is not None and event["collector_received_at_epoch"] < high_wall:
            reasons.append("collector_clock_regressed")
        if "source_sha256" in event:
            source = event["book_source_time_ms"]/1000
            if high_source is not None and source < high_source:
                reasons.append("source_clock_regressed")
            if high_receipt is not None and event["mirror_received_at_epoch"] < high_receipt:
                reasons.append("receipt_clock_regressed")
            if high_source is not None and source == high_source and event["source_sha256"] not in high_hashes:
                reasons.append("same_source_time_changed_book")
            if event["kind"] == "book_observation" and event["source_sha256"] == last_hash:
                duplicate_polls.append(event["poll_sequence"])
            last_hash = event["source_sha256"]
        if reasons:
            faults.append(dict(poll_sequence=event["poll_sequence"], observed=event["collector_received_at_epoch"], reasons=reasons))
    last_a = capture_a["books"][-1] if capture_a["books"] else None
    first_b = next((book for book in capture_b["books"]
                    if book["poll_sequence"] not in duplicate_polls), None)
    return dict(same_source_path=same_source,
                host_provenance="Same-host collection is declared by the pinned launch provenance; recorder headers contain no independently verifiable host identifier.",
                capture_gap_start_epoch=capture_a["footer"]["capture_finished_at_epoch"],
                capture_gap_end_epoch=capture_b["header"]["capture_started_at_epoch"],
                capture_gap_seconds=capture_b["header"]["capture_started_at_epoch"]-capture_a["footer"]["capture_finished_at_epoch"],
                last_A_distinct_book_observed_epoch=last_a["observed"] if last_a else None,
                first_B_distinct_book_observed_epoch=first_b["observed"] if first_b else None,
                distinct_book_source_gap_seconds=first_b["source"]-last_a["source"] if last_a and first_b else None,
                distinct_book_collector_gap_seconds=first_b["observed"]-last_a["observed"] if last_a and first_b else None,
                source_highwater_A=high_source, mirror_highwater_A=high_receipt, collector_highwater_A=high_wall,
                globally_duplicate_B_book_polls=duplicate_polls, faults=faults,
                missing_publisher_update_count=None)


def holding_evidence(a, b, original, exit_book, boundary):
    last_b_poll = exit_book["poll_sequence"] if exit_book else len(b["raw_events"])-1
    books = [("A", book) for book in a["books"] if book["poll_sequence"] >= original["entry_poll"]]
    books += [("B", book) for book in b["books"] if book["poll_sequence"] <= last_b_poll
              and book["poll_sequence"] not in boundary["globally_duplicate_B_book_polls"]]
    breaks = [("A", item) for item in a["quality_breaks"] if item["poll_sequence"] > original["entry_poll"]]
    breaks += [("B", item) for item in b["quality_breaks"] if item["poll_sequence"] <= last_b_poll]
    breaks += [("B_boundary", item) for item in boundary["faults"] if item["poll_sequence"] <= last_b_poll]
    fault = any(FAULT_REASONS.intersection(item["reasons"]) for _, item in breaks)
    until = exit_book["observed"] if exit_book else b["observed_until_epoch"]
    gaps = dict(distinct_books_observed=len(books), intervals_observed=max(0, len(books)-1),
                maximum_observed_source_gap_seconds=max((y[1]["source"]-x[1]["source"] for x, y in zip(books, books[1:])), default=None) if not fault else None,
                maximum_distinct_book_collector_gap_seconds=max((y[1]["observed"]-x[1]["observed"] for x, y in zip(books, books[1:])), default=None) if not fault else None,
                last_distinct_book_observed_epoch=books[-1][1]["observed"] if books else None,
                observed_until_epoch=until,
                trailing_no_new_book_seconds=max(0.0, until-books[-1][1]["observed"]) if books else None,
                clock_or_identity_fault=fault, all_publisher_updates_observed=None,
                interpretation="Observed intervals across two independently validated captures, including their unobserved boundary gap; no path, stop, fill or publisher completeness is inferred.")
    return gaps, breaks


def resolve_endpoint(original, a, b, boundary):
    result = deepcopy(original)
    intent, deadline = original["exit_intent_epoch"], original["exit_deadline_epoch"]
    # Select by source time alone. Bad or shallow first candidates remain selected.
    book = next((book for book in b["books"] if book["source"] >= deadline
                 and book["poll_sequence"] not in boundary["globally_duplicate_B_book_polls"]), None)
    gaps, breaks = holding_evidence(a, b, original, book, boundary)
    until = book["observed"] if book else b["observed_until_epoch"]
    raw = b["raw_events"][book["poll_sequence"]] if book else None
    result.update(exit_capture_id="B" if book else None, exit_poll=book["poll_sequence"] if book else None,
                  exit_source_epoch=book["source"] if book else None, exit_observed_epoch=book["observed"] if book else None,
                  exit_source_sha256=raw["source_sha256"] if raw else None,
                  intervening_quality_breaks=len(breaks), observed_gaps=gaps,
                  exit_deadline_reached_in_capture=b["observed_until_epoch"] >= deadline,
                  unresolved_exposure=True, status="exit_unresolved_missing")
    # Include the actual no-distinct-book interval as well as the file gap.
    gap_start = min(boundary["capture_gap_start_epoch"], boundary["last_A_distinct_book_observed_epoch"] or boundary["capture_gap_start_epoch"])
    gap_end = max(boundary["capture_gap_end_epoch"], boundary["first_B_distinct_book_observed_epoch"] or until)
    if gaps["clock_or_identity_fault"]:
        result["status"] = "exit_unresolved_clock_identity_or_payload_fault"
    elif max(gap_start, intent) <= min(gap_end, until):
        result["status"] = "exit_unresolved_capture_gap"
    elif any(item["observed"] >= intent for _, item in breaks):
        result["status"] = "exit_unresolved_coverage_or_invalid_frame"
    elif book is None:
        pass
    elif book["source"]-deadline > 1.5:
        result["status"] = "exit_unresolved_late"
    elif not book["valid"] or not 0 <= book["observed"]-book["source"] <= 1.5:
        result["status"] = "exit_unresolved_invalid"
    else:
        with localcontext() as context:
            context.prec = 40
            quantity = Decimal(original["hypothetical_unrounded_quantity"])
            price = book["values"]["bid"]
            if quantity > book["values"]["bid_q"]:
                result["status"] = "exit_unresolved_capacity"
            else:
                entry_notional = quantity*Decimal(original["entry_price"])
                exit_notional = quantity*price
                exit_fee = exit_notional*Decimal("0.00045")
                fees = Decimal(original["entry_fee_quote_currency"])+exit_fee
                gross, net = exit_notional-entry_notional, exit_notional-entry_notional-fees
                result.update(status="labeled", direction=1, exit_price=str(price), exit_fee_quote_currency=str(exit_fee),
                              gross_quoted_return_bps=float(gross/entry_notional*10000),
                              fee_bps_of_entry_notional=float(fees/entry_notional*10000),
                              net_quoted_return_bps=float(net/entry_notional*10000),
                              net_quoted_change_per_100=str(net), fees_per_100=str(fees), unresolved_exposure=False)
                if math.floor(original["entry_source_epoch"]/3600) != math.floor(book["observed"]/3600):
                    result["status"] = "funding_unknown"
                    result.pop("net_quoted_return_bps")
                    result.pop("net_quoted_change_per_100")
                    result["total_net_quoted_return_bps"] = None
    if any(result[key] != original[key] for key in ENTRY_KEYS):
        raise ValueError("followup_changed_frozen_entry")
    return result


def summarize(rows):
    result = {name: outcome_summary([row[name] for row in rows]) for name in ALTERNATIVES}
    result["scheduled_grids"] = len(rows)
    result["paired_common_eligibility"] = paired_summary(rows)
    result["control_only_labeled_grid_indices"] = [row["grid_index"] for row in rows
        if row["broad_long_control"]["status"] == "labeled" and not row["candidate"]["entered_quote_benchmark"]]
    result["decision_cohorts"] = {}
    for label, value in (("qualifying", True), ("nonqualifying", False), ("unknown", None)):
        selected = [row for row in rows if row["decision_features"]["qualifies"] is value]
        result["decision_cohorts"][label] = {name: outcome_summary([row[name] for row in selected]) for name in ALTERNATIVES}
        result["decision_cohorts"][label]["scheduled"] = len(selected)
    return result


def followup(design, report, capture_a, capture_b):
    eligible = validate_inventory(design, report, capture_a)
    boundary = boundary_evidence(capture_a, capture_b)
    rows, changes = deepcopy(report["rows"]), []
    for row in rows:
        grid = row["grid_index"]
        if grid not in eligible:
            continue
        changes.append(dict(grid_index=grid, alternatives={}))
        for name in ALTERNATIVES:
            original = row[name]
            if name in eligible[grid]:
                row[name] = resolve_endpoint(original, capture_a, capture_b, boundary)
            changes[-1]["alternatives"][name] = dict(affected=name in eligible[grid],
                old_status=original["status"], new_status=row[name]["status"],
                original_outcome_sha256=digest(original), supplemental_outcome_sha256=digest(row[name]),
                outcome=deepcopy(row[name]))
    return dict(version="hl-A-tail-followup-v2", implementation_status="implemented_offline_only",
                design_sha256=digest(design), inventory_sha256=digest(design["inventory"]),
                implementation_sha256=hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
                capture_A_sha256=capture_a["input_sha256"], capture_B_sha256=capture_b["input_sha256"],
                original_A_rows_sha256=digest(report["rows"]), supplemental_A_rows_sha256=digest(rows),
                boundary=boundary, affected_grid_count=len(eligible),
                affected_endpoint_count=sum(map(len, eligible.values())), changes=changes,
                original_summary=summarize(report["rows"]), supplemental_summary=summarize(rows), rows=rows,
                interpretation="Supplemental endpoint evidence for frozen A starts only. Original A reports and B standalone methods remain unchanged. Conditional means have explicit changed label denominators. These overlapping quote comparisons reuse B evidence and are neither fills, a funded portfolio nor independent validations. No missing result is zero and no return sum is reported.")


def run(design_path, capture_a_path, report_path, launch_path, capture_b_path, capture_b_sha256):
    design_raw, report_raw, launch_raw = (read_immutable(path) for path in (design_path, report_path, launch_path))
    document, report, launch = (strict_json(raw) for raw in (design_raw, report_raw, launch_raw))
    design = document["design"]
    if document.get("design_sha256") != DESIGN_SHA256 or digest(design) != DESIGN_SHA256:
        raise ValueError("followup_design_changed")
    expected = design["inputs"]
    if (hashlib.sha256(report_raw).hexdigest() != expected["A_report_sha256"]
            or hashlib.sha256(launch_raw).hexdigest() != expected["B_launch_manifest_sha256"]):
        raise ValueError("frozen_report_or_launch_hash_mismatch")
    for report_key, expected_key, filename in (("method_sha256", "A_method_sha256", None),
            ("implementation_sha256", "A_implementation_sha256", "momentum.py"),
            ("loader_sha256", "A_loader_sha256", "analyzer.py")):
        if report[report_key] != expected[expected_key]:
            raise ValueError("frozen_A_source_or_method_changed")
        if filename and hashlib.sha256(Path(__file__).with_name(filename).read_bytes()).hexdigest() != expected[expected_key]:
            raise ValueError("current_frozen_source_changed")
    a = complete_capture(capture_a_path, expected["capture_A_sha256"])
    b = complete_capture(capture_b_path, capture_b_sha256)
    if (b["header"]["capture_started_at_epoch"] != expected["B_started_at_epoch"]
            or b["header"].get("script_sha256") != expected["B_expected_recorder_sha256"]
            or b["header"]["capture_started_at_epoch"]+b["header"]["duration_limit_seconds"] != expected["B_expected_due_at_epoch"]
            or b["header_line_sha256"] != launch["header_sha256"]
            or launch["output"] != expected["B_capture_expected_path"]
            or launch["prior_capture"]["sha256"] != a["input_sha256"]):
        raise ValueError("B_frozen_launch_identity_mismatch")
    result = followup(design, report, a, b)
    result.update(original_A_report_sha256=hashlib.sha256(report_raw).hexdigest(),
                  launch_manifest_sha256=hashlib.sha256(launch_raw).hexdigest(),
                  design_artifact_sha256=hashlib.sha256(design_raw).hexdigest(),
                  frozen_momentum_sha256=expected["A_implementation_sha256"], frozen_loader_sha256=expected["A_loader_sha256"])
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("design", "capture-a", "report-a", "launch-b", "capture-b", "output"):
        parser.add_argument("--"+name, required=True, type=Path)
    parser.add_argument("--capture-b-sha256", required=True)
    args = parser.parse_args(argv)
    try:
        report = run(args.design, args.capture_a, args.report_a, args.launch_b, args.capture_b, args.capture_b_sha256)
        # Exclusive creation and read-only mode prevent accidental report replacement.
        with args.output.open("x", encoding="utf-8") as output:
            json.dump(report, output, indent=2, allow_nan=False)
            output.write("\n")
        args.output.chmod(0o444)
    except (ValueError, OSError, KeyError, TypeError, RecursionError) as error:
        print(f"followup_failed: {type(error).__name__}", file=sys.stderr)
        return 2
    print(json.dumps(dict(output=str(args.output.resolve()), capture_B_sha256=report["capture_B_sha256"],
                          affected_grid_count=report["affected_grid_count"], affected_endpoint_count=report["affected_endpoint_count"])))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
