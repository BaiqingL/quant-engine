"""Offline model replay. Supplied timestamps are assertions, never live proof.

The engine has no file, network, wall-clock or order interface. Its caller must
validate the external journal before passing payloads in their original order.
"""

from copy import deepcopy
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation, localcontext
import re


DAY = 86_400_000
HOUR = 3_600_000
MINUTE = 60_000
DURATION_DAYS = 90
LOOKBACK = 200
PROTOCOL_SHA256 = "ffa17b2deeb497cdfde7c0bb3b2ffe31f7ba38c6127ad5209e31b20292c2295c"
FEE = Decimal("0.001")
SLIPPAGE = {"base": Decimal("0.0005"), "stress": Decimal("0.0025")}
NUMBER = re.compile(r"[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?\Z", re.ASCII)
HASH = re.compile(r"[0-9a-f]{64}\Z", re.ASCII)


class ReplayError(ValueError):
    """Structural input errors stop the entire replay, never skip a record."""


def _integer(value, *, positive=False):
    if type(value) is not int or value < (1 if positive else 0):
        raise ValueError("expected a positive integer" if positive else "expected a nonnegative integer")
    return value


def _text(value):
    if not isinstance(value, str) or not value:
        raise ValueError("expected a nonempty string")
    return value


def _decimal(value):
    if not isinstance(value, str) or len(value) > 128 or not NUMBER.fullmatch(value):
        raise ValueError("expected a bounded Decimal string")
    try:
        result = Decimal(value)
    except InvalidOperation as exc:
        raise ValueError("invalid Decimal") from exc
    if (not result.is_finite() or result <= 0
            or abs(result.adjusted()) > 1000 or abs(result.as_tuple().exponent) > 1000):
        raise ValueError("Decimal must be positive, finite and within exponent/scale limits")
    return result


def _provenance(event):
    _text(event.get("source_id"))
    if not isinstance(event.get("source_sha256"), str) or not HASH.fullmatch(event["source_sha256"]):
        raise ValueError("invalid source_sha256")


def _signal(values):
    """Carry space plus the full exponent span makes both sums exact."""
    precision = max(value.adjusted() for value in values) - min(value.as_tuple().exponent for value in values) + 5
    with localcontext() as ctx:
        ctx.prec = max(50, precision)
        total = sum(values, Decimal(0))
        return values[0] * LOOKBACK > total, str(total)


@dataclass
class _Model:
    policy: str
    scenario: str
    known_at_ms: int
    cash: Decimal = Decimal("10000")
    units: Decimal = Decimal(0)
    fees: Decimal = Decimal(0)
    unresolved_since: int | None = None
    unresolved_reason: str | None = None
    unresolved_detected_at_ms: int | None = None
    fills: list = field(default_factory=list)
    terminal_status: str = "pending"

    def unresolved(self, when, reason, detected):
        if self.unresolved_since is None:
            self.unresolved_since = when
            self.unresolved_reason = reason
            self.unresolved_detected_at_ms = detected

    def transition(self, target, observation):
        if self.unresolved_since is not None or target == bool(self.units):
            return
        event = observation["candidate"]
        raw = Decimal(event["price"])
        with localcontext() as ctx:
            ctx.prec = 50
            if target:
                price = raw * (1 + SLIPPAGE[self.scenario])
                quantity = self.cash / (price * (1 + FEE))
                notional = quantity * price
                fee = notional * FEE
                self.cash, self.units = Decimal(0), quantity
                side = "buy"
            else:
                price = raw * (1 - SLIPPAGE[self.scenario])
                quantity = self.units
                notional = quantity * price
                fee = notional * FEE
                self.cash, self.units = notional * (1 - FEE), Decimal(0)
                side = "sell"
            self.fees += fee
        self.known_at_ms = event["observed_at_ms"]
        self.fills.append({
            "side": side, "scheduled_reference_ms": observation["window_start_ms"],
            "asserted_observed_at_ms": event["observed_at_ms"],
            "asserted_exchange_time_ms": event["exchange_time_ms"],
            "trade_event_id": event["event_id"], "trade_id": event["trade_id"],
            "reference_price": str(raw), "assumed_price": str(price),
            "quantity": str(quantity), "notional": str(notional), "fee": str(fee),
            "cash_after": str(self.cash), "units_after": str(self.units),
            "reason": observation["kind"],
        })

    def report(self):
        terminal_known = self.terminal_status == "known_cash" and self.unresolved_since is None
        with localcontext() as ctx:
            ctx.prec = 50
            pnl = self.cash - Decimal("10000") if terminal_known else None
            total_return = pnl / Decimal("10000") if pnl is not None else None
        return {
            "policy": self.policy, "scenario": self.scenario,
            "status": "indeterminate" if self.unresolved_since is not None else "determinate",
            "unresolved_since": self.unresolved_since, "unresolved_reason": self.unresolved_reason,
            "unresolved_detected_at_ms": self.unresolved_detected_at_ms,
            "last_known_cash": str(self.cash), "last_known_units": str(self.units),
            "last_known_at_ms": self.known_at_ms, "fees": str(self.fees), "fills": self.fills,
            "terminal_status": self.terminal_status,
            "terminal_pnl": None if pnl is None else str(pnl),
            "terminal_return": None if total_return is None else str(total_return),
        }


