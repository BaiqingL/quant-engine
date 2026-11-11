"""Funded Kraken paper accounting from normalized, supplied durable facts.

This pure component does not authenticate a journal, clocks, source selection,
account fees, or executable fills. It never performs I/O or computes a signal.
"""
from __future__ import annotations

from copy import deepcopy
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation, localcontext

PROTOCOL_SHA256 = "f19a452c5c88b4a632cc201d23b97675845e4aca1ea44af63530c76719ba3b5d"
COVERAGE_CLARIFICATION_SHA256 = "6fef88f48194bbe6363da69d85f19660baa873357b63a156d56f8d1affd32270"
SECOND = 1_000_000_000
MINUTE = 60 * SECOND
HOUR = 3600 * SECOND
DAY = 24 * HOUR
INITIAL = Decimal("10000")
FEE = Decimal("0.008")
SLIPPAGE = {"base": Decimal("0.0005"), "stress": Decimal("0.0025")}
COMMON = {"kind", "evidence_id", "recorded_at_ns"}
FIELDS = {
    "decision": {"day_start_ns", "target_long", "valid"},
    "reference": {"window_start_ns", "observed_at_ns", "price", "valid", "coverage_valid"},
    "daily_mark": {"period_end_ns", "observed_at_ns", "close", "valid"},
}


class LedgerError(ValueError):
    pass


def _integer(value):
    return type(value) is int and value >= 0


def _price(raw, valid):
    if raw is not None and (not isinstance(raw, str) or len(raw) > 128):
        raise LedgerError("invalid_numeric_representation")
    if not valid:
        return None
    try:
        value = Decimal(raw) if isinstance(raw, str) else Decimal("NaN")
        if (not value.is_finite() or value <= 0
                or abs(value.adjusted()) > 1000 or abs(value.as_tuple().exponent) > 1000):
            raise ValueError
    except (InvalidOperation, ValueError):
        raise LedgerError("invalid_positive_decimal") from None
    return value


