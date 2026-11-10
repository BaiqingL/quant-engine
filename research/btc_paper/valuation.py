"""Optional sampled valuations of an unchanged, already validated offline replay.

No decisions or fills are recalculated. The caller supplies the same ordered
payloads and core report from one validated journal. All clocks remain assertions.
"""

from copy import deepcopy
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation, localcontext


DAY = 86_400_000
HOUR = 3_600_000
MINUTE = 60_000
WEEK = 7 * DAY
MONDAY_OFFSET = 4 * DAY  # 1970-01-05, the first Monday after the Unix epoch.
PARENT_PROTOCOL_SHA256 = "ffa17b2deeb497cdfde7c0bb3b2ffe31f7ba38c6127ad5209e31b20292c2295c"
VALUATION_PROTOCOL_SHA256 = "ab0a63f7f4047b71a926a263e300ba37b5a3d71a07ca5ee1f1d9fa1f8d437c52"
MODEL_NAMES = {f"{policy}/{cost}" for policy in ("sma200", "buy_hold", "cash") for cost in ("base", "stress")}


class ValuationError(ValueError):
    """The supplied parent report and payload stream cannot be used together."""


def _integer(value):
    if type(value) is not int or value < 0:
        raise ValuationError("expected a nonnegative integer timestamp/count")
    return value


def _amount(value, *, positive=False):
    try:
        if not isinstance(value, str):
            raise ValueError("amount is not a string")
        number = Decimal(value)
        if not number.is_finite() or number < 0 or (positive and number == 0):
            raise ValueError("amount is not finite/nonnegative")
        return number
    except (ValueError, InvalidOperation) as exc:
        raise ValuationError("invalid amount in supplied core evidence") from exc


def _bind(events, core):
    if not isinstance(core, dict) or core.get("schema") != "btc-paper-offline-replay-v1":
        raise ValuationError("unsupported parent report schema")
    if core.get("protocol_sha256") != PARENT_PROTOCOL_SHA256:
        raise ValuationError("parent protocol hash mismatch")
    if core.get("source_mode") not in ("synthetic", "unverified_external") or core.get("contemporaneous_validation") is not False:
        raise ValuationError("unsupported source/provenance mode")
    start, end = _integer(core.get("study_start_ms")), _integer(core.get("end_exclusive_ms"))
    if start % DAY or end != start + 90 * DAY:
        raise ValuationError("parent study must use the frozen 90-day UTC grid")
    if _integer(core.get("event_count")) != len(events):
        raise ValuationError("event count does not match parent report")
    seen, last = {}, None
    for event in events:
        if not isinstance(event, dict):
            raise ValuationError("payload must be an object")
        at = _integer(event.get("observed_at_ms"))
        identity = event.get("event_id")
        if not isinstance(identity, str) or not identity or identity in seen:
            raise ValuationError("missing/duplicate event identity")
        if last is not None and at < last:
            raise ValuationError("payload clocks move backwards")
        if event.get("kind") not in ("tick", "daily_close", "trade", "bbo"):
            raise ValuationError("unknown payload kind")
        if event["kind"] != "tick" and (event.get("venue") != "binance_spot" or event.get("symbol") != "BTCUSDT"):
            raise ValuationError("market identity mismatch")
        seen[identity], last = event, at
    if events and events[0]["kind"] != "tick":
        raise ValuationError("first payload is not a tick")
    if core.get("as_of_ms") != last:
        raise ValuationError("as-of clock does not match parent report")
    if not isinstance(core.get("models"), dict) or set(core["models"]) != MODEL_NAMES:
        raise ValuationError("expected all six model identities")
    for name, model in core["models"].items():
        policy, scenario = name.split("/")
        if model.get("policy") != policy or model.get("scenario") != scenario:
            raise ValuationError("model identity mismatch")
        previous = start
        for fill in model.get("fills", []):
            at = _integer(fill.get("asserted_observed_at_ms"))
            source = seen.get(fill.get("trade_event_id"))
            if (at < previous or last is None or at > last or source is None
                    or source.get("kind") != "trade" or source.get("observed_at_ms") != at):
                raise ValuationError("fill timeline is not bound to supplied events")
            _amount(fill.get("cash_after"))
            _amount(fill.get("units_after"))
            previous = at
        if model.get("unresolved_since") is not None:
            _integer(model["unresolved_since"])
    decisions = core.get("decisions", [])
    if [row.get("day_start_ms") for row in decisions] != list(range(start, end, DAY)):
        raise ValuationError("parent decision grid mismatch")
    observations = core.get("observations", [])
    if (len(observations) != 91 or observations[-1].get("kind") != "terminal"
            or observations[-1].get("window_start_ms") != end - HOUR):
        raise ValuationError("parent terminal grid mismatch")
    for index, observation in enumerate(observations[:-1]):
        if observation.get("kind") != "daily" or observation.get("window_start_ms") != start + index * DAY + HOUR:
            raise ValuationError("parent observation grid mismatch")
    return start, end, last, seen