class _Engine:
    """Private shorter-duration option exists solely for focused synthetic tests."""

    def __init__(self, *, study_start_ms, source_mode, _days=DURATION_DAYS):
        try:
            _integer(study_start_ms)
            if study_start_ms % DAY or type(_days) is not int or not 1 <= _days <= DURATION_DAYS:
                raise ValueError("invalid study boundaries")
        except ValueError as exc:
            raise ReplayError(str(exc)) from exc
        if source_mode not in ("synthetic", "unverified_external"):
            raise ReplayError("source_mode must be synthetic or unverified_external")
        if _days != DURATION_DAYS and source_mode != "synthetic":
            raise ReplayError("shorter private fixtures must be synthetic")
        self.start = study_start_ms
        self.end = study_start_ms + _days * DAY
        self.source_mode = source_mode
        self.now = None
        self.event_count = 0
        self.event_ids = set()
        self.trade_ids = set()
        self.closes = {}
        self.latest_bbo = None
        self.issues = []
        self.source_quality_valid = True
        self.models = {f"{policy}/{scenario}": _Model(policy, scenario, self.start)
                       for policy in ("sma200", "buy_hold", "cash") for scenario in SLIPPAGE}
        self.decisions = [{
            "day_start_ms": day, "source_cutoff_ms": day, "deadline_ms": day + MINUTE,
            "status": "pending", "decision_tick_ms": None, "decision_event_id": None,
            "target_long": None, "references": [], "sum_daily_closes": None,
            "revised_after_use": [],
        } for day in range(self.start, self.end, DAY)]
        self.observations = [self._observation(day + HOUR, "daily", index)
                             for index, day in enumerate(range(self.start, self.end, DAY))]
        self.observations.append(self._observation(self.end - HOUR, "terminal", None))

    @staticmethod
    def _observation(start, kind, decision_index):
        return {
            "kind": kind, "decision_index": decision_index,
            "window_start_ms": start, "window_end_ms": start + MINUTE,
            "arm_start_ms": start - MINUTE, "armed_at_ms": None, "armed_event_id": None,
            "status": "pending", "candidate": None, "candidate_error": None, "bbo_audit": None,
        }

    def _issue(self, reason, event=None, **fields):
        item = {"reason": reason, "detected_at_ms": self.now, **fields}
        if event is not None:
            item["event"] = deepcopy(event)
        self.issues.append(item)

    def _target(self, model, observation):
        if observation["kind"] == "terminal":
            return False
        if model.policy == "buy_hold":
            return True
        if model.policy == "cash":
            return False
        return self.decisions[observation["decision_index"]]["target_long"]

    def _close_observation(self, observation):
        for model in self.models.values():
            target = self._target(model, observation)
            if target is not None and target != bool(model.units):
                model.unresolved(observation["window_start_ms"], observation["status"], self.now)
            if observation["kind"] == "terminal":
                model.terminal_status = ("unresolved_unliquidated" if model.units else "unresolved") if model.unresolved_since is not None else "known_cash"

    def _advance(self, now):
        self.now = now
        expirations = []
        for decision in self.decisions:
            if decision["status"] == "pending" and now >= decision["deadline_ms"]:
                expirations.append((decision["deadline_ms"], "decision", decision))
        for observation in self.observations:
            if observation["status"] != "pending":
                continue
            if observation["armed_at_ms"] is None:
                deadline = observation["window_start_ms"]
            else:
                deadline = observation["window_end_ms"]
            if now >= deadline:
                expirations.append((deadline, "observation", observation))
        for _, kind, row in sorted(expirations, key=lambda item: item[0]):
            if kind == "decision":
                decision = row
                decision["status"] = "missing_decision"
                decision["missing_or_unready_close_days"] = self._unready(decision["day_start_ms"], decision["deadline_ms"])
                self._issue("missing_decision", day_start_ms=decision["day_start_ms"])
                for model in self.models.values():
                    if model.policy == "sma200":
                        model.unresolved(decision["day_start_ms"] + HOUR, "missing_decision", now)
            else:
                observation = row
                observation["status"] = "unarmed" if observation["armed_at_ms"] is None else "missing_reference"
                self._issue(observation["status"], window_start_ms=observation["window_start_ms"])
                self._close_observation(observation)

    def _unready(self, day, tick):
        return [source_day for source_day in (day - (k + 1) * DAY for k in range(LOOKBACK))
                if source_day not in self.closes or not self.closes[source_day]["valid"]
                or self.closes[source_day]["first"]["observed_at_ms"] >= tick]

    def _tick(self, event):
        for decision in self.decisions:
            day = decision["day_start_ms"]
            if decision["status"] != "pending" or not day <= self.now < decision["deadline_ms"]:
                continue
            if self._unready(day, self.now):
                continue
            refs = [self.closes[day - (k + 1) * DAY] for k in range(LOOKBACK)]
            target, total = _signal([entry["value"] for entry in refs])
            decision.update(status="decided", decision_tick_ms=self.now,
                            decision_event_id=event["event_id"], target_long=target,
                            references=[deepcopy(entry["first"]) for entry in refs], sum_daily_closes=total)
        for observation in self.observations:
            if (observation["status"] == "pending" and observation["armed_at_ms"] is None
                    and observation["arm_start_ms"] <= self.now < observation["window_start_ms"]):
                observation["armed_at_ms"] = self.now
                observation["armed_event_id"] = event["event_id"]

    def _daily_close(self, event):
        try:
            day = _integer(event.get("day_open_ms"))
            if day % DAY:
                raise ValueError("day_open_ms must be UTC midnight")
        except ValueError as exc:
            raise ReplayError("unidentifiable daily_close: " + str(exc)) from exc
        error = None
        try:
            _provenance(event)
            source_close = _integer(event.get("source_close_ms"))
            if source_close != day + DAY - 1 or source_close > self.now:
                raise ValueError("noncanonical or future source_close_ms")
            value = _decimal(event.get("close"))
            volume = _decimal(event.get("closing_hour_volume"))
            trades = _integer(event.get("closing_hour_trades"), positive=True)
            identity = (source_close, value, volume, trades)
        except ValueError as exc:
            error = str(exc)
            identity = tuple((key, repr(event.get(key))) for key in ("source_close_ms", "close", "closing_hour_volume", "closing_hour_trades"))
            value = None
            self.source_quality_valid = False
            self._issue("invalid_daily_close", event, detail=error)
        existing = self.closes.get(day)
        if existing is None:
            self.closes[day] = {"first": deepcopy(event), "identity": identity, "value": value,
                                "valid": error is None, "error": error}
            if self.start <= day + DAY < self.end and self.now >= day + DAY + MINUTE:
                self._issue("late_daily_close", event)
            return
        if identity == existing["identity"] and error is None:
            self._issue("duplicate_daily_close", event, first_event_id=existing["first"]["event_id"])
            return
        existing["valid"] = False
        self.source_quality_valid = False
        self._issue("revised_daily_close", event, first_observation=deepcopy(existing["first"]))
        for decision in self.decisions:
            if decision["status"] == "decided" and any(ref["day_open_ms"] == day for ref in decision["references"]):
                if day not in decision["revised_after_use"]:
                    decision["revised_after_use"].append(day)

    def _validate_trade(self, event, observation):
        _provenance(event)
        at = _integer(event.get("exchange_time_ms"))
        if not observation["window_start_ms"] <= at < observation["window_end_ms"] or at > self.now:
            raise ValueError("trade exchange time outside window or after asserted receipt")
        _decimal(event.get("price"))
        _decimal(event.get("quantity"))
        trade_id = _text(event.get("trade_id"))
        if trade_id in self.trade_ids:
            raise ValueError("trade_id reused across observations")

    def _bbo_audit(self, trade, observation):
        if self.latest_bbo is None:
            return {"status": "missing", "bbo_event": None, "contemporaneous_validation": False}
        book = self.latest_bbo
        audit = {"status": None, "bbo_event": deepcopy(book), "contemporaneous_validation": False,
                 "asserted_receipt_age_ms": self.now - book["observed_at_ms"], "asserted_source_age_ms": None,
                 "required_model_quantities": {}}
        try:
            _provenance(book)
            bid, ask = _decimal(book.get("bid")), _decimal(book.get("ask"))
            bid_size, ask_size = _decimal(book.get("bid_quantity")), _decimal(book.get("ask_quantity"))
            if bid > ask:
                raise ValueError("crossed BBO")
            book_at = book.get("exchange_time_ms")
            if book_at is not None:
                _integer(book_at)
                if book_at > book["observed_at_ms"]:
                    raise ValueError("BBO source time after asserted receipt")
            trade_at = trade.get("exchange_time_ms")
            if book_at is not None and type(trade_at) is int:
                audit["asserted_source_age_ms"] = trade_at - book_at
            with localcontext() as ctx:
                ctx.prec = 50
                audit.update(spread=str(ask - bid), spread_bps=str((ask - bid) / ((ask + bid) / 2) * 10000),
                             displayed_bid_notional=str(bid * bid_size), displayed_ask_notional=str(ask * ask_size))
                for name, model in self.models.items():
                    target = self._target(model, observation)
                    if model.unresolved_since is not None or target is None or target == bool(model.units):
                        continue
                    try:
                        self._validate_trade(trade, observation)
                        reference = _decimal(trade.get("price"))
                    except ValueError:
                        audit["required_model_quantities"][name] = {
                            "side": "buy" if target else "sell", "hypothetical_quantity": None,
                            "displayed_side_quantity_sufficient": None, "reason": "invalid_trade_reference",
                        }
                        continue
                    quantity = model.cash / (reference * (1 + SLIPPAGE[model.scenario]) * (1 + FEE)) if target else model.units
                    audit["required_model_quantities"][name] = {
                        "side": "buy" if target else "sell", "hypothetical_quantity": str(quantity),
                        "displayed_side_quantity_sufficient": quantity <= (ask_size if target else bid_size),
                    }
            age = audit["asserted_source_age_ms"]
            if age is None:
                audit["status"] = "unknown_source_age"
            elif not 0 <= audit["asserted_receipt_age_ms"] <= 1000 or not 0 <= age <= 1000:
                audit["status"] = "stale_or_future_asserted_time"
            else:
                audit["status"] = "fresh_under_asserted_clocks"
        except ValueError as exc:
            audit.update(status="invalid", error=str(exc))
        return audit

    def _trade(self, event):
        observation = next((item for item in self.observations
                            if item["window_start_ms"] <= self.now < item["window_end_ms"]), None)
        if observation is None or observation["status"] != "pending" or observation["armed_at_ms"] is None:
            self._issue("unselected_trade", event,
                        observation_status=None if observation is None else observation["status"])
            return
        observation["candidate"] = deepcopy(event)
        observation["bbo_audit"] = self._bbo_audit(event, observation)
        try:
            self._validate_trade(event, observation)
        except ValueError as exc:
            observation.update(status="invalid_reference", candidate_error=str(exc))
            self.source_quality_valid = False
            self._issue("invalid_reference", event, detail=str(exc))
            self._close_observation(observation)
        else:
            observation["status"] = "valid_reference"
            for model in self.models.values():
                target = self._target(model, observation)
                if target is not None:
                    model.transition(target, observation)
                if observation["kind"] == "terminal":
                    model.terminal_status = ("unresolved_unliquidated" if model.units else "unresolved") if model.unresolved_since is not None else "known_cash"
        # Even a bad first candidate consumes its recognizable source identity.
        if isinstance(event.get("trade_id"), str) and event["trade_id"]:
            self.trade_ids.add(event["trade_id"])

    def consume(self, event):
        if not isinstance(event, dict):
            raise ReplayError("payload must be an object")
        if self.event_count >= 100_000:
            raise ReplayError("event count exceeds journal protocol bound")
        try:
            now = _integer(event.get("observed_at_ms"))
            event_id = _text(event.get("event_id"))
        except ValueError as exc:
            raise ReplayError(str(exc)) from exc
        kind = event.get("kind")
        if kind not in ("tick", "daily_close", "trade", "bbo"):
            raise ReplayError("unknown event kind")
        if self.event_count == 0 and kind != "tick":
            raise ReplayError("first payload must be tick")
        if self.now is not None and now < self.now:
            raise ReplayError("asserted receipt clocks must not move backwards")
        if event_id in self.event_ids:
            raise ReplayError("duplicate event_id")
        if kind != "tick" and (event.get("venue") != "binance_spot" or event.get("symbol") != "BTCUSDT"):
            raise ReplayError("wrong venue or symbol")
        self.event_count += 1
        self.event_ids.add(event_id)
        self._advance(now)
        if kind == "tick":
            self._tick(event)
        elif kind == "daily_close":
            self._daily_close(event)
        elif kind == "bbo":
            self.latest_bbo = deepcopy(event)
        else:
            self._trade(event)

    def report(self):
        decisions_complete = all(row["status"] == "decided" for row in self.decisions)
        observations_complete = all(row["status"] == "valid_reference" for row in self.observations)
        return deepcopy({
            "schema": "btc-paper-offline-replay-v1", "protocol_sha256": PROTOCOL_SHA256,
            "source_mode": self.source_mode, "study_start_ms": self.start, "end_exclusive_ms": self.end,
            "as_of_ms": self.now, "event_count": self.event_count,
            "elapsed_study_ms": None if self.now is None else max(0, min(self.now, self.end) - self.start),
            "decision_provenance": "offline_reconstructed_from_asserted_ticks",
            "clock_provenance": "Caller-asserted receipt and exchange clocks; journal append clocks do not prove collection time.",
            "contemporaneous_validation": False, "daily_path_computed": False, "drawdown": None,
            "execution_reference_convention": "First observed candidate trade in the fixed window, not proven exchange-first trade/hourly OPEN or fill.",
            "execution_feasibility_validated": False, "executable_quote_fill_simulator": False,
            "outstanding_before_complete_prospective_study": [
                "Admitted source and durable live decision adapter with independently verified timing/continuity.",
                "Sampled daily valuations with inventory as of each mark and explicit late/revision/gap status.",
                "Verified fees, fee asset, lot filters and executable quote-fill assumptions.",
            ],
            "coverage": {"complete": decisions_complete and observations_complete and self.source_quality_valid,
                         "decisions_complete": decisions_complete,
                         "execution_observations_complete": observations_complete,
                         "source_quality_valid": self.source_quality_valid},
            "decisions": self.decisions, "observations": self.observations, "issues": self.issues,
            "models": {name: model.report() for name, model in self.models.items()},
            "interpretation": "Synthetic or unverified offline model output is not prospective performance evidence, live readiness, alpha or future profitability.",
        })


def replay(events, *, study_start_ms, source_mode):
    """Replay already validated journal payloads without inserting time events."""
    engine = _Engine(study_start_ms=study_start_ms, source_mode=source_mode)
    for event in events:
        engine.consume(event)
    return engine.report()
