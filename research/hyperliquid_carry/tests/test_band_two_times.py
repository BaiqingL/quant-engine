from copy import deepcopy
from fractions import Fraction as F
import json
from types import SimpleNamespace
import unittest

from research.hyperliquid_carry import band, ledger, observe, source
from research.hyperliquid_carry.instruments import instrument
from research.hyperliquid_carry.tests import test_band_recovery as fixtures
from research.kraken_perpetual_paper.carry import Book


def configure_comparison(fixture):
    state = fixture.fixture
    portfolios, scenarios, rules = {}, {}, {}
    definitions = (("band_two_thirds", "6666.66", "3333.34", 2, "2/3", "1/2", "3/4"),
                   ("band50", "5000", "5000", 1, "1/2", "1/3", "2/3"))
    for strategy, spot, derivative, leverage, target, lower, upper in definitions:
        rules[strategy] = {"target": target, "lower": lower, "upper": upper, "delay_hours": 1}
        for scenario, adverse in (("base", "1/2000"), ("stress", "1/400")):
            name = strategy + "_" + scenario
            portfolios[name] = {"strategy": strategy, "spot_cash": spot, "derivative_cash": derivative,
                "margin_mode": ledger.MARKED_LEVERAGE, "selected_leverage": leverage,
                "target_fraction": target, "lower_fraction": lower, "upper_fraction": upper}
            scenarios[name] = adverse
    offset = 37 * 60 * 1_000_000_000
    state.clock.advance(offset)
    economic = {"market": "HYPE", "portfolios": portfolios, "observation_offset_ns": offset,
        "allocation_rules": rules, "costs": {"adverse_per_fill": scenarios,
            "spot_fee": str(ledger.SPOT_FEE), "perpetual_fee": str(ledger.PERPETUAL_FEE)},
        "funding": {"oracle_delta": "0", "payment_error_usdc": "0"},
        "risk": {"mark_eta": "0"}, "minimum_order_notional_usdc": "10",
        "margin": {"maintenance_fraction": "1/20", "first_tier_limit_usdc": "20000000"}}
    economic_path = state.root / "economic.json"
    economic_path.write_text(json.dumps(economic))
    state.policy.update(schema=band.SELECTED_LEVERAGE_POLICY, market="HYPE", portfolios=deepcopy(portfolios),
        scenarios=deepcopy(scenarios), observation_offset_ns=offset, economic_policy=source.pin(economic_path),
        mark_eta="0", code_pins=[])
    path = state.root / "policy.json"
    path.write_text(json.dumps(state.policy))
    state.policy_pin = source.pin(path)
    state.study = state.reload()
    return economic