def _facts(events, start, as_of, duration_days=90):
    if (not _integer(start) or start % DAY or not _integer(as_of) or as_of < start
            or not isinstance(events, (list, tuple))
            or type(duration_days) is not int or not 1 <= duration_days <= 90):
        raise LedgerError("invalid_report_arguments")
    try:
        datetime.fromtimestamp((start + duration_days * DAY) // SECOND, timezone.utc)
    except (ValueError, OverflowError, OSError):
        raise LedgerError("unrepresentable_calendar") from None
    days = {start + i * DAY for i in range(duration_days)}
    windows = {d + HOUR for d in days} | {start + (duration_days - 1) * DAY + 23 * HOUR}
    decisions, references, marks = {}, {}, {}
    ids, previous = set(), -1
    for supplied in events:
        if not isinstance(supplied, dict) or supplied.get("kind") not in FIELDS:
            raise LedgerError("invalid_event_kind")
        event = deepcopy(supplied)
        kind = event["kind"]
        if set(event) != COMMON | FIELDS[kind]:
            raise LedgerError("invalid_event_fields")
        identity, recorded = event["evidence_id"], event["recorded_at_ns"]
        if (not isinstance(identity, str) or not 1 <= len(identity) <= 256 or identity in ids
                or not _integer(recorded) or recorded < previous or recorded > as_of
                or type(event["valid"]) is not bool):
            raise LedgerError("invalid_event_identity_or_clock")
        ids.add(identity)
        previous = recorded
        if kind == "decision":
            day, target = event["day_start_ns"], event["target_long"]
            if (not _integer(day) or day not in days or day in decisions
                    or (event["valid"] and type(target) is not bool)
                    or (not event["valid"] and target is not None)):
                raise LedgerError("invalid_decision")
            event["_valid"] = event["valid"] and day <= recorded < day + MINUTE
            decisions[day] = event
        elif kind == "reference":
            window, observed = event["window_start_ns"], event["observed_at_ns"]
            if (not _integer(window) or window not in windows or window in references
                    or not _integer(observed) or observed > recorded
                    or type(event["coverage_valid"]) is not bool):
                raise LedgerError("invalid_reference")
            event["_price"] = _price(event["price"], event["valid"])
            event["_valid"] = event["valid"] and window <= observed <= recorded < window + MINUTE
            references[window] = event
        else:
            boundary, observed = event["period_end_ns"], event["observed_at_ns"]
            if (not _integer(boundary) or boundary % DAY or not _integer(observed)
                    or not boundary <= observed <= recorded):
                raise LedgerError("invalid_mark")
            price = _price(event["close"], event["valid"])
            if boundary not in marks:
                marks[boundary] = {"first": event, "price": price,
                                   "valid": event["valid"], "revised": False, "revisions": []}
            else:
                old = marks[boundary]
                if not event["valid"] or price != old["price"]:
                    old["valid"] = False
                    old["revised"] = True
                    old["revisions"].append(identity)
    return decisions, references, marks


def _new_model(policy, scenario):
    return {"policy": policy, "scenario": scenario, "cash": INITIAL, "units": Decimal(0),
            "fees": Decimal(0), "adverse": Decimal(0), "fills": [],
            "unresolved_since_ns": None, "unresolved_reason": None}


def _unresolve(model, when, reason):
    if model["unresolved_since_ns"] is None:
        model["unresolved_since_ns"], model["unresolved_reason"] = when, reason


def _fill(model, reference, target, terminal):
    price, slip = reference["_price"], SLIPPAGE[model["scenario"]]
    if target:
        effective = price * (1 + slip)
        quantity = model["cash"] / (effective * (1 + FEE))
        gross = quantity * effective
        fee = gross * FEE
        model["cash"], model["units"] = Decimal(0), quantity
        side = "buy"
    else:
        quantity = model["units"]
        effective = price * (1 - slip)
        gross = quantity * effective
        fee = gross * FEE
        model["cash"] += gross - fee
        model["units"] = Decimal(0)
        side = "sell"
    adverse = quantity * price * slip
    model["fees"] += fee
    model["adverse"] += adverse
    model["fills"].append({"side": side, "terminal": terminal,
                           "window_start_ns": reference["window_start_ns"],
                           "observed_at_ns": reference["observed_at_ns"],
                           "recorded_at_ns": reference["recorded_at_ns"],
                           "evidence_id": reference["evidence_id"],
                           "reference_price": price, "effective_price": effective,
                           "quantity": quantity, "gross": gross, "fee": fee,
                           "adverse_price_cost": adverse,
                           "cash_after": model["cash"], "units_after": model["units"]})


def _transition(model, target, reference, window, as_of, terminal=False):
    if model["unresolved_since_ns"] is not None or target == (model["units"] > 0):
        return
    if reference is not None and reference["_valid"]:
        _fill(model, reference, target, terminal)
    elif reference is not None or as_of >= window + MINUTE:
        _unresolve(model, window, "invalid_execution_reference" if reference else "missing_execution_reference")


def _inventory(model, boundary):
    if model["unresolved_since_ns"] is not None and model["unresolved_since_ns"] <= boundary:
        return None, None
    cash, units = INITIAL, Decimal(0)
    for fill in model["fills"]:
        if fill["observed_at_ns"] < boundary:
            cash, units = fill["cash_after"], fill["units_after"]
    return cash, units


def _daily_slot(model, boundary, as_of, mark):
    slot = {"kind": "daily", "boundary_ns": boundary, "source_close_before_ns": boundary,
            "status": "pending", "equity": None, "first_observed_equity": None,
            "price_status": "pending", "first_evidence_id": None,
            "first_recorded_at_ns": None, "price_available_by_deadline": None,
            "late": None, "revised": False}
    if boundary > as_of:
        return slot
    cash, units = _inventory(model, boundary)
    slot["cash_as_of_close"], slot["units_as_of_close"] = cash, units
    original_price = None
    if mark:
        first = mark["first"]
        original_price = mark["price"]
        slot.update(first_evidence_id=first["evidence_id"],
                    first_recorded_at_ns=first["recorded_at_ns"], revised=mark["revised"],
                    late=first["recorded_at_ns"] >= boundary + MINUTE,
                    price_available_by_deadline=first["valid"] and first["recorded_at_ns"] < boundary + MINUTE,
                    price_status="revised" if mark["revised"] else ("valid" if mark["valid"] else "invalid_first"))
    else:
        slot["price_status"] = "missing" if as_of >= boundary + MINUTE else "awaiting_receipt"
        if as_of >= boundary + MINUTE:
            slot["price_available_by_deadline"] = False
    if cash is None:
        slot["reason"] = "unresolved_inventory"
    elif not units:
        slot["equity"] = slot["first_observed_equity"] = cash
    else:
        if original_price is not None:
            slot["first_observed_equity"] = cash + units * original_price
        if mark and mark["valid"]:
            slot["equity"] = cash + units * original_price
        else:
            slot["reason"] = "unavailable_or_tainted_price"
    slot["status"] = "known" if slot["equity"] is not None else "unknown"
    return slot


def _return(left, right):
    return None if left is None or right is None else right / left - 1


def _path(model, start, as_of, marks, terminal_cash, duration_days=90):
    terminal = start + (duration_days - 1) * DAY + 23 * HOUR
    slots = [{"kind": "initial", "boundary_ns": start, "status": "known", "equity": INITIAL}]
    slots.extend(_daily_slot(model, start + i * DAY, as_of, marks.get(start + i * DAY))
                 for i in range(1, duration_days))
    slots.append({"kind": "terminal", "boundary_ns": terminal,
                  "status": "pending" if as_of < terminal else ("known" if terminal_cash is not None else "unknown"),
                  "equity": terminal_cash})
    peak, drawdown, known, unknown = INITIAL, Decimal(0), 0, 0
    previous = None
    for slot in slots:
        value = slot["equity"]
        slot["return_from_previous_sample"] = None if previous is None else _return(previous["equity"], value)
        previous = slot
        if slot["status"] == "pending":
            continue
        if value is None:
            unknown += 1
        else:
            known += 1
            peak = max(peak, value)
            drawdown = max(drawdown, 1 - value / peak)
    endpoints = {s["boundary_ns"]: s["equity"] for s in slots}
    weekly = [start] + [start + i * DAY for i in range(7, duration_days, 7)] + [terminal]
    # Year boundaries are ordinary daily source boundaries, never later prices.
    years = [start] + [s["boundary_ns"] for s in slots[1:-1]
                       if datetime.fromtimestamp(s["boundary_ns"] // SECOND, timezone.utc).strftime("%m-%d") == "01-01"] + [terminal]
    def intervals(boundaries):
        return [{"start_ns": a, "end_ns": b, "return": _return(endpoints[a], endpoints[b]),
                 "matured": b <= as_of} for a, b in zip(boundaries, boundaries[1:])]
    return {"samples": slots, "known_samples": known, "unknown_samples": unknown,
            "pending_samples": len(slots) - known - unknown,
            "all_matured_samples_known": unknown == 0, "sampled_drawdown": drawdown,
            "drawdown_semantics": "lower-bound magnitude from known sampled equities; not continuous-path drawdown",
            "weekly_returns": intervals(weekly), "calendar_year_returns": intervals(years)}


def _coverage(decisions, references, marks, start, as_of, duration_days=90):
    decision_slots, reference_slots = [], []
    for day in [start + i * DAY for i in range(duration_days)]:
        event = decisions.get(day)
        status = "pending" if as_of < day + MINUTE else ("missing" if event is None else ("valid" if event["_valid"] else "invalid"))
        decision_slots.append({"day_start_ns": day, "status": status})
    for window in [start + i * DAY + HOUR for i in range(duration_days)] + [start + (duration_days - 1) * DAY + 23 * HOUR]:
        event = references.get(window)
        status = "pending" if as_of < window + MINUTE else ("missing" if event is None else ("valid" if event["_valid"] and event["coverage_valid"] else "invalid"))
        reference_slots.append({"window_start_ns": window, "status": status,
                                "financial_reference_valid": bool(event and event["_valid"])})
    mark_slots = []
    for boundary in [start + i * DAY for i in range(1, duration_days)]:
        mark = marks.get(boundary)
        if as_of < boundary + MINUTE:
            status = "pending"
        elif mark is None:
            status = "missing"
        else:
            status = "revised" if mark["revised"] else ("valid" if mark["valid"] else "invalid")
        mark_slots.append({"period_end_ns": boundary, "status": status,
                           "late": bool(mark and mark["first"]["recorded_at_ns"] >= boundary + MINUTE)})
    def counts(slots):
        return {status: sum(s["status"] == status for s in slots)
                for status in ("valid", "invalid", "missing", "pending")}
    return {"decisions": decision_slots, "references": reference_slots,
            "decision_counts": counts(decision_slots), "reference_counts": counts(reference_slots),
            "daily_marks": mark_slots,
            "daily_mark_counts": {**counts(mark_slots), "revised": sum(s["status"] == "revised" for s in mark_slots)},
            "late_daily_marks": sum(s["late"] for s in mark_slots),
            "all_due_valid": all(s["status"] in ("valid", "pending") for s in decision_slots + reference_slots + mark_slots),
            "complete": all(s["status"] == "valid" for s in decision_slots + reference_slots + mark_slots)}


def _strings(value):
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, dict):
        return {k: _strings(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_strings(v) for v in value]
    return value


def build_report(events, *, study_start_ns, as_of_ns, duration_days=90,
                 signal_policy=None, signal_policy_label=None):
    """Replay fixed funded proxy ledgers using declared facts available as of now."""
    if signal_policy is not None:
        if (not callable(signal_policy) or not isinstance(signal_policy_label, str)
                or not signal_policy_label.strip() or signal_policy_label in ("sma200", "buy_hold", "cash")):
            raise LedgerError("invalid_signal_policy")
    elif signal_policy_label is not None:
        raise LedgerError("signal_policy_label_without_policy")
    decisions, references, marks = _facts(events, study_start_ns, as_of_ns, duration_days)
    terminal = study_start_ns + (duration_days - 1) * DAY + 23 * HOUR
    with localcontext() as context:
        context.prec = 80
        models = {}
        for policy in ("sma200", "buy_hold", "cash"):
            for scenario in SLIPPAGE:
                label = signal_policy_label if policy == "sma200" and signal_policy is not None else policy
                model = _new_model(label, scenario)
                for i in range(duration_days):
                    day, window = study_start_ns + i * DAY, study_start_ns + i * DAY + HOUR
                    if window > as_of_ns:
                        break
                    if policy == "sma200":
                        decision = decisions.get(day)
                        if decision is None or not decision["_valid"]:
                            _unresolve(model, window, "missing_decision" if decision is None else "invalid_decision")
                            continue
                        target = decision["target_long"]
                        if signal_policy is not None:
                            if model["unresolved_since_ns"] is not None:
                                continue
                            target = signal_policy(day, bool(model["units"]))
                            if type(target) is not bool:
                                raise LedgerError("nonboolean_signal_policy_target")
                    else:
                        target = policy == "buy_hold"
                    _transition(model, target, references.get(window), window, as_of_ns)
                terminal_cash = None
                if as_of_ns >= terminal:
                    _transition(model, False, references.get(terminal), terminal, as_of_ns, terminal=True)
                    if model["unresolved_since_ns"] is None and not model["units"]:
                        terminal_cash = model["cash"]
                models[f"{label}/{scenario}"] = {
                    "policy": label, "scenario": scenario,
                    "financial_state_known": model["unresolved_since_ns"] is None,
                    "last_known_cash": model["cash"], "last_known_units": model["units"],
                    "unresolved_since_ns": model["unresolved_since_ns"],
                    "unresolved_reason": model["unresolved_reason"],
                    "fees_paid": model["fees"], "adverse_price_cost": model["adverse"],
                    "fills": model["fills"], "entries": sum(f["side"] == "buy" for f in model["fills"]),
                    "exits": sum(f["side"] == "sell" for f in model["fills"]),
                    "terminal_exits": sum(f["terminal"] for f in model["fills"]),
                    "terminal_net_cash": terminal_cash,
                    "net_pnl": None if terminal_cash is None else terminal_cash - INITIAL,
                    "total_return": _return(INITIAL, terminal_cash),
                    "valuation": _path(model, study_start_ns, as_of_ns, marks, terminal_cash, duration_days),
                }
        return _strings({"schema": "kraken-paper-ledger-report-v1", "protocol_sha256": PROTOCOL_SHA256,
                         "coverage_clarification_sha256": COVERAGE_CLARIFICATION_SHA256,
                         "study_start_ns": study_start_ns, "as_of_ns": as_of_ns,
                         "terminal_window_start_ns": terminal, "initial_cash": INITIAL,
                         "fee_bps": "80", "adverse_bps": {"base": "5", "stress": "25"},
                         "provenance": "supplied normalized durable facts; adapter validity and durability trusted",
                         "contemporaneous_validation": False, "execution_model": "trade-reference funded proxy; no lot or quote fills",
                         "coverage": _coverage(decisions, references, marks, study_start_ns, as_of_ns, duration_days),
                         "models": models})
