"""Frozen v3 conditional evaluator. CLI evaluation requires a reviewed source receipt.

Primary reads are bounded, hashed, and read-only. No network/account/order code exists.
Validation discloses schema and clocks only. Calculation uses exact rational arithmetic
from finite Decimal source values and the exact frozen matched-quantity formula.
All bounds are conditional on UNVERIFIED C1-C6; none certifies executable profit.
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import io
import json
import os
import re
import stat
import zipfile
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation, localcontext
from fractions import Fraction as Q
from pathlib import Path
from urllib.parse import urlparse

ROOT = Path("/home/seed/.codex/visualizations/2026/11/08/01a1bc70-6841-7ad3-8e86-a336e606f882")
PLAN_PATH = ROOT / "defi-sol-carry-conditional-bounds-plan-v3-20261110.json"
PLAN_SHA256 = "b03113e0849f509cf68b0eeafc6648892e81d78c62a33606f211a415f565a047"
HOUR = 3_600_000
MINUTE = 60_000
JITTER = 15_000
MAX_FILE = 2 * 1024 * 1024
MAX_TOTAL = 24 * 1024 * 1024
FUNDING_HEADER = ["calc_time", "funding_interval_hours", "last_funding_rate"]
CANDLE_HEADER = ["open_time", "open", "high", "low", "close", "volume", "close_time",
                 "quote_volume", "count", "taker_buy_volume", "taker_buy_quote_volume", "ignore"]
CONDITIONAL = "CONDITIONAL on UNVERIFIED C1-C6 where applicable; not executable profit or certified survival"
REQUIRED_FLAGS = {key: False for key in (
    "exact_v2_requirements_met", "executable_profit_verified", "funding_archive_charge_semantics_verified",
    "funding_interval_orientation_verified", "historical_commissions_verified",
    "historical_liquidation_survival_verified", "instrument_identity_verified")}


class InvalidInput(ValueError):
    pass


def require(condition, message):
    if not condition:
        raise InvalidInput(message)


def utc_ms(text):
    return int(datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp() * 1000)


def sha(data):
    return hashlib.sha256(data).hexdigest()


def integer(raw):
    require(bool(re.fullmatch(r"[0-9]+", raw)), "noncanonical nonnegative integer")
    require(len(raw) <= 20, "integer exceeds size limit")
    return int(raw)


def decimal(raw):
    require(len(raw) <= 80, "decimal exceeds size limit")
    try:
        value = Decimal(raw)
    except InvalidOperation as exc:
        raise InvalidInput("invalid decimal") from exc
    require(value.is_finite(), "nonfinite decimal")
    require(abs(value.adjusted()) <= 40 or value == 0, "decimal exponent exceeds limit")
    return value


@dataclass(frozen=True)
class Candle:
    row: int
    time: int
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    volume: Decimal
    trades: int
    original: tuple[str, ...]


@dataclass(frozen=True)
class Event:
    row: int
    time: int
    interval_hours: int
    rate: Decimal
    original: tuple[str, ...]

    @property
    def window(self):
        return (self.time - JITTER, self.time + JITTER)


def fail(errors, scope, code, detail, row=None):
    errors.append({"scope": scope, "code": code, "detail": detail, "row": row})


def rows_of(data):
    try:
        text = data.decode("utf-8", errors="strict")
    except UnicodeError as exc:
        raise InvalidInput("CSV is not UTF-8") from exc
    require("\x00" not in text, "CSV contains NUL")
    rows = list(csv.reader(io.StringIO(text), strict=True))
    require(len(rows) <= 50_000, "CSV exceeds row limit")
    return rows


def parse_candles(data, scope, step, scale, start, stop, header, errors):
    """No price or return output. Invalid rows remain explicit failures."""
    rows = rows_of(data)
    if header:
        if not rows or rows[0] != CANDLE_HEADER:
            fail(errors, scope, "candle_header", "expected exact futures header")
            return {}
        rows = rows[1:]
    parsed = {}
    previous = None
    seen = set()
    for number, row in enumerate(rows, 2 if header else 1):
        try:
            require(len(row) == 12, "expected 12 candle columns")
            native = integer(row[0])
            require(native % scale == 0, "wrong timestamp units or fractional millisecond")
            opened = native // scale
            require(start <= opened < stop and opened % step == 0, "noncanonical interval open")
            require(integer(row[6]) == native + step * scale - 1, "noncanonical interval close")
            require(opened not in seen, "duplicate candle identity")
            seen.add(opened)
            require(previous is None or opened > previous, "non-increasing candle identity")
            previous = opened
            o, h, l, c = [decimal(value) for value in row[1:5]]
            require(0 < l <= min(o, c) <= max(o, c) <= h, "incoherent or nonpositive OHLC")
            vol = decimal(row[5])
            count = integer(row[8])
            require(vol >= 0, "negative volume")
            # Validate otherwise-unused numeric fields without treating mark volume as activity.
            require(all(decimal(row[i]) >= 0 for i in (7, 9, 10)), "negative auxiliary volume")
            decimal(row[11])
            parsed[opened] = Candle(number, opened, o, h, l, c, vol, count, tuple(row))
        except (InvalidInput, InvalidOperation) as exc:
            fail(errors, scope, "invalid_candle", str(exc), number)
    return parsed


def parse_funding(data, start, stop, errors):
    rows = rows_of(data)
    if not rows or rows[0] != FUNDING_HEADER:
        fail(errors, "funding", "funding_header", "expected exact funding archive header")
        return []
    events = []
    previous = None
    seen = set()
    for number, row in enumerate(rows[1:], 2):
        try:
            require(len(row) == 3, "expected 3 funding columns")
            time = integer(row[0])
            require(start <= time < stop, "funding time outside October UTC milliseconds")
            require(time not in seen, "duplicate funding charge identity")
            seen.add(time)
            require(previous is None or time > previous, "non-increasing funding identity")
            previous = time
            interval = decimal(row[1])
            require(interval > 0 and interval == interval.to_integral_value(), "interval must be a positive integer")
            rate = decimal(row[2])
            events.append(Event(number, time, int(interval), rate, tuple(row)))
        except (InvalidInput, InvalidOperation) as exc:
            fail(errors, "funding", "invalid_funding_record", str(exc), number)
    return events


def intersecting_hours(lower, upper):
    """Closed [hour,hour+HOUR] intersections, including both bars at a boundary."""
    require(lower <= upper, "reversed time window")
    first = (lower // HOUR) * HOUR
    if lower % HOUR == 0:
        first -= HOUR
    return list(range(first, (upper // HOUR) * HOUR + 1, HOUR))


def classify(event, entry, exit):
    lo, hi = event.window
    if hi < entry or lo > exit + MINUTE:
        return "excluded"
    if lo > entry + MINUTE and hi < exit:
        return "held"
    return "ambiguous"


def clock_coverage(events, entry, exit, allow_c6, errors):
    classified = [{"row": e.row, "calc_time": e.time, "window": list(e.window),
                   "classification": classify(e, entry, exit)} for e in events]
    for e in classified:
        if e["classification"] == "ambiguous":
            fail(errors, "funding_clock", "boundary_ambiguous", "closed funding window touches execution uncertainty", e["row"])
    head_indices = [i for i, e in enumerate(events) if e.window[1] < entry]
    head = max(head_indices) if head_indices else None
    checks = []
    if head is None or head + 1 >= len(events):
        fail(errors, "funding_clock", "missing_observed_head", "entry needs an observed pre-entry event and observed successor")
    else:
        following = events[head + 1]
        if following.window[0] <= entry + MINUTE:
            fail(errors, "funding_clock", "entry_not_bracketed", "observed successor does not lie wholly beyond entry minute")
        for i in range(head + 1, len(events)):
            prev, current = events[i-1], events[i]
            gap = current.time - prev.time
            forward = abs(gap - prev.interval_hours * HOUR) <= 2 * JITTER
            backward = abs(gap - current.interval_hours * HOUR) <= 2 * JITTER
            checks.append({"previous_row": prev.row, "row": current.row, "gap_ms": gap,
                           "previous_interval_forward_pass": forward, "current_interval_backward_pass": backward})
            if not (forward and backward):
                fail(errors, "funding_clock", "dual_cadence_failure", "both interval orientations must pass within 30000ms", current.row)
    post = [e for e in events if e.window[0] > exit + MINUTE]
    tail = {"status": "unknown"}
    if post:
        tail = {"status": "observed_post_exit", "row": post[0].row, "window": list(post[0].window)}
    elif events and allow_c6:
        last = events[-1]
        center = last.time + last.interval_hours * HOUR
        window = [center - JITTER, center + JITTER]
        if window[0] > exit + MINUTE:
            tail = {"status": "assumed_tail_coverage", "condition": "C6_UNVERIFIED", "window": window,
                    "observed": False, "rate": None, "mark": None, "cashflow": None}
        else:
            fail(errors, "funding_clock", "tail_window_not_after_exit", "assumed successor must lie wholly after exit minute")
    else:
        fail(errors, "funding_clock", "missing_tail_coverage", "no observed post-exit event; explicit C6 required")
    return {"events": classified, "cadence_checks": checks, "tail": tail,
            "completeness_independently_verified": False, "interval_orientation_verified": False}


class ImmutableInputs:
    def __init__(self):
        self.total = 0
        self.records = []

    def read(self, path, expected_hash, limit=MAX_FILE, expected_bytes=None):
        path = Path(path)
        require(path.is_absolute(), "input path must be absolute")
        def identity(st):
            return (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)
        # O_NONBLOCK prevents a malicious FIFO from hanging before the regular-file test.
        # O_NOFOLLOW closes the final-component symlink race between lstat and open.
        try:
            descriptor = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
        except OSError as exc:
            raise InvalidInput("cannot open immutable input: " + str(path)) from exc
        with os.fdopen(descriptor, "rb") as stream:
            before = os.fstat(stream.fileno())
            require(stat.S_ISREG(before.st_mode), "input must be a regular file")
            require(before.st_size <= min(limit, MAX_FILE), "input exceeds bounded size")
            data = stream.read(min(limit, MAX_FILE) + 1)
            after = os.fstat(stream.fileno())
            current = path.lstat()
        require(identity(before) == identity(after) == identity(current), "input changed or replaced during read")
        require(stat.S_ISREG(current.st_mode), "current input path is not a regular file")
        require(len(data) == before.st_size, "read length differs from file size")
        require(len(data) <= min(limit, MAX_FILE), "bounded read overflow")
        require(expected_bytes is None or len(data) == expected_bytes, "raw byte count mismatch")
        require(sha(data) == expected_hash, "SHA256 mismatch: " + str(path))
        self.total += len(data)
        require(self.total <= MAX_TOTAL, "aggregate input byte limit exceeded")
        self.records.append({"path": str(path), "sha256": sha(data), "bytes": len(data)})
        return data


def inflate(archive, checksum, archive_name, member, expected_size):
    """Official checksum identity, one exact member, bounded inflation, CRC checked."""
    try:
        parts = checksum.decode("ascii").strip().split()
        require(len(parts) == 2 and parts[1].lstrip("*") == archive_name, "official checksum filename mismatch")
        require(parts[0].lower() == sha(archive), "official archive checksum mismatch")
        with zipfile.ZipFile(io.BytesIO(archive)) as z:
            infos = z.infolist()
            require(len(infos) == 1 and infos[0].filename == member and "/" not in member,
                    "archive must contain the single expected member")
            info = infos[0]
            require(not info.is_dir() and not (info.flag_bits & 1), "encrypted/directory member forbidden")
            require(info.file_size == expected_size and 0 <= info.file_size <= MAX_FILE, "archive inflated size mismatch/limit")
            with z.open(info, "r") as stream:
                data = stream.read(MAX_FILE + 1)
            require(len(data) == info.file_size, "inflated length mismatch")
        return data
    except (UnicodeError, zipfile.BadZipFile, RuntimeError) as exc:
        raise InvalidInput("invalid archive/checksum: " + str(exc)) from exc


def load_inputs():
    """Only reads retained inputs. Hash every manifest reference, including HTTP451 bodies."""
    reader = ImmutableInputs()
    plan = json.loads(reader.read(PLAN_PATH, PLAN_SHA256))
    v2 = plan["lineage"]["v2_plan"]
    reader.read(v2["path"], v2["sha256"])
    carry_ref = plan["lineage"]["carry_raw_manifest"]
    spot_ref = plan["lineage"]["spot_hourly_raw_manifest"]
    carry = json.loads(reader.read(carry_ref["path"], carry_ref["sha256"]))
    spot = json.loads(reader.read(spot_ref["path"], spot_ref["sha256"]))
    raw = {}
    for request in carry["requests"]:
        require(request["id"] not in raw, "duplicate request identity")
        raw[request["id"]] = reader.read(request["raw_path"], request["raw_sha256"],
                                         request["limit"], request["raw_bytes"])
    requests = {r["id"]: r for r in carry["requests"]}
    archives = {}
    for integrity in carry["archive_integrity"]:
        request = requests[integrity["archive_request_id"]]
        require(integrity["dataset"] not in archives, "duplicate dataset identity")
        require(request["http_status"] == 200, "archive response not HTTP200")
        archives[integrity["dataset"]] = inflate(raw[integrity["archive_request_id"]],
            raw[integrity["checksum_request_id"]], Path(urlparse(request["url"]).path).name,
            integrity["csv_member"], integrity["csv_bytes"])
    # Verify every referenced spot raw file and checksum. Only pilot CSV is interpreted.
    for file in spot["files"]:
        archive = reader.read(file["zip_path"], file["zip_sha256"], expected_bytes=file["zip_bytes"])
        checksum = reader.read(file["checksum_path"], file["checksum_sha256"], 1024)
        data = inflate(archive, checksum, Path(urlparse(file["zip_url"]).path).name,
                       file["csv_member"], file["csv_bytes"])
        if file["month"] == "2026-10":
            require("spot1h" not in archives, "duplicate pilot spot archive")
            archives["spot1h"] = data
    return plan, archives, {"verified_inputs": reader.records, "carry_requests": carry["requests"],
                            "spot_archives": spot["files"], "network_requests_made": 0,
                            "v2_failures_preserved": plan["lineage"]["v2_failures"]}


def validate(plan, archives, provenance):
    section = plan["unchanged_v2_economic_and_execution_sections"]
    entry = utc_ms(section["pilot"]["entry_minute_open_utc"])
    exit = utc_ms(section["pilot"]["exit_minute_open_utc"])
    start, stop = utc_ms("2026-10-01T00:00:00Z"), utc_ms("2026-11-01T00:00:00Z")
    errors, candles = [], {}
    specs = [("spot1h", HOUR, 1000, start, stop, False),
             ("USDⓈ-M trade1h", HOUR, 1, start, stop, True),
             ("USDⓈ-M mark1h", HOUR, 1, start, stop, True)]
    for leg in ("spot", "perp"):
        for endpoint, time in (("entry", entry), ("exit", exit)):
            day = (time // (24 * HOUR)) * 24 * HOUR
            specs.append((f"{leg} {endpoint}1m", MINUTE, 1000 if leg == "spot" else 1,
                          day, day + 24 * HOUR, leg == "perp"))
    for name, step, scale, first, end, header in specs:
        try:
            require(name in archives, "missing retained dataset")
            candles[name] = parse_candles(archives[name], name, step, scale, first, end, header, errors)
        except (InvalidInput, csv.Error) as exc:
            fail(errors, name, "unreadable_dataset", str(exc))
            candles[name] = {}
    try:
        events = parse_funding(archives["funding archive corroboration only"], start, stop, errors)
    except (KeyError, InvalidInput, csv.Error) as exc:
        fail(errors, "funding", "unreadable_dataset", str(exc))
        events = []
    clocks = clock_coverage(events, entry, exit, True, errors)
    mark = candles["USDⓈ-M mark1h"]
    needed_path = intersecting_hours(entry, exit + MINUTE)
    missing_path = [t for t in needed_path if t not in mark]
    if missing_path:
        fail(errors, "margin_path", "missing_mark_path", "missing canonical hourly marks: " + repr(missing_path))
    for e in events:
        if classify(e, entry, exit) == "held":
            required = intersecting_hours(*e.window)
            if any(t not in mark for t in required):
                fail(errors, "funding_mark", "missing_event_mark", "incomplete closed intersecting-hour mark coverage", e.row)
    endpoints = {}
    for leg in ("spot", "perp"):
        for endpoint, time in (("entry", entry), ("exit", exit)):
            name = f"{leg} {endpoint}1m"
            bar = candles[name].get(time)
            if bar is None or bar.volume <= 0 or bar.trades <= 0:
                fail(errors, "execution", "endpoint_unavailable_or_inactive", name)
            else:
                endpoints[f"{leg}_{endpoint}"] = bar
    report = {"schema": "conditional-carry-validation-v1", "conditional_label": CONDITIONAL,
              "plan_sha256": PLAN_SHA256, "required_status_flags": plan["report_contract"]["required_status_flags"],
              "conditions": [{**c, "status": "UNVERIFIED"} for c in plan["unverified_conditions_required_for_any_numeric_bound"]],
              "validation_failures": errors, "necessary_checks_passed": not errors,
              "no_funding_aggregates_rate_sign_summaries_prices_or_returns_emitted": True,
              "clocks": clocks, "holding_mark_coverage": {"expected_hours": len(needed_path), "missing_hours": missing_path},
              "dataset_coverage": {name: {"valid_rows": len(bars), "first_open": min(bars) if bars else None,
                                         "last_open": max(bars) if bars else None} for name, bars in candles.items()},
              "provenance": provenance}
    return report, {"entry": entry, "exit": exit, "events": events, "mark": mark,
                    "endpoints": endpoints, "path": needed_path}


def fixed_quantity(spot_entry, perp_entry, spot_fee, perp_fee):
    return min(Q(2500) / (spot_entry * (1 + spot_fee)), Q(7500) / (perp_entry * (1 + perp_fee)))


def economics(endpoints, scenario):
    s = Q(Decimal(scenario["adverse_price_bps_per_fill"])) / 10000
    sf = Q(Decimal(scenario["spot_fee_bps_per_fill"])) / 10000
    pf = Q(Decimal(scenario["perp_fee_bps_per_fill"])) / 10000
    se, sx, fe, fx = [Q(endpoints[k].open) for k in ("spot_entry", "spot_exit", "perp_entry", "perp_exit")]
    ase, asx, afe, afx = se * (1+s), sx * (1-s), fe * (1-s), fx * (1+s)
    q = fixed_quantity(ase, afe, sf, pf)
    notionals = {"spot_entry": q*ase, "spot_exit": q*asx, "perp_entry": q*afe, "perp_exit": q*afx}
    fees = {key: notional*(sf if key.startswith("spot") else pf) for key, notional in notionals.items()}
    raw_pair = q*((sx-se)+(fe-fx))
    spot_pnl, perp_pnl = q*(asx-ase), q*(afe-afx)
    return {"quantity_sol_constant": q, "raw_prices": dict(zip(("spot_entry", "spot_exit", "perp_entry", "perp_exit"), (se,sx,fe,fx))),
            "adverse_prices": dict(zip(("spot_entry", "spot_exit", "perp_entry", "perp_exit"), (ase,asx,afe,afx))),
            "raw_basis_entry_F_minus_S": fe-se, "raw_basis_exit_F_minus_S": fx-sx,
            "raw_basis_change": (fx-sx)-(fe-se), "raw_paired_trade_pnl": raw_pair,
            "basis_identity_exact": raw_pair == q*((fe-se)-(fx-sx)),
            "spot_pnl_after_adverse_prices": spot_pnl, "perp_pnl_after_adverse_prices": perp_pnl,
            "adverse_price_drag": raw_pair-spot_pnl-perp_pnl, "four_fee_notionals": notionals,
            "four_fee_legs": fees, "four_fees_total": sum(fees.values(), Q()),
            "nonfunding_net": spot_pnl+perp_pnl-sum(fees.values(), Q()),
            "spot_cash_unused_separate": Q(2500)-q*ase-fees["spot_entry"],
            "perp_initial_margin_after_entry_fee": Q(7500)-fees["perp_entry"],
            "initial_margin_admission": Q(7500)-fees["perp_entry"] >= q*afe,
            "perp_fee_rate": pf}


def funding_range(q, event, marks):
    hours = intersecting_hours(*event.window)
    require(all(t in marks for t in hours), "missing required event mark range")
    low, high = min(Q(marks[t].low) for t in hours), max(Q(marks[t].high) for t in hours)
    r = Q(event.rate)
    values = (q*r*low, q*r*high)
    return {"conditional_label": CONDITIONAL, "row": event.row, "original_record": event.original,
            "window": list(event.window), "intersecting_hours": hours, "mark_low": low, "mark_high": high,
            "lower": min(values), "upper": max(values)}


def margin_bounds(econ, event_ranges, events, marks, path):
    q = econ["quantity_sol_constant"]
    entry_price = econ["adverse_prices"]["perp_entry"]
    by_row = {e.row: e for e in events}
    hours, breaches = [], []
    for h in path:
        high = Q(marks[h].high)
        funding = Q()
        credited, debited = [], []
        for interval in event_ranges:
            event = by_row[interval["row"]]
            if event.rate > 0 and event.window[1] <= h:
                funding += interval["lower"]
                credited.append(event.row)
            elif event.rate < 0 and event.window[0] <= h + HOUR:
                funding += interval["lower"]
                debited.append(event.row)
        lower = econ["perp_initial_margin_after_entry_fee"] + funding + q*(entry_price-high)
        notional = q*high
        reserve = notional*econ["perp_fee_rate"]
        required = notional/Q(10) + reserve
        record = {"hour_open": h, "conditional_margin_lower": lower,
                  "conditional_margin_to_notional_lower": lower/notional,
                  "maintenance_stress_plus_closing_fee_reserve": required,
                  "closing_fee_reserve": reserve, "positive_credit_rows_available": credited,
                  "negative_debit_rows_possible": debited, "stress_breached": lower < required}
        hours.append(record)
        if record["stress_breached"]:
            breaches.append(h)
    return {"conditional_label": CONDITIONAL, "status": "conditional_stress_breached" if breaches else "conditional_stress_lower_bound_pass",
            "minimum_conditional_margin_lower": min(h["conditional_margin_lower"] for h in hours),
            "minimum_conditional_margin_to_notional_lower": min(h["conditional_margin_to_notional_lower"] for h in hours),
            "breach_hours": breaches, "hours": hours, "historical_liquidation_survival_verified": False,
            "spot_assets_or_cash_transferred": False, "negative_bound_is_not_proof_of_actual_liquidation": True}


def evaluate(plan, validation, state):
    errors = validation["validation_failures"]
    funding_bad = any(e["scope"] in ("funding", "funding_clock", "funding_mark", "margin_path", "USDⓈ-M mark1h") for e in errors)
    endpoints_bad = len(state["endpoints"]) != 4 or any(e["scope"] == "execution" or "1m" in e["scope"] for e in errors)
    path_bad = any(e["scope"] in ("margin_path", "USDⓈ-M mark1h") for e in errors)
    results = []
    for scenario in plan["unchanged_v2_economic_and_execution_sections"]["cost_scenarios"]:
        result = {"scenario": scenario, "conditional_label": CONDITIONAL, "conditional_funding_interval": None,
                  "conditional_net_interval": None, "conditional_full_capital_return_interval": None,
                  "conditional_margin": {"status": "unknown"}, "economic_decision": "inconclusive"}
        if endpoints_bad:
            result["component_status"] = "execution_prices_unknown"
            results.append(result)
            continue
        econ = economics(state["endpoints"], scenario)
        result["validated_nonfunding_components"] = econ
        result["endpoint_source_records"] = {key: {"row": bar.row, "open_time_ms": bar.time,
                                                   "original_record": bar.original}
                                             for key, bar in state["endpoints"].items()}
        result["coverage_status"] = {"funding_complete_conditional": not funding_bad,
                                     "holding_mark_path_complete": not path_bad,
                                     "all_necessary_validation_checks_passed": not errors}
        ranges = []
        for event in state["events"]:
            if classify(event, state["entry"], state["exit"]) == "held":
                try:
                    ranges.append(funding_range(econ["quantity_sol_constant"], event, state["mark"]))
                except InvalidInput:
                    pass  # The explicit missing-range failure was retained by validation.
        result["validated_event_components_not_a_total"] = ranges
        if not funding_bad:
            lower = sum((r["lower"] for r in ranges), Q())
            upper = sum((r["upper"] for r in ranges), Q())
            result["conditional_funding_interval"] = {"lower": lower, "upper": upper}
            netlo, nethi = econ["nonfunding_net"]+lower, econ["nonfunding_net"]+upper
            result["conditional_net_interval"] = {"lower": netlo, "upper": nethi}
            result["conditional_full_capital_return_interval"] = {"lower": netlo/10000, "upper": nethi/10000,
                                                                    "denominator_usdt": 10000, "annualized": False}
            if not path_bad and econ["initial_margin_admission"]:
                result["conditional_margin"] = margin_bounds(econ, ranges, state["events"], state["mark"], state["path"])
            if nethi <= 0:
                result["economic_decision"] = "reject_this_fixed_period_scenario_conditional_economics"
            elif netlo > 0 and result["conditional_margin"]["status"] == "conditional_stress_lower_bound_pass" and not errors:
                result["economic_decision"] = "positive_conditional_case_only"
        results.append(result)
    base_reject = results[0]["economic_decision"].startswith("reject_")
    both_positive = all(r["economic_decision"] == "positive_conditional_case_only" for r in results)
    return {"schema": "conditional-carry-bounds-v1", "conditional_label": CONDITIONAL, "validation": validation,
            "scenarios": results, "decision": "reject_current_pilot_conditional_economics" if base_reject else
            "eligible_to_consider_separately_frozen_prospective_feasibility_only" if both_positive else "inconclusive",
            "paper_or_live_trading_authorized": False, "profitable_strategy_established": False,
            "funded_equity_curve_produced": False}


def json_value(value):
    if isinstance(value, Q):
        with localcontext() as ctx:
            ctx.prec = 50
            approx = str(Decimal(value.numerator) / Decimal(value.denominator))
        return {"decimal_approx": approx, "exact_fraction": f"{value.numerator}/{value.denominator}"}
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, dict):
        return {k: json_value(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [json_value(v) for v in value]
    return value


def source_hashes():
    folder = Path(__file__).resolve().parent
    return {str(path.relative_to(folder)): sha(path.read_bytes())
            for path in sorted(folder.rglob("*.py"))}


def verify_freeze(path):
    """Parent creates receipt after independent review + synthetic tests, before outcomes."""
    require(path is not None, "evaluation needs a reviewed freeze receipt")
    receipt_path = Path(path)
    require(receipt_path.stat().st_size <= 64 * 1024, "freeze receipt exceeds limit")
    receipt = json.loads(receipt_path.read_bytes())
    require(receipt.get("plan_sha256") == PLAN_SHA256, "freeze plan differs")
    require(receipt.get("source_sha256") == source_hashes(), "source changed after freeze")
    require(receipt.get("independent_review_passed") is True and receipt.get("synthetic_tests_passed") is True,
            "independent review and synthetic tests required")
    require(receipt.get("outcomes_authorized") is True, "parent has not authorized outcomes")
    return {"path": str(receipt_path.resolve()), "sha256": sha(receipt_path.read_bytes()), "receipt": receipt}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("sources", "validate", "evaluate"))
    parser.add_argument("--freeze")
    args = parser.parse_args()
    try:
        if args.mode == "sources":
            report = {"plan_sha256": PLAN_SHA256, "source_sha256": source_hashes()}
        else:
            frozen = verify_freeze(args.freeze)  # Also gates actual-data schema/coverage run.
            plan, archives, provenance = load_inputs()
            provenance["implementation_freeze"] = frozen
            validation, state = validate(plan, archives, provenance)
            report = validation if args.mode == "validate" else evaluate(plan, validation, state)
        print(json.dumps(json_value(report), indent=2, sort_keys=True))
    except (InvalidInput, OSError, KeyError, ValueError, csv.Error) as exc:
        print(json.dumps({"schema": "conditional-carry-failure-v1", "conditional_label": CONDITIONAL,
                          "error_type": type(exc).__name__, "failure": str(exc), "total_bounds": None,
                          "required_status_flags": REQUIRED_FLAGS,
                          "v2_failure_status": "UNCHANGED: funding history and instrument identities unavailable (HTTP451)"}, indent=2))
        raise SystemExit(2)


if __name__ == "__main__":
    main()
