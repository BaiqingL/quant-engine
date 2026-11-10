"""Offline native-day signal candidates; no clocks, files, network or orders.

This component cannot commit a live decision or establish source admission.
Its state retains first evidence, including bad first observations, for replay
by a future separately registered collector. Only fabricated inputs validate it.
"""
from __future__ import annotations

from copy import deepcopy
from decimal import Decimal, InvalidOperation, localcontext
import hashlib
import json
import re


DAY = 86_400_000
MINUTE = 60_000
LOOKBACK = 200
MAX_BYTES = 524_288
MAX_IDENTITIES = 4096
MAX_ATTEMPTS = 4096
PROTOCOL_SHA256 = "dc13c2ca63cecb90cb0810b7539e05de38644c67d10798e5ba14ee6d666c7274"
NUMBER = re.compile(r"[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?\Z", re.ASCII)


class NativeDailyError(ValueError):
    """Structural misuse or exhausted bounds; no state was changed."""


def _integer(value):
    return type(value) is int and value >= 0


def _amount(value):
    if type(value) is not str or len(value) > 128 or not NUMBER.fullmatch(value):
        raise ValueError("invalid_decimal_string")
    try:
        amount = Decimal(value)
    except InvalidOperation:
        raise ValueError("invalid_decimal_string") from None
    if (not amount.is_finite() or amount <= 0 or abs(amount.adjusted()) > 1000
            or abs(amount.as_tuple().exponent) > 1000):
        raise ValueError("invalid_decimal_value")
    return amount


