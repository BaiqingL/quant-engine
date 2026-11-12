"""Causal allocation targets and restartable matched HYPE paper rebalancing.

Signals use the preceding completed hour and the financial state just before
its ending boundary. An absolute target becomes eligible one boundary later.
Every cash transfer and fill is published before requesting the next leg.
"""
from __future__ import annotations

from fractions import Fraction as F

from research.hyperliquid_carry import capture, ledger as accounting, source


ZERO = F(0)
SELECTED_LEVERAGE_POLICY = "hyperliquid-carry-forward-policy-v3"


def enabled(policy):
    return "portfolios" in policy


def target_intent(balance, target, path, boundary, offset, insolvent):
    direction = "reduce" if target < balance.short_quantity else "increase"
    return {"target_short": target, "due_at_ns": boundary + accounting.HOUR_NS + offset,
            "signal_boundary_ns": boundary, "decision": source.pin(path), "direction": direction,
            "initial_short": balance.short_quantity,
            "initial_surplus": balance.spot_quantity - balance.short_quantity,
            "stage": "cover" if direction == "reduce" else "buy", "insolvent": insolvent}


def signal_decisions(study, manifest, path, observed_at_ns):
    """Reproducible decisions, including holds and unavailable-source outcomes."""
    boundary = observed_at_ns // accounting.HOUR_NS * accounting.HOUR_NS
    offset = study.policy.get("observation_offset_ns", 0)
    if observed_at_ns < boundary + offset:
        return {}
    evidence = manifest["completed"]["wall_ns"]
    if evidence > observed_at_ns:
        raise ValueError("signal_evidence_in_future")
    decisions = {}
    configured = study.policy.get("schema") == SELECTED_LEVERAGE_POLICY
    for name, model in study.models.items():
        settings = study.policy["portfolios"][name]
        band_strategy = settings["strategy"] == "band50" or configured and settings["strategy"] == "band_two_thirds"
        if not band_strategy or model["last_signal_boundary"] >= boundary:
            continue
        decision = {"boundary_ns": boundary, "status": "hold", "target": None}
        operations = model["ledger"].trades + model["ledger"].transfers
        if (model["phase"] != "open" or model["rebalance"] is not None
                or any(item.timestamp_ns >= boundary for item in operations)):
            decision["status"] = "pending_or_activity_in_slot"
            decisions[name] = decision
            continue
        if model["insolvent"]:
            decision["status"] = "insolvent_episode"
            if configured:
                balance = accounting.balances(model["ledger"], boundary - 1)
                if balance.short_quantity:
                    decision.update(status="target", insolvent=True, state_at_ns=boundary - 1,
                        target=target_intent(balance, ZERO, path, boundary, offset, True))
            decisions[name] = decision
            continue
        try:
            closes = []
            expected_hour = boundary // source.MILLISECOND_NS - source.HOUR_MS
            for kind in ("spot_candles", "perpetual_candles"):
                parsed = manifest["records"][kind]["parsed"]
                rows = [row for row in parsed["completed_rows"] if row["t"] == expected_hour]
                if len(rows) != 1:
                    raise ValueError("previous_completed_close_unavailable")
                closes.append(source.exact(rows[0]["c"], "signal_close"))
            balance = accounting.balances(model["ledger"], boundary - 1)
            funding = accounting.funding_summary(model["ledger"], boundary - 1, evidence)
            if funding["cash_lower"] is None:
                raise accounting.UnresolvedFunding("signal_funding_lower_unavailable")
            spot_close, perpetual_close = closes
            nav = (balance.spot_cash + balance.spot_quantity * spot_close
                   + balance.derivative_cash_without_funding + balance.short_entry_notional
                   - balance.short_quantity * perpetual_close + funding["cash_lower"])
            decision.update(nav_lower=nav, spot_close=spot_close, perpetual_close=perpetual_close,
                            short_quantity=balance.short_quantity,
                            funding_lower=funding["cash_lower"], state_at_ns=boundary - 1,
                            evidence_at_ns=evidence)
            decision["insolvent"] = nav <= 0
            ratio = balance.short_quantity * perpetual_close / nav if nav > 0 else None
            decision["allocation"] = ratio
            target_fraction, lower, upper = F(1, 2), F(1, 3), F(2, 3)
            if configured:
                target_fraction, lower, upper = (F(settings[key]) for key in
                    ("target_fraction", "lower_fraction", "upper_fraction"))
            if nav <= 0 or ratio < lower or ratio > upper:
                lot = study.instrument.perpetual_lot
                target = max(ZERO, nav * target_fraction / perpetual_close) // lot * lot
                if target != balance.short_quantity:
                    decision["status"] = "target"
                    decision["target"] = target_intent(balance, target, path, boundary, offset, nav <= 0)
        except (KeyError, TypeError, ValueError, ZeroDivisionError) as error:
            decision.update(status="source_unavailable", error=str(error))
        decisions[name] = decision
    return decisions