def _sources(events, core, seen):
    invalid, revisions = set(), {}
    for issue in core["issues"]:
        if issue.get("reason") not in ("invalid_daily_close", "revised_daily_close"):
            continue
        event = issue.get("event", {})
        if seen.get(event.get("event_id")) != event:
            raise ValuationError("source-quality issue is not bound to supplied events")
        if issue["reason"] == "invalid_daily_close":
            invalid.add(event["event_id"])
        else:
            revisions.setdefault(event["day_open_ms"], []).append(event)
    sources = {}
    for event in events:
        if event["kind"] != "daily_close":
            continue
        day = _integer(event.get("day_open_ms"))
        if day % DAY:
            raise ValuationError("source day identity is not UTC midnight")
        if day in sources:
            continue
        valid = event["event_id"] not in invalid
        if valid:
            if event.get("source_close_ms") != day + DAY - 1 or event["source_close_ms"] > event["observed_at_ms"]:
                raise ValuationError("valid-first source clock contradicts core validation")
            price = _amount(event.get("close"), positive=True)
        else:
            price = None
        sources[day] = {"first": event, "first_valid": valid, "first_price": price,
                        "revisions": revisions.get(day, [])}
    return sources


def _inventory_at(model, when, start):
    cash, units, known_at = Decimal("10000"), Decimal(0), start
    for fill in model["fills"]:
        if fill["asserted_observed_at_ms"] > when:
            break
        cash, units = _amount(fill["cash_after"]), _amount(fill["units_after"])
        known_at = fill["asserted_observed_at_ms"]
    unresolved = model["unresolved_since"]
    known = unresolved is None or unresolved > when
    return {"known": known, "cash": cash if known else None, "units": units if known else None,
            "last_known_cash": cash, "last_known_units": units, "last_known_at_ms": known_at}


def _base_slot(kind, when, boundary):
    return {"kind": kind, "slot_id": kind if kind != "daily" else f"daily:{boundary - DAY}",
            "mark_time_ms": when, "boundary_ms": boundary, "source_day_open_ms": None,
            "inventory_status": "known", "inventory_cash": None, "inventory_units": None,
            "first_observed_price": None, "effective_price": None, "first_observed_equity": None,
            "effective_equity": None, "effective_equity_known_at_ms": None,
            "price_status": "not_applicable", "receipt_status": "not_applicable",
            "receipt_deadline_ms": None, "first_price_available_by_deadline": None,
            "first_observation": None, "revision_observations": [], "price_revised": False,
            "first_price_initially_valid": None, "equity_status": None}


def _initial(start):
    slot = _base_slot("initial", start, start)
    slot.update(inventory_cash="10000", inventory_units="0", first_observed_equity="10000",
                effective_equity="10000", effective_equity_known_at_ms=start, equity_status="known_cash")
    return slot


