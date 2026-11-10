"""Finite B-tail follow-up using C exit evidence, with no new trial starts.

This wrapper pins the separately frozen B/C artifacts. The original A/B
follow-up module and its provenance contract are deliberately unchanged.
"""
from __future__ import annotations

import argparse
from copy import deepcopy
import hashlib
import json
from pathlib import Path
import sys

from research.hl_book.analyzer import strict_json
from research.hl_book.followup import (ALTERNATIVES, ENTRY_KEYS, boundary_evidence,
    complete_capture, digest, read_immutable, resolve_endpoint, summarize)
from research.hl_book.momentum import paired_summary

PLAN_SHA256 = "def53aff3b467c46be64ea78a9c9aca5f5229aa6080b35267dcefa129570d82d"
LAUNCH_SHA256 = "9db39c35a964e2df62c4a13ca74c5fb018626cda4a6b9fb46de0fedbe8b46a15"
HELPERS_SHA256 = "f44eabe2e0a38bc480350237b7bdec1b8e557e16e243d0e5455d288c06caa5a7"
TARGET_GRIDS = (45, 47, 48, 49, 52, 53, 55, 56, 57, 58, 59)
FROZEN_KEYS = ENTRY_KEYS + ("status", "unresolved_exposure")


def validate_inventory(plan, report, capture_b):
    rows = report["rows"]
    if [row["grid_index"] for row in rows] != list(range(5, 60)):
        raise ValueError("frozen_B_grid_schedule_changed")
    if digest(rows) != plan["all_B_rows_sha256"]:
        raise ValueError("frozen_B_rows_changed")
    finish = capture_b["footer"]["capture_finished_at_epoch"]
    if finish != plan["B_finished_at_epoch"]:
        raise ValueError("B_inventory_finish_mismatch")
    eligible = {}
    for row in rows:
        names = [name for name in ALTERNATIVES
                 if row[name]["entered_quote_benchmark"] is True
                 and row[name]["status"] == "exit_unresolved_missing"
                 and row[name]["exit_deadline_epoch"] > finish]
        if names:
            eligible[row["grid_index"]] = names
    targets = plan["frozen_targets"]
    declared = {item["grid_index"]: [name for name in ALTERNATIVES
                if name in item["affected_alternatives"]] for item in targets}
    if (len(declared) != len(targets) or declared != eligible
            or list(eligible) != list(TARGET_GRIDS)
            or [grid for grid, names in eligible.items() if "candidate" in names] != [57]
            or plan["tail_grid_count"] != 11 or plan["broad_control_tail_count"] != 11
            or plan["candidate_tail_count"] != 1 or plan["alternative_endpoint_count"] != 12):
        raise ValueError("frozen_B_tail_inventory_incomplete_or_ineligible")
    by_grid = {row["grid_index"]: row for row in rows}
    for target in targets:
        row = by_grid[target["grid_index"]]
        if (digest(row) != target["original_row_sha256"]
                or row["scheduled_at_epoch"] != target["scheduled_at_epoch"]
                or row["candidate"]["status"] != target["candidate_original_status"]
                or row["broad_long_control"]["status"] != target["broad_control_original_status"]):
            raise ValueError("frozen_B_target_row_changed")
        if set(target["affected_alternatives"]) != set(eligible[row["grid_index"]]):
            raise ValueError("frozen_B_target_alternatives_changed")
        for name, frozen in target["affected_alternatives"].items():
            item = row[name]
            if frozen != {key: item[key] for key in FROZEN_KEYS}:
                raise ValueError("frozen_B_entry_changed")
            if (item["exit_intent_epoch"] != item["entry_observed_epoch"]+900
                    or item["exit_deadline_epoch"] != item["exit_intent_epoch"]+1
                    or item["entry_fee_quote_currency"] != "0.045"
                    or item["entry_notional_quote_currency"] != "100"):
                raise ValueError("frozen_B_entry_contract_mismatch")
    paired_summary(rows)
    return eligible


def named_boundary(boundary):
    """Translate helper role labels without rewriting original input provenance."""
    keys = {
        "last_A_distinct_book_observed_epoch": "last_B_distinct_book_observed_epoch",
        "first_B_distinct_book_observed_epoch": "first_C_distinct_book_observed_epoch",
        "source_highwater_A": "source_highwater_B",
        "mirror_highwater_A": "mirror_highwater_B",
        "collector_highwater_A": "collector_highwater_B",
        "globally_duplicate_B_book_polls": "globally_duplicate_C_book_polls",
    }
    result = {keys.get(key, key): deepcopy(value) for key, value in boundary.items()}
    result["host_provenance"] = (
        "The frozen B-to-C plan names the prior remote B path and the local C source. "
        "Recorder headers contain no independently verifiable host identifier.")
    return result