def schedule(study, manifest, path, clock):
    now = clock()["wall_ns"]
    decisions = signal_decisions(study, manifest, path, now)
    if decisions:
        study.append("band_decisions", {"decision": source.pin(path),
            "observed_at_ns": now, "decisions": decisions}, clock)


def progress(study, name, state, reason, clock):
    return study.append("band_progress", {name: {"rebalance": state, "reason": reason}}, clock)


def sale_debt(ledger, state):
    balance = accounting.balances(ledger)
    return max(ZERO, balance.spot_quantity - balance.short_quantity - F(state["initial_surplus"]))


def validate_fill(model, trade):
    state = model.get("rebalance")
    if state is None:
        raise ValueError("rebalance_fill_without_target")
    if trade.timestamp_ns < state["due_at_ns"]:
        raise ValueError("rebalance_fill_precedes_target_eligibility")
    balance = accounting.balances(model["ledger"])
    target = F(state["target_short"])
    if state["direction"] == "reduce":
        if trade.leg == "perpetual" and trade.side == "buy":
            allowed = max(ZERO, balance.short_quantity - target)
        elif trade.leg == "spot" and trade.side == "sell":
            allowed = sale_debt(model["ledger"], state)
        else:
            raise ValueError("wrong_reduction_fill_direction")
    elif trade.leg == "perpetual" and trade.side == "sell":
        allowed = max(ZERO, target - balance.short_quantity)
    elif trade.leg == "spot" and trade.side == "buy":
        # Buying the smallest gross lot count can leave one extra fee-net lot.
        needed = max(ZERO, target - balance.spot_quantity) / (1 - trade.fee_rate)
        lot = accounting.instrument(trade.market).spot_lot
        allowed = ceil_lots(needed, lot)
    else:
        raise ValueError("wrong_increase_fill_direction")
    if trade.quantity > allowed:
        raise ValueError("rebalance_fill_exceeds_absolute_target")