def _daily_slot(day, source, model, start, now):
    boundary, when = day + DAY, day + DAY - 1
    slot = _base_slot("daily", when, boundary)
    slot.update(source_day_open_ms=day, receipt_deadline_ms=boundary + MINUTE)
    state = _inventory_at(model, when, start)
    slot.update(inventory_status="known" if state["known"] else "unknown",
                inventory_cash=None if state["cash"] is None else str(state["cash"]),
                inventory_units=None if state["units"] is None else str(state["units"]),
                last_known_cash=str(state["last_known_cash"]), last_known_units=str(state["last_known_units"]),
                last_known_at_ms=state["last_known_at_ms"])
    first_price = effective_price = None
    if source is None:
        slot.update(price_status="awaiting_receipt" if now < boundary + MINUTE else "missing",
                    receipt_status="not_received",
                    first_price_available_by_deadline=None if now < boundary + MINUTE else False)
    else:
        first = source["first"]
        first_price = source["first_price"]
        revised = bool(source["revisions"])
        if source["first_valid"] and not revised:
            effective_price = first_price
        slot.update(first_observation=deepcopy(first), revision_observations=deepcopy(source["revisions"]),
                    first_price_initially_valid=source["first_valid"], price_revised=revised,
                    first_observed_price=None if first_price is None else str(first_price),
                    effective_price=None if effective_price is None else str(effective_price),
                    price_status="invalid" if not source["first_valid"] else "revised" if revised else "usable",
                    receipt_status="on_time" if first["observed_at_ms"] < boundary + MINUTE else "late",
                    first_price_available_by_deadline=source["first_valid"] and first["observed_at_ms"] < boundary + MINUTE)
    if not state["known"]:
        slot["equity_status"] = "unknown_inventory"
        return slot
    cash, units = state["cash"], state["units"]
    if first_price is not None:
        slot["first_observed_equity"] = str(cash + units * first_price)
    if units == 0:
        slot.update(effective_equity=str(cash), effective_equity_known_at_ms=boundary, equity_status="known_cash")
    elif effective_price is not None:
        slot.update(effective_equity=str(cash + units * effective_price),
                    effective_equity_known_at_ms=max(boundary, source["first"]["observed_at_ms"]),
                    equity_status="known_marked")
    else:
        slot["equity_status"] = "unknown_price"
    return slot


def _terminal(model, observation, core, when):
    slot = _base_slot("terminal", when, when)
    slot.update(terminal_status=model["terminal_status"], reference_status=observation["status"],
                last_known_cash=model["last_known_cash"], last_known_units=model["last_known_units"],
                last_known_at_ms=model["last_known_at_ms"], reference_event=deepcopy(observation["candidate"]))
    if model["terminal_status"] == "known_cash" and model["unresolved_since"] is None:
        cash = _amount(model["last_known_cash"])
        if _amount(model["last_known_units"]) != 0:
            raise ValuationError("known terminal cash contradicts retained units")
        candidate = observation["candidate"]
        if candidate is not None:
            known_at = candidate["observed_at_ms"]
        else:
            known_at = next((issue["detected_at_ms"] for issue in core["issues"]
                             if issue.get("window_start_ms") == when and issue.get("reason") == observation["status"]), None)
        if known_at is None:
            raise ValuationError("known terminal state has no causal resolution evidence")
        slot.update(inventory_cash=str(cash), inventory_units="0", first_observed_equity=str(cash),
                    effective_equity=str(cash), effective_equity_known_at_ms=known_at, equity_status="known_cash")
    else:
        slot.update(inventory_status="pending_terminal" if model["terminal_status"] == "pending" else "unknown",
                    equity_status="pending_terminal" if model["terminal_status"] == "pending" else "unknown_inventory")
    return slot


def _counts(slots):
    daily = [slot for slot in slots if slot["kind"] == "daily"]
    known = sum(slot["effective_equity"] is not None for slot in slots)
    return {
        "sample_slot_count": len(slots), "known_sample_count": known, "unknown_sample_count": len(slots) - known,
        "ordinary_daily_slot_count": len(daily),
        "unknown_daily_slot_count": sum(slot["effective_equity"] is None for slot in daily),
        "missing_price_slot_count": sum(slot["price_status"] == "missing" for slot in daily),
        "awaiting_price_slot_count": sum(slot["price_status"] == "awaiting_receipt" for slot in daily),
        "invalid_first_price_slot_count": sum(slot["first_price_initially_valid"] is False for slot in daily),
        "late_price_slot_count": sum(slot["receipt_status"] == "late" for slot in daily),
        "revised_price_slot_count": sum(slot["price_revised"] for slot in daily),
        "revised_held_slot_count": sum(slot["price_revised"] and slot["inventory_units"] is not None
                                        and Decimal(slot["inventory_units"]) > 0 for slot in daily),
        "all_sample_slots_known": bool(slots) and known == len(slots),
        "all_daily_slots_known": all(slot["effective_equity"] is not None for slot in daily),
        "source_price_coverage_complete": all(slot["effective_price"] is not None for slot in daily),
        "on_time_price_coverage_complete": all(slot["effective_price"] is not None and slot["receipt_status"] == "on_time" for slot in daily),
    }


