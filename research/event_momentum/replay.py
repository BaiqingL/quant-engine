"""Replay a declared, delayed-entry momentum policy on frozen native inputs.

This is an exploratory historical diagnostic, NOT a registered holdout or proof
of profitability. The existing prospective panel's clocks and observations are
unchanged. No network, provider reads, portfolio writes or orders occur here.
"""
from __future__ import annotations

import argparse
from collections import Counter
from copy import deepcopy
import hashlib
import json
import math
from pathlib import Path
import sys

from research.policy_panel.study import PolicyPanel
from research.whale_flow.collector import unpack_input
from research.whale_flow.storage import _strict_json
from research.whale_flow.study import WhaleStudy, round2

POLICY = {
    "version": "exploratory-delayed-cost-momentum-v1",
    "status": "historical diagnostic; not untouched validation",
    "initial_cash_usd": 10000.0,
    "notional_usd": 100.0,
    "maximum_positions_and_orders": 3,
    "signal": "first observed known-false to known-true past_300s_above_cost crossing",
    "entry_delay_seconds": 1.0,
    "entry_expiry_seconds": 5.0,
    "holding_seconds": 900.0,
    "exit_delay_seconds": 1.0,
    "security_exit_slippage_bps": 65.0,
    "ordering": "exits, pending orders, then crossings; ties token then pool",
    "unknown": "disarm future crossings; first new executable/security-approved post-delay quote cancels if signal false or unknown",
    "exposure": "one position or order per token, including alternative pools",
    "exit": "full exit after900s or fresh affirmative security failure; unavailable exit stays open",
    "source": "nonregressing source time and slot, at least one newer than intent, received after delay",
    "costs": "recorded native fixed100 entry and shared liquidation arithmetic; security exits use65bps(32+15+18), the full modeled SOL stress increment because contemporaneous SOL input is absent; no yield",
    "limitations": [
        "1s delay and5s expiry are declared assumptions, not calibrated execution latency",
        "reserve impact is an approximation; hypothetical fills do not change subsequent reserves",
        "current liquidation model has a zero proceeds floor; dust cases are unresolved, not filled",
        "security exits see only explicit fresh failures echoed in captured rows; delisted-token security coverage is incomplete",
        "65bps is a declared model stress for security exits, not a bound on actual market slippage",
        "releases halt the portfolio with open exposure retained, never silently reset capital",
        "no claim of independent observations, significance or a profitable strategy",
    ],
}


def identity(quote):
    return quote["updated_at_epoch"], quote["slot"]


def newer(quote, reference):
    stamp, slot = identity(quote)
    old_stamp, old_slot = reference
    return stamp >= old_stamp and slot >= old_slot and (stamp > old_stamp or slot > old_slot)


def ordered(markets):
    return sorted(markets, key=lambda market: (market[1], market[0]))


def liquidation(position, quote):
    slippage = POLICY["security_exit_slippage_bps"] if position.get("exit_reason") == "security_failed" else 18.0
    return WhaleStudy._liquidation(position, quote, slippage_bps=slippage)


