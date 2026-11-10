"""Offline descriptive matching of immutable policy-panel start/outcome events.

Run with ``python -m research.policy_panel.analysis --data-dir PATH``. This
reader never opens Journal (which would lock/repair/prune the live directory),
decompresses provider inputs, or substitutes checkpoint aggregates for starts.
Limits fail closed rather than publishing a selected prefix of the input.
"""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from copy import deepcopy
import hashlib
import json
import math
from pathlib import Path
import time

from research.policy_panel.study import (
    COHORTS, POLICY, POLICY_VERSION, _fresh_security, _identity, _number, _valid_quote,
)
from research.whale_flow.storage import _strict_json

ANALYSIS_VERSION = "policy-panel-matched-controls-v1"
MAX_PANEL_RECORDS = 100_000
MAX_INPUT_RECORDS = 25_000_000
MAX_RECORD_BYTES = 1024 * 1024
MAX_READ_BYTES = 40 * 1024**3
PRIMARY = "past_300s_above_cost"
MATCHING = {
    "outcomes_used": False,
    "strata": ["same pool and token", "same UTC entry hour", "same observed entry fee",
               "same25bps flat-cost bucket"],
    "rule": "Sort qualifying starts chronologically; nearest-time unused nonqualifying start within stratum, ties earlier time thenstableID. Unknown history is excluded from treated/control assignment. Unmatched and missing pairs remain reported; do not widen strata after looking at returns.",
}
FROZEN_FIELDS = (
    "policy_version", "registration_cutoff_epoch", "sample_id", "release_revision",
    "release_segment", "pool_address", "token_address", "horizon_seconds",
    "entry_at_epoch", "due_at_epoch", "entry", "entry_quote", "features",
)


class AnalysisError(ValueError):
    """Stable errors deliberately omit input content and provider URLs."""


def _require(condition, reason="invalid_panel_event"):
    if not condition:
        raise AnalysisError(reason)


def _canonical(value):
    try:
        return json.dumps(value, sort_keys=True, separators=(",", ":"),
                          allow_nan=False).encode()
    except (TypeError, ValueError, OverflowError, RecursionError, UnicodeError):
        raise AnalysisError("non_json_panel_event") from None


def _registration():
    raw = Path(__file__).with_name("registration.json").read_bytes()
    registration = _strict_json(raw)
    _require(registration.get("policy_version") == POLICY_VERSION
             and registration.get("primary_horizon_seconds") == 900
             and registration.get("notional_usd") == 100
             and registration.get("primary_control_matching") == MATCHING,
             "unsupported_registration")
    return registration["registration_id"], hashlib.sha256(raw).hexdigest()


