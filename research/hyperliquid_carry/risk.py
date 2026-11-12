"""Conditional historical margin checks for funded spot/perpetual paper cohorts.

Completed hourly trade highs bound the mark only under the reported envelope
assumption. A negative lower headroom or a missing source leaves survival
unresolved. These observations never create liquidation fills or exit orders.
"""
from __future__ import annotations

from bisect import bisect_right
from dataclasses import replace
from fractions import Fraction as F

from research.hyperliquid_carry.instruments import instrument
from research.hyperliquid_carry.ledger import (
    HOUR_NS, MARKED_LEVERAGE, MARKED_MARGIN, ZERO, Ledger, balances, funding_summary,
)
from research.hyperliquid_carry.source import exact, integer
from research.kraken_perpetual_paper.ledger import (
    exact_nonnegative, exact_positive, timestamp_ns,
)


MAINTENANCE_FRACTION = instrument().maintenance_fraction
FIRST_TIER_LIMIT = instrument().first_tier_limit
MILLISECOND_NS = 1_000_000


def _completed_candles(candles, evidence_at_ns, market="BTC"):
    accepted, conflicts, rejected = {}, set(), []
    for row in candles:
        try:
            stamp_ms = integer(row["t"], "candle_open")
            hour = stamp_ms * MILLISECOND_NS
            low, high = exact(row["l"], "candle_low"), exact(row["h"], "candle_high")
            if hour % HOUR_NS or low <= 0 or high < low:
                raise ValueError("invalid_hourly_range")
            if row.get("s", "BTC") != market or row.get("i", "1h") != "1h":
                raise ValueError("wrong_candle_identity")
            if hour + HOUR_NS > evidence_at_ns:
                continue
            if hour in accepted and accepted[hour] != row:
                conflicts.add(hour)
            accepted[hour] = row
        except (KeyError, TypeError, ValueError, ZeroDivisionError) as error:
            rejected.append({"row": row, "reason": str(error)})
    for hour in conflicts:
        accepted.pop(hour, None)
    return accepted, conflicts, rejected


def _funding_prefix(ledger, at_ns, evidence_at_ns):
    """Reuse the ledger's eligible payments and build exact cumulative bounds."""
    summary = funding_summary(ledger, at_ns, evidence_at_ns)
    changes = {}
    for payment in summary["payments"]:
        stamp = payment["timestamp_ns"]
        changes[stamp] = changes.get(stamp, ZERO) + payment["cash_lower"]
    visible = {}
    for event in ledger.funding_events:
        if event.available_at_ns <= evidence_at_ns:
            visible.setdefault(event.hour_ns, []).append(event)
    unknown_from = []
    for missing in summary["unknown_hours"]:
        hour = missing["hour_ns"]
        if missing["reason"] != "missing_oracle":
            # The missing payment can occur anywhere in this hour. Using its
            # start preserves a conservative lower bound at every prefix.
            unknown_from.append(hour)
            continue
        events = visible[hour]
        event = events[0]
        if event.rate < 0:
            unknown_from.append(event.timestamp_ns)
        else:
            error = max(item.payment_error_usdc for item in events)
            changes[event.timestamp_ns] = changes.get(event.timestamp_ns, ZERO) - error
    stamps = sorted(changes)
    totals, cumulative = [], ZERO
    for stamp in stamps:
        cumulative += changes[stamp]
        totals.append(cumulative)
    return stamps, totals, min(unknown_from, default=None), summary


def _check(balance, funding_lower, mark, stamp, phase, origin, operation_id=None,
           *, profile):
    if balance.short_quantity == 0:
        return None
    notional = balance.short_quantity * mark
    equity = None if funding_lower is None else (
        balance.derivative_cash_without_funding + funding_lower
        + balance.short_entry_notional - notional
    )
    maintenance = notional * profile.maintenance_fraction
    return {
        "timestamp_ns": stamp, "phase": phase, "origin": origin,
        "operation_id": operation_id, "short_quantity": balance.short_quantity,
        "mark": mark, "funding_cash_lower": funding_lower,
        "equity_lower": equity, "maintenance_required": maintenance,
        "maintenance_headroom_lower": None if equity is None else equity - maintenance,
        "first_margin_tier_supported": profile.first_tier_limit is None or notional < profile.first_tier_limit,
    }