class ExecutionReplay:
    """Finite cash/exposure model fed only validated observations and features."""

    def __init__(self):
        self.cash = POLICY["initial_cash_usd"]
        self.armed = {}
        self.orders = {}
        self.positions = {}
        self.events = []
        self.counts = Counter()
        self.last_quotes = {}
        self.revision = None
        self.halted = False
        self.last_clock = None
        self.maximum_committed_cash = 0.0

    def event(self, kind, now, market, **fields):
        self.events.append(dict(kind=kind, received_at_epoch=now,
                                pool_address=market[0], token_address=market[1], **deepcopy(fields)))
        self.counts[kind] += 1

    def _reserved(self, excluding=None):
        return sum(order["reserved_usd"] for market, order in self.orders.items() if market != excluding)

    def _occupied(self, token):
        return any(market[1] == token for market in (*self.positions, *self.orders))

    def _clock(self, now):
        if not math.isfinite(now) or (self.last_clock is not None and now < self.last_clock):
            raise ValueError("regressed_replay_clock")
        self.last_clock = now

    def _expire_orders(self, now):
        for market in ordered(list(self.orders)):
            order = self.orders[market]
            if now > order["expires_at"]:
                self.event("order_expired", now, market, intent_at_epoch=order["intent_at"])
                del self.orders[market]

    def observe(self, now, revision, endpoints, entries, unsafe_tokens=()):
        self._clock(now)
        if self.revision is None:
            self.revision = revision
        elif revision != self.revision:
            if not self.halted:
                self.counts["release_halt"] += 1
                for market in ordered(self.orders):
                    self.event("order_cancelled_release", now, market)
                self.orders.clear()
                self.armed.clear()
            self.halted = True
        if self.halted:
            return
        for market, source in list(self.armed.items()):
            if now - source[0] > 3.5:
                del self.armed[market]
                self.counts["armed_state_expired_during_observation_gap"] += 1
        # A held position can outlive the panel's shorter retained history.
        # Retain our own causal watermark even after a long quote outage.
        endpoints, entries = dict(endpoints), dict(entries)
        for market, quote in list(endpoints.items()):
            previous = self.last_quotes.get(market)
            if previous is None:
                continue
            previous_quote = previous[1]
            stamp, slot = identity(quote)
            old_stamp, old_slot = identity(previous_quote)
            conflict = stamp == old_stamp and slot == old_slot and any(
                quote[field] != previous_quote[field]
                for field in ("price_usd", "liquidity_usd", "trade_fee_bps"))
            if stamp < old_stamp or slot < old_slot or conflict:
                del endpoints[market]
                entries.pop(market, None)
                self.counts["execution_watermark_rejections"] += 1
        previous_quotes = self.last_quotes.copy()
        self.last_quotes.update({market: (now, deepcopy(q)) for market, q in endpoints.items()})
        # Holding intervals include actual quote gaps. An expiry never fabricates
        # a fill or releases the position's occupied cash/capacity.
        for market in ordered(list(self.positions)):
            position = self.positions[market]
            if position["exit_intent_at"] is not None and market[1] in unsafe_tokens:
                # Escalate an already-pending reducing intent; a new hazard
                # changes its cost regime, not its original execution deadline.
                position["exit_reason"] = "security_failed"
            if position["exit_intent_at"] is None:
                if market[1] in unsafe_tokens:
                    position["exit_intent_at"] = now
                    position["exit_reason"] = "security_failed"
                elif now >= position["due_at"]:
                    position["exit_intent_at"] = position["due_at"]
                    position["exit_reason"] = "holding_period"
                if position["exit_intent_at"] is not None:
                    position["exit_reference"] = identity(previous_quotes.get(market, (None, position["entry_quote"]))[1])
            quote = endpoints.get(market)
            if (position["exit_intent_at"] is None or quote is None
                    or now < position["exit_intent_at"] + POLICY["exit_delay_seconds"]
                    or not newer(quote, position["exit_reference"])):
                continue
            result = liquidation(position, quote)
            if result is None or result["exit_proceeds_usd"] <= 0:
                self.counts["unresolved_exit_cost_or_arithmetic"] += 1
                continue
            self.cash = round2(self.cash + result["exit_proceeds_usd"])
            self.event("exit", now, market, entry_at_epoch=position["entry_at"],
                       due_at_epoch=position["due_at"], exit_reason=position["exit_reason"],
                       entry=position["entry"], entry_quote=position["entry_quote"],
                       exit_quote=quote, result=result)
            del self.positions[market]

        self._expire_orders(now)
        for market in ordered(list(self.orders)):
            order = self.orders[market]
            row = entries.get(market)
            if row is None:
                continue
            if (now < order["ready_at"]
                    or not newer(row["quote"], order["source"])):
                continue
            flag = row["features"]["past_300s_above_cost"]
            if flag is not True:
                self.event("order_cancelled_signal", now, market, intent_at_epoch=order["intent_at"],
                           signal_at_revalidation=flag)
                del self.orders[market]
                continue
            entry = row["entry"]
            debit = round2(entry["notional_usd"] + entry["fee_usd"])
            if self.cash - self._reserved(excluding=market) < debit:
                self.event("order_rejected_cash_at_fill", now, market)
                del self.orders[market]
                continue
            self.cash = round2(self.cash - debit)
            self.positions[market] = dict(entry=deepcopy(entry), entry_quote=deepcopy(row["quote"]),
                                         entry_at=now, due_at=now + POLICY["holding_seconds"],
                                         exit_intent_at=None, exit_reference=None, exit_reason=None)
            self.event("entry", now, market, intent_at_epoch=order["intent_at"],
                       entry=entry, entry_quote=row["quote"], features=row["features"],
                       source=order["source"], cash_usd=self.cash)
            del self.orders[market]
        # Missing/unknown inputs cannot reconstruct a false-to-true transition.
        for market in list(self.armed):
            if market not in entries:
                del self.armed[market]
        for market in ordered(entries):
            row = entries[market]
            flag = row["features"]["past_300s_above_cost"]
            prior = self.armed.pop(market, None)
            if flag is False:
                self.armed[market] = identity(row["quote"])
                continue
            if flag is not True:
                self.counts["unknown_feature_receipts"] += 1
                continue
            if prior is None or not newer(row["quote"], prior):
                self.counts["unarmed_qualifying_receipts"] += 1
                continue
            self.counts["observed_crossings"] += 1
            if self._occupied(market[1]):
                self.event("crossing_blocked_token_exposure", now, market)
                continue
            if len(self.positions) + len(self.orders) >= POLICY["maximum_positions_and_orders"]:
                self.event("crossing_blocked_capacity", now, market)
                continue
            reserve = round2(row["entry"]["notional_usd"] + row["entry"]["fee_usd"])
            if self.cash - self._reserved() < reserve:
                self.event("crossing_blocked_cash", now, market)
                continue
            self.orders[market] = dict(intent_at=now, ready_at=now + POLICY["entry_delay_seconds"],
                                       expires_at=now + POLICY["entry_expiry_seconds"],
                                       source=identity(row["quote"]), reserved_usd=reserve)
            self.event("order_intent", now, market, source=identity(row["quote"]),
                       reserved_usd=reserve, features=row["features"])
        committed = sum(p["entry"]["notional_usd"] + p["entry"]["fee_usd"] for p in self.positions.values()) + self._reserved()
        self.maximum_committed_cash = max(self.maximum_committed_cash, committed)
        if self.cash < 0 or len(self.positions) + len(self.orders) > POLICY["maximum_positions_and_orders"]:
            raise AssertionError("invalid_cash_or_capacity")

    def report(self, as_of):
        if self.last_clock is not None and as_of < self.last_clock:
            raise ValueError("capture_precedes_last_observation")
        # Order expiry is driven by the clock, not by availability of a quote.
        # Advancing the final capture clock cannot fabricate a liquidation.
        self._clock(as_of)
        self._expire_orders(as_of)
        terminal = self.cash
        open_positions = []
        for market in ordered(self.positions):
            position = self.positions[market]
            observed_at, quote = self.last_quotes.get(market, (None, None))
            fresh = quote is not None and 0 <= as_of - quote["updated_at_epoch"] <= 3.5 and not self.halted
            liquidated = liquidation(position, quote) if fresh else None
            if liquidated is not None and liquidated["exit_proceeds_usd"] <= 0:
                liquidated = None
            terminal = None if terminal is None or liquidated is None else terminal + liquidated["exit_proceeds_usd"]
            open_positions.append(dict(pool_address=market[0], token_address=market[1],
                                       **deepcopy(position), last_quote_received_at_epoch=observed_at,
                                       overdue_seconds=max(0.0, as_of - position["due_at"]),
                                       fresh_terminal_liquidation=liquidated))
        closed_net = round2(sum(e["result"]["net_pnl_usd"] for e in self.events if e["kind"] == "exit"))
        open_notional = sum(p["entry"]["notional_usd"] for p in self.positions.values())
        open_fees = sum(p["entry"]["fee_usd"] for p in self.positions.values())
        realized = round2(closed_net - open_fees)
        if round2(POLICY["initial_cash_usd"] + realized - open_notional) != self.cash:
            raise AssertionError("cash_reconciliation_failed")
        return dict(policy=POLICY, as_of_epoch=as_of, counts=dict(self.counts), events=self.events,
                    cash_usd=self.cash, reserved_order_cash_usd=round2(self._reserved()),
                    no_trade_cash_usd=POLICY["initial_cash_usd"], realized_pnl_usd=realized,
                    closed_trade_net_pnl_usd=closed_net,
                    terminal_net_liquidation_equity_usd=round2(terminal) if terminal is not None else None,
                    terminal_value_is_hypothetical_not_a_fill=True,
                    maximum_committed_cash_usd=round2(self.maximum_committed_cash),
                    open_positions=open_positions, open_orders=[dict(pool_address=k[0], token_address=k[1], **v) for k,v in self.orders.items()],
                    halted_on_release=self.halted)