def _validate(event):
    """Validate facts used by matching/joining; never repair or reclassify them."""
    try:
        kind = event["kind"].removeprefix("policy_panel_")
        _require(event["policy_version"] == POLICY_VERSION, "unsupported_panel_policy")
        sample_id = event["sample_id"]
        _require(isinstance(sample_id, str) and len(sample_id) == 64)
        market = event["pool_address"], event["token_address"]
        _require(all(isinstance(x, str) and x for x in market))
        revision, segment = event["release_revision"], event["release_segment"]
        _require(isinstance(revision, str) and revision not in {"", "unknown"})
        _require(type(segment) is int and segment > 0)
        cutoff, at, recorded = (event[name] for name in
                                ("registration_cutoff_epoch", "entry_at_epoch", "recorded_at_epoch"))
        _require(all(_number(x) is not None and x > 0 for x in (cutoff, at, recorded)))
        _require(cutoff <= at <= recorded)
        horizon = event["horizon_seconds"]
        _require(type(horizon) is int and horizon in POLICY["horizons_seconds"])
        _require(event["due_at_epoch"] == at + horizon)
        _require(sample_id == _identity(POLICY_VERSION, segment, revision, market, horizon, at))
        _require(event["id"] == event["record_id"] == "policy-panel:" + _identity(POLICY_VERSION, kind, sample_id))
        entry, features, quote = event["entry"], event["features"], event["entry_quote"]
        _require(type(entry["notional_usd"]) in (int, float) and entry["notional_usd"] == 100)
        _require((_number(entry["effective_price_usd"]) or 0) > 0)
        _require(_number(entry["fee_usd"]) is not None and entry["fee_usd"] >= 0)
        _require(_valid_quote({"candidate": event, "quote": {**quote, "execution_liquidity_supported": True}}, at) is None)
        _require(_fresh_security({"candidate": event, "security_check": features["security_check_at_entry"]}, at))
        for cohort in COHORTS[1:]:
            _require(features.get(cohort) is None or type(features[cohort]) is bool)
        _require(features["cohorts"] == ["all_eligible"] + [c for c in COHORTS[1:] if features.get(c) is True])
        cost = _number(features.get("modeled_flat_cost_bps"))
        _require(features.get("modeled_flat_cost_bps") is None or cost is not None)
        for lookback in POLICY["lookbacks_seconds"]:
            prefix = f"past_{lookback}s"
            value, reference, span = (features[prefix + suffix] for suffix in
                                      ("_return_bps", "_reference_observed_at_epoch", "_actual_span_seconds"))
            _require(value is None or _number(value) is not None)
            _require((value is None and reference is None and span is None) or
                     (value is not None and _number(reference) is not None and reference > 0
                      and _number(span) is not None and lookback <= span <= lookback + 3.5
                      and quote["updated_at_epoch"] - reference == span))
            expected = value >= cost if value is not None and cost is not None and cost > 0 else None
            _require(features[prefix + "_above_cost"] is expected)
        if kind == "start":
            _require(recorded == at and event["deadline_epoch"] == at + horizon + 2.0)
        else:
            _require(event["status"] in {"labeled", "missing"})
            _require(event["endpoint_delay_seconds"] == recorded - event["due_at_epoch"])
            if event["status"] == "missing":
                _require(isinstance(event["missing_reason"], str) and bool(event["missing_reason"]))
                _require(event["result"] is None and event["exit_quote"] is None)
            else:
                _require(event["missing_reason"] is None and 0 <= event["endpoint_delay_seconds"] <= 2)
                exit_quote, result = event["exit_quote"], event["result"]
                _require(_valid_quote({"candidate": event, "quote": {**exit_quote, "execution_liquidity_supported": True}}, recorded, quote["slot"]) is None)
                _require(exit_quote["updated_at_epoch"] >= quote["updated_at_epoch"])
                _require(all(_number(result[k]) is not None for k in
                             ("net_pnl_usd", "net_return_bps_on_notional", "mark_return_bps")))
                _require(math.isclose(result["net_return_bps_on_notional"], result["net_pnl_usd"] * 100,
                                     rel_tol=1e-12, abs_tol=1e-9))
    except (KeyError, TypeError, AttributeError, OverflowError):
        raise AnalysisError("invalid_panel_event") from None


def _partition(start):
    return start["registration_cutoff_epoch"], start["release_revision"], start["release_segment"]