def _interval(slots, first, last, *, start_boundary=None, end_boundary=None):
    start = slots[first] if first is not None else None
    end = slots[last] if last is not None else None
    subset = slots[first:last + 1] if first is not None and last is not None else slots
    counts = _counts(subset)
    a = None if start is None or start["effective_equity"] is None else Decimal(start["effective_equity"])
    b = None if end is None or end["effective_equity"] is None else Decimal(end["effective_equity"])
    known = a is not None and b is not None and a > 0
    return {"start_slot_id": None if start is None else start["slot_id"],
            "end_slot_id": None if end is None else end["slot_id"],
            "start_boundary_ms": start_boundary if start is None else start["boundary_ms"],
            "end_boundary_ms": end_boundary if end is None else end["boundary_ms"],
            "start_mark_time_ms": None if start is None else start["mark_time_ms"],
            "end_mark_time_ms": None if end is None else end["mark_time_ms"],
            "starting_equity": None if a is None else str(a), "ending_equity": None if b is None else str(b),
            "endpoints_known": known, "pnl": str(b - a) if known else None,
            "return_fraction": str(b / a - 1) if known else None,
            "sample_path_complete": counts["all_sample_slots_known"] and start is not None and end is not None,
            "sample_counts": counts}


def _week_start(when):
    return ((when - MONDAY_OFFSET) // WEEK) * WEEK + MONDAY_OFFSET


def _utc_date(when):
    try:
        return datetime.fromtimestamp(when // 1000, timezone.utc)
    except (ValueError, OverflowError, OSError) as exc:
        raise ValuationError("timestamp outside supported UTC calendar range") from exc


def _year_start(when):
    dt = _utc_date(when)
    return int(datetime(dt.year, 1, 1, tzinfo=timezone.utc).timestamp()) * 1000


def _calendar_intervals(slots, kind):
    if len(slots) < 2:
        return []
    aligned_start = _week_start if kind == "week" else _year_start
    cuts = [0]
    cuts += [index for index in range(1, len(slots))
             if slots[index]["boundary_ms"] == aligned_start(slots[index]["boundary_ms"])]
    if cuts[-1] != len(slots) - 1:
        cuts.append(len(slots) - 1)
    result = []
    for first, last in zip(cuts, cuts[1:]):
        row = _interval(slots, first, last)
        left, right = row["start_boundary_ms"], row["end_boundary_ms"]
        if kind == "week":
            row.update(calendar_week_start_ms=_week_start(left),
                       complete_calendar_week=left == _week_start(left) and right == left + WEEK)
        else:
            year = _utc_date(left).year
            row.update(calendar_year=year,
                       complete_calendar_year=left == _year_start(left) and right == _year_start(right) and _utc_date(right).year == year + 1)
        result.append(row)
    return result


def _metrics(slots, start, terminal):
    counts = _counts(slots)
    peak, worst = None, Decimal(0)
    for slot in slots:
        value = slot["effective_equity"]
        if value is None:
            continue
        value = Decimal(value)
        peak = value if peak is None else max(peak, value)
        worst = min(worst, value / peak - 1)
    adjacent = []
    for index in range(1, len(slots)):
        row = _interval(slots, index - 1, index)
        row.update(interval_kind=f"{slots[index - 1]['kind']}_to_{slots[index]['kind']}",
                   boundary_duration_ms=slots[index]["boundary_ms"] - slots[index - 1]["boundary_ms"])
        adjacent.append(row)
    initial_index = 0 if slots else None
    terminal_index = len(slots) - 1 if slots and slots[-1]["kind"] == "terminal" else None
    elapsed = _interval(slots, initial_index, len(slots) - 1 if slots else None, start_boundary=start)
    full = _interval(slots, initial_index, terminal_index, start_boundary=start, end_boundary=terminal)
    full["planned_grid_matured"] = terminal_index is not None
    return {"daily_valuation_slots": slots, "sample_counts": counts,
            "adjacent_sample_return_intervals": adjacent,
            "calendar_week_intervals": _calendar_intervals(slots, "week"),
            "calendar_year_intervals": _calendar_intervals(slots, "year"),
            "elapsed_period": elapsed, "full_period": full,
            "sampled_daily_max_drawdown": str(worst) if counts["known_sample_count"] >= 2 else None,
            "drawdown_interpretation": "Loss magnitude is a conditional lower bound over unobserved intraday or missing samples under valid retained prices; prior known peaks persist across gaps.",
            "continuous_path_complete": False}


def value_report(events, core_report):
    """Value the same supplied event stream without changing its core replay."""
    events = list(events)
    start, end, now, seen = _bind(events, core_report)
    sources = _sources(events, core_report, seen)
    terminal = end - HOUR
    daily_days = [day for day in range(start, terminal, DAY)
                  if now is not None and day + DAY <= now and day + DAY <= terminal]
    initial_matured = now is not None and now >= start
    terminal_matured = now is not None and now >= terminal
    models = {}
    with localcontext() as ctx:
        ctx.prec = 50
        for name, model in core_report["models"].items():
            slots = [_initial(start)] if initial_matured else []
            slots.extend(_daily_slot(day, sources.get(day), model, start, now) for day in daily_days)
            if terminal_matured:
                slots.append(_terminal(model, core_report["observations"][-1], core_report, terminal))
            models[name] = _metrics(slots, start, terminal)
            models[name].update(core_model_status=model["status"], core_terminal_status=model["terminal_status"])
    return {
        "schema": "btc-paper-valuation-report-v1", "valuation_protocol_sha256": VALUATION_PROTOCOL_SHA256,
        "core_protocol_sha256": PARENT_PROTOCOL_SHA256, "source_mode": core_report["source_mode"],
        "initial_cash_usdt": "10000",
        "study_start_ms": start, "end_exclusive_ms": end, "terminal_start_ms": terminal, "as_of_ms": now,
        "daily_path_computed": True, "contemporaneous_validation": False,
        "decision_provenance": core_report["decision_provenance"], "clock_provenance": core_report["clock_provenance"],
        "input_binding": "Same validated journal payloads and core report supplied by caller; structural/count/clock/grid checks do not authenticate market sources.",
        "horizon": {"expected_ordinary_daily_slots": 89, "matured_ordinary_daily_slots": len(daily_days),
                    "expected_total_sample_slots": 91,
                    "matured_total_sample_slots": int(initial_matured) + len(daily_days) + int(terminal_matured),
                    "initial_matured": initial_matured, "terminal_matured": terminal_matured,
                    "complete_planned_grid_matured": terminal_matured},
        "evidence_conventions": {
            "first_observed_equity": "For daily slots requires an initially valid first price and known source-time inventory. Missing/invalid price can still yield effective known cash when flat.",
            "inventory_effective_time": "Recorded fill asserted_observed_at_ms, not its earlier exchange timestamp or the later mark receipt time.",
            "revisions": "First observations and first-observed values are retained; revised held effective valuations are unknown. Causal decisions/fills and known terminal cash are unchanged.",
            "interval_counts": "Counts include both scheduled endpoints; a shared boundary slot can appear in two adjacent interval summaries. Overall model counts use each slot once.",
            "coverage_scope": "Price/timing/late/revision counts cover matured ordinary daily slots only. All-sample coverage includes initial and matured terminal. Terminal reference coverage remains in the core report.",
        },
        "models": models,
        "interpretation": "Optional sampled reporting for synthetic or unverified offline models, not contemporaneous collection, actual fills, continuous-path risk, prospective validation or future profitability.",
    }