class TwoTimesBandTests(unittest.TestCase):
    def setUp(self):
        self.fixture = fixtures.BandRecoveryTests(methodName="runTest")
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.economic = configure_comparison(self.fixture)

    @property
    def state(self):
        return self.fixture.fixture

    def signal(self, price):
        initial = self.fixture.observe()
        self.assertEqual(initial["errors"], [])
        self.state.clock.advance(ledger.HOUR_NS)
        self.fixture.price = F(price)
        report = self.fixture.observe()
        self.assertEqual(report["executions"], [])
        return report

    def load_policy(self):
        economic_path = self.state.root / "economic.json"
        economic_path.write_text(json.dumps(self.economic))
        self.state.policy["economic_policy"] = source.pin(economic_path)
        path = self.state.root / "policy.json"
        path.write_text(json.dumps(self.state.policy))
        return observe.load_policy(path)

    def test_registered_four_portfolios_enter_from_shared_sources_and_replay(self):
        policy, reference = self.load_policy()
        self.state.study = observe.Study(self.state.root, policy, reference)
        report = self.fixture.observe()
        self.assertEqual(report["errors"], [])
        self.assertEqual(set(report["phases"].values()), {"open"})
        self.assertEqual(len(report["executions"]), 1)
        entries = {}
        for name, model in self.state.study.models.items():
            value = model["ledger"]
            leverage = 2 if name.startswith("band_two_thirds") else 1
            self.assertEqual(value.selected_leverage, leverage)
            self.assertEqual(value.margin_mode, ledger.MARKED_LEVERAGE)
            self.assertEqual(value.initial_margin_fraction, F(1, leverage))
            self.assertEqual(value.initial_spot_cash + value.initial_derivative_cash, 10000)
            self.assertEqual(len(value.trades), 2)
            self.assertEqual(ledger.from_dict(ledger.to_dict(value)), value)
            entries[name] = value.trades[1].quantity
        self.assertGreater(entries["band_two_thirds_base"], entries["band50_base"])
        self.assertEqual(self.state.reload().models, self.state.study.models)
        self.fixture.restart()
        repeated = self.fixture.observe()
        self.assertEqual(repeated["executions"], [])

    def test_selected_rule_triggers_candidate_while_band50_holds(self):
        report = self.signal(85)
        self.assertEqual(report["errors"], [])
        for name, model in self.state.study.models.items():
            if name.startswith("band_two_thirds"):
                self.assertEqual(model["rebalance"]["direction"], "reduce")
                boundary = self.state.clock.wall_ns // ledger.HOUR_NS * ledger.HOUR_NS
                self.assertEqual(model["rebalance"]["due_at_ns"], boundary + ledger.HOUR_NS + self.state.policy["observation_offset_ns"])
            else:
                self.assertIsNone(model["rebalance"])
        self.state.clock.advance(ledger.HOUR_NS)
        self.fixture.observe()
        for name, model in self.state.study.models.items():
            self.assertIsNone(model["rebalance"])
            self.assertEqual(len(model["ledger"].trades), 4 if name.startswith("band_two_thirds") else 2)
        self.assertEqual(self.state.reload().models, self.state.study.models)

    def test_two_times_increase_retains_transfers_and_spot_after_failed_hedge(self):
        self.signal(45)
        self.state.clock.advance(ledger.HOUR_NS)
        self.fixture.observe({"second_book": OSError("missing hedge")})
        for model in self.state.study.models.values():
            self.assertEqual(len(model["ledger"].transfers), 1)
            self.assertEqual(len(model["ledger"].trades), 3)
            self.assertEqual(model["rebalance"]["stage"], "hedge")
        self.fixture.restart()
        self.fixture.observe()
        for model in self.state.study.models.values():
            self.assertEqual(len(model["ledger"].transfers), 1)
            self.assertEqual(len(model["ledger"].trades), 4)
            value = model["ledger"]
            balance = ledger.balances(value)
            equity = balance.derivative_cash_without_funding + balance.short_entry_notional - balance.short_quantity * self.fixture.price
            self.assertGreaterEqual(equity, balance.short_quantity * self.fixture.price * value.initial_margin_fraction)
        self.assertEqual(self.state.reload().models, self.state.study.models)

    def test_two_times_partial_cover_and_sale_recover_exactly(self):
        self.signal(95)
        self.state.clock.advance(ledger.HOUR_NS)
        targets = {name: F(model["rebalance"]["target_short"]) for name, model in self.state.study.models.items()}
        def partial(payload, now):
            body = self.fixture.book(payload, now)
            body["levels"][1][0]["sz"] = "2"
            body["levels"][0][0]["sz"] = "1"
            return body
        self.fixture.observe({"first_book": partial, "second_book": partial})
        for model in self.state.study.models.values():
            self.assertIsNotNone(model["rebalance"])
            self.assertEqual(band.sale_debt(model["ledger"], model["rebalance"]), F(1))
        self.fixture.restart()
        self.fixture.observe()
        for name, model in self.state.study.models.items():
            self.assertIsNone(model["rebalance"])
            self.assertEqual(ledger.balances(model["ledger"]).short_quantity, targets[name])
        self.assertEqual(self.state.reload().models, self.state.study.models)

    def test_prospective_close_overrides_both_targets_without_new_exposure(self):
        self.signal(45)
        effective = self.state.clock.wall_ns + 100_000_000
        self.state.study.append("close_amendment", {"effective_at_ns": effective, "reason": "Prospective test close"}, self.state.clock)
        self.state.clock.advance(ledger.HOUR_NS)
        report = self.fixture.observe()
        self.assertEqual(set(report["phases"].values()), {"closed"})
        for model in self.state.study.models.values():
            self.assertEqual(len(model["ledger"].transfers), 0)
            self.assertIsNone(model["rebalance"])
            self.assertEqual(ledger.balances(model["ledger"]).short_quantity, 0)
        self.assertEqual(self.state.reload().models, self.state.study.models)

    def test_policy_binds_leverage_rules_costs_and_capital(self):
        for field, changed in (("selected_leverage", 3), ("target_fraction", "3/4"),
                               ("spot_cash", "7000"), ("margin_mode", ledger.MARKED_MARGIN)):
            with self.subTest(field=field):
                policy = deepcopy(self.state.policy)
                economic = deepcopy(self.economic)
                self.state.policy["portfolios"]["band_two_thirds_base"][field] = changed
                self.economic["portfolios"]["band_two_thirds_base"][field] = changed
                with self.assertRaises(ValueError):
                    self.load_policy()
                self.state.policy, self.economic = policy, economic
        self.state.policy["scenarios"]["band_two_thirds_base"] = "0"
        self.economic["costs"]["adverse_per_fill"]["band_two_thirds_base"] = "0"
        with self.assertRaisesRegex(ValueError, "comparison_cost_mismatch"):
            self.load_policy()

    def test_policy_binds_economic_fee_risk_and_minimum_declarations(self):
        for section, key, changed in (("costs", "spot_fee", "0"), ("funding", "oracle_delta", "1/100"),
                                      ("risk", "mark_eta", "1/100"), ("margin", "maintenance_fraction", "1/10")):
            original = deepcopy(self.economic)
            self.economic[section][key] = changed
            with self.subTest(section=section), self.assertRaises(ValueError):
                self.load_policy()
            self.economic = original
        self.economic["minimum_order_notional_usdc"] = "1"
        with self.assertRaisesRegex(ValueError, "minimum_order_mismatch"):
            self.load_policy()

    def test_legacy_policy_cannot_silently_select_new_comparison(self):
        self.state.policy["schema"] = "hyperliquid-carry-forward-policy-v2"
        with self.assertRaises(ValueError):
            self.load_policy()

    def test_existing_v2_still_uses_original_margin_and_rule(self):
        legacy = fixtures.BandRecoveryTests(methodName="runTest")
        legacy.setUp()
        try:
            legacy.fixture.policy["schema"] = "hyperliquid-carry-forward-policy-v2"
            legacy.fixture.study = legacy.fixture.reload()
            legacy.entered()
            for name, model in legacy.study.models.items():
                self.assertEqual(model["ledger"].margin_mode, ledger.MARKED_MARGIN)
                self.assertEqual(model["ledger"].selected_leverage, 1)
                self.assertEqual(ledger.to_dict(model["ledger"])["schema"], "hyperliquid-carry-ledger-v3")
            self.assertEqual(legacy.fixture.reload().models, legacy.study.models)
        finally:
            legacy.doCleanups()

    def signal_fixture(self):
        boundary = self.state.clock.wall_ns // ledger.HOUR_NS * ledger.HOUR_NS
        value = ledger.Ledger(F(5000), F(5000), market="HYPE", margin_mode=ledger.MARKED_LEVERAGE, selected_leverage=2)
        stamp = boundary - ledger.HOUR_NS + 1
        value = ledger.apply_trade(value, ledger.Trade("spot", "spot", "buy", stamp, F(100), F(50), F(50), F(0), market="HYPE"))
        value = ledger.apply_trade(value, ledger.Trade("short", "perpetual", "sell", stamp + 1, F(100), F(50), F(50), F(0), F(50), "HYPE"))
        value = ledger.merge_funding(value, (ledger.FundingEvent(boundary - ledger.HOUR_NS, F(0), None, None, boundary - ledger.HOUR_NS, market="HYPE"),))
        model = {"ledger": value, "phase": "open", "rebalance": None, "last_signal_boundary": -1, "insolvent": False}
        study = SimpleNamespace(policy=self.state.policy, instrument=instrument("HYPE"), models={"band_two_thirds_base": model})
        now = boundary + self.state.policy["observation_offset_ns"] + 1
        manifest = {"completed": {"wall_ns": now}, "records": {}}
        return study, manifest, boundary, now

    def test_candidate_band_equalities_hold_and_target_uses_two_thirds_nav(self):
        study, manifest, boundary, now = self.signal_fixture()
        path = self.state.root / "policy.json"
        for close in (F(50), F(75), F(100)):
            row = {"t": (boundary - ledger.HOUR_NS) // source.MILLISECOND_NS, "c": str(close)}
            manifest["records"] = {name: {"parsed": {"completed_rows": [row]}} for name in ("spot_candles", "perpetual_candles")}
            decision = band.signal_decisions(study, manifest, path, now)["band_two_thirds_base"]
            if close in (F(50), F(75)):
                self.assertIsNone(decision["target"])
            else:
                self.assertEqual(decision["target"]["target_short"], F("66.66"))

    def test_joint_increase_sizing_matches_independent_one_and_two_times_enumeration(self):
        for leverage in (1, 2):
            value = ledger.Ledger(F(5000), F(5000), market="HYPE", margin_mode=ledger.MARKED_LEVERAGE, selected_leverage=leverage)
            value = ledger.merge_funding(value, (ledger.FundingEvent(0, F(0), None, None, 0, market="HYPE"),))
            value = ledger.apply_trade(value, ledger.Trade("spot", "spot", "buy", 1, F(100), F(50), F(50), F(0), market="HYPE"))
            value = ledger.apply_trade(value, ledger.Trade("short", "perpetual", "sell", 2, F(100), F(50), F(50), F(0), F(50), "HYPE"))
            for mark, ask, bid in ((F(25), F(25), F(25)), (F(40), F(40), F("39.9")), (F(60), F(60), F(60))):
                spot = Book(((ask - 1, F(1000)),), ((ask, F(1000)),))
                perpetual = Book(((bid, F(1000)),), ((bid + 1, F(1000)),))
                target = F(200)
                expected = F(0)
                equity = F(10000) - F(100) * mark
                for lots in range(1, 10001):
                    extra = F(lots, 100)
                    units = extra / (F(1) - F(7, 10000)) * 100
                    gross = F((units.numerator + units.denominator - 1) // units.denominator, 100)
                    cash_moved = gross * ask
                    new_equity = equity - cash_moved - extra * bid * F(9, 20000) + extra * (bid - mark)
                    if (equity - cash_moved >= F(100) * mark / leverage
                            and new_equity >= (F(100) + extra) * mark / leverage):
                        expected = extra
                actual = band.plan_increase(value, target, spot, perpetual, mark, 3, F(0))
                with self.subTest(leverage=leverage, mark=mark):
                    self.assertEqual(actual["additional_short"], expected)

    def test_insolvent_v3_episode_renews_zero_target_without_new_price_or_funding(self):
        study, manifest, boundary, now = self.signal_fixture()
        model = study.models["band_two_thirds_base"]
        model["insolvent"] = True
        decision = band.signal_decisions(study, manifest, self.state.root / "policy.json", now)["band_two_thirds_base"]
        self.assertEqual(decision["target"]["target_short"], 0)
        self.assertEqual(decision["target"]["direction"], "reduce")
        self.assertTrue(decision["target"]["insolvent"])
        study.policy = {**study.policy, "schema": "hyperliquid-carry-forward-policy-v2"}
        study.policy["portfolios"] = {"band_two_thirds_base": {"strategy": "band50"}}
        legacy = band.signal_decisions(study, manifest, self.state.root / "policy.json", now)["band_two_thirds_base"]
        self.assertEqual(legacy["status"], "insolvent_episode")
        self.assertIsNone(legacy["target"])


if __name__ == "__main__":
    unittest.main()