def ceil_lots(quantity, lot):
    count = quantity / lot
    return ((count.numerator + count.denominator - 1) // count.denominator) * lot


def plan_increase(ledger, target, spot_book, perpetual_book, mark, at_ns, adverse):
    """Greatest jointly funded extra hedge, including the withdrawal constraint."""
    accounting.exact_nonnegative(target, "Absolute short target")
    accounting.exact_positive(mark, "Contemporaneous mark")
    accounting.rate(adverse, "Adverse execution")
    accounting._validate_new_trade_time(ledger, at_ns)
    if ledger.margin_mode not in (accounting.MARKED_MARGIN, accounting.MARKED_LEVERAGE):
        raise ValueError("increase_requires_marked_margin")
    balance = accounting.balances(ledger)
    funding = accounting.funding_summary(ledger, at_ns)
    if funding["cash_lower"] is None:
        raise accounting.UnresolvedFunding("increase_funding_lower_unavailable")
    profile = accounting.instrument(ledger.market)
    desired = max(ZERO, target - balance.short_quantity)
    spot_depth = sum((q for _, q in spot_book.asks), ZERO) // profile.spot_lot * profile.spot_lot
    perpetual_depth = sum((q for _, q in perpetual_book.bids), ZERO)
    upper_quantity = min(desired, perpetual_depth,
        max(ZERO, balance.spot_quantity + spot_depth * (1 - accounting.SPOT_FEE) - balance.short_quantity))
    upper = int(upper_quantity // profile.perpetual_lot)
    equity = (balance.derivative_cash_without_funding + funding["cash_lower"]
              + balance.short_entry_notional - balance.short_quantity * mark)
    for count in range(upper, 0, -1):
        hedge = count * profile.perpetual_lot
        gross = ceil_lots(max(ZERO, balance.short_quantity + hedge - balance.spot_quantity)
                          / (1 - accounting.SPOT_FEE), profile.spot_lot)
        spot = accounting.quote_trade(spot_book, "spot", "buy", gross, at_ns,
            "plan-spot", adverse, market=ledger.market) if gross else None
        short = accounting.quote_trade(perpetual_book, "perpetual", "sell", hedge, at_ns,
            "plan-short", adverse, mark=mark, market=ledger.market)
        transfer = max(ZERO, (spot.notional if spot else ZERO) - balance.spot_cash)
        after = equity - transfer - short.fee_amount + hedge * (short.price - mark)
        if (transfer <= max(ZERO, equity - balance.short_quantity * mark * ledger.transfer_margin_fraction)
                and after >= (balance.short_quantity + hedge) * mark * ledger.initial_margin_fraction):
            return {"gross_spot": gross, "additional_short": hedge, "transfer": transfer,
                    "short_price": short.price,
                    "capacity_limited": count < upper, "depth_limited": upper_quantity < desired}
    return {"gross_spot": ZERO, "additional_short": ZERO, "transfer": ZERO,
            "short_price": None,
            "capacity_limited": upper > 0, "depth_limited": upper_quantity < desired}


def eligible_direction(study, now_ns):
    for model in study.models.values():
        state = model.get("rebalance")
        if state and now_ns >= state["due_at_ns"] and model["phase"] == "open":
            return state["direction"]
    return None


def execute(study, decision_manifest, decision_path, output, direction, *, clock,
            execution_capture=capture.capture_execution):
    from research.hyperliquid_carry import observe as observer

    errors = []
    subminimum_covers = set()
    profile = study.instrument
    minimum = F(study.policy["minimum_order_notional"])
    names = [name for name, model in study.models.items()
             if model.get("rebalance") and model["rebalance"]["direction"] == direction
             and clock()["wall_ns"] >= model["rebalance"]["due_at_ns"] and model["phase"] == "open"]

    def append_fill(name, trade, record, context, now, state=None):
        item = {"trade": trade, "phase": "open", "reference": record["receipt"],
                "fill_clock": now, "band_action": True}
        if context:
            item["context_reference"] = context["receipt"]
        if state is not None:
            item["rebalance"] = state
        return study.append("fills", {name: item}, clock)

    def transfer(name, amount, direction, context):
        if amount <= 0:
            return
        now = clock()
        if direction == "derivative_to_spot" and observer.closing(study, now["wall_ns"]):
            raise ValueError("exit_instruction_became_effective")
        mark = None
        reference = None
        if direction == "derivative_to_spot":
            observer.fresh(context, now, study.policy)
            observer.qualify_perpetual(context["parsed"], profile.market)
            mark, reference = context["parsed"]["mark"], context["receipt"]
        else:
            try:
                mark = observer.fresh(context, now, study.policy)["mark"]
                reference = context["receipt"]
            except (KeyError, TypeError, ValueError):
                pass
        operation_id = output.name + "-" + name + "-" + direction + "-" + str(len(study.models[name]["ledger"].transfers))
        operation = accounting.Transfer(operation_id,
            direction, now["wall_ns"], amount, mark, profile.market)
        study.append("transfers", {name: {"transfer": operation,
            "context_reference": reference, "transfer_clock": now}}, clock)

    def first_leg(record, manifest):
        observer.retain_execution_marks(study, manifest, clock)
        context = manifest["records"]["context_before"]
        for name in names:
            model = study.models[name]
            state = model["rebalance"]
            if state is None:
                continue
            try:
                now = clock()
                if observer.closing(study, now["wall_ns"]):
                    raise ValueError("exit_instruction_became_effective")
                balance = accounting.balances(model["ledger"])
                target = F(state["target_short"])
                adverse = F(study.policy["scenarios"][name])
                if direction == "reduce":
                    debt = sale_debt(model["ledger"], state)
                    if debt < profile.spot_lot and balance.short_quantity < F(state["initial_short"]):
                        transfer(name, balance.spot_cash, "spot_to_derivative", context)
                        model = study.models[name]
                        balance = accounting.balances(model["ledger"])
                        now = clock()
                    remaining = max(ZERO, balance.short_quantity - target)
                    if not remaining:
                        if debt < profile.spot_lot and not balance.spot_cash:
                            progress(study, name, None, "matched_reduction_complete", clock)
                        continue
                    observer.fresh(record, now, study.policy)
                    reference = observer.book(record)
                    quantity = min(remaining, sum((q for _, q in reference.asks), ZERO)) // profile.perpetual_lot * profile.perpetual_lot
                    if quantity:
                        mark = None
                        try:
                            mark = observer.fresh(context, now, study.policy)["mark"]
                        except (KeyError, TypeError, ValueError):
                            pass
                        trade = accounting.quote_trade(reference, "perpetual", "buy", quantity,
                            now["wall_ns"], output.name + "-" + name + "-cover", adverse,
                            mark=mark, market=profile.market)
                        if remaining * trade.price < minimum:
                            errors.append(name + ":subminimum_reduce_only_exception_unverified")
                            if debt < profile.spot_lot:
                                transfer(name, balance.spot_cash, "spot_to_derivative", context)
                                progress(study, name, None, "subminimum_reduction_residual", clock)
                            else:
                                subminimum_covers.add(name)
                            continue
                        append_fill(name, trade, record, context, now)
                    continue
                if state["stage"] == "hedge":
                    continue
                observer.fresh(record, now, study.policy)
                observer.fresh(context, now, study.policy)
                observer.qualify_perpetual(context["parsed"], profile.market)
                perpetual_record = decision_manifest["records"]["perpetual_book"]
                observer.fresh(perpetual_record, now, study.policy)
                reference = observer.book(record)
                planned = plan_increase(model["ledger"], target, reference,
                    observer.book(perpetual_record), context["parsed"]["mark"], now["wall_ns"], adverse)
                if not planned["additional_short"]:
                    if planned["capacity_limited"] or target <= balance.short_quantity:
                        progress(study, name, None, "funded_capacity_or_target_reached", clock)
                    continue
                partial_depth = planned["depth_limited"] and not planned["capacity_limited"]
                if planned["additional_short"] * planned["short_price"] < minimum and not partial_depth:
                    progress(study, name, None, "funded_increment_below_minimum", clock)
                    continue
                if (target - balance.short_quantity) * planned["short_price"] < minimum:
                    progress(study, name, None, "target_increment_below_minimum", clock)
                    continue
                new_state = {**state, "stage": "hedge", "capacity_limited": planned["capacity_limited"],
                             "attempt_target": balance.short_quantity + planned["additional_short"]}
                if planned["gross_spot"]:
                    candidate = accounting.quote_trade(reference, "spot", "buy", planned["gross_spot"],
                        now["wall_ns"], output.name + "-" + name + "-spot", adverse, market=profile.market)
                    if candidate.notional < minimum and not partial_depth:
                        progress(study, name, None, "spot_increment_below_minimum", clock)
                        continue
                    full_gross = ceil_lots(max(ZERO, target - balance.spot_quantity)
                        / (1 - accounting.SPOT_FEE), profile.spot_lot)
                    if full_gross * candidate.price < minimum:
                        progress(study, name, None, "full_spot_intent_below_minimum", clock)
                        continue
                    transfer(name, planned["transfer"], "derivative_to_spot", context)
                    now = clock()
                    if observer.closing(study, now["wall_ns"]):
                        raise ValueError("exit_instruction_became_effective")
                    observer.fresh(record, now, study.policy)
                    candidate = accounting.quote_trade(reference, "spot", "buy", planned["gross_spot"],
                        now["wall_ns"], output.name + "-" + name + "-spot", adverse, market=profile.market)
                    append_fill(name, candidate, record, context, now, new_state)
                else:
                    progress(study, name, new_state, "retained_spot_can_fund_hedge", clock)
            except (KeyError, TypeError, ValueError) as error:
                errors.append(name + ":" + str(error))
        return study.events[-1] if study.events else None

    manifest = execution_capture(output, decision_path, leg_order="perpetual_first" if direction == "reduce" else "spot_first",
        on_first_leg=first_leg, clock=clock, market=profile.market)
    observer.qualify_capture_market(manifest, profile.market)
    observer.retain_execution_marks(study, manifest, clock)
    record = manifest["records"].get("second_book")
    if not manifest["first_leg_callback_completed"] or record is None:
        return {"capture": source.pin(output / "manifest.json"), "errors": errors + [manifest.get("failure") or "first_leg_unavailable"]}
    context = manifest["records"].get("context_between")
    for name in names:
        model = study.models[name]
        state = model["rebalance"]
        if state is None:
            continue
        try:
            now = clock()
            if observer.closing(study, now["wall_ns"]):
                raise ValueError("exit_instruction_became_effective")
            observer.fresh(record, now, study.policy)
            reference = observer.book(record)
            balance = accounting.balances(model["ledger"])
            target = F(state["target_short"])
            adverse = F(study.policy["scenarios"][name])
            if direction == "reduce":
                debt = sale_debt(model["ledger"], state) // profile.spot_lot * profile.spot_lot
                quantity = min(debt, sum((q for _, q in reference.bids), ZERO)) // profile.spot_lot * profile.spot_lot
                if quantity:
                    trade = accounting.quote_trade(reference, "spot", "sell", quantity, now["wall_ns"],
                        output.name + "-" + name + "-spot-exit", adverse, market=profile.market)
                    if debt * trade.price < minimum:
                        errors.append(name + ":spot_reduction_below_minimum")
                        if balance.short_quantity <= target or name in subminimum_covers:
                            transfer(name, balance.spot_cash, "spot_to_derivative", context)
                            progress(study, name, None, "subminimum_reduction_residual", clock)
                        continue
                    append_fill(name, trade, record, context, now)
                # Study.apply replaces model dictionaries after each event.
                balance = accounting.balances(study.models[name]["ledger"])
                transfer(name, balance.spot_cash, "spot_to_derivative", context)
                updated = study.models[name]
                if sale_debt(updated["ledger"], state) < profile.spot_lot:
                    if accounting.balances(updated["ledger"]).short_quantity <= target:
                        progress(study, name, None, "matched_reduction_complete", clock)
                    elif name in subminimum_covers:
                        progress(study, name, None, "subminimum_reduction_residual", clock)
            elif state["stage"] == "hedge":
                observer.fresh(context, now, study.policy)
                observer.qualify_perpetual(context["parsed"], profile.market)
                remaining = max(ZERO, F(state["attempt_target"]) - balance.short_quantity)
                if not remaining:
                    if balance.short_quantity >= target or state["capacity_limited"]:
                        progress(study, name, None, "completed_hedge_attempt", clock)
                    else:
                        progress(study, name, {**state, "stage": "buy"}, "resume_completed_depth_partial", clock)
                    continue
                depth = sum((q for _, q in reference.bids), ZERO) // profile.perpetual_lot * profile.perpetual_lot
                if depth == 0:
                    errors.append(name + ":hedge_depth_below_lot")
                    continue
                trade = accounting.hedge_trade(model["ledger"], reference, context["parsed"]["mark"],
                    now["wall_ns"], output.name + "-" + name + "-hedge", adverse, max_quantity=remaining)
                if trade and remaining * trade.price < minimum:
                    progress(study, name, None, "remaining_hedge_below_order_minimum", clock)
                    continue
                if trade and trade.notional < minimum and trade.quantity < min(remaining, depth):
                    trade = None
                if trade:
                    append_fill(name, trade, record, context, now)
                updated = accounting.balances(study.models[name]["ledger"])
                if updated.short_quantity >= target:
                    progress(study, name, None, "absolute_target_reached", clock)
                elif trade is None or trade.quantity < min(remaining, depth):
                    progress(study, name, None, "hedge_funded_capacity_reached", clock)
                elif updated.short_quantity >= F(state["attempt_target"]):
                    if state["capacity_limited"]:
                        progress(study, name, None, "joint_funded_capacity_reached", clock)
                    else:
                        progress(study, name, {**state, "stage": "buy"}, "depth_partial_requires_more_spot", clock)
        except (KeyError, TypeError, ValueError) as error:
            errors.append(name + ":" + str(error))
    return {"capture": source.pin(output / "manifest.json"), "errors": errors}