def risk_summary(ledger, candles, at_ns, evidence_at_ns, mark=None, mark_eta=F(0),
                 mark_observations=()):
    """Check every held-hour financial prefix and separately sampled marks.

    Later evidence can qualify an earlier valuation. The caller supplies only
    candle observations available by ``evidence_at_ns``. Full-hour highs are
    also used for an hour held only partly, which is conservative. Funding at
    a fill timestamp is processed before every fill at that timestamp.
    """
    if not isinstance(ledger, Ledger):
        raise ValueError("Risk input must be a Ledger")
    profile = instrument(ledger.market)
    timestamp_ns(at_ns)
    timestamp_ns(evidence_at_ns)
    if evidence_at_ns < at_ns:
        raise ValueError("Evidence time must cover the risk valuation time")
    exact_nonnegative(mark_eta, "Mark envelope eta")
    if mark is not None:
        exact_positive(mark, "Current mark")
    candle_by_hour, conflicts, rejected = _completed_candles(candles, evidence_at_ns, ledger.market)
    stamps, totals, unknown_from, funding = _funding_prefix(ledger, at_ns, evidence_at_ns)

    def cash_lower(stamp):
        if unknown_from is not None and stamp >= unknown_from:
            return None
        index = bisect_right(stamps, stamp) - 1
        return totals[index] if index >= 0 else ZERO

    trades_by_time = {}
    for index, trade in enumerate(ledger.trades):
        if trade.leg == "perpetual" and trade.timestamp_ns <= at_ns:
            trades_by_time.setdefault(trade.timestamp_ns, []).append((index, trade))
    transfers_by_time = {
        transfer.timestamp_ns: transfer for transfer in ledger.transfers
        if transfer.timestamp_ns <= at_ns
    }
    funding_times = {
        event.timestamp_ns for event in ledger.funding_events
        if event.available_at_ns <= evidence_at_ns and event.timestamp_ns <= at_ns
    }
    event_times = sorted(set(trades_by_time) | set(transfers_by_time) | funding_times)
    empty_balance = balances(replace(ledger, trades=(), transfers=()))
    state_cache = {}

    def trade_balance(index, inclusive):
        stamp = ledger.trades[index].timestamp_ns
        prefix = replace(ledger, trades=ledger.trades[:index + int(inclusive)],
                         transfers=tuple(item for item in ledger.transfers
                                         if item.timestamp_ns < stamp))
        return balances(prefix)

    def states(stamp):
        if stamp not in state_cache:
            before = balances(ledger, stamp - 1) if stamp else empty_balance
            result = [("before_funding", before, cash_lower(stamp - 1), None),
                      ("after_funding_before_fills", before, cash_lower(stamp), None)]
            for index, trade in trades_by_time.get(stamp, []):
                after = trade_balance(index, True)
                result.append(("after_fill", after, cash_lower(stamp), trade.operation_id))
            if stamp in transfers_by_time:
                transfer = transfers_by_time[stamp]
                result.append(("after_transfer", balances(ledger, stamp), cash_lower(stamp),
                               transfer.operation_id))
            state_cache[stamp] = result
        return state_cache[stamp]

    checks, unknown, held_hours = [], [], []
    first_hour = min(trades_by_time, default=at_ns) // HOUR_NS * HOUR_NS
    for hour in range(first_hour, at_ns + 1, HOUR_NS):
        end = min(hour + HOUR_NS - 1, at_ns)
        first_event = bisect_right(event_times, hour - 1)
        last_event = bisect_right(event_times, end)
        points = sorted({hour, end, *event_times[first_event:last_event]})
        boundary_mark_known = any(trade.mark is not None
                                  for _, trade in trades_by_time.get(hour, []))
        if hour in transfers_by_time:
            boundary_mark_known |= transfers_by_time[hour].mark is not None
        held_states = [
            (stamp, phase, balance, lower, operation_id)
            for stamp in points
            for phase, balance, lower, operation_id in (
                states(stamp)[-1:] if (ledger.margin_mode in (MARKED_MARGIN, MARKED_LEVERAGE)
                                      and stamp == hour and boundary_mark_known)
                else states(stamp))
            if balance.short_quantity > 0
        ]
        if not held_states:
            continue
        held_hours.append(hour)
        row = candle_by_hour.get(hour)
        if row is None:
            reason = "missing_completed_candle"
            if hour in conflicts:
                reason = "conflicting_candle"
            elif hour + HOUR_NS > evidence_at_ns:
                reason = "incomplete_hour"
            unknown.append({"hour_ns": hour, "through_ns": end, "reason": reason})
            continue
        upper_mark = exact(row["h"], "candle_high") * (1 + mark_eta)
        hour_checks = []
        for stamp, phase, balance, lower, operation_id in held_states:
            check = _check(balance, lower, upper_mark, stamp, phase,
                           "completed_hour_high_envelope", operation_id, profile=profile)
            check["hour_ns"] = hour
            hour_checks.append(check)
        checks.extend(hour_checks)
        if any(check["equity_lower"] is None for check in hour_checks):
            unknown.append({"hour_ns": hour, "through_ns": end,
                            "reason": "funding_lower_bound_unresolved"})

    trade_samples = []
    for stamp, trades in sorted(trades_by_time.items()):
        for index, trade in trades:
            if trade.mark is None:
                continue
            before = trade_balance(index, False)
            after = trade_balance(index, True)
            observations = [("before_fill", before, cash_lower(stamp)),
                            ("after_fill", after, cash_lower(stamp))]
            if ledger.margin_mode in (MARKED_MARGIN, MARKED_LEVERAGE) and stamp % HOUR_NS == 0:
                _, prior, lower, _ = states(stamp)[0]
                observations.insert(0, ("before_funding", prior, lower))
            for phase, balance, lower in observations:
                check = _check(balance, lower, trade.mark, stamp, phase,
                               "trade_mark_sample", trade.operation_id, profile=profile)
                if check is not None:
                    check["mark_reference_operation_id"] = trade.operation_id
                    trade_samples.append(check)
    transfer_samples = []
    for stamp, transfer in sorted(transfers_by_time.items()):
        if transfer.mark is None:
            continue
        before = balances(ledger, stamp - 1) if stamp else empty_balance
        after = balances(ledger, stamp)
        observations = [("before_transfer", before, cash_lower(stamp)),
                        ("after_transfer", after, cash_lower(stamp))]
        if ledger.margin_mode in (MARKED_MARGIN, MARKED_LEVERAGE) and stamp % HOUR_NS == 0:
            observations.insert(0, ("before_funding", before, cash_lower(stamp - 1)))
        for phase, balance, lower in observations:
            check = _check(balance, lower, transfer.mark, stamp, phase,
                           "transfer_mark_sample", transfer.operation_id, profile=profile)
            if check is not None:
                check["mark_reference_operation_id"] = transfer.operation_id
                transfer_samples.append(check)
    retained_samples = []
    for stamp, observed_mark, available_at in mark_observations:
        timestamp_ns(stamp)
        timestamp_ns(available_at)
        exact_positive(observed_mark, "Retained mark")
        if available_at < stamp:
            raise ValueError("A retained mark cannot be available before its observation time")
        if stamp > at_ns or available_at > evidence_at_ns:
            continue
        for phase, balance, lower, operation_id in states(stamp):
            check = _check(balance, lower, observed_mark, stamp, phase,
                           "retained_mark_sample", operation_id, profile=profile)
            if check is not None:
                check["available_at_ns"] = available_at
                retained_samples.append(check)
    current_balance = balances(ledger, at_ns)
    current = None if mark is None else _check(
        current_balance, cash_lower(at_ns), mark, at_ns, "after_all_events",
        "current_mark_sample", profile=profile,
    )
    sampled = trade_samples + transfer_samples + retained_samples + ([current] if current is not None else [])
    all_checks = checks + sampled
    resolved = [check for check in all_checks if check["equity_lower"] is not None]
    crossings = [check for check in resolved if check["maintenance_headroom_lower"] < 0]
    tier_crossings = [check for check in all_checks if not check["first_margin_tier_supported"]]
    envelope_violations = []
    for check in sampled:
        hour = check["timestamp_ns"] // HOUR_NS * HOUR_NS
        row = candle_by_hour.get(hour)
        if row is not None and check["mark"] > exact(row["h"], "candle_high") * (1 + mark_eta):
            envelope_violations.append(check)
    supported = (not unknown and not crossings and not tier_crossings and not envelope_violations
                 and all(check["equity_lower"] is not None for check in all_checks))
    minimum = min(resolved, key=lambda check: check["maintenance_headroom_lower"], default=None)
    result = {
        "at_ns": at_ns, "evidence_at_ns": evidence_at_ns,
        "conditional_survival_supported": supported,
        "status": "conditional_survival_supported" if supported else "survival_unresolved",
        "held_hour_count": len(held_hours), "completed_hour_checks": checks,
        "trade_mark_samples": trade_samples, "current_mark_sample": current,
        "retained_mark_samples": retained_samples,
        "current_short_quantity": current_balance.short_quantity,
        "unknown_intervals": unknown, "funding_unknown_hours": funding["unknown_hours"],
        "rejected_candles": rejected, "conflicting_candle_hours": sorted(conflicts),
        "lower_bound_crossings": crossings, "margin_tier_qualification_failures": tier_crossings,
        "mark_envelope_violations": envelope_violations,
        "minimum_equity_lower": min((check["equity_lower"] for check in resolved), default=None),
        "minimum_maintenance_headroom_lower": None if minimum is None else minimum["maintenance_headroom_lower"],
        "binding_maintenance_check": minimum,
        "assumptions": {
            "maintenance_fraction": profile.maintenance_fraction,
            "current_first_tier_limit_usdc": profile.first_tier_limit,
            "margin_schedule": f"Current {float(profile.maintenance_fraction * 100):g}% first-tier maintenance is applied conditionally throughout history.",
            "mark_eta": mark_eta,
            "historical_mark_envelope": f"Mark <= completed native {ledger.market} hourly HIGH * (1 + eta), including partially held hours.",
            "sampled_marks": "Trade, retained and current marks are separate point observations, without the hourly trade-high eta adjustment. Receipt-time context samples have unknown native age.",
            "candle_availability": "Caller-supplied candle observations must be available by evidence_at_ns. Completion is checked independently.",
            "crossing_interpretation": "A negative lower bound or a source gap leaves survival unresolved. Liquidation and an exit are never inferred.",
        },
    }
    if ledger.transfers:
        result["transfer_mark_samples"] = transfer_samples
    if ledger.margin_mode in (MARKED_MARGIN, MARKED_LEVERAGE):
        result["assumptions"]["hour_boundary_operations"] = (
            "A boundary operation with an observed mark uses that point for pre-operation states, "
            "including funding settlement. The subsequent hour HIGH applies to retained inventory. "
            "A boundary without an operation mark retains the conservative full-hour checks."
        )
    if ledger.margin_mode == MARKED_LEVERAGE:
        result["assumptions"]["selected_leverage"] = ledger.selected_leverage
        result["assumptions"]["initial_margin_fraction"] = ledger.initial_margin_fraction
        result["assumptions"]["transfer_margin_fraction"] = ledger.transfer_margin_fraction
    return result