def followup(plan, report, capture_b, capture_c):
    eligible = validate_inventory(plan, report, capture_b)
    boundary = boundary_evidence(capture_b, capture_c)
    rows, changes = deepcopy(report["rows"]), []
    for row in rows:
        grid = row["grid_index"]
        if grid not in eligible:
            continue
        changes.append(dict(grid_index=grid, alternatives={}))
        for name in ALTERNATIVES:
            original = row[name]
            if name in eligible[grid]:
                row[name] = resolve_endpoint(original, capture_b, capture_c, boundary)
                if row[name]["exit_capture_id"] is not None:
                    row[name]["exit_capture_id"] = "C"
                row[name]["entry_capture_id"] = "B"
            changes[-1]["alternatives"][name] = dict(affected=name in eligible[grid],
                old_status=original["status"], new_status=row[name]["status"],
                original_outcome_sha256=digest(original), supplemental_outcome_sha256=digest(row[name]),
                outcome=deepcopy(row[name]))
    return dict(version="hl-B-tail-C-followup-v1", implementation_status="implemented_offline_only",
        implementation_sha256=hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
        followup_helpers_sha256=HELPERS_SHA256, plan_content_sha256=digest(plan),
        capture_B_sha256=capture_b["input_sha256"], capture_C_sha256=capture_c["input_sha256"],
        original_B_rows_sha256=digest(report["rows"]), supplemental_B_rows_sha256=digest(rows),
        boundary=named_boundary(boundary), affected_grid_count=len(eligible),
        affected_endpoint_count=sum(map(len, eligible.values())), changes=changes,
        original_summary=summarize(report["rows"]), supplemental_summary=summarize(rows), rows=rows,
        interpretation="Supplemental endpoint evidence for all frozen B tails only. All 55 original B scheduled grids remain; no C starts or standalone C strategy benchmark are created. Original reports are unchanged. Missing, invalid, late, shallow or capture-gap exits remain unresolved and are never retried. Hour-crossing endpoints remain funding_unknown. Conditional means disclose changed label denominators. Overlapping quote comparisons are neither fills, a funded portfolio nor independent validation. No missing result is zero and no return sum is reported.")


def validate_launch(plan, launch, capture_b, capture_c):
    header = capture_c["header"]
    expected_command = ["python3", plan["recorder_path"], "--source", plan["source"],
        "--output", plan["output"], "--duration-seconds", "900", "--poll-seconds", "0.25",
        "--max-output-mib", "16"]
    if (launch["plan_sha256"] != PLAN_SHA256 or launch["frozen_plan_sha256"] != PLAN_SHA256
            or launch["output"] != plan["output"] or launch["command"] != expected_command
            or header != launch["header"] or capture_c["header_line_sha256"] != launch["header_sha256"]
            or header["capture_started_at_epoch"] != launch["started_at_epoch"]
            or launch["started_at_epoch"] < plan["not_before"]
            or launch["due_at_epoch"] != launch["started_at_epoch"]+plan["duration_seconds"]
            or header["duration_limit_seconds"] != plan["duration_seconds"]
            or header["maximum_output_bytes"] != plan["maximum_output_bytes"]
            or header["poll_interval_seconds"] != plan["poll_seconds"]
            or header["script_sha256"] != plan["recorder_sha256"]
            or header["version"] != plan["recorder_version"]
            or header["source_path"] != plan["source"]
            or capture_b["header"]["source_path"] != plan["source"]
            or capture_b["footer"]["capture_finished_at_epoch"] >= launch["started_at_epoch"]):
        raise ValueError("C_frozen_launch_identity_mismatch")


def run(plan_path, capture_b_path, report_path, launch_path, capture_c_path, capture_c_sha256):
    plan_raw, report_raw, launch_raw = (read_immutable(path) for path in (plan_path, report_path, launch_path))
    if hashlib.sha256(plan_raw).hexdigest() != PLAN_SHA256:
        raise ValueError("frozen_BC_plan_changed")
    if hashlib.sha256(launch_raw).hexdigest() != LAUNCH_SHA256:
        raise ValueError("frozen_C_launch_changed")
    plan, report, launch = (strict_json(raw) for raw in (plan_raw, report_raw, launch_raw))
    if hashlib.sha256(report_raw).hexdigest() != plan["B_report_sha256"]:
        raise ValueError("frozen_B_report_changed")
    if hashlib.sha256(Path(__file__).with_name("followup.py").read_bytes()).hexdigest() != HELPERS_SHA256:
        raise ValueError("reviewed_followup_helpers_changed")
    for report_key, plan_key, filename in (("method_sha256", "B_method_sha256", None),
            ("implementation_sha256", "B_momentum_source_sha256", "momentum.py"),
            ("loader_sha256", "B_loader_sha256", "analyzer.py")):
        if report[report_key] != plan[plan_key]:
            raise ValueError("frozen_B_source_or_method_changed")
        if filename and hashlib.sha256(Path(__file__).with_name(filename).read_bytes()).hexdigest() != plan[plan_key]:
            raise ValueError("current_frozen_source_changed")
    if report["capture"]["input_sha256"] != plan["B_capture_sha256"]:
        raise ValueError("B_report_capture_identity_mismatch")
    b = complete_capture(capture_b_path, plan["B_capture_sha256"])
    c = complete_capture(capture_c_path, capture_c_sha256)
    validate_launch(plan, launch, b, c)
    result = followup(plan, report, b, c)
    result.update(original_B_report_sha256=hashlib.sha256(report_raw).hexdigest(),
        launch_manifest_sha256=hashlib.sha256(launch_raw).hexdigest(),
        plan_artifact_sha256=hashlib.sha256(plan_raw).hexdigest(),
        frozen_momentum_sha256=plan["B_momentum_source_sha256"], frozen_loader_sha256=plan["B_loader_sha256"])
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("plan", "capture-b", "report-b", "launch-c", "capture-c", "output"):
        parser.add_argument("--"+name, required=True, type=Path)
    parser.add_argument("--capture-c-sha256", required=True)
    args = parser.parse_args(argv)
    try:
        result = run(args.plan, args.capture_b, args.report_b, args.launch_c, args.capture_c, args.capture_c_sha256)
        with args.output.open("x", encoding="utf-8") as output:
            json.dump(result, output, indent=2, allow_nan=False)
            output.write("\n")
        args.output.chmod(0o444)
    except (ValueError, OSError, KeyError, TypeError, RecursionError) as error:
        print(f"followup_bc_failed: {type(error).__name__}", file=sys.stderr)
        return 2
    print(json.dumps(dict(output=str(args.output.resolve()), capture_C_sha256=result["capture_C_sha256"],
        affected_grid_count=result["affected_grid_count"], affected_endpoint_count=result["affected_endpoint_count"])))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
