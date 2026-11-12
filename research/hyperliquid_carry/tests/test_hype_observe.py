from fractions import Fraction as F
import json
import unittest

from research.hyperliquid_carry import capture as c, ledger as l, observe as o, source as s
from research.hyperliquid_carry.tests import test_observe as fixtures
from research.hyperliquid_carry.tests.test_hype_source_capture import (
    mixed_perpetual_metadata, mixed_spot_metadata,
)
from research.hyperliquid_carry.tests.test_source import candle, funding


def hype_book(payload, now_ms):
    return {"coin": payload["coin"], "time": now_ms,
            "levels": [[{"px": "70.10", "sz": "100"}],
                       [{"px": "70.12", "sz": "100"}]]}


def hype_funding(payload, now_ms):
    hour = now_ms // s.HOUR_MS * s.HOUR_MS
    return [dict(funding(stamp), coin="HYPE") for stamp in (hour - s.HOUR_MS, hour)]


def hype_candles(payload, now_ms):
    hour = now_ms // s.HOUR_MS * s.HOUR_MS
    return [dict(candle(stamp), s="HYPE", o="70", c="71", l="69", h="72")
            for stamp in (hour - s.HOUR_MS, hour)]


class HypeObserveTests(unittest.TestCase):
    def setUp(self):
        self.fixture = fixtures.ObserveTests(methodName="runTest")
        self.fixture.setUp()
        self.addCleanup(self.fixture.tearDown)
        self.fixture.policy.update(market="HYPE", spot_cash="2500", derivative_cash="7500")
        path = self.fixture.root / "policy.json"
        path.write_text(json.dumps(self.fixture.policy))
        self.fixture.policy_pin = s.pin(path)
        self.fixture.study = self.fixture.reload()

    def fetcher(self, overrides=None):
        values = {
            "spot_metadata": mixed_spot_metadata(),
            "perpetual_metadata": mixed_perpetual_metadata(),
            "perpetual_context_after": mixed_perpetual_metadata(),
            "context_before": mixed_perpetual_metadata(),
            "context_between": mixed_perpetual_metadata(),
            "spot_book": hype_book, "perpetual_book": hype_book,
            "first_book": hype_book, "second_book": hype_book,
            "funding_00": hype_funding, "perpetual_candles": hype_candles,
        }
        values.update(overrides or {})
        return fixtures.Fetcher(self.fixture.clock, values)

    def decision_capture(self, output, **kwargs):
        return c.capture_decision(output, fetcher=self.fetcher(), **kwargs)

    def execution_capture(self, output, decision, **kwargs):
        return c.capture_execution(output, decision, fetcher=self.fetcher(), **kwargs)

    def observe(self):
        return o.observe(self.fixture.study, clock=self.fixture.clock,
                         decision_capture=self.decision_capture,
                         execution_capture=self.execution_capture)

    def prepared(self):
        fixture = self.fixture
        output = fixture.root / "captures/decision"
        manifest = self.decision_capture(output, market="HYPE", clock=fixture.clock)
        path = output / "manifest.json"
        o.ingest_history(fixture.study, manifest, path, fixture.clock)
        o.plan(fixture.study, manifest, path, fixture.clock)
        return path

    def execute(self, path, name, overrides=None):
        fixture = self.fixture

        def execution_capture(output, decision, **kwargs):
            return c.capture_execution(output, decision, fetcher=self.fetcher(overrides), **kwargs)

        return o.execute(fixture.study, path, fixture.root / "captures" / name,
                         clock=fixture.clock, execution_capture=execution_capture)

    def test_entry_native_prices_and_restart_through_observer(self):
        _, report = self.observe()
        fixture = self.fixture
        ledger = fixture.study.models["base"]["ledger"]
        self.assertEqual(report["errors"], [])
        self.assertEqual(report["market"], "HYPE")
        self.assertEqual(report["phases"]["base"], "open")
        self.assertEqual((ledger.initial_spot_cash, ledger.initial_derivative_cash), (F(2500), F(7500)))
        self.assertEqual([trade.market for trade in ledger.trades], ["HYPE", "HYPE"])
        self.assertEqual(ledger.trades[0].price, F("70.156"))
        self.assertEqual(ledger.trades[1].price, F("70.064"))
        self.assertEqual(ledger.trades[0].fee_asset, "HYPE")
        self.assertTrue(all(trade.quantity % F("0.01") == 0 for trade in ledger.trades))
        value = report["current"]["models"]["base"]
        self.assertEqual(value["maintenance_requirement"], l.balances(ledger).short_quantity * F("70.123") / 20)
        fixture.study = fixture.reload()
        _, repeated = self.observe()
        self.assertEqual(repeated["executions"], [])
        self.assertEqual(fixture.study.models["base"]["ledger"].trades, ledger.trades)

    def test_failed_hedge_replays_spot_and_retries_only_existing_inventory(self):
        path = self.prepared()
        result = self.execute(path, "failed", {"second_book": OSError("missing HYPE hedge")})
        self.assertTrue(result["errors"])
        fixture = self.fixture
        self.assertEqual([trade.leg for trade in fixture.study.models["base"]["ledger"].trades], ["spot"])
        fixture.study = fixture.reload()
        self.assertEqual(self.execute(path, "retry")["errors"], [])
        self.assertEqual([trade.leg for trade in fixture.study.models["base"]["ledger"].trades], ["spot", "perpetual"])
        self.assertEqual(fixture.reload().models, fixture.study.models)

    def test_funding_and_later_quote_reconciliation_remain_hype_bound(self):
        self.observe()
        fixture = self.fixture
        original_trades = fixture.study.models["base"]["ledger"].trades
        fixture.clock.advance(l.HOUR_NS)
        first_pin, first = self.observe()
        self.assertFalse(first["current"]["models"]["base"]["funding"]["resolved"])
        fixture.clock.advance(l.HOUR_NS)
        _, second = self.observe()
        recovered = next(item["valuation"] for item in second["historical_quote_reconciliations"]
                         if item["original_report"] == first_pin)
        self.assertTrue(recovered["models"]["base"]["funding"]["resolved"])
        self.assertGreater(recovered["models"]["base"]["funding"]["cash_lower"], 0)
        self.assertEqual(recovered["quote_at_ns"], first["current"]["quote_at_ns"])
        ledger = fixture.study.models["base"]["ledger"]
        self.assertTrue(all(event.market == "HYPE" for event in ledger.funding_events))
        self.assertEqual(ledger.trades, original_trades)

    def test_cover_survives_failed_spot_exit_and_resume_preserves_dust(self):
        path = self.prepared()
        self.execute(path, "entry")
        fixture = self.fixture
        effective = fixture.clock.wall_ns + 100_000_000
        fixture.study.append("close_amendment", {"effective_at_ns": effective,
                             "reason": "Prospective HYPE fixture close"}, fixture.clock)
        fixture.clock.advance(200_000_000)
        result = self.execute(path, "partial-close", {"second_book": OSError("missing spot exit")})
        self.assertTrue(result["errors"])
        self.assertEqual(l.balances(fixture.study.models["base"]["ledger"]).short_quantity, 0)
        fixture.study = fixture.reload()
        self.assertEqual(self.execute(path, "close-retry")["errors"], [])
        ledger = fixture.study.models["base"]["ledger"]
        self.assertEqual(len(ledger.trades), 4)
        self.assertEqual(fixture.study.models["base"]["phase"], "closed")
        self.assertLess(l.balances(ledger).spot_quantity, F("0.01"))
        self.assertEqual(fixture.reload().models, fixture.study.models)

    def test_btc_capture_cannot_enter_hype_history_intent_or_valuation(self):
        fixture = self.fixture
        output = fixture.root / "captures/btc"
        manifest = fixture.capture_decision(output, clock=fixture.clock)
        path = output / "manifest.json"
        for operation in (
            lambda: o.ingest_history(fixture.study, manifest, path, fixture.clock),
            lambda: o.plan(fixture.study, manifest, path, fixture.clock),
            lambda: o.valuation(fixture.study, manifest, fixture.clock.wall_ns, fixture.clock.wall_ns),
            lambda: fixture.study.append("intent", {"base": {"decision": s.pin(path)}}, fixture.clock),
        ):
            with self.assertRaisesRegex(ValueError, "capture_market_mismatch"):
                operation()
        self.assertEqual(fixture.study.events, [])

    def test_changed_hype_margin_keeps_spot_and_defers_short(self):
        path = self.prepared()
        metadata = mixed_perpetual_metadata()
        metadata[0]["marginTables"][-1][1]["marginTiers"][0]["maxLeverage"] = 5
        result = self.execute(path, "changed-margin", {"context_between": metadata})
        self.assertTrue(any("changed_maintenance_schedule" in error for error in result["errors"]))
        self.assertEqual([trade.leg for trade in self.fixture.study.models["base"]["ledger"].trades], ["spot"])

    def test_history_payload_cannot_mix_candles_into_later_funding_bounds(self):
        path = self.prepared()
        fixture = self.fixture
        original = dict(fixture.study.candles)
        for row in (candle(799 * s.HOUR_MS), {"t": 799 * s.HOUR_MS, "l": "1", "h": "2"}):
            with self.assertRaisesRegex(ValueError, "history_candle_market_mismatch"):
                fixture.study.append("history", {"capture": s.pin(path), "funding": [],
                                     "candles": [row]}, fixture.clock)
        self.assertEqual(fixture.study.candles, original)
        self.assertEqual(fixture.reload().candles, original)

    def test_policy_market_must_match_pinned_economic_policy(self):
        root = self.fixture.root
        economic = c.write_record(root, "economic.json", {"market": "HYPE"})
        for name, fields in (("missing", {}), ("wrong", {"market": "BTC"})):
            policy = {"schema": "hyperliquid-carry-forward-policy-v1", "economic_policy": economic,
                      "code_pins": [], **fields}
            reference = c.write_record(root, name + ".json", policy)
            with self.assertRaisesRegex(ValueError, "economic_policy_market_mismatch"):
                o.load_policy(reference["path"])
        legacy_economic = c.write_record(root, "legacy-economic.json", {"instruments": {"perpetual_coin": "BTC"}})
        legacy = c.write_record(root, "legacy-policy.json", {
            "schema": "hyperliquid-carry-forward-policy-v1", "economic_policy": legacy_economic,
            "code_pins": []})
        policy, _ = o.load_policy(legacy["path"])
        self.assertNotIn("market", policy)

    def test_policy_allocations_and_scenarios_match_economic_declarations(self):
        root = self.fixture.root
        economic = c.write_record(root, "allocation-economic.json", {
            "market": "HYPE", "capital": {"spot_usdc": "2500", "perpetual_usdc": "7500"},
            "costs": {"adverse_per_fill": {"base": "1/2000"}}})
        policy = {**self.fixture.policy, "schema": "hyperliquid-carry-forward-policy-v1",
                  "economic_policy": economic, "code_pins": []}
        for name, changes, error in (
            ("spot", {"spot_cash": "5000"}, "capital"),
            ("derivative", {"derivative_cash": "5000"}, "capital"),
            ("scenario", {"scenarios": {"base": "0"}}, "scenarios"),
            ("omitted", {"scenarios": {}}, "scenarios"),
        ):
            reference = c.write_record(root, name + "-allocation.json", {**policy, **changes})
            with self.assertRaisesRegex(ValueError, "economic_policy_" + error + "_mismatch"):
                o.load_policy(reference["path"])
        reference = c.write_record(root, "valid-allocation.json", policy)
        self.assertEqual(o.load_policy(reference["path"])[0], policy)


if __name__ == "__main__":
    unittest.main()
