from copy import deepcopy
from fractions import Fraction as F
import json
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from research.hyperliquid_carry import capture as c, ledger as l, observe as o, source as s
from research.hyperliquid_carry.tests.test_source import book, candle, funding, perpetual_metadata, spot_metadata


class Clock:
    def __init__(self):
        self.wall_ns = 800 * l.HOUR_NS + 5_000_000_000
        self.monotonic_ns = 10_000_000_000

    def __call__(self):
        self.advance(1_000_000)
        return {"wall_ns": self.wall_ns, "monotonic_ns": self.monotonic_ns}

    def advance(self, duration):
        self.wall_ns += duration
        self.monotonic_ns += duration


class Fetcher:
    """Exercise real capture persistence and parsers using deterministic bodies."""

    def __init__(self, clock, overrides=None):
        self.clock, self.overrides = clock, overrides or {}
        self.calls = []

    def __call__(self, directory, name, payload):
        self.calls.append(name)
        before = self.clock()
        now_ms = before["wall_ns"] // s.MILLISECOND_NS
        hour = now_ms // s.HOUR_MS * s.HOUR_MS
        request = c.write_record(directory, name + ".request.json", {"url": c.ENDPOINT, "body": payload})
        if name in self.overrides:
            body = self.overrides[name]
            if isinstance(body, BaseException):
                raise body
            body = body(payload, now_ms) if callable(body) else deepcopy(body)
        elif payload["type"] == "spotMetaAndAssetCtxs":
            body = spot_metadata()
        elif payload["type"] == "metaAndAssetCtxs":
            body = perpetual_metadata()
        elif payload["type"] == "fundingHistory":
            body = [funding(hour - s.HOUR_MS), funding(hour)]
        elif payload["type"] == "candleSnapshot":
            body = [candle(hour - s.HOUR_MS), candle(hour)]
        else:
            body = book(payload["coin"], now_ms)
        body_pin = c.write_record(directory, name + ".body", body)
        receipt = {"before": before, "after": self.clock(), "request": request,
                   "body": body_pin, "status": 200, "complete": True, "error": None}
        return c.write_record(directory, name + ".receipt.json", receipt)


class ObserveTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        for name in ("events", "captures", "reports"):
            (self.root / name).mkdir()
        self.clock = Clock()
        self.policy = {
            "spot_cash": "5000", "derivative_cash": "5000", "scenarios": {"base": "0.0005"},
            "effective_at_ns": self.clock.wall_ns, "max_reference_age_ns": 5_000_000_000,
            "minimum_order_notional": "10", "oracle_delta": "0", "mark_eta": "0.001",
            "payment_error_usdc": "0", "max_execution_attempts": 2, "max_funding_pages": 2,
            "qualifications": ["Synthetic public response fixtures"],
        }
        path = self.root / "policy.json"
        path.write_text(json.dumps(self.policy))
        self.policy_pin = s.pin(path)
        self.study = o.Study(self.root, self.policy, self.policy_pin)

    def tearDown(self):
        for path in self.root.rglob("*"):
            if path.is_dir():
                path.chmod(0o700)
        self.temporary.cleanup()

    def reload(self):
        return o.Study(self.root, self.policy, self.policy_pin)

    def capture_decision(self, output, **kwargs):
        return c.capture_decision(output, fetcher=Fetcher(self.clock), **kwargs)

    def capture_execution(self, output, decision, **kwargs):
        return c.capture_execution(output, decision, fetcher=Fetcher(self.clock), **kwargs)

    def decision(self, name="decision", overrides=None):
        directory = self.root / "captures" / name
        manifest = c.capture_decision(directory, fetcher=Fetcher(self.clock, overrides), clock=self.clock)
        path = directory / "manifest.json"
        o.ingest_history(self.study, manifest, path, self.clock)
        return manifest, path

    def prepared(self):
        manifest, path = self.decision()
        o.plan(self.study, manifest, path, self.clock)
        self.assertIsNotNone(self.study.models["base"]["intent"])
        return manifest, path

    def execution(self, path, name="execution", overrides=None):
        fetcher = Fetcher(self.clock, overrides)

        def run(output, decision, **kwargs):
            return c.capture_execution(output, decision, fetcher=fetcher, **kwargs)

        result = o.execute(self.study, path, self.root / "captures" / name,
                           clock=self.clock, execution_capture=run)
        return result, fetcher

    def entered(self):
        manifest, path = self.prepared()
        result, _ = self.execution(path)
        self.assertEqual(result["errors"], [])
        self.assertEqual(self.study.models["base"]["phase"], "open")
        self.assertEqual(len(self.study.models["base"]["ledger"].trades), 2)
        return manifest, path

    def test_real_capture_plan_execution_and_restart_replay(self):
        self.entered()
        replay = self.reload()
        self.assertEqual(replay.models, self.study.models)
        self.assertEqual(replay.events, self.study.events)
        self.assertEqual(replay.candles, self.study.candles)

    def test_spot_commit_survives_second_leg_source_failure_and_retry(self):
        _, path = self.prepared()
        result, _ = self.execution(path, overrides={"second_book": c.EmergencyDeadline("hedge deadline")})
        self.assertTrue(result["errors"])
        ledger = self.study.models["base"]["ledger"]
        self.assertEqual([trade.leg for trade in ledger.trades], ["spot"])
        self.assertEqual(self.study.models["base"]["phase"], "hedging")
        self.study = self.reload()
        result, _ = self.execution(path, name="retry")
        self.assertEqual(result["errors"], [])
        self.assertEqual([trade.leg for trade in self.study.models["base"]["ledger"].trades], ["spot", "perpetual"])
        self.assertEqual(self.reload().models, self.study.models)

    def test_hedge_only_retry_ignores_unavailable_spot_reference(self):
        _, path = self.prepared()
        self.execution(path, overrides={"second_book": c.EmergencyDeadline("hedge deadline")})
        result, _ = self.execution(path, name="retry", overrides={"first_book": []})
        self.assertEqual(result["errors"], [])
        self.assertEqual(self.study.models["base"]["phase"], "open")
        self.assertEqual([trade.leg for trade in self.study.models["base"]["ledger"].trades], ["spot", "perpetual"])

    def test_first_fill_is_replayable_before_second_reference_request(self):
        _, path = self.prepared()
        fetcher = Fetcher(self.clock)

        def inspect(directory, name, payload):
            if name == "context_between":
                replay = self.reload()
                self.assertEqual(len(replay.models["base"]["ledger"].trades), 1)
                self.assertEqual(replay.models["base"]["phase"], "hedging")
            return fetcher(directory, name, payload)

        def run(output, decision, **kwargs):
            return c.capture_execution(output, decision, fetcher=inspect, **kwargs)

        o.execute(self.study, path, self.root / "captures" / "execution",
                  clock=self.clock, execution_capture=run)

    def test_publication_failure_is_fatal_and_restores_in_memory_state(self):
        _, path = self.prepared()
        before = deepcopy(self.study.models)
        with mock.patch.object(o, "publish", side_effect=OSError("fsync failed")):
            with self.assertRaises(o.PersistenceFailure):
                self.execution(path)
        self.assertEqual(self.study.models, before)
        self.assertEqual(self.reload().models, before)

    def test_fill_batch_validation_cannot_leave_only_one_scenario_mutated(self):
        self.policy["scenarios"]["stress"] = "0.0025"
        self.study = o.Study(self.root, self.policy, self.policy_pin)
        _, path = self.prepared()
        before = deepcopy(self.study.models)
        original = l.apply_trade

        def reject_stress(ledger, trade):
            if "stress" in trade.operation_id:
                raise ValueError("scenario validation failure")
            return original(ledger, trade)

        with mock.patch.object(l, "apply_trade", side_effect=reject_stress):
            result, _ = self.execution(path)
        self.assertTrue(result["errors"])
        self.assertEqual(self.study.models, before)
        self.assertEqual(self.reload().models, before)

    def test_failure_after_file_publication_replays_exactly_one_spot_fill(self):
        _, path = self.prepared()
        original = o.publish

        def uncertain(path, value):
            reference = original(path, value)
            if value["kind"] == "fills":
                raise OSError("directory fsync outcome uncertain")
            return reference

        with mock.patch.object(o, "publish", side_effect=uncertain):
            with self.assertRaises(o.PersistenceFailure):
                self.execution(path)
        self.assertEqual(len(self.study.models["base"]["ledger"].trades), 0)
        self.study = self.reload()
        self.assertEqual(len(self.study.models["base"]["ledger"].trades), 1)
        self.execution(path, name="restart")
        self.assertEqual([trade.leg for trade in self.study.models["base"]["ledger"].trades], ["spot", "perpetual"])

    def test_depth_limited_hedge_retries_existing_inventory(self):
        _, path = self.prepared()

        def shallow(payload, now_ms):
            body = book(payload["coin"], now_ms)
            body["levels"][0] = [{"px": "99", "sz": "10"}]
            return body

        self.execution(path, overrides={"second_book": shallow})
        self.assertEqual(self.study.models["base"]["phase"], "hedging")
        ledger = self.study.models["base"]["ledger"]
        self.assertEqual(ledger.trades[-1].quantity, F(10))
        self.execution(path, name="retry")
        self.assertEqual(self.study.models["base"]["phase"], "open")
        self.assertEqual([trade.leg for trade in self.study.models["base"]["ledger"].trades], ["spot", "perpetual", "perpetual"])

    def test_valid_intent_may_partially_fill_below_minimum_order_value(self):
        _, path = self.prepared()

        def tiny(payload, now_ms):
            body = book(payload["coin"], now_ms)
            body["levels"][0] = [{"px": "99", "sz": "0.01"}]
            return body

        self.execution(path, overrides={"second_book": tiny})
        ledger = self.study.models["base"]["ledger"]
        self.assertLess(ledger.trades[-1].notional, 10)
        self.assertEqual(ledger.trades[-1].leg, "perpetual")
        self.assertEqual(self.study.models["base"]["phase"], "hedging")

    def test_subminimum_collateral_limited_hedge_is_not_mistaken_for_depth_partial(self):
        _, path = self.prepared()
        high = perpetual_metadata()
        high[1][0]["markPx"] = "1000000"

        def shallow(payload, now_ms):
            body = book(payload["coin"], now_ms)
            body["levels"][0] = [{"px": "99", "sz": "10"}]
            return body

        self.execution(path, overrides={"second_book": shallow, "context_between": high})
        ledger = self.study.models["base"]["ledger"]
        self.assertEqual([trade.leg for trade in ledger.trades], ["spot"])

    def test_prospective_exit_covers_before_spot_even_with_pending_funding(self):
        _, path = self.entered()
        effective = self.clock.wall_ns + l.HOUR_NS
        self.study.append("close_amendment", {"effective_at_ns": effective, "reason": "prospective test"}, self.clock)
        self.clock.advance(l.HOUR_NS + 1_000_000_000)
        self.assertFalse(l.funding_summary(self.study.models["base"]["ledger"], self.clock.wall_ns)["resolved"])
        self.execution(path, name="close")
        ledger = self.study.models["base"]["ledger"]
        self.assertEqual([(trade.leg, trade.side) for trade in ledger.trades[-2:]], [("perpetual", "buy"), ("spot", "sell")])
        self.assertEqual(self.study.models["base"]["phase"], "closed")
        self.assertEqual(l.balances(ledger).short_quantity, 0)

    def test_exit_first_leg_remains_recorded_if_spot_source_fails(self):
        _, path = self.entered()
        effective = self.clock.wall_ns + 100_000_000
        self.study.append("close_amendment", {"effective_at_ns": effective, "reason": "prospective test"}, self.clock)
        self.clock.advance(200_000_000)
        self.execution(path, name="close", overrides={"second_book": OSError("spot unavailable")})
        model = self.reload().models["base"]
        self.assertEqual(model["phase"], "closing")
        self.assertEqual(l.balances(model["ledger"]).short_quantity, 0)
        self.assertGreater(l.balances(model["ledger"]).spot_quantity, 0)
        self.study = self.reload()
        result, _ = self.execution(path, name="spot-retry", overrides={"first_book": []})
        self.assertEqual(result["errors"], [])
        self.assertEqual(self.study.models["base"]["phase"], "closed")
        self.assertEqual(len(self.study.models["base"]["ledger"].trades), 4)

    def test_spot_residual_minimum_uses_adverse_rounded_order_price(self):
        _, path = self.entered()
        effective = self.clock.wall_ns + 100_000_000
        self.study.append("close_amendment", {"effective_at_ns": effective, "reason": "prospective test"}, self.clock)
        self.clock.advance(200_000_000)

        def partial_sale(payload, now_ms):
            body = book(payload["coin"], now_ms)
            body["levels"][0] = [{"px": "99", "sz": "29.9"}]
            return body

        self.execution(path, name="partial-close", overrides={"second_book": partial_sale})
        self.assertEqual(self.study.models["base"]["phase"], "closing")
        before = self.study.models["base"]["ledger"]
        target = (l.balances(before).spot_quantity // l.LOT) * l.LOT
        self.assertEqual(target, F("0.1"))

        def marginal_sale(payload, now_ms):
            body = book(payload["coin"], now_ms)
            body["levels"][0] = [{"px": "100.01", "sz": "10"}]
            return body

        self.execution(path, name="residual-close", overrides={"second_book": marginal_sale})
        self.assertEqual(self.study.models["base"]["ledger"], before)
        self.assertEqual(self.study.models["base"]["phase"], "closing")

    def test_past_or_duplicate_close_amendment_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "prospective"):
            self.study.append("close_amendment", {"effective_at_ns": self.clock.wall_ns, "reason": "late"}, self.clock)
        self.assertIsNone(self.study.close_amendment)
        self.study.append("close_amendment", {"effective_at_ns": self.clock.wall_ns + l.HOUR_NS, "reason": "future"}, self.clock)
        with self.assertRaisesRegex(ValueError, "already"):
            self.study.append("close_amendment", {"effective_at_ns": self.clock.wall_ns + 2 * l.HOUR_NS, "reason": "duplicate"}, self.clock)

    def test_invalid_and_out_of_range_funding_rows_never_enter_ledger(self):
        rows = [funding(800 * s.HOUR_MS), {"coin": "BTC", "time": 800 * s.HOUR_MS},
                funding(999 * s.HOUR_MS), funding(1), "bad-row", dict(funding(800 * s.HOUR_MS), fundingRate="1/0")]
        self.decision(overrides={"funding_00": rows})
        events = self.study.models["base"]["ledger"].funding_events
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].timestamp_ns, 800 * l.HOUR_NS)

    def test_native_timestamp_conflicts_remain_unresolved_after_ingestion(self):
        rows = [funding(800 * s.HOUR_MS), funding(800 * s.HOUR_MS + 1)]
        self.decision(overrides={"funding_00": rows})
        events = self.study.models["base"]["ledger"].funding_events
        self.assertEqual(len(events), 2)
        self.assertEqual({event.timestamp_ns for event in events}, {800 * l.HOUR_NS, 800 * l.HOUR_NS + s.MILLISECOND_NS})

    def test_conflicting_completed_candle_revisions_widen_existing_envelope(self):
        self.decision()
        hour = 799 * s.HOUR_MS
        revised = [dict(candle(hour), l="97", h="103"), dict(candle(hour), l="96", h="110")]
        self.decision(name="revised", overrides={"perpetual_candles": revised})
        self.assertEqual(F(self.study.candles[hour]["l"]), F(96))
        self.assertEqual(F(self.study.candles[hour]["h"]), F(110))
        events = [event for event in self.study.models["base"]["ledger"].funding_events
                  if event.hour_ns == 799 * l.HOUR_NS]
        self.assertEqual(min(event.oracle_lower for event in events), F(96))
        self.assertEqual(max(event.oracle_upper for event in events), F(110))
        self.assertEqual(self.reload().candles, self.study.candles)

    def test_changed_execution_margin_schedule_preserves_spot_and_blocks_new_short(self):
        _, path = self.prepared()
        changed = perpetual_metadata()
        changed[0]["marginTables"][0][1]["marginTiers"][0]["maxLeverage"] = 20
        result, _ = self.execution(path, overrides={"context_between": changed})
        self.assertTrue(any("maintenance" in error for error in result["errors"]))
        self.assertEqual([trade.leg for trade in self.study.models["base"]["ledger"].trades], ["spot"])
        self.assertEqual(self.study.models["base"]["phase"], "hedging")
        self.study = self.reload()
        self.execution(path, name="retry")
        self.assertEqual([trade.leg for trade in self.study.models["base"]["ledger"].trades], ["spot", "perpetual"])

    def test_late_completed_candle_matures_old_quote_without_changing_prices(self):
        self.entered()
        self.clock.advance(l.HOUR_NS)
        pending, _ = self.decision(name="pending")
        at_ns = pending["completed"]["wall_ns"]
        old = o.valuation(self.study, pending, at_ns, self.clock()["wall_ns"])
        self.assertIsNone(old["models"]["base"]["cash_upper"])
        self.clock.advance(l.HOUR_NS)
        self.decision(name="mature")
        mature = o.valuation(self.study, pending, at_ns, self.clock()["wall_ns"])
        self.assertIsNotNone(mature["models"]["base"]["cash_upper"])
        self.assertEqual(mature["models"]["base"]["spot_exit"], old["models"]["base"]["spot_exit"])
        self.assertEqual(mature["models"]["base"]["perpetual_cover"], old["models"]["base"]["perpetual_cover"])

    def test_repeat_history_does_not_double_count_funding(self):
        self.decision()
        before = self.study.models["base"]["ledger"].funding_events
        self.decision(name="repeat")
        self.assertEqual(self.study.models["base"]["ledger"].funding_events, before)

    def test_replay_detects_tampered_nested_source_body(self):
        self.entered()
        path = self.root / "captures" / "execution" / "first_book.body"
        path.chmod(0o644)
        path.write_text("{}")
        with self.assertRaisesRegex(ValueError, "pin_mismatch"):
            self.reload()

    def test_full_observe_is_restart_safe_and_does_not_reenter_open_inventory(self):
        _, first = o.observe(self.study, clock=self.clock, decision_capture=self.capture_decision,
                             execution_capture=self.capture_execution)
        self.assertEqual(first["phases"], {"base": "open"})
        self.assertEqual(first["errors"], [])
        self.study = self.reload()
        _, second = o.observe(self.study, clock=self.clock, decision_capture=self.capture_decision,
                              execution_capture=self.capture_execution)
        self.assertEqual(second["executions"], [])
        self.assertEqual(len(self.study.models["base"]["ledger"].trades), 2)
        self.assertTrue(second["historical_quote_reconciliations"])

    def test_full_observe_limits_depth_retries_then_finishes_next_run(self):
        def shallow(payload, now_ms):
            body = book(payload["coin"], now_ms)
            body["levels"][0] = [{"px": "99", "sz": "1"}]
            return body

        def limited_execution(output, decision, **kwargs):
            return c.capture_execution(output, decision,
                fetcher=Fetcher(self.clock, {"second_book": shallow}), **kwargs)

        _, report = o.observe(self.study, clock=self.clock, decision_capture=self.capture_decision,
                              execution_capture=limited_execution)
        self.assertEqual(len(report["executions"]), 2)
        self.assertEqual(report["phases"], {"base": "hedging"})
        self.assertEqual(len(self.study.models["base"]["ledger"].trades), 3)
        self.study = self.reload()
        _, report = o.observe(self.study, clock=self.clock, decision_capture=self.capture_decision,
                              execution_capture=self.capture_execution)
        self.assertEqual(report["phases"], {"base": "open"})
        ledger = self.study.models["base"]["ledger"]
        self.assertEqual(len([trade for trade in ledger.trades if trade.leg == "spot"]), 1)

    def test_hedge_recovery_uses_retained_decision_if_unused_current_source_fails(self):
        _, path = self.prepared()
        self.execution(path, overrides={"second_book": c.EmergencyDeadline("hedge deadline")})

        def damaged_decision(output, **kwargs):
            return c.capture_decision(output,
                fetcher=Fetcher(self.clock, {"spot_book": []}), **kwargs)

        _, report = o.observe(self.study, clock=self.clock, decision_capture=damaged_decision,
                              execution_capture=self.capture_execution)
        self.assertEqual(report["phases"], {"base": "open"})
        ledger = self.study.models["base"]["ledger"]
        self.assertEqual([trade.leg for trade in ledger.trades], ["spot", "perpetual"])

    def test_sampled_margin_crossing_survives_later_mark_recovery(self):
        o.observe(self.study, clock=self.clock, decision_capture=self.capture_decision,
                  execution_capture=self.capture_execution)
        high = perpetual_metadata()
        high[1][0]["markPx"] = "300"

        def high_mark(output, **kwargs):
            return c.capture_decision(output,
                fetcher=Fetcher(self.clock, {"perpetual_context_after": high}), **kwargs)

        _, stressed = o.observe(self.study, clock=self.clock, decision_capture=high_mark,
                                execution_capture=self.capture_execution)
        self.assertTrue(stressed["risk"]["base"]["lower_bound_crossings"])
        self.study = self.reload()
        _, recovered = o.observe(self.study, clock=self.clock, decision_capture=self.capture_decision,
                                 execution_capture=self.capture_execution)
        self.assertTrue(recovered["risk"]["base"]["lower_bound_crossings"])
        self.assertFalse(recovered["risk"]["base"]["conditional_survival_supported"])

    def test_execution_mark_before_close_is_retained_for_margin_history(self):
        _, path = self.entered()
        effective = self.clock.wall_ns + 100_000_000
        self.study.append("close_amendment", {"effective_at_ns": effective, "reason": "prospective test"}, self.clock)
        self.clock.advance(200_000_000)
        high = perpetual_metadata()
        high[1][0]["markPx"] = "300"
        self.execution(path, name="close", overrides={"context_before": high})
        self.study = self.reload()
        _, report = o.observe(self.study, clock=self.clock, decision_capture=self.capture_decision,
                              execution_capture=self.capture_execution)
        self.assertEqual(report["phases"], {"base": "closed"})
        self.assertTrue(report["risk"]["base"]["lower_bound_crossings"])

    def test_empty_unused_books_do_not_block_flat_cash_valuation(self):
        def empty(payload, now_ms):
            body = book(payload["coin"], now_ms)
            body["levels"] = [[], []]
            return body

        manifest, _ = self.decision(overrides={"spot_book": empty, "perpetual_book": empty})
        result = o.valuation(self.study, manifest, manifest["completed"]["wall_ns"], self.clock()["wall_ns"])
        self.assertEqual(result["models"]["base"]["cash_lower"], F(10000))


if __name__ == "__main__":
    unittest.main()