class FeatureCapture(PolicyPanel):
    """Observe the existing panel's accepted inputs before its sampling clocks."""

    def __init__(self, cutoff):
        super().__init__(cutoff)
        self.endpoints = {}
        self.entries = {}

    def _remember(self, market, quote):
        super()._remember(market, quote)
        self.endpoints[market] = deepcopy(quote)

    def _features(self, row):
        features = super()._features(row)
        market = row["candidate"]["pool_address"], row["candidate"]["token_address"]
        self.entries[market] = dict(quote=deepcopy(row["quote"]), entry=deepcopy(row["entry"]), features=deepcopy(features))
        return features


def replay_file(path):
    path = Path(path)
    if path.stat().st_size > 256 * 1024**2:
        raise ValueError("capture_size_limit")
    raw = path.read_bytes()
    if not raw.endswith(b"\n"):
        raise ValueError("incomplete_capture")
    lines = raw.splitlines()
    if len(lines) > 100_000 or any(len(line) > 1024**2 for line in lines):
        raise ValueError("capture_record_limit")
    records = [_strict_json(line) for line in lines]
    metadata, completed = records[0], records[-1]
    if (metadata.get("kind") != "analysis_capture_metadata"
            or completed.get("kind") != "analysis_capture_complete"
            or completed.get("selected_records") != len(records) - 2):
        raise ValueError("capture_envelope_mismatch")
    panel = FeatureCapture(metadata["registration_cutoff_epoch"])
    model = ExecutionReplay()
    replayed_starts = {}
    frozen_starts = {}
    seen_inputs = set()
    for packed in records[1:-1]:
        if packed["kind"] == "policy_panel_start":
            if packed["sample_id"] in frozen_starts:
                raise ValueError("duplicate_frozen_start")
            frozen_starts[packed["sample_id"]] = packed
        if packed["kind"] == "input_error" and packed.get("component") == "policy_panel":
            now = packed["received_at_epoch"]
            if model.revision is not None:
                model.observe(now, model.revision, {}, {})
            else:
                model._clock(now)
            model.counts["native_input_errors"] += 1
        if packed["kind"] != "input_policy_panel":
            continue
        record = unpack_input(packed)
        if record["id"] in seen_inputs:
            raise ValueError("duplicate_native_input")
        seen_inputs.add(record["id"])
        now = record["received_at_epoch"]
        revision = record["release_revision"] + "|observer:" + record["observer_revision"] + "|policy:" + record["helper_sha256"]
        panel.endpoints, panel.entries = {}, {}
        output = panel.observe(record["response"], now, revision)
        for event in output:
            if event["kind"] == "policy_panel_start":
                replayed_starts[event["sample_id"]] = event
        unsafe = set()
        for row in record["response"]["rows"]:
            security = row.get("security_check") or {}
            candidate = row.get("candidate") or {}
            checked = security.get("checked_at_epoch")
            if (security.get("chain") == "solana" and security.get("token_address") == candidate.get("token_address")
                    and security.get("is_safe") is False and type(checked) in (int,float)
                    and math.isfinite(checked) and 0 <= now - checked < 60):
                unsafe.add(candidate["token_address"])
        model.observe(now, revision, panel.endpoints, panel.entries, unsafe)
    if replayed_starts.keys() != frozen_starts.keys():
        raise ValueError("frozen_panel_start_coverage_mismatch")
    for key, actual in replayed_starts.items():
        for field in ("features", "entry", "entry_quote", "entry_at_epoch", "due_at_epoch", "release_revision"):
            if actual[field] != frozen_starts[key][field]:
                raise ValueError("frozen_panel_start_replay_mismatch")
    result = model.report(metadata["captured_at_epoch"])
    research_root = Path(__file__).resolve().parents[1]
    implementation = {relative: hashlib.sha256((research_root / relative).read_bytes()).hexdigest()
                      for relative in ("event_momentum/replay.py", "policy_panel/study.py",
                                       "whale_flow/study.py", "whale_flow/collector.py", "whale_flow/storage.py")}
    result.update(source_path=str(path.resolve()), source_sha256=hashlib.sha256(raw).hexdigest(),
                  capture_metadata=metadata, native_inputs=len(seen_inputs), verified_frozen_panel_starts=len(frozen_starts))
    result.update(implementation_sha256=implementation, python_version=sys.version,
                  policy_sha256=hashlib.sha256(json.dumps(POLICY, sort_keys=True, separators=(",", ":")).encode()).hexdigest())
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("capture", type=Path)
    args = parser.parse_args()
    print(json.dumps(replay_file(args.capture), indent=2, allow_nan=False))


if __name__ == "__main__":
    main()