def _response(raw):
    def unique(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError("duplicate_json_key")
            result[key] = value
        return result

    def reject(_value):
        raise ValueError("nonfinite_json")

    try:
        value = json.loads(raw.decode("utf-8"), object_pairs_hook=unique,
                           parse_constant=reject,
                           parse_float=lambda token: {"json_number_lexeme": token})
        if (type(value) is not dict or set(value) != {"error", "result"}
                or value["error"] != [] or type(value["result"]) is not dict
                or set(value["result"]) != {"XXBTZUSD", "last"}
                or not _integer(value["result"]["last"])):
            raise ValueError("invalid_rest_envelope")
        rows = value["result"]["XXBTZUSD"]
        if type(rows) is not list or not 1 <= len(rows) <= 720:
            raise ValueError("invalid_row_count")
        previous = None
        for row in rows:
            if (type(row) is not list or len(row) != 8 or not _integer(row[0])
                    or row[0] % 86400 or (previous is not None and row[0] <= previous)):
                raise ValueError("invalid_row_identity")
            previous = row[0]
        return rows
    except (UnicodeError, RecursionError):
        raise ValueError("invalid_json") from None


def _row_evidence(row, index, source_hash, received):
    day = row[0] * 1000
    error, normalized, identity = None, None, None
    try:
        amounts = [_amount(value) for value in row[1:7]]
        opening, high, low, closing, vwap, _volume = amounts
        if not _integer(row[7]) or row[7] == 0:
            raise ValueError("invalid_trade_count")
        if not (low <= opening <= high and low <= closing <= high and low <= vwap <= high):
            raise ValueError("invalid_price_bounds")
        identity = (row[0], *amounts, row[7])
        normalized = [row[0], *(str(value) for value in amounts), row[7]]
        if day + DAY > received:
            raise ValueError("period_ends_after_receipt")
    except ValueError as exc:
        error = str(exc)
    if identity is None:
        identity = ("invalid", json.dumps(row, sort_keys=True, separators=(",", ":")))
    return {"day_start_ms": day, "period_end_exclusive_ms": day + DAY,
            "raw_row": deepcopy(row), "normalized_row": normalized,
            "source_sha256": source_hash, "source_row_index": index,
            "first_received_at_ms": received, "valid": error is None,
            "revised": False, "error": error, "_identity": identity}


def _signal(references):
    values = [Decimal(row["normalized_row"][4]) for row in references]
    precision = max(v.adjusted() for v in values) - min(v.as_tuple().exponent for v in values) + 5
    with localcontext() as context:
        context.prec = max(50, precision)
        total = sum(values, Decimal(0))
        return values[-1] * LOOKBACK > total, str(total)


def _public(entry):
    return deepcopy({key: value for key, value in entry.items() if not key.startswith("_")})


class NativeDailyDecider:
    def __init__(self, *, source_mode):
        if source_mode not in ("synthetic", "unverified_external"):
            raise NativeDailyError("unsupported_source_mode")
        self._mode = source_mode
        self._history = {}
        self._attempts = set()
        self._last_received = self._last_tick = None

    def snapshot(self):
        return {"source_mode": self._mode, "attempted_days": sorted(self._attempts),
                "last_received_at_ms": self._last_received,
                "last_decision_tick_ms": self._last_tick,
                "observations": [_public(self._history[day]) for day in sorted(self._history)]}

    def decide(self, body, *, day_start_ms, received_at_ms, decision_tick_ms):
        if (type(body) is not bytes or len(body) > MAX_BYTES
                or not all(_integer(v) for v in (day_start_ms, received_at_ms, decision_tick_ms))
                or day_start_ms % DAY):
            raise NativeDailyError("invalid_call_or_byte_bound")
        if (day_start_ms in self._attempts
                or (self._last_tick is not None and
                    (received_at_ms < self._last_tick or decision_tick_ms <= self._last_tick))
                or (self._last_received is not None and received_at_ms < self._last_received)):
            raise NativeDailyError("duplicate_day_or_backwards_clock")
        if len(self._attempts) >= MAX_ATTEMPTS:
            raise NativeDailyError("attempt_bound")

        required = list(range(day_start_ms - LOOKBACK * DAY, day_start_ms, DAY))
        required_set = set(required)
        source_hash = hashlib.sha256(body).hexdigest()
        reasons, current = [], {}
        excluded = {"final": None, "nonfinal_current_or_future": None, "older_nonrequired": None}
        try:
            rows = _response(body)
        except (ValueError, TypeError, OverflowError):
            reasons.append("invalid_response")
        else:
            excluded = {"final": 1, "nonfinal_current_or_future": 0, "older_nonrequired": 0}
            for index, row in enumerate(rows[:-1]):
                day = row[0] * 1000
                if day in required_set:
                    current[day] = (index, row)
                elif day >= day_start_ms:
                    excluded["nonfinal_current_or_future"] += 1
                else:
                    excluded["older_nonrequired"] += 1

        timely = day_start_ms <= received_at_ms < decision_tick_ms < day_start_ms + MINUTE
        if not timely:
            reasons.append("invalid_timing")
        # Stage all close changes before committing any part of the attempt.
        staged = deepcopy(self._history)
        if "invalid_response" not in reasons and decision_tick_ms > received_at_ms:
            new_days = set(current) - set(staged)
            if len(staged) + len(new_days) > MAX_IDENTITIES:
                raise NativeDailyError("identity_bound")
            for day, (index, row) in current.items():
                incoming = _row_evidence(row, index, source_hash, received_at_ms)
                previous = staged.get(day)
                if previous is None:
                    staged[day] = incoming
                elif incoming["valid"] and incoming["_identity"] == previous["_identity"]:
                    pass  # Duplicate evidence never refreshes or repairs the first.
                else:
                    previous.update(valid=False, revised=True)

        missing = [day for day in required if day not in current]
        invalid = [day for day in required if day in staged and not staged[day]["valid"]]
        revised = [day for day in required if day in staged and staged[day]["revised"]]
        if missing:
            reasons.append("missing_required_days")
        if invalid:
            reasons.append("invalid_required_days")
        if revised:
            reasons.append("revised_required_days")
        references = [_public(staged[day]) for day in required if day in staged]
        target, total = _signal(references) if not reasons else (None, None)
        result = {"schema": "kraken-native-daily-candidate-v1",
                  "protocol_sha256": PROTOCOL_SHA256,
                  "status": "candidate_rejected" if reasons else "candidate_ready",
                  "target_long": target, "sum_closes": total, "reasons": reasons,
                  "source_mode": self._mode, "contemporaneous_validation": False,
                  "decision_committed": False, "body_sha256": source_hash,
                  "day_start_ms": day_start_ms, "received_at_ms": received_at_ms,
                  "decision_tick_ms": decision_tick_ms, "required_days": required,
                  "missing_days": missing, "invalid_days": invalid, "revised_days": revised,
                  "excluded_counts": excluded, "references": references,
                  "period_end_convention": "Derived exclusive UTC day boundary, not an exchange closed flag.",
                  "interpretation": "Offline candidate only. A future adapter must establish actual receipt ownership and a timely durable decision; no source admission, execution or profit is established."}
        self._history = staged
        self._attempts.add(day_start_ms)
        self._last_received, self._last_tick = received_at_ms, decision_tick_ms
        return result