def _stratum(start):
    # Half-open [25*k,25*(k+1)) buckets; exact observed fees are not rounded.
    return (start["pool_address"], start["token_address"],
            int(start["entry_at_epoch"] // 3600) * 3600,
            start["entry_quote"]["trade_fee_bps"],
            math.floor(start["features"]["modeled_flat_cost_bps"] / 25))


def _match(starts):
    """Only start fields enter this function; endpoints cannot influence pairing."""
    treated, controls = [], defaultdict(list)
    for start in starts:
        flag = start["features"][PRIMARY]
        if flag is True:
            treated.append(start)
        elif flag is False:
            controls[_stratum(start)].append(start)
    pairs, unmatched, used = [], [], set()
    for start in sorted(treated, key=lambda s: (s["entry_at_epoch"], s["sample_id"])):
        candidates = [s for s in controls[_stratum(start)] if s["sample_id"] not in used]
        if not candidates:
            unmatched.append(start["sample_id"])
            continue
        control = min(candidates, key=lambda s: (abs(s["entry_at_epoch"] - start["entry_at_epoch"]),
                                                s["entry_at_epoch"], s["sample_id"]))
        used.add(control["sample_id"])
        pairs.append((start, control))
    unused = sorted(s["sample_id"] for group in controls.values() for s in group if s["sample_id"] not in used)
    return pairs, unmatched, unused


def _status(start, outcomes, as_of):
    outcome = outcomes.get(start["sample_id"])
    if outcome is not None:
        return outcome["status"]
    return "open_overdue" if as_of > start["deadline_epoch"] else "open"


def _mean(values):
    if not values:
        return None
    try:
        result = math.fsum(values) / len(values)
    except OverflowError:
        raise AnalysisError("nonfinite_aggregate") from None
    _require(math.isfinite(result), "nonfinite_aggregate")
    return result


def _describe(starts, outcomes, as_of):
    counts, reasons, pnls = Counter(), Counter(), []
    for start in starts:
        status = _status(start, outcomes, as_of)
        counts[status] += 1
        outcome = outcomes.get(start["sample_id"])
        if status == "labeled":
            pnls.append(outcome["result"]["net_pnl_usd"])
        elif status == "missing":
            reasons[outcome["missing_reason"]] += 1
    return {"starts": len(starts), **{k: counts[k] for k in ("labeled", "missing", "open", "open_overdue")},
            "positive_net": sum(pnl > 0 for pnl in pnls),
            "mean_net_pnl_usd_observed": _mean(pnls),
            "missing_reasons": dict(sorted(reasons.items()))}


def _analyze_segment(starts, outcomes, as_of):
    primary = [s for s in starts if s["horizon_seconds"] == 900]
    # Freeze all assignments before any outcome is inspected, including open starts.
    matched, unmatched, unused = _match(primary)
    pairs, pair_counts, deltas = [], Counter(), []
    for treated, control in matched:
        statuses = [_status(s, outcomes, as_of) for s in (treated, control)]
        pair_counts["/".join(statuses)] += 1
        complete = statuses == ["labeled", "labeled"]
        pnls = [outcomes[s["sample_id"]]["result"]["net_pnl_usd"] if status == "labeled" else None
                for s, status in zip((treated, control), statuses)]
        difference = pnls[0] - pnls[1] if complete else None
        if complete:
            deltas.append(difference)
        pool, token, hour, fee, bucket = _stratum(treated)
        pairs.append({"treated_sample_id": treated["sample_id"], "control_sample_id": control["sample_id"],
                      "treated_entry_at_epoch": treated["entry_at_epoch"], "control_entry_at_epoch": control["entry_at_epoch"],
                      "pool_address": pool, "token_address": token, "entry_utc_hour_epoch": hour,
                      "observed_entry_fee_bps": fee, "flat_cost_bucket_lower_bps": bucket * 25,
                      "matching_hour_closed": as_of >= hour + 3600,
                      "treated_status": statuses[0], "control_status": statuses[1],
                      "treated_missing_reason": outcomes.get(treated["sample_id"], {}).get("missing_reason"),
                      "control_missing_reason": outcomes.get(control["sample_id"], {}).get("missing_reason"),
                      "treated_net_pnl_usd_observed": pnls[0], "control_net_pnl_usd_observed": pnls[1],
                      "net_pnl_difference_usd_observed": difference})
    first = starts[0]
    cohorts = {}
    for cohort in COHORTS:
        if cohort == "all_eligible":
            cohorts[cohort] = {"true": len(primary), "false": 0, "unknown": 0}
        else:
            cohorts[cohort] = {label: sum(s["features"].get(cohort) is flag for s in primary)
                               for label, flag in (("true", True), ("false", False), ("unknown", None))}
    return {"registration_cutoff_epoch": first["registration_cutoff_epoch"],
            "release_revision": first["release_revision"], "release_segment": first["release_segment"],
            "starts_by_horizon": {str(h): sum(s["horizon_seconds"] == h for s in starts) for h in POLICY["horizons_seconds"]},
            "primary_cohort_start_counts": cohorts,
            "primary_groups": {name: _describe([s for s in primary if s["features"][PRIMARY] is flag], outcomes, as_of)
                               for name, flag in (("qualifying", True), ("nonqualifying", False), ("unknown_excluded", None))},
            "matched_pairs": len(pairs), "complete_pairs": len(deltas),
            "pairs_with_missing": sum("missing" in (p["treated_status"], p["control_status"]) for p in pairs),
            "pairs_with_open": sum(any(p[k].startswith("open") for k in ("treated_status", "control_status")) for p in pairs),
            "pairs_in_open_entry_hour": sum(not p["matching_hour_closed"] for p in pairs),
            "pair_status_counts": dict(sorted(pair_counts.items())),
            "mean_paired_net_pnl_difference_usd_observed": _mean(deltas),
            "unmatched_qualifying": len(unmatched), "unused_nonqualifying": len(unused),
            "unmatched_qualifying_sample_ids": unmatched, "unused_nonqualifying_sample_ids": unused,
            "pairs": pairs}


def analyze(records, *, as_of_epoch=None, max_panel_records=MAX_PANEL_RECORDS,
            max_input_records=MAX_INPUT_RECORDS):
    """Analyze a finite event snapshot. No timestamps or outcomes are invented.

    Exact duplicate events are ignored after excluding storage envelope fields.
    Conflicting event IDs, duplicate sample starts/terminals, and changed frozen
    entry facts fail closed. Orphan outcomes are counted but never supply starts.
    """
    _require(all(type(n) is int and n > 0 for n in (max_panel_records, max_input_records)), "invalid_analysis_limit")
    _require(as_of_epoch is None or (_number(as_of_epoch) is not None and as_of_epoch > 0), "invalid_analysis_clock")
    registration_id, registration_hash = _registration()
    starts, outcomes, seen, groups = {}, {}, {}, defaultdict(list)
    counts, latest, earliest = Counter(), 0.0, None
    for record in records:
        counts["input_records"] += 1
        _require(counts["input_records"] <= max_input_records, "input_record_limit_exceeded")
        _require(isinstance(record, dict), "invalid_journal_record")
        kind = record.get("kind")
        _require(isinstance(kind, str) and bool(kind), "invalid_journal_kind")
        if kind not in {"policy_panel_start", "policy_panel_outcome"}:
            counts["ignored_records"] += 1
            continue
        counts["panel_records"] += 1
        _require(counts["panel_records"] <= max_panel_records, "panel_record_limit_exceeded")
        event = {k: v for k, v in record.items() if k not in {"written_at", "schema_version"}}
        canonical = _canonical(event)
        _require(len(canonical) <= MAX_RECORD_BYTES, "panel_record_bytes_exceeded")
        _validate(event)
        fingerprint = hashlib.sha256(canonical).digest()
        event_id = event["id"]
        if event_id in seen:
            _require(seen[event_id] == fingerprint, "conflicting_duplicate_panel_event")
            counts["identical_duplicate_events"] += 1
            continue
        seen[event_id] = fingerprint
        target = starts if kind == "policy_panel_start" else outcomes
        _require(event["sample_id"] not in target, "duplicate_sample_event")
        target[event["sample_id"]] = deepcopy(event)
        latest = max(latest, event["recorded_at_epoch"])
        earliest = min(earliest, event["recorded_at_epoch"]) if earliest is not None else event["recorded_at_epoch"]
    if as_of_epoch is None:
        as_of_epoch = latest or None
    _require(as_of_epoch is None or as_of_epoch >= latest, "events_after_analysis_clock")
    for sample_id, start in starts.items():
        if sample_id in outcomes:
            _require(all(start[k] == outcomes[sample_id][k] for k in FROZEN_FIELDS), "outcome_changed_frozen_entry")
        groups[_partition(start)].append(start)
    # Detect overlapping starts rather than silently counting duplicated exposure.
    clocks = {}
    for start in sorted(starts.values(), key=lambda s: (s["entry_at_epoch"], s["sample_id"])):
        key = (_partition(start), start["pool_address"], start["token_address"], start["horizon_seconds"])
        _require(start["entry_at_epoch"] >= clocks.get(key, 0), "overlapping_same_market_horizon_starts")
        clocks[key] = start["deadline_epoch"]
    orphans = sorted(set(outcomes) - set(starts))
    return {"analysis_version": ANALYSIS_VERSION, "policy_version": POLICY_VERSION,
            "registration_id": registration_id, "registration_sha256": registration_hash,
            "primary_horizon_seconds": 900, "primary_cohort": PRIMARY,
            "as_of_epoch": as_of_epoch, "first_panel_event_at_epoch": earliest, "last_panel_event_at_epoch": latest or None,
            "inputs": {**{k: counts[k] for k in ("input_records", "ignored_records", "panel_records", "identical_duplicate_events")},
                       "unique_starts": len(starts), "unique_outcomes": len(outcomes),
                       "orphan_outcomes": len(orphans), "orphan_outcome_sample_ids": orphans,
                       "max_panel_records": max_panel_records, "max_input_records": max_input_records,
                       "max_record_bytes": MAX_RECORD_BYTES, "truncated_by_limit": False,
                       "duplicate_policy": "identical events deduplicated excluding storage envelope; conflicts fail closed",
                       "completeness": "unverified; retained or filtered inputs may omit entire samples"},
            "matching": {**MATCHING, "flat_cost_buckets": "[25*k,25*(k+1)) bps",
                         "independent_partitions": "registration cutoff, release revision, release segment; never pooled"},
            "segments": [_analyze_segment(group, outcomes, as_of_epoch) for _, group in sorted(groups.items())],
            "interpretation": [
                "Descriptive pilot only. No significance, causal effect or profitability claim; no portfolio backtest.",
                "Assignments use every supplied start, including open/missing outcomes; unknown history is excluded. Missing controls are never replaced.",
                "Means condition on observed endpoints; missing and open outcomes are never zero. Open-overdue means no terminal event was supplied, not a proven collection failure.",
                "Matching describes this input snapshot. Open entry hours are provisional because later starts can change the nearest unused match.",
                "Retained or filtered journals may omit starts, outcomes or whole matched sets. Orphans flag known gaps; absence of orphans does not establish completeness.",
                "Cohorts and horizons overlap; market/hour observations are dependent. Pair missing/open counts can overlap. No common support is inconclusive.",
            ]}


class JournalSnapshot:
    """Read fixed file byte ranges without any writer-side storage operations."""
    def __init__(self, paths, *, max_read_bytes=MAX_READ_BYTES, max_record_bytes=MAX_RECORD_BYTES):
        _require(all(type(n) is int and n > 0 for n in (max_read_bytes, max_record_bytes)), "invalid_read_limit")
        unique = sorted({Path(path).resolve() for path in paths})
        self.files = [(path, path.stat().st_size) for path in unique]
        self.max_record_bytes = max_record_bytes
        self.captured_at_epoch = time.time()
        total = sum(size for _, size in self.files)
        _require(total <= max_read_bytes, "journal_read_bytes_exceeded")
        self.stats = {"files": len(self.files), "snapshot_bytes": total, "max_read_bytes": max_read_bytes,
                      "bytes_read": 0, "partial_tail_records_ignored": 0, "partial_tail_bytes_ignored": 0}

    def __iter__(self):
        for path, size in self.files:
            with path.open("rb") as source:
                while source.tell() < size:
                    remaining = size - source.tell()
                    line = source.readline(min(remaining, self.max_record_bytes + 1))
                    _require(bool(line), "journal_shrank_during_read")
                    _require(len(line) <= self.max_record_bytes, "journal_record_bytes_exceeded")
                    self.stats["bytes_read"] += len(line)
                    if not line.endswith(b"\n"):
                        _require(source.tell() == size, "journal_shrank_during_read")
                        self.stats["partial_tail_records_ignored"] += 1
                        self.stats["partial_tail_bytes_ignored"] += len(line)
                        break
                    try:
                        yield _strict_json(line)
                    except (ValueError, TypeError, RecursionError):
                        raise AnalysisError("invalid_journal_json") from None


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-dir", type=Path, default=Path("data/whale-research"))
    parser.add_argument("--journal", type=Path, action="append", help="Explicit JSONL input; repeat for multiple files")
    parser.add_argument("--max-read-bytes", type=int, default=MAX_READ_BYTES)
    parser.add_argument("--max-panel-records", type=int, default=MAX_PANEL_RECORDS)
    parser.add_argument("--as-of-epoch", type=float, help="Original capture time for an exported immutable journal")
    args = parser.parse_args()
    try:
        paths = args.journal if args.journal is not None else args.data_dir.glob("whale-events-????-??-??.jsonl")
        snapshot = JournalSnapshot(paths, max_read_bytes=args.max_read_bytes)
        as_of = snapshot.captured_at_epoch if args.as_of_epoch is None else args.as_of_epoch
        result = analyze(snapshot, as_of_epoch=as_of, max_panel_records=args.max_panel_records)
        result["journal_snapshot"] = snapshot.stats
        print(json.dumps(result, indent=2, allow_nan=False))
    except (AnalysisError, OSError) as exc:
        parser.exit(2, f"analysis failed: {exc if isinstance(exc, AnalysisError) else 'journal_read_failed'}\n")


if __name__ == "__main__":
    main()
