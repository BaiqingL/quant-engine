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

from research.hyperliquid_carry import capture, ledger as accounting, source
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

    def __init__(self, directory, policy, policy_pin):
        self.directory, self.policy, self.policy_pin = directory, policy, policy_pin
        self.instrument = instrument(policy.get("market", "BTC"))
        self.models = {
            name: {"ledger": accounting.Ledger(F(policy["spot_cash"]), F(policy["derivative_cash"]),
                                               market=self.instrument.market),
                   "phase": "unentered", "intent": None}
            for name in policy["scenarios"]
        }
        self.candles = {}
        self.mark_observations = []
        self.events = []
        self.close_amendment = None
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
            self.apply(event)
            self.events.append(source.pin(path))

    def apply(self, event):
        kind, payload = event["kind"], event["payload"]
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
                    verify_fill_reference(item, trade, model, self.policy, name)
                    updated = accounting.apply_trade(updated, trade)
                replacements[name] = {**model, "ledger": updated, "phase": item["phase"]}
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
        event = {"schema": "hyperliquid-carry-event-v1", "policy_sha256": self.policy_pin["sha256"],
                 "previous": self.events[-1] if self.events else None, "created": clock(),
                 "kind": kind, "payload": encode(payload)}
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
        return reference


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


def verify_fill_reference(item, trade, model, policy, scenario):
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
    if trade.leg == "perpetual" and trade.side == "sell":
        body, receipt, _ = verified_response(item["context_reference"], "metaAndAssetCtxs")
        context = source.parse_perpetual_metadata(body, receipt, market)
        fresh({"parsed": context}, item["fill_clock"], policy)
        qualify_perpetual(context, market)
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


def qualify_perpetual(perpetual, market="BTC"):
    profile = instrument(market)
    if perpetual["instrument"]["name"] != market:
        raise ValueError("perpetual_identity_mismatch")
    if perpetual["instrument"]["szDecimals"] != profile.perpetual_size_decimals:
        raise ValueError("changed_lot_precision")
    if perpetual["instrument"].get("isDelisted", False):
        raise ValueError("perpetual_delisted")
    tiers = perpetual["margin_table"]["marginTiers"]
    if (F(tiers[0]["lowerBound"]) != 0
            or tiers[0]["maxLeverage"] != 1 / (2 * profile.maintenance_fraction)
            or len(tiers) < 2 or F(tiers[1]["lowerBound"]) != profile.first_tier_limit):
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
                at_ns, F(study.policy["scenarios"][name]), evidence_at_ns=evidence_at_ns)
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

    run_id = str(clock()["wall_ns"]) + "-" + uuid.uuid4().hex[:8]
    errors, executions = [], []

    def decision(suffix):
        output = study.directory / "captures" / (run_id + suffix)
        manifest = decision_capture(output, history_start_ms=history_start(study, clock()["wall_ns"]),
            max_funding_pages=study.policy["max_funding_pages"], clock=clock, market=study.instrument.market)
        path = output / "manifest.json"
        ingest_history(study, manifest, path, clock)
        return manifest, path

    manifest, path = decision("-decision")
    before = sum(len(model["ledger"].trades) for model in study.models.values())
    needs_plan = any(model["phase"] == "unentered" and model["intent"] is None for model in study.models.values())
    if manifest["decision_references_qualified"] and needs_plan and not closing(study, clock()["wall_ns"]):
        try:
            plan(study, manifest, path, clock)
        except (KeyError, TypeError, ValueError) as error:
            errors.append(type(error).__name__ + ":" + str(error))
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
                exit_mode = closing(study, clock()["wall_ns"])
                eligible = any(model["phase"] != "closed" if exit_mode else
                    model["phase"] == "hedging" or model["phase"] == "unentered" and model["intent"] is not None
                    for model in study.models.values())
                if not eligible:
                    break
                output = study.directory / "captures" / f"{run_id}-execution-{attempt}"
                executions.append(execute(study, execution_decision, output, clock=clock, execution_capture=execution_capture))
        except (KeyError, TypeError, ValueError) as error:
            errors.append(type(error).__name__ + ":" + str(error))
    after = sum(len(model["ledger"].trades) for model in study.models.values())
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
    reference = publish(study.directory / "reports" / (run_id + ".json"), report)
    return reference, report


def load_policy(path):
    reference = source.pin(path)
    policy = source.read_pin(reference)
    if policy["schema"] != "hyperliquid-carry-forward-policy-v1":
        raise ValueError("unsupported_policy")
    profile = instrument(policy.get("market", "BTC"))
    economic = source.read_pin(policy["economic_policy"])
    declared_market = economic.get("market", economic.get("instruments", {}).get("perpetual_coin"))
    if declared_market is not None and declared_market != profile.market:
        raise ValueError("economic_policy_market_mismatch")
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


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--study", type=Path, required=True)
    parser.add_argument("--request-close", help="Record a prospective close instruction with this rationale")
    parser.add_argument("--effective-at-ns", type=int)
    args = parser.parse_args()
    directory = args.study.resolve()
    for name in ("events", "captures", "reports"):
        (directory / name).mkdir(exist_ok=True)
    with (directory / "writer.lock").open("a") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        policy, reference = load_policy(directory / "policy.json")
        study = Study(directory, policy, reference)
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
