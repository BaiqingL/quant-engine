from copy import deepcopy
from fractions import Fraction as F
import json
import unittest
from unittest import mock

from research.hyperliquid_carry import ledger as l, observe as o, source as s
from research.hyperliquid_carry.tests import test_observe as fixtures
from research.hyperliquid_carry.tests.test_hype_source_capture import (
    mixed_perpetual_metadata, mixed_spot_metadata,
)
from research.hyperliquid_carry.tests.test_source import candle, funding


class BandRecoveryTests(unittest.TestCase):
    """Drive persisted targets, transfers and fills through real public parsers."""

    def setUp(self):
        self.fixture = fixtures.ObserveTests(methodName="runTest")
        self.fixture.setUp()
        self.addCleanup(self.fixture.tearDown)
        self.price = F(70)
        portfolios = {}
        scenarios = {}
        for strategy, allocation in (("band50", (5000, 5000)), ("fixed25", (2500, 7500))):
            for scenario, adverse in (("base", "0.0005"), ("stress", "0.0025")):
                name = strategy + "_" + scenario
                portfolios[name] = {
                    "strategy": strategy, "spot_cash": str(allocation[0]),
                    "derivative_cash": str(allocation[1]), "margin_mode": "marked_one_times",
                }
                scenarios[name] = adverse
        self.fixture.policy.update(market="HYPE", portfolios=portfolios, scenarios=scenarios,
                                    max_execution_attempts=1)
        path = self.fixture.root / "policy.json"
        path.write_text(json.dumps(self.fixture.policy))
        self.fixture.policy_pin = s.pin(path)
        self.fixture.study = self.fixture.reload()

    @property
    def study(self):
        return self.fixture.study

    def metadata(self, payload, now_ms):
        body = mixed_perpetual_metadata()
        body[1][-1].update(markPx=str(self.price), oraclePx=str(self.price), funding="0")
        return body

    def book(self, payload, now_ms):
        return {"coin": payload["coin"], "time": now_ms, "levels": [
            [{"px": str(self.price - F("0.01")), "sz": "1000"}],
            [{"px": str(self.price + F("0.01")), "sz": "1000"}],
        ]}

    def candles(self, payload, now_ms):
        request = payload["req"]
        start = request["startTime"] // s.HOUR_MS * s.HOUR_MS
        end = request["endTime"] // s.HOUR_MS * s.HOUR_MS
        return [dict(candle(stamp), s=request["coin"], o=str(self.price), c=str(self.price),
                     l=str(self.price - 1), h=str(self.price + 1))
                for stamp in range(start, end + s.HOUR_MS, s.HOUR_MS)]

    def funding(self, payload, now_ms):
        start = payload["startTime"] // s.HOUR_MS * s.HOUR_MS
        end = payload["endTime"] // s.HOUR_MS * s.HOUR_MS
        return [dict(funding(stamp, "0"), coin="HYPE")
                for stamp in range(start, end + s.HOUR_MS, s.HOUR_MS)]

    def fetcher(self, overrides=None):
        values = {
            "spot_metadata": mixed_spot_metadata(),
            "perpetual_metadata": self.metadata, "perpetual_context_after": self.metadata,
            "context_before": self.metadata, "context_between": self.metadata,
            "spot_book": self.book, "perpetual_book": self.book,
            "first_book": self.book, "second_book": self.book,
            "perpetual_candles": self.candles, "spot_candles": self.candles,
            "funding_00": self.funding,
        }
        values.update(overrides or {})
        return fixtures.Fetcher(self.fixture.clock, values)

    def observe(self, overrides=None, before_fetch=None):
        decision_fetcher = self.fetcher()
        execution_fetcher = self.fetcher(overrides)

        def capture_decision(output, **kwargs):
            return o.capture.capture_decision(output, fetcher=decision_fetcher, **kwargs)

        def fetch(directory, name, payload):
            if before_fetch:
                before_fetch(name)
            return execution_fetcher(directory, name, payload)

        def capture_execution(output, decision, **kwargs):
            return o.capture.capture_execution(output, decision, fetcher=fetch, **kwargs)

        return o.observe(self.study, clock=self.fixture.clock,
                         decision_capture=capture_decision, execution_capture=capture_execution)[1]

    def restart(self):
        self.fixture.study = self.fixture.reload()

    def entered(self):
        report = self.observe()
        self.assertEqual(report["errors"], [])
        self.assertEqual(len(report["executions"]), 1)
        for model in self.study.models.values():
            self.assertEqual(model["phase"], "open")
            self.assertEqual(len(model["ledger"].trades), 2)
        return report

    def targeted(self, direction):
        self.entered()
        self.fixture.clock.advance(l.HOUR_NS)
        self.price = F(100) if direction == "reduce" else F(30)
        report = self.observe()
        self.assertEqual(report["executions"], [])
        targets = {}
        for name, model in self.study.models.items():
            if name.startswith("band50"):
                self.assertEqual(model["rebalance"]["direction"], direction)
                targets[name] = F(model["rebalance"]["target_short"])
            else:
                self.assertIsNone(model["rebalance"])
        self.fixture.clock.advance(l.HOUR_NS)
        return targets

    def assert_controls_unchanged(self):
        for name, model in self.study.models.items():
            if name.startswith("fixed25"):
                self.assertEqual(len(model["ledger"].trades), 2)
                self.assertEqual(model["ledger"].transfers, ())
                self.assertIsNone(model["rebalance"])

    def assert_targets_complete(self, targets, *, capacity_limited=False):
        for name, target in targets.items():
            model = self.study.models[name]
            self.assertIsNone(model["rebalance"])
            quantity = l.balances(model["ledger"]).short_quantity
            if capacity_limited:
                self.assertLessEqual(quantity, target)
                self.assertGreater(quantity, model["ledger"].trades[1].quantity)
                events = [s.read_pin(reference) for reference in self.study.events]
                endings = [event["payload"][name] for event in events
                           if event["kind"] == "band_progress" and name in event["payload"]]
                self.assertEqual(endings[-1]["reason"], "joint_funded_capacity_reached")
            else:
                self.assertEqual(quantity, target)
        self.assert_controls_unchanged()
        self.assertEqual(self.fixture.reload().models, self.study.models)

    def test_four_alternatives_share_entry_references_and_replay(self):
        report = self.entered()
        self.assertEqual(set(report["phases"]), set(self.fixture.policy["portfolios"]))
        for name, model in self.study.models.items():
            expected = (5000, 5000) if name.startswith("band50") else (2500, 7500)
            self.assertEqual((model["ledger"].initial_spot_cash, model["ledger"].initial_derivative_cash), expected)
            self.assertEqual(model["ledger"].margin_mode, "marked_one_times")
        events = [s.read_pin(reference) for reference in self.study.events]
        fills = [event["payload"] for event in events if event["kind"] == "fills"]
        self.assertEqual(len(fills), 2)
        for payload in fills:
            self.assertEqual(len({item["reference"]["sha256"] for item in payload.values()}), 1)
        original = deepcopy(self.study.models)
        self.restart()
        self.assertEqual(self.study.models, original)
        repeated = self.observe()
        self.assertEqual(repeated["executions"], [])
        self.assertEqual(self.study.models, original)

    def test_failed_cover_keeps_matched_spot_and_pending_targets(self):
        targets = self.targeted("reduce")
        before = {name: l.balances(model["ledger"]) for name, model in self.study.models.items()}
        report = self.observe({"first_book": OSError("cover source unavailable")})
        self.assertTrue(report["executions"][0]["errors"])
        for name in targets:
            self.assertEqual(l.balances(self.study.models[name]["ledger"]), before[name])
            self.assertIsNotNone(self.study.models[name]["rebalance"])
        self.restart()
        self.observe()
        self.assert_targets_complete(targets)

    def test_cover_is_durable_before_missing_spot_sale_then_resume(self):
        targets = self.targeted("reduce")
        original_spot = {name: l.balances(self.study.models[name]["ledger"]).spot_quantity for name in targets}

        def before_fetch(name):
            if name == "context_between":
                replay = self.fixture.reload()
                for portfolio, target in targets.items():
                    self.assertEqual(l.balances(replay.models[portfolio]["ledger"]).short_quantity, target)
                    self.assertEqual(len(replay.models[portfolio]["ledger"].trades), 3)

        self.observe({"second_book": OSError("spot source unavailable")}, before_fetch)
        for name in targets:
            self.assertEqual(l.balances(self.study.models[name]["ledger"]).spot_quantity, original_spot[name])
        self.restart()
        self.observe()
        self.assert_targets_complete(targets)
        for name in targets:
            self.assertEqual(len(self.study.models[name]["ledger"].trades), 4)
            self.assertEqual(len(self.study.models[name]["ledger"].transfers), 1)

    def test_partial_cover_sells_only_covered_quantity_and_retries_remainder(self):
        targets = self.targeted("reduce")
        before = {name: l.balances(self.study.models[name]["ledger"]) for name in targets}

        def shallow_cover(payload, now_ms):
            body = self.book(payload, now_ms)
            body["levels"][1][0]["sz"] = "2"
            return body

        self.observe({"first_book": shallow_cover})
        for name in targets:
            after = l.balances(self.study.models[name]["ledger"])
            self.assertEqual(before[name].short_quantity - after.short_quantity, 2)
            self.assertEqual(before[name].spot_quantity - after.spot_quantity, 2)
            self.assertEqual(after.spot_cash, 0)
            self.assertIsNotNone(self.study.models[name]["rebalance"])
        self.restart()
        self.observe()
        self.assert_targets_complete(targets)
        for name in targets:
            self.assertEqual(len(self.study.models[name]["ledger"].trades), 6)
            self.assertEqual(len(self.study.models[name]["ledger"].transfers), 2)

    def test_subminimum_partial_cover_can_accumulate_with_later_cover_for_spot_sale(self):
        targets = self.targeted("reduce")

        def tiny_cover(payload, now_ms):
            body = self.book(payload, now_ms)
            body["levels"][1][0]["sz"] = "0.05"
            return body

        report = self.observe({"first_book": tiny_cover})
        self.assertTrue(report["executions"][0]["errors"])
        for name in targets:
            model = self.study.models[name]
            self.assertEqual(len(model["ledger"].trades), 3)
            self.assertEqual(model["ledger"].trades[-1].quantity, F("0.05"))
            self.assertIsNotNone(model["rebalance"])
        self.restart()
        self.observe()
        self.assert_targets_complete(targets)
        for name in targets:
            trades = self.study.models[name]["ledger"].trades
            self.assertEqual(sum(trade.leg == "perpetual" and trade.side == "buy" for trade in trades), 2)
            self.assertEqual(sum(trade.leg == "spot" and trade.side == "sell" for trade in trades), 1)

    def test_partial_sale_retries_spot_without_another_cover(self):
        targets = self.targeted("reduce")

        def shallow_sale(payload, now_ms):
            body = self.book(payload, now_ms)
            body["levels"][0][0]["sz"] = "1"
            return body

        self.observe({"second_book": shallow_sale})
        for name, target in targets.items():
            model = self.study.models[name]
            self.assertEqual(l.balances(model["ledger"]).short_quantity, target)
            self.assertIsNotNone(model["rebalance"])
            self.assertEqual(len(model["ledger"].trades), 4)
        self.restart()
        self.observe()
        self.assert_targets_complete(targets)
        for name in targets:
            trades = self.study.models[name]["ledger"].trades
            self.assertEqual(sum(trade.leg == "perpetual" and trade.side == "buy" for trade in trades), 1)
            self.assertEqual(sum(trade.leg == "spot" and trade.side == "sell" for trade in trades), 2)

    def test_failed_sweep_preserves_both_fills_and_retries_only_transfer(self):
        targets = self.targeted("reduce")
        original_append = self.study.append

        def reject_deposit(kind, payload, clock):
            if kind == "transfers":
                raise ValueError("synthetic_deposit_rejection")
            return original_append(kind, payload, clock)

        with mock.patch.object(self.study, "append", side_effect=reject_deposit):
            report = self.observe()
        self.assertTrue(report["executions"][0]["errors"])
        for name in targets:
            model = self.study.models[name]
            self.assertEqual(len(model["ledger"].trades), 4)
            self.assertEqual(model["ledger"].transfers, ())
            self.assertGreater(l.balances(model["ledger"]).spot_cash, 1000)
            self.assertIsNotNone(model["rebalance"])
        self.restart()
        retry = self.observe({"context_before": [], "first_book": [],
                              "context_between": [], "second_book": []})
        self.assertEqual(retry["executions"][0]["errors"], [])
        self.assert_targets_complete(targets)
        for name in targets:
            ledger = self.study.models[name]["ledger"]
            self.assertEqual(len(ledger.trades), 4)
            self.assertEqual(len(ledger.transfers), 1)
            self.assertEqual(l.balances(ledger).spot_cash, 0)

    def test_completed_reduction_deposit_succeeds_with_unavailable_context(self):
        targets = self.targeted("reduce")
        report = self.observe({"context_between": []})
        self.assertEqual(report["executions"][0]["errors"], [])
        self.assert_targets_complete(targets)
        for name in targets:
            ledger = self.study.models[name]["ledger"]
            self.assertEqual(len(ledger.transfers), 1)
            self.assertIsNone(ledger.transfers[0].mark)
            self.assertEqual(l.balances(ledger).spot_cash, 0)

    def test_failed_withdrawal_keeps_increase_pending_without_buy(self):
        targets = self.targeted("increase")
        original_append = self.study.append

        def fail_transfer(kind, payload, clock):
            if kind == "transfers":
                raise ValueError("synthetic_transfer_rejection")
            return original_append(kind, payload, clock)

        with mock.patch.object(self.study, "append", side_effect=fail_transfer):
            report = self.observe()
        self.assertTrue(report["executions"][0]["errors"])
        for name in targets:
            model = self.study.models[name]
            self.assertEqual(len(model["ledger"].trades), 2)
            self.assertEqual(model["ledger"].transfers, ())
            self.assertEqual(model["rebalance"]["stage"], "buy")
        self.restart()
        self.observe()
        self.assert_targets_complete(targets, capacity_limited=True)

    def test_withdrawal_survives_failed_buy_and_is_consumed_once_on_retry(self):
        targets = self.targeted("increase")
        original_append = self.study.append

        def fail_spot_fill(kind, payload, clock):
            if kind == "fills" and any(item.get("band_action") and item["trade"].leg == "spot"
                                       for item in payload.values()):
                raise ValueError("synthetic_spot_rejection")
            return original_append(kind, payload, clock)

        with mock.patch.object(self.study, "append", side_effect=fail_spot_fill):
            report = self.observe()
        self.assertTrue(report["executions"][0]["errors"])
        for name in targets:
            model = self.study.models[name]
            self.assertEqual(len(model["ledger"].trades), 2)
            self.assertEqual(len(model["ledger"].transfers), 1)
            self.assertGreater(l.balances(model["ledger"]).spot_cash, 1000)
            self.assertEqual(model["rebalance"]["stage"], "buy")
        self.restart()
        self.observe()
        self.assert_targets_complete(targets, capacity_limited=True)
        for name in targets:
            self.assertEqual(len(self.study.models[name]["ledger"].transfers), 1)
            self.assertEqual(len(self.study.models[name]["ledger"].trades), 4)

    def test_increase_buy_is_durable_before_hedge_failure_and_retry(self):
        targets = self.targeted("increase")

        def before_fetch(name):
            if name == "context_between":
                replay = self.fixture.reload()
                for portfolio in targets:
                    model = replay.models[portfolio]
                    self.assertEqual(len(model["ledger"].transfers), 1)
                    self.assertEqual(len(model["ledger"].trades), 3)
                    self.assertEqual(model["rebalance"]["stage"], "hedge")

        self.observe({"second_book": OSError("hedge source unavailable")}, before_fetch)
        self.restart()
        self.observe()
        self.assert_targets_complete(targets, capacity_limited=True)
        for name in targets:
            self.assertEqual(len(self.study.models[name]["ledger"].transfers), 1)
            self.assertEqual(len(self.study.models[name]["ledger"].trades), 4)

    def test_published_buy_survives_uncertain_publication_and_locked_replay(self):
        targets = self.targeted("increase")
        original_publish = o.publish

        def publish_then_fail(path, value):
            reference = original_publish(path, value)
            if value.get("kind") == "fills" and any(item.get("band_action") and item["trade"]["leg"] == "spot"
                                                    for item in value["payload"].values()):
                raise OSError("synthetic_failure_after_publication")
            return reference

        with mock.patch.object(o, "publish", side_effect=publish_then_fail):
            with self.assertRaises(o.PersistenceFailure):
                self.observe()
        self.restart()
        first = self.study.models["band50_base"]
        self.assertEqual(len(first["ledger"].trades), 3)
        self.assertEqual(len(first["ledger"].transfers), 1)
        self.assertEqual(first["rebalance"]["stage"], "hedge")
        self.observe()
        self.assert_targets_complete(targets, capacity_limited=True)
        for name in targets:
            self.assertEqual(len(self.study.models[name]["ledger"].transfers), 1)
            self.assertEqual(len(self.study.models[name]["ledger"].trades), 4)

    def test_empty_and_sub_lot_hedge_depth_keep_bought_inventory_and_target(self):
        targets = self.targeted("increase")

        def empty_hedge(payload, now_ms):
            body = self.book(payload, now_ms)
            body["levels"][0] = []
            return body

        def sub_lot_hedge(payload, now_ms):
            body = self.book(payload, now_ms)
            body["levels"][0][0]["sz"] = "0.005"
            return body

        for source in (empty_hedge, sub_lot_hedge):
            report = self.observe({"second_book": source})
            self.assertTrue(report["executions"][0]["errors"])
            for name in targets:
                model = self.study.models[name]
                self.assertEqual(len(model["ledger"].transfers), 1)
                self.assertEqual(len(model["ledger"].trades), 3)
                self.assertEqual(model["rebalance"]["stage"], "hedge")
            self.restart()
        self.observe()
        self.assert_targets_complete(targets, capacity_limited=True)

    def test_partial_hedge_retries_only_short_and_keeps_original_target(self):
        targets = self.targeted("increase")

        def partial_hedge(payload, now_ms):
            body = self.book(payload, now_ms)
            body["levels"][0][0]["sz"] = "2"
            return body

        self.observe({"second_book": partial_hedge})
        for name, target in targets.items():
            model = self.study.models[name]
            self.assertEqual(len(model["ledger"].trades), 4)
            self.assertEqual(model["ledger"].trades[-1].quantity, 2)
            self.assertEqual(model["rebalance"]["stage"], "hedge")
            self.assertEqual(F(model["rebalance"]["target_short"]), target)
        self.restart()
        self.observe()
        self.assert_targets_complete(targets, capacity_limited=True)
        for name in targets:
            ledger = self.study.models[name]["ledger"]
            self.assertEqual(len(ledger.transfers), 1)
            self.assertEqual(len(ledger.trades), 5)
            self.assertEqual(sum(trade.leg == "spot" for trade in ledger.trades), 2)

    def test_partial_spot_depth_matches_partial_short_then_resumes_absolute_target(self):
        targets = self.targeted("increase")

        def partial_spot(payload, now_ms):
            body = self.book(payload, now_ms)
            body["levels"][1][0]["sz"] = "2"
            return body

        self.observe({"first_book": partial_spot})
        for name, target in targets.items():
            model = self.study.models[name]
            self.assertEqual(len(model["ledger"].trades), 4)
            self.assertLessEqual(model["ledger"].trades[-2].quantity, 2)
            self.assertEqual(model["rebalance"]["stage"], "buy")
            self.assertEqual(F(model["rebalance"]["target_short"]), target)
            balance = l.balances(model["ledger"])
            self.assertLess(balance.spot_quantity - balance.short_quantity, F("0.02"))
        self.restart()
        self.observe()
        self.assert_targets_complete(targets, capacity_limited=True)
        for name in targets:
            ledger = self.study.models[name]["ledger"]
            self.assertEqual(len(ledger.transfers), 2)
            self.assertEqual(len(ledger.trades), 6)

    def test_completed_hedge_replays_after_publication_failure_without_duplicate_fills(self):
        targets = self.targeted("increase")
        original_publish = o.publish

        def publish_then_fail(path, value):
            reference = original_publish(path, value)
            if value.get("kind") == "fills" and any(item.get("band_action") and item["trade"]["leg"] == "perpetual"
                                                    for item in value["payload"].values()):
                raise OSError("synthetic_failure_after_hedge_publication")
            return reference

        with mock.patch.object(o, "publish", side_effect=publish_then_fail):
            with self.assertRaises(o.PersistenceFailure):
                self.observe()
        self.restart()
        first = self.study.models["band50_base"]
        self.assertEqual(len(first["ledger"].trades), 4)
        self.assertEqual(first["rebalance"]["stage"], "hedge")
        self.assertEqual(l.balances(first["ledger"]).short_quantity, F(first["rebalance"]["attempt_target"]))
        self.observe()
        for name in targets:
            ledger = self.study.models[name]["ledger"]
            self.assertIsNone(self.study.models[name]["rebalance"])
            self.assertEqual(len(ledger.transfers), 1)
            self.assertEqual(len(ledger.trades), 4)
        self.assert_controls_unchanged()
        self.assertEqual(self.fixture.reload().models, self.study.models)


if __name__ == "__main__":
    unittest.main()
