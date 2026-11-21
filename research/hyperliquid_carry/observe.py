"""Restart-safe, public-data-only forward spot/perpetual paper observations.

Financial events are atomically published under an exclusive study lock. The
spot fill is committed inside the first-reference callback, before the hedge
reference is requested. Each cost scenario is an alternative 10,000 USDC book.
"""
from __future__ import annotations

import argparse
from dataclasses import asdict, is_dataclass
import fcntl
from fractions import Fraction as F
import json
from pathlib import Path
import uuid

from research.hyperliquid_carry import band, capture, implementation, ledger as accounting, source
from research.hyperliquid_carry.instruments import instrument
from research.kraken_paper.lifecycle import system_clock
from research.kraken_perpetual_paper.carry import Book
from research.kraken_perpetual_paper.observe import publish as atomic_publish


class PersistenceFailure(BaseException):
    """Abort the process when publication durability is uncertain."""


def encode(value):
    if is_dataclass(value):
        return encode(asdict(value))
    if isinstance(value, dict):
        return {str(key): encode(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [encode(item) for item in value]
    return source.native(value)


def publish(path, value):
    atomic_publish(path, encode(value))
    return source.pin(path)


def decode_trade(record):
    fields = dict(record)
    for key in ("quantity", "raw_price", "price", "fee_rate"):
        fields[key] = source.exact(fields[key], key)
    if fields["mark"] is not None:
        fields["mark"] = source.exact(fields["mark"], "mark")
    return accounting.Trade(**fields)


def decode_funding(record):
    fields = dict(record)
    for key in ("rate", "oracle_lower", "oracle_upper", "payment_error_usdc"):
        if fields[key] is not None:
            fields[key] = source.exact(fields[key], key)
    return accounting.FundingEvent(**fields)


class Study:
    """Replay a policy-bound immutable event chain while holding its writer lock."""

    def __init__(self, directory, policy, policy_pin, implementation_amendment=None):
        self.directory, self.policy, self.policy_pin = directory, policy, policy_pin
        self.implementation_amendment = implementation_amendment
        self.implementation = (implementation.validate(implementation_amendment, policy_pin, active=True)
                               if implementation_amendment is not None else None)
        self.instrument = instrument(policy.get("market", "BTC"))
        self.models = {}
        for name in policy["scenarios"]:
            settings = policy.get("portfolios", {}).get(name, policy)
            options = {"margin_mode": settings["margin_mode"]} if band.enabled(policy) else {}
            if not band.enabled(policy) and "margin_mode" in policy:
                options["margin_mode"] = policy["margin_mode"]
            if policy.get("schema") == band.SELECTED_LEVERAGE_POLICY:
                options["selected_leverage"] = settings["selected_leverage"]
            model = {"ledger": accounting.Ledger(F(settings["spot_cash"]), F(settings["derivative_cash"]),
                        market=self.instrument.market, **options), "phase": "unentered", "intent": None}
            if band.enabled(policy):
                model.update(rebalance=None, last_signal_boundary=-1, insolvent=False,
                             last_rebalance_outcome=None)
            self.models[name] = model
        self.candles = {}
        self.mark_observations = []
        self.events = []
        self.close_amendment = None
        provenance = []
        last_event_wall_ns = 0
        for path in sorted((directory / "events").glob("*.json")):
            event = json.loads(path.read_text())
            expected = f"{len(self.events):08d}.json"
            if path.name != expected or event["policy_sha256"] != policy_pin["sha256"]:
                raise ValueError("event_sequence_or_policy_mismatch")
            previous = self.events[-1] if self.events else None
            if event["previous"] != previous:
                raise ValueError("event_chain_mismatch")
            if previous:
                source.read_pin(previous)
            wall_ns = source.integer(event["created"]["wall_ns"], "event_wall_ns")
            if wall_ns < last_event_wall_ns:
                raise ValueError("event_clock_regressed")
            last_event_wall_ns = wall_ns
            provenance.append((wall_ns, event.get("implementation_amendment")))
            self.apply(event, replaying=True)
            self.events.append(source.pin(path))
        last_report_wall_ns = 0
        for path in sorted((directory / "reports").glob("*.json")):
            report = json.loads(path.read_text())
            if "created_wall_ns" not in report and "implementation_amendment" not in report:
                continue
            wall_ns = source.integer(report["created_wall_ns"], "report_wall_ns")
            if wall_ns < last_report_wall_ns:
                raise ValueError("report_clock_regressed")
            last_report_wall_ns = wall_ns
            provenance.append((wall_ns, report.get("implementation_amendment")))
        self.latest_implementation_pin, self.latest_implementation, self.last_write_wall_ns = implementation.history(
            provenance, policy_pin)

    def require_write(self, at_ns):
        implementation.require_write(self.implementation_amendment, self.implementation,
            self.latest_implementation_pin, self.latest_implementation, self.last_write_wall_ns, at_ns)

    def record_write(self, at_ns):
        self.last_write_wall_ns = at_ns
        if self.implementation_amendment is not None:
            self.latest_implementation_pin = self.implementation_amendment
            self.latest_implementation = self.implementation

    def apply(self, event, *, replaying=False):
        kind, payload = event["kind"], event["payload"]
        legacy_qualification = replaying and event.get("implementation_amendment") is None
        if kind == "history":
            source.read_pin(payload["capture"])
            manifest = capture.load_capture(payload["capture"]["path"])
            qualify_capture_market(manifest, self.instrument.market)
            events = tuple(decode_funding(row) for row in payload["funding"])
            for model in self.models.values():
                model["ledger"] = accounting.merge_funding(model["ledger"], events)
            for row in payload["candles"]:
                if row.get("s", "BTC") != self.instrument.market:
                    raise ValueError("history_candle_market_mismatch")
                stamp = row["t"]
                prior = self.candles.get(stamp)
                combined = dict(row)
                if prior:
                    combined["l"] = str(min(F(prior["l"]), F(row["l"])))
                    combined["h"] = str(max(F(prior["h"]), F(row["h"])))
                self.candles[stamp] = combined
            if payload.get("mark_observation"):
                stamp, mark, available = payload["mark_observation"]
                observation = (stamp, F(mark), available)
                if observation not in self.mark_observations:
                    self.mark_observations.append(observation)
        elif kind == "intent":
            for name, intent in payload.items():
                source.read_pin(intent["decision"])
                decision = capture.load_capture(intent["decision"]["path"])
                qualify_capture_market(decision, self.instrument.market)
                self.models[name]["intent"] = intent
        elif kind == "marks":
            for item in payload:
                body, receipt, _ = verified_response(item["reference"], "metaAndAssetCtxs")
                context = source.parse_perpetual_metadata(body, receipt, self.instrument.market)
                observation = (context["receipt"]["after"]["wall_ns"], context["mark"], item["available_at_ns"])
                if observation[0] > observation[2] or observation[2] > event["created"]["wall_ns"]:
                    raise ValueError("mark_availability_clock_mismatch")
                if observation not in self.mark_observations:
                    self.mark_observations.append(observation)
        elif kind == "fills":
            # Validate the whole batch before mutating any scenario in memory.
            replacements = {}
            for name, item in payload.items():
                model = self.models[name]
                updated = model["ledger"]
                if item.get("trade"):
                    trade = decode_trade(item["trade"])
                    if trade.timestamp_ns > event["created"]["wall_ns"]:
                        raise ValueError("fill_clock_after_event_creation")
                    verify_fill_reference(item, trade, model, self.policy, name,
                                          legacy_qualification=legacy_qualification)
                    if item.get("band_action"):
                        band.validate_fill(model, trade)
                    updated = accounting.apply_trade(updated, trade)
                replacements[name] = {**model, "ledger": updated, "phase": item["phase"]}
                if "rebalance" in item:
                    validate_band_progress(model, item["rebalance"])
                    replacements[name]["rebalance"] = item["rebalance"]
            self.models.update(replacements)
        elif kind == "band_decisions":
            if not band.enabled(self.policy):
                raise ValueError("band_event_requires_registered_portfolios")
            manifest = capture.load_capture(payload["decision"]["path"])
            source.read_pin(payload["decision"])
            qualify_capture_market(manifest, self.instrument.market)
            if payload["observed_at_ns"] > event["created"]["wall_ns"]:
                raise ValueError("band_decision_clock_in_future")
            expected = encode(band.signal_decisions(self, manifest, payload["decision"]["path"], payload["observed_at_ns"]))
            if payload["decisions"] != expected:
                raise ValueError("band_decision_does_not_match_sources")
            for name, decision in expected.items():
                self.models[name]["last_signal_boundary"] = decision["boundary_ns"]
                if decision.get("insolvent"):
                    self.models[name]["insolvent"] = True
                if decision["target"] is not None:
                    self.models[name]["rebalance"] = decision["target"]
                    self.models[name]["insolvent"] = decision["target"]["insolvent"]
        elif kind == "band_progress":
            for name, item in payload.items():
                validate_band_progress(self.models[name], item["rebalance"])
                if item["rebalance"] is None:
                    self.models[name]["last_rebalance_outcome"] = {
                        "reason": item["reason"], "created_wall_ns": event["created"]["wall_ns"],
                        "target_short": self.models[name]["rebalance"]["target_short"]}
                self.models[name]["rebalance"] = item["rebalance"]
                self.models[name]["last_signal_boundary"] = max(self.models[name]["last_signal_boundary"],
                    event["created"]["wall_ns"] // accounting.HOUR_NS * accounting.HOUR_NS)
        elif kind == "transfers":
            replacements = {}
            for name, item in payload.items():
                model = self.models[name]
                if not band.enabled(self.policy) or model["rebalance"] is None:
                    raise ValueError("transfer_requires_registered_target")
                fields = dict(item["transfer"])
                fields["amount"] = source.exact(fields["amount"], "transfer_amount")
                fields["mark"] = None if fields["mark"] is None else source.exact(fields["mark"], "transfer_mark")
                transfer = accounting.Transfer(**fields)
                expected_direction = ("spot_to_derivative" if model["rebalance"]["direction"] == "reduce"
                                      else "derivative_to_spot")
                if (transfer.direction != expected_direction
                        or transfer.timestamp_ns < model["rebalance"]["due_at_ns"]):
                    raise ValueError("transfer_target_mismatch")
                if transfer.mark is not None:
                    body, receipt, _ = verified_response(item["context_reference"], "metaAndAssetCtxs")
                    context = source.parse_perpetual_metadata(body, receipt, self.instrument.market)
                    fresh({"parsed": context}, item["transfer_clock"], self.policy)
                    if transfer.direction == "derivative_to_spot":
                        qualify_perpetual(context, self.instrument.market, legacy=legacy_qualification)
                    if transfer.mark != context["mark"]:
                        raise ValueError("transfer_mark_mismatch")
                elif transfer.direction != "spot_to_derivative" or item["context_reference"] is not None:
                    raise ValueError("withdrawal_requires_context_reference")
                if (transfer.timestamp_ns != item["transfer_clock"]["wall_ns"]
                        or transfer.timestamp_ns > event["created"]["wall_ns"]):
                    raise ValueError("transfer_reference_mismatch")
                updated = accounting.apply_transfer(model["ledger"], transfer)
                replacements[name] = {**model, "ledger": updated}
            self.models.update(replacements)
        elif kind == "close_amendment":
            if self.close_amendment is not None:
                raise ValueError("close_amendment_already_recorded")
            if payload["effective_at_ns"] <= event["created"]["wall_ns"]:
                raise ValueError("exit_amendment_must_be_prospective")
            self.close_amendment = payload
        else:
            raise ValueError("unknown_event_kind")

    def append(self, kind, payload, clock=system_clock):
        created = clock()
        self.require_write(created["wall_ns"])
        event = {"schema": "hyperliquid-carry-event-v1", "policy_sha256": self.policy_pin["sha256"],
                 "previous": self.events[-1] if self.events else None, "created": created,
                 "kind": kind, "payload": encode(payload)}
        if self.implementation_amendment is not None:
            event["implementation_amendment"] = self.implementation_amendment
        original = ({name: dict(model) for name, model in self.models.items()},
                    dict(self.candles), list(self.mark_observations), self.close_amendment)
        try:
            self.apply(event)
        except BaseException:
            self.models, self.candles, self.mark_observations, self.close_amendment = original
            raise
        try:
            reference = publish(self.directory / "events" / f"{len(self.events):08d}.json", event)
        except BaseException as error:
            self.models, self.candles, self.mark_observations, self.close_amendment = original
            # A link/fsync failure can leave a published event. Exit immediately
            # so the next locked replay determines the durable state.
            raise PersistenceFailure("event_publication_failed") from error
        self.events.append(reference)
        self.record_write(created["wall_ns"])
        return reference


def validate_band_progress(model, state):
    prior = model.get("rebalance")
    if prior is None:
        raise ValueError("band_progress_requires_pending_target")
    if state is not None:
        for key in ("target_short", "due_at_ns", "signal_boundary_ns", "decision", "direction",
                    "initial_short", "initial_surplus", "insolvent"):
            if state.get(key) != prior[key]:
                raise ValueError("band_progress_changed_absolute_target")
        if state["stage"] not in ("buy", "hedge", "cover"):
            raise ValueError("invalid_band_stage")


def book(record):
    parsed = record["parsed"]
    if parsed is None:
        raise ValueError("unavailable_book")
    return Book(tuple(tuple(level) for level in parsed["bids"]),
                tuple(tuple(level) for level in parsed["asks"]))


def fresh(record, now, policy):
    parsed = record.get("parsed")
    if parsed is None:
        raise ValueError("unavailable_reference")
    receipt = parsed["receipt"]["after"]
    maximum = policy["max_reference_age_ns"]
    for kind in ("wall_ns", "monotonic_ns"):
        age = now[kind] - receipt[kind]
        if not 0 <= age <= maximum:
            raise ValueError("stale_or_regressed_reference")
    if "source_time_ms" in parsed:
        age = now["wall_ns"] - parsed["source_time_ms"] * source.MILLISECOND_NS
        if not 0 <= age <= maximum:
            raise ValueError("stale_native_book")
    return parsed


def verified_response(reference, expected_type):
    receipt = source.read_pin(reference)
    request = source.read_pin(receipt["request"])
    body = source.read_pin(receipt["body"])
    if (request["url"] != capture.ENDPOINT or request["body"]["type"] != expected_type
            or receipt["status"] != 200 or receipt["complete"] is not True or receipt.get("error")):
        raise ValueError("fill_reference_unqualified")
    return body, receipt, request["body"]


def verify_fill_reference(item, trade, model, policy, scenario, *, legacy_qualification=False):
    market = policy.get("market", "BTC")
    if trade.market != market:
        raise ValueError("fill_market_mismatch")
    body, receipt, request = verified_response(item["reference"], "l2Book")
    parsed = source.parse_book(body, request["coin"], receipt)
    if trade.leg == "spot":
        decision = source.read_pin(model["intent"]["decision"])
        qualify_capture_market(decision, market)
        expected_coin = decision["records"]["spot_metadata"]["parsed"]["pair"]["name"]
    else:
        expected_coin = market
    if parsed["coin"] != expected_coin or item["fill_clock"]["wall_ns"] != trade.timestamp_ns:
        raise ValueError("fill_identity_or_clock_mismatch")
    fresh({"parsed": parsed}, item["fill_clock"], policy)
    if trade.leg == "perpetual" and (trade.side == "sell" or trade.mark is not None):
        body, receipt, _ = verified_response(item["context_reference"], "metaAndAssetCtxs")
        context = source.parse_perpetual_metadata(body, receipt, market)
        fresh({"parsed": context}, item["fill_clock"], policy)
        if trade.side == "sell":
            qualify_perpetual(context, market, legacy=legacy_qualification)
        if context["mark"] != trade.mark:
            raise ValueError("fill_mark_mismatch")
    expected = accounting.quote_trade(book({"parsed": parsed}), trade.leg, trade.side,
        trade.quantity, trade.timestamp_ns, trade.operation_id, F(policy["scenarios"][scenario]),
        mark=trade.mark, market=market)
    if expected != trade:
        raise ValueError("fill_accounting_does_not_match_reference")


def qualify_capture_market(manifest, market):
    if manifest.get("market", "BTC") != market:
        raise ValueError("capture_market_mismatch")


def qualify_instruments(manifest, market="BTC"):
    profile = instrument(market)
    qualify_capture_market(manifest, market)
    records = manifest["records"]
    spot = records["spot_metadata"]["parsed"]
    perpetual = records["perpetual_context_after"]["parsed"]
    if spot["base"]["tokenId"] != profile.spot_token_id:
        raise ValueError("spot_identity_mismatch")
    if spot["base"]["szDecimals"] != profile.spot_size_decimals:
        raise ValueError("changed_lot_precision")
    qualify_perpetual(perpetual, market)


def qualify_perpetual(perpetual, market="BTC", *, legacy=False):
    """Qualify new risk, preserving the recorded rule for pre-amendment replay."""
    profile = instrument(market)
    if perpetual["instrument"]["name"] != market:
        raise ValueError("perpetual_identity_mismatch")
    if perpetual["instrument"]["szDecimals"] != profile.perpetual_size_decimals:
        raise ValueError("changed_lot_precision")
    if perpetual["instrument"].get("isDelisted", False):
        raise ValueError("perpetual_delisted")
    if legacy:
        isolated_only = profile.first_tier_limit is None and perpetual["instrument"].get("onlyIsolated", False)
    else:
        isolated_only = (perpetual["instrument"].get("onlyIsolated", False)
                         or perpetual["instrument"].get("marginMode") in ("strictIsolated", "noCross"))
    if isolated_only:
        raise ValueError("perpetual_isolated_only")
    tiers = perpetual["margin_table"]["marginTiers"]
    if (F(tiers[0]["lowerBound"]) != 0
            or tiers[0]["maxLeverage"] != 1 / (2 * profile.maintenance_fraction)):
        raise ValueError("changed_maintenance_schedule")
    if profile.first_tier_limit is None:
        if (len(tiers) != 1
                or perpetual["instrument"]["marginTableId"] != 1 / (2 * profile.maintenance_fraction)):
            raise ValueError("changed_maintenance_schedule")
    elif len(tiers) < 2 or F(tiers[1]["lowerBound"]) != profile.first_tier_limit:
        raise ValueError("changed_maintenance_schedule")


def history_start(study, now_ns):
    ledgers = [model["ledger"] for model in study.models.values()]
    trades = [trade for value in ledgers for trade in value.trades]
    if not trades:
        return None
    first_hour = min(trade.timestamp_ns for trade in trades) // accounting.HOUR_NS * accounting.HOUR_NS
    candidate = max(first_hour, now_ns // accounting.HOUR_NS * accounting.HOUR_NS - accounting.HOUR_NS)
    for value in ledgers:
        for missing in accounting.funding_summary(value, now_ns)["unknown_hours"]:
            candidate = min(candidate, missing["hour_ns"])
    for hour in range(first_hour, now_ns // accounting.HOUR_NS * accounting.HOUR_NS, accounting.HOUR_NS):
        if hour // source.MILLISECOND_NS not in study.candles:
            candidate = min(candidate, hour)
            break
    return candidate // source.MILLISECOND_NS


def ingest_history(study, manifest, path, clock):
    qualify_capture_market(manifest, study.instrument.market)
    records = manifest["records"]
    parsed_candles = records.get("perpetual_candles", {}).get("parsed") or {}
    candles = list(parsed_candles.get("completed_rows", []))
    for candidates in parsed_candles.get("conflicting_rows", {}).values():
        candles.extend(row for row in candidates if row["t"] < parsed_candles["completion_cutoff_ms"])
    combined = dict(study.candles)
    for row in candles:
        prior = combined.get(row["t"], row)
        combined[row["t"]] = {**row, "l": str(min(F(prior["l"]), F(row["l"]))),
                              "h": str(max(F(prior["h"]), F(row["h"])))}
    rows = list(manifest.get("funding", {}).get("rows", []))
    # Preserve contradictory rates so replay cannot silently retain an older
    # accepted rate after a later response reports a conflict.
    for conflicts in manifest.get("funding", {}).get("conflicting_rows", {}).values():
        rows.extend(conflicts)
    coverage = manifest.get("funding", {})
    for name, record in records.items():
        if name.startswith("funding_") and record["parsed"]:
            rows.extend(record["parsed"])
    known = {event.financial_key() for event in next(iter(study.models.values()))["ledger"].funding_events}
    events = []
    for row in rows:
        try:
            stamp_ms = source.integer(row["time"], "funding_time")
            funding_rate = source.exact(row["fundingRate"], "funding_rate")
            if row["coin"] != study.instrument.market or not coverage["start_ms"] <= stamp_ms <= coverage["end_ms"]:
                continue
        except (KeyError, TypeError, ValueError):
            continue
        stamp = stamp_ms * source.MILLISECOND_NS
        candle = combined.get(row["time"] // source.HOUR_MS * source.HOUR_MS)
        delta = F(study.policy["oracle_delta"])
        event = accounting.FundingEvent(
            stamp, funding_rate,
            F(candle["l"]) * (1 - delta) if candle else None,
            F(candle["h"]) * (1 + delta) if candle else None,
            manifest["completed"]["wall_ns"], F(study.policy["payment_error_usdc"]),
            market=study.instrument.market)
        if event.financial_key() not in known:
            known.add(event.financial_key())
            events.append(event)
    # Mature previously pending events even if this page omitted their rates.
    existing = next(iter(study.models.values()))["ledger"].funding_events
    for prior in existing:
        candle = combined.get(prior.hour_ns // source.MILLISECOND_NS)
        if candle:
            event = accounting.FundingEvent(prior.timestamp_ns, prior.rate,
                F(candle["l"]) * (1 - F(study.policy["oracle_delta"])),
                F(candle["h"]) * (1 + F(study.policy["oracle_delta"])),
                manifest["completed"]["wall_ns"], prior.payment_error_usdc,
                market=study.instrument.market)
            if event.financial_key() not in known:
                known.add(event.financial_key())
                events.append(event)
    mark_observation = None
    try:
        context = fresh(records["perpetual_context_after"], manifest["completed"], study.policy)
        mark_observation = (context["receipt"]["after"]["wall_ns"], context["mark"], manifest["completed"]["wall_ns"])
    except (KeyError, TypeError, ValueError):
        pass
    return study.append("history", {"capture": source.pin(path), "funding": events,
        "candles": candles, "mark_observation": mark_observation}, clock)


def plan(study, manifest, path, clock):
    qualify_instruments(manifest, study.instrument.market)
    now = clock()
    if now["wall_ns"] < study.policy["effective_at_ns"]:
        return
    records = manifest["records"]
    for name in ("spot_book", "perpetual_book", "perpetual_context_after"):
        fresh(records[name], now, study.policy)
    mark = records["perpetual_context_after"]["parsed"]["mark"]
    if not records["spot_book"]["parsed"]["asks"] or not records["perpetual_book"]["parsed"]["bids"]:
        return
    intents = {}
    for name, model in study.models.items():
        if model["phase"] != "unentered" or model["intent"] is not None:
            continue
        intent = accounting.plan_entry(model["ledger"], book(records["spot_book"]),
            book(records["perpetual_book"]), mark, now["wall_ns"], F(study.policy["scenarios"][name]))
        if min(intent["gross_spot_quantity"] * records["spot_book"]["parsed"]["asks"][0][0],
               intent["planned_hedge_quantity"] * records["perpetual_book"]["parsed"]["bids"][0][0]) < F(study.policy["minimum_order_notional"]):
            continue
        intents[name] = {**intent, "decision": source.pin(path)}
    if intents:
        study.append("intent", intents, clock)


def closing(study, now_ns):
    return study.close_amendment is not None and now_ns >= study.close_amendment["effective_at_ns"]


def retain_execution_marks(study, manifest, clock):
    known = {(stamp, mark) for stamp, mark, _ in study.mark_observations}
    items = []
    for name in ("context_before", "context_between"):
        record = manifest["records"].get(name)
        if record and record["parsed"]:
            context = record["parsed"]
            identity = (context["receipt"]["after"]["wall_ns"], context["mark"])
            if identity not in known:
                known.add(identity)
                items.append({"reference": record["receipt"], "available_at_ns": clock()["wall_ns"]})
    if items:
        study.append("marks", items, clock)


def execute(study, decision_path, output, *, clock=system_clock, execution_capture=capture.capture_execution):
    study.require_write(clock()["wall_ns"])
    errors = []
    profile = study.instrument
    spot_lot, perpetual_lot = profile.spot_lot, profile.perpetual_lot
    exit_mode = closing(study, clock()["wall_ns"])
    minimum = F(study.policy["minimum_order_notional"])

    def first_leg(record, manifest):
        retain_execution_marks(study, manifest, clock)
        now = clock()
        if not exit_mode and (now["wall_ns"] < study.policy["effective_at_ns"] or closing(study, now["wall_ns"])):
            raise ValueError("entry_outside_policy_window")
        if exit_mode and not closing(study, now["wall_ns"]):
            raise ValueError("exit_clock_regressed")
        needs_reference = any(accounting.balances(model["ledger"]).short_quantity if exit_mode else
            model["phase"] == "unentered" and model["intent"] is not None for model in study.models.values())
        reference = None
        if needs_reference:
            if not exit_mode:
                context = fresh(manifest["records"]["context_before"], now, study.policy)
                qualify_perpetual(context, profile.market)
            fresh(record, now, study.policy)
            reference = book(record)
        payload = {}
        for name, model in study.models.items():
            value = model["ledger"]
            balance = accounting.balances(value)
            adverse = F(study.policy["scenarios"][name])
            trade = None
            phase = model["phase"]
            if exit_mode:
                if phase == "closed":
                    continue
                phase = "closing"
                quantity = F(0)
                if balance.short_quantity:
                    quantity = min(balance.short_quantity, sum((q for _, q in reference.asks), F(0))) // perpetual_lot * perpetual_lot
                if quantity:
                    trade = accounting.quote_trade(reference, "perpetual", "buy", quantity,
                        now["wall_ns"], output.name + "-" + name + "-cover", adverse, market=profile.market)
                    if balance.short_quantity * trade.price < minimum:
                        errors.append(name + ":subminimum_reduce_only_exception_unverified")
                        trade = None
            elif phase == "unentered" and model["intent"] is not None:
                target = F(model["intent"]["gross_spot_quantity"])
                if target * reference.asks[0][0] >= minimum:
                    trade = accounting.spot_buy_trade(value, reference, target, now["wall_ns"],
                        output.name + "-" + name + "-spot", adverse)
                if trade:
                    phase = "hedging"
            if trade or phase != model["phase"]:
                payload[name] = {"trade": trade, "phase": phase, "reference": record["receipt"], "fill_clock": now}
        return study.append("fills", payload, clock) if payload else None

    manifest = execution_capture(output, decision_path,
        leg_order="perpetual_first" if exit_mode else "spot_first", on_first_leg=first_leg,
        clock=clock, market=profile.market)
    qualify_capture_market(manifest, profile.market)
    retain_execution_marks(study, manifest, clock)
    record = manifest["records"].get("second_book")
    if not manifest["first_leg_callback_completed"] or record is None:
        return {"capture": source.pin(output / "manifest.json"), "errors": errors + [manifest.get("failure") or "first_leg_unavailable"]}
    try:
        now = clock()
        if not exit_mode and closing(study, now["wall_ns"]):
            raise ValueError("exit_instruction_became_effective")
        fresh(record, now, study.policy)
        reference = book(record)
        context = manifest["records"]["context_between"]
        if not exit_mode:
            fresh(context, now, study.policy)
            qualify_perpetual(context["parsed"], profile.market)
        payload = {}
        for name, model in study.models.items():
            value = model["ledger"]
            balance = accounting.balances(value)
            adverse = F(study.policy["scenarios"][name])
            trade = None
            phase = model["phase"]
            if exit_mode:
                target = max(F(0), balance.spot_quantity - balance.short_quantity) // spot_lot * spot_lot
                quantity = min(target, sum((q for _, q in reference.bids), F(0))) // spot_lot * spot_lot
                intent_notional = F(0)
                if quantity:
                    candidate = accounting.quote_trade(reference, "spot", "sell", quantity, now["wall_ns"],
                        output.name + "-" + name + "-spot-exit", adverse, market=profile.market)
                    intent_notional = target * candidate.price
                    if intent_notional >= minimum:
                        trade = candidate
                remaining = balance.spot_quantity - (trade.quantity if trade else 0)
                phase = "closed" if not balance.short_quantity and remaining < spot_lot else "closing"
                if target and intent_notional < minimum:
                    errors.append(name + ":spot_residual_below_order_minimum")
            elif phase == "hedging":
                target = (balance.spot_quantity - balance.short_quantity) // perpetual_lot * perpetual_lot
                try:
                    trade = accounting.hedge_trade(value, reference, context["parsed"]["mark"],
                        now["wall_ns"], output.name + "-" + name + "-hedge", adverse)
                except accounting.UnresolvedFunding as error:
                    errors.append(name + ":" + str(error))
                    continue
                depth = sum((q for _, q in reference.bids), F(0)) // perpetual_lot * perpetual_lot
                if trade and trade.notional < minimum and (depth >= target or trade.quantity < depth):
                    trade = None
                if trade and target * trade.price < minimum:
                    trade = None
                if target * reference.bids[0][0] < minimum:
                    trade = None
                    phase = "open"
                elif trade is None or trade.quantity < depth or trade.quantity >= target:
                    phase = "open"
                # A depth-limited fill leaves the remainder eligible for retry.
            if trade or phase != model["phase"]:
                payload[name] = {"trade": trade, "phase": phase, "reference": record["receipt"],
                                 "context_reference": context["receipt"], "fill_clock": now}
        if payload:
            study.append("fills", payload, clock)
    except (KeyError, TypeError, ValueError) as error:
        errors.append(type(error).__name__ + ":" + str(error))
    return {"capture": source.pin(output / "manifest.json"), "errors": errors}


def valuation(study, manifest, at_ns, evidence_at_ns):
    qualify_capture_market(manifest, study.instrument.market)
    records = manifest["records"]
    results = {}
    for name, model in study.models.items():
        try:
            balance = accounting.balances(model["ledger"], at_ns)
            required = []
            if balance.spot_quantity >= study.instrument.spot_lot:
                required.append("spot_book")
            if balance.short_quantity:
                required.extend(("perpetual_book", "perpetual_context_after"))
            for kind in required:
                fresh(records[kind], manifest["completed"], study.policy)
            spot_book = None
            if balance.spot_quantity:
                try:
                    fresh(records["spot_book"], manifest["completed"], study.policy)
                    spot_book = book(records["spot_book"])
                except (KeyError, TypeError, ValueError):
                    if balance.spot_quantity >= study.instrument.spot_lot:
                        raise
            perpetual_book = book(records["perpetual_book"]) if balance.short_quantity else None
            context = records.get("perpetual_context_after", {}).get("parsed")
            result = accounting.liquidation_value(model["ledger"], spot_book,
                perpetual_book, context["mark"] if context else None,
                at_ns, F(study.policy["scenarios"][name]), evidence_at_ns=evidence_at_ns,
                minimum_order_notional=F(study.policy["minimum_order_notional"]))
            result["funding"]["payment_count"] = len(result["funding"].pop("payments"))
            results[name] = result
        except (KeyError, TypeError, ValueError) as error:
            results[name] = {"error": str(error), "balances": accounting.balances(model["ledger"], at_ns)}
    return {"quote_at_ns": at_ns, "funding_evidence_at_ns": evidence_at_ns, "models": results}


def reconcile_prior_quotes(study, now):
    reports = sorted((study.directory / "reports").glob("*.json"))
    if not reports:
        return [], []
    latest_pin = source.pin(reports[-1])
    latest = source.read_pin(latest_pin)
    candidates = {item["path"]: item for item in latest.get("pending_quote_pins", [])}
    candidates[latest_pin["path"]] = latest_pin
    reconciled, pending = [], []
    for reference in candidates.values():
        previous = source.read_pin(reference)
        source.read_pin(previous["valuation_capture"])
        manifest = capture.load_capture(previous["valuation_capture"]["path"])
        result = valuation(study, manifest, previous["current"]["quote_at_ns"], now)
        reconciled.append({"original_report": reference, "valuation": result})
        # Stale or missing execution references stay unavailable permanently.
        # Only unresolved funding can mature with later history observations.
        if any("error" not in model and not model["funding"]["resolved"] for model in result["models"].values()):
            pending.append(reference)
    return reconciled, pending


def observe(study, *, clock=system_clock, decision_capture=capture.capture_decision,
            execution_capture=capture.capture_execution):
    from research.hyperliquid_carry.risk import risk_summary

    started = clock()["wall_ns"]
    study.require_write(started)
    run_id = str(started) + "-" + uuid.uuid4().hex[:8]
    errors, executions = [], []

    def decision(suffix):
        study.require_write(clock()["wall_ns"])
        output = study.directory / "captures" / (run_id + suffix)
        options = {"include_spot_candles": True} if band.enabled(study.policy) else {}
        manifest = decision_capture(output, history_start_ms=history_start(study, clock()["wall_ns"]),
            max_funding_pages=study.policy["max_funding_pages"], clock=clock, market=study.instrument.market, **options)
        path = output / "manifest.json"
        ingest_history(study, manifest, path, clock)
        return manifest, path

    manifest, path = decision("-decision")
    def operation_count():
        return sum(len(model["ledger"].trades) + len(getattr(model["ledger"], "transfers", ()))
                   for model in study.models.values())

    before = operation_count()
    needs_plan = any(model["phase"] == "unentered" and model["intent"] is None for model in study.models.values())
    if manifest["decision_references_qualified"] and needs_plan and not closing(study, clock()["wall_ns"]):
        try:
            plan(study, manifest, path, clock)
        except (KeyError, TypeError, ValueError) as error:
            errors.append(type(error).__name__ + ":" + str(error))
    if band.enabled(study.policy) and not closing(study, clock()["wall_ns"]):
        band.schedule(study, manifest, path, clock)
    execution_decision = path if manifest["decision_references_qualified"] else None
    if execution_decision is None:
        for model in study.models.values():
            if model["intent"]:
                source.read_pin(model["intent"]["decision"])
                execution_decision = Path(model["intent"]["decision"]["path"])
                break
    if execution_decision is not None:
        try:
            for attempt in range(study.policy["max_execution_attempts"]):
                study.require_write(clock()["wall_ns"])
                exit_mode = closing(study, clock()["wall_ns"])
                eligible = any(model["phase"] != "closed" if exit_mode else
                    model["phase"] == "hedging" or model["phase"] == "unentered" and model["intent"] is not None
                    for model in study.models.values())
                direction = band.eligible_direction(study, clock()["wall_ns"]) if band.enabled(study.policy) and not exit_mode else None
                if not eligible and direction is None:
                    break
                output = study.directory / "captures" / f"{run_id}-execution-{attempt}"
                if eligible:
                    if exit_mode and band.enabled(study.policy):
                        for name, model in study.models.items():
                            if model["rebalance"] is not None:
                                band.progress(study, name, None, "prospective_close_overrides_target", clock)
                    executions.append(execute(study, execution_decision, output, clock=clock, execution_capture=execution_capture))
                else:
                    executions.append(band.execute(study, manifest, execution_decision, output, direction,
                        clock=clock, execution_capture=execution_capture))
        except (KeyError, TypeError, ValueError) as error:
            errors.append(type(error).__name__ + ":" + str(error))
    after = operation_count()
    if after != before:
        manifest, path = decision("-valuation")
    report_clock = clock()
    now = report_clock["wall_ns"]
    at_ns = manifest["completed"]["wall_ns"]
    current = valuation(study, manifest, at_ns, now)
    reconciled, pending = reconcile_prior_quotes(study, now)
    context = manifest["records"].get("perpetual_context_after", {}).get("parsed")
    try:
        fresh(manifest["records"]["perpetual_context_after"], report_clock, study.policy)
    except (KeyError, TypeError, ValueError):
        context = None
    risks = {name: risk_summary(model["ledger"], list(study.candles.values()), now, now,
                mark=context["mark"] if context else None, mark_eta=F(study.policy["mark_eta"]),
                mark_observations=study.mark_observations)
             for name, model in study.models.items()}
    metadata_error = None
    try:
        qualify_instruments(manifest, study.instrument.market)
    except (KeyError, TypeError, ValueError) as error:
        metadata_error = str(error)
    if metadata_error:
        for result in risks.values():
            result["conditional_survival_supported"] = False
            result["status"] = "survival_unresolved"
            result["current_metadata_qualification_error"] = metadata_error
    report = {"schema": "hyperliquid-carry-observation-v1", "created_wall_ns": now,
              "market": study.instrument.market,
              "policy": study.policy_pin, "event_head": study.events[-1] if study.events else None,
              "valuation_capture": source.pin(path), "executions": executions, "errors": errors,
              "current_metadata_qualification_error": metadata_error,
              "phases": {name: model["phase"] for name, model in study.models.items()},
              "current": current, "historical_quote_reconciliations": reconciled,
              "pending_quote_pins": pending, "risk": risks,
              "qualifications": study.policy["qualifications"]}
    if study.implementation_amendment is not None:
        report["implementation_amendment"] = study.implementation_amendment
    if band.enabled(study.policy):
        report["allocation_targets"] = {name: {"pending": model["rebalance"],
            "last_signal_boundary": model["last_signal_boundary"], "insolvent": model["insolvent"],
            "last_outcome": model["last_rebalance_outcome"],
            "transfer_count": len(model["ledger"].transfers)} for name, model in study.models.items()}
    study.require_write(now)
    reference = publish(study.directory / "reports" / (run_id + ".json"), report)
    study.record_write(now)
    return reference, report


def load_policy(path):
    reference = source.pin(path)
    policy = source.read_pin(reference)
    if policy["schema"] not in ("hyperliquid-carry-forward-policy-v1", "hyperliquid-carry-forward-policy-v2", band.SELECTED_LEVERAGE_POLICY):
        raise ValueError("unsupported_policy")
    profile = instrument(policy.get("market", "BTC"))
    economic = source.read_pin(policy["economic_policy"])
    if policy["schema"] in ("hyperliquid-carry-forward-policy-v2", band.SELECTED_LEVERAGE_POLICY):
        validate_band_policy(policy, economic)
    elif band.enabled(policy):
        raise ValueError("portfolio_settings_require_policy_v2")
    declared_market = economic.get("market", economic.get("instruments", {}).get("perpetual_coin"))
    if declared_market is not None and declared_market != profile.market:
        raise ValueError("economic_policy_market_mismatch")
    if policy["schema"] == "hyperliquid-carry-forward-policy-v1" and ("margin_mode" in policy or "margin_mode" in economic):
        validate_fixed_margin_policy(policy, economic)
    for runtime_key, economic_key in (("spot_cash", "spot_usdc"), ("derivative_cash", "perpetual_usdc")):
        declared = economic.get("capital", {}).get(economic_key)
        if declared is not None and F(policy[runtime_key]) != F(declared):
            raise ValueError("economic_policy_capital_mismatch")
    declared_scenarios = economic.get("costs", {}).get("adverse_per_fill")
    if declared_scenarios is not None:
        expected = {name: F(value) for name, value in declared_scenarios.items()}
        actual = {name: F(value) for name, value in policy["scenarios"].items()}
        if actual != expected:
            raise ValueError("economic_policy_scenarios_mismatch")
    for item in policy["code_pins"]:
        if source.pin(item["path"]) != item:
            raise ValueError("implementation_pin_mismatch")
    return policy, reference


def validate_fixed_margin_policy(policy, economic):
    mode = policy.get("margin_mode", accounting.LEGACY_MARGIN)
    if (mode not in (accounting.LEGACY_MARGIN, accounting.MARKED_MARGIN)
            or mode != economic.get("margin_mode", accounting.LEGACY_MARGIN)):
        raise ValueError("economic_policy_margin_mode_mismatch")
    margin = economic["margin"]
    for leverage in (margin["selected_leverage"], policy.get("selected_leverage", 1)):
        if type(leverage) is not int or leverage != 1:
            raise ValueError("fixed_policy_selected_leverage_mismatch")
    profile = instrument(policy.get("market", "BTC"))
    if source.exact(margin["maintenance_fraction"], "maintenance_fraction") != profile.maintenance_fraction:
        raise ValueError("economic_policy_margin_schedule_mismatch")
    limit = margin["first_tier_limit_usdc"]
    if limit is not None:
        limit = source.exact(limit, "first_tier_limit_usdc")
    if limit != profile.first_tier_limit:
        raise ValueError("economic_policy_margin_schedule_mismatch")
    if profile.first_tier_limit is None and "margin_table_id" in margin:
        table_id = source.integer(margin["margin_table_id"], "margin_table_id")
        if table_id != 1 / (2 * profile.maintenance_fraction):
            raise ValueError("economic_policy_margin_schedule_mismatch")
    declared_instruments = economic.get("instruments", {})
    for key, expected in (("perpetual_coin", profile.market), ("spot_token_id", profile.spot_token_id),
                          ("spot_token_name", profile.spot_asset), ("spot_quote_token", "USDC"),
                          ("spot_quote_token_id", source.USDC_TOKEN_ID)):
        if key in declared_instruments and declared_instruments[key] != expected:
            raise ValueError("economic_policy_instrument_mismatch")
    for key, expected in (("spot_lot", profile.spot_lot), ("perpetual_lot", profile.perpetual_lot)):
        if key in declared_instruments and source.exact(declared_instruments[key], key) != expected:
            raise ValueError("economic_policy_instrument_mismatch")
    for key, expected in (("spot_fee", accounting.SPOT_FEE), ("perpetual_fee", accounting.PERPETUAL_FEE)):
        if source.exact(economic["costs"][key], key) != expected:
            raise ValueError("economic_policy_fee_mismatch")
    for key, section in (("oracle_delta", "funding"), ("payment_error_usdc", "funding"), ("mark_eta", "margin")):
        if source.exact(economic[section][key], key) != source.exact(policy[key], key):
            raise ValueError("economic_policy_uncertainty_mismatch")
    minimum = source.exact(economic["minimum_order_notional_usdc"], "minimum_order_notional")
    if minimum != source.exact(policy["minimum_order_notional"], "minimum_order_notional"):
        raise ValueError("economic_policy_minimum_order_mismatch")


def validate_band_policy(policy, economic):
    if policy.get("market") != "HYPE":
        raise ValueError("band_policy_requires_hype")
    portfolios = policy.get("portfolios", {})
    if not portfolios or set(portfolios) != set(policy["scenarios"]):
        raise ValueError("portfolio_scenarios_mismatch")
    if portfolios != economic.get("portfolios"):
        raise ValueError("economic_policy_portfolios_mismatch")
    offset = policy.get("observation_offset_ns")
    if type(offset) is not int or not 0 <= offset < accounting.HOUR_NS:
        raise ValueError("invalid_observation_offset")
    if offset != economic.get("observation_offset_ns"):
        raise ValueError("economic_policy_schedule_mismatch")
    if policy["schema"] == band.SELECTED_LEVERAGE_POLICY:
        validate_selected_leverage_policy(policy, economic)
        return
    rule = {"target": "1/2", "lower": "1/3", "upper": "2/3", "delay_hours": 1}
    if economic.get("allocation_rule") != rule:
        raise ValueError("economic_policy_allocation_rule_mismatch")
    for settings in portfolios.values():
        if settings["strategy"] not in ("band50", "fixed25") or settings["margin_mode"] != "marked_one_times":
            raise ValueError("unsupported_portfolio_strategy_or_margin")
        expected = (F(5000), F(5000)) if settings["strategy"] == "band50" else (F(2500), F(7500))
        if (F(settings["spot_cash"]), F(settings["derivative_cash"])) != expected:
            raise ValueError("portfolio_allocation_mismatch")


def validate_selected_leverage_policy(policy, economic):
    for key, expected in (("spot_fee", accounting.SPOT_FEE), ("perpetual_fee", accounting.PERPETUAL_FEE)):
        declared = economic.get("costs", {}).get(key)
        if declared is not None and source.exact(declared, key) != expected:
            raise ValueError("economic_policy_fee_mismatch")
    for key, section in (("oracle_delta", "funding"), ("payment_error_usdc", "funding"), ("mark_eta", "risk")):
        declared = economic.get(section, {}).get(key)
        if declared is not None and source.exact(declared, key) != source.exact(policy[key], key):
            raise ValueError("economic_policy_uncertainty_mismatch")
    minimum = economic.get("minimum_order_notional_usdc")
    if minimum is not None and source.exact(minimum, "minimum_order_notional") != source.exact(policy["minimum_order_notional"], "minimum_order_notional"):
        raise ValueError("economic_policy_minimum_order_mismatch")
    profile = instrument(policy["market"])
    for key, expected in (("maintenance_fraction", profile.maintenance_fraction),
                          ("first_tier_limit_usdc", profile.first_tier_limit)):
        declared = economic.get("margin", {}).get(key)
        if declared is not None and source.exact(declared, key) != expected:
            raise ValueError("economic_policy_margin_schedule_mismatch")
    definitions = {
        "band_two_thirds": {"cash": (F("6666.66"), F("3333.34")), "leverage": 2,
                            "target": F(2, 3), "lower": F(1, 2), "upper": F(3, 4)},
        "band50": {"cash": (F(5000), F(5000)), "leverage": 1,
                   "target": F(1, 2), "lower": F(1, 3), "upper": F(2, 3)},
    }
    expected_names = {strategy + "_" + scenario for strategy in definitions for scenario in ("base", "stress")}
    if set(policy["portfolios"]) != expected_names:
        raise ValueError("selected_leverage_comparison_portfolios_mismatch")
    expected_rules = {strategy: {key: str(definition[key]) for key in ("target", "lower", "upper")}
                      for strategy, definition in definitions.items()}
    for rule in expected_rules.values():
        rule["delay_hours"] = 1
    if economic.get("allocation_rules") != expected_rules:
        raise ValueError("economic_policy_allocation_rules_mismatch")
    for name, settings in policy["portfolios"].items():
        strategy, scenario = name.rsplit("_", 1)
        definition = definitions[strategy]
        if settings.get("strategy") != strategy or settings.get("margin_mode") != accounting.MARKED_LEVERAGE:
            raise ValueError("selected_leverage_strategy_or_margin_mismatch")
        leverage = settings.get("selected_leverage")
        if type(leverage) is not int or leverage != definition["leverage"]:
            raise ValueError("selected_leverage_configuration_mismatch")
        for setting, expected in (("target_fraction", definition["target"]),
                                  ("lower_fraction", definition["lower"]),
                                  ("upper_fraction", definition["upper"])):
            if source.exact(settings[setting], setting) != expected:
                raise ValueError("selected_leverage_allocation_rule_mismatch")
        cash = (source.exact(settings["spot_cash"], "spot_cash"),
                source.exact(settings["derivative_cash"], "derivative_cash"))
        if cash != definition["cash"]:
            raise ValueError("selected_leverage_allocation_mismatch")
        expected_adverse = F(1, 2000) if scenario == "base" else F(1, 400)
        if source.exact(policy["scenarios"][name], "adverse_execution") != expected_adverse:
            raise ValueError("selected_leverage_comparison_cost_mismatch")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--study", type=Path, required=True)
    parser.add_argument("--request-close", help="Record a prospective close instruction with this rationale")
    parser.add_argument("--effective-at-ns", type=int)
    parser.add_argument("--implementation-amendment", type=Path)
    args = parser.parse_args()
    directory = args.study.resolve()
    for name in ("events", "captures", "reports"):
        (directory / name).mkdir(exist_ok=True)
    with (directory / "writer.lock").open("a") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        policy, reference = load_policy(directory / "policy.json")
        amendment_pin = source.pin(args.implementation_amendment) if args.implementation_amendment else None
        study = Study(directory, policy, reference, amendment_pin)
        if args.request_close:
            if args.effective_at_ns is None:
                parser.error("--effective-at-ns is required with --request-close")
            result = study.append("close_amendment", {"effective_at_ns": args.effective_at_ns,
                "reason": args.request_close})
        else:
            result, _ = observe(study)
        print(json.dumps(result, sort_keys=True))


if __name__ == "__main__":
    main()
