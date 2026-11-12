from copy import deepcopy
from fractions import Fraction as F
import json
from pathlib import Path
import tempfile
import unittest

from research.hyperliquid_carry import observe, source


class BandPolicyTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        portfolios, scenarios = {}, {}
        for strategy, cash in (("band50", (5000, 5000)), ("fixed25", (2500, 7500))):
            for scenario, adverse in (("base", "1/2000"), ("stress", "1/400")):
                name = strategy + "_" + scenario
                portfolios[name] = {"strategy": strategy, "spot_cash": str(cash[0]),
                    "derivative_cash": str(cash[1]), "margin_mode": "marked_one_times"}
                scenarios[name] = adverse
        self.economic = {"market": "HYPE", "portfolios": portfolios,
            "observation_offset_ns": 27 * 60 * 1_000_000_000,
            "allocation_rule": {"target": "1/2", "lower": "1/3", "upper": "2/3", "delay_hours": 1},
            "costs": {"adverse_per_fill": scenarios}}
        self.policy = {"schema": "hyperliquid-carry-forward-policy-v2", "market": "HYPE",
            "portfolios": deepcopy(portfolios), "scenarios": deepcopy(scenarios), "code_pins": [],
            "observation_offset_ns": self.economic["observation_offset_ns"]}

    def load(self):
        economic = self.root / "economic.json"
        economic.write_text(json.dumps(self.economic))
        self.policy["economic_policy"] = source.pin(economic)
        path = self.root / "policy.json"
        path.write_text(json.dumps(self.policy))
        return observe.load_policy(path)

    def test_registered_comparison_loads_four_funded_alternatives(self):
        policy, reference = self.load()
        study = observe.Study(self.root, policy, reference)
        self.assertEqual(len(study.models), 4)
        for model in study.models.values():
            value = model["ledger"]
            self.assertEqual(value.initial_spot_cash + value.initial_derivative_cash, F(10000))
            self.assertEqual(value.margin_mode, "marked_one_times")

    def test_portfolio_cash_is_bound_to_economic_policy(self):
        self.policy["portfolios"]["band50_base"]["spot_cash"] = "6000"
        with self.assertRaisesRegex(ValueError, "portfolios_mismatch"):
            self.load()

    def test_economic_and_runtime_cannot_jointly_change_declared_allocation(self):
        for document in (self.policy, self.economic):
            document["portfolios"]["fixed25_base"]["spot_cash"] = "3000"
        with self.assertRaisesRegex(ValueError, "allocation_mismatch"):
            self.load()

    def test_schedule_is_bound_and_requires_exact_nonnegative_offset(self):
        for offset in (-1, True, 3_600_000_000_000):
            self.policy["observation_offset_ns"] = offset
            with self.assertRaisesRegex(ValueError, "invalid_observation_offset"):
                self.load()
        self.policy["observation_offset_ns"] = 0
        with self.assertRaisesRegex(ValueError, "schedule_mismatch"):
            self.load()

    def test_cost_scenarios_are_economically_bound(self):
        self.policy["scenarios"]["band50_stress"] = "0"
        with self.assertRaisesRegex(ValueError, "scenarios_mismatch"):
            self.load()

    def test_frozen_allocation_rule_must_match_implementation(self):
        self.economic["allocation_rule"]["delay_hours"] = 0
        with self.assertRaisesRegex(ValueError, "allocation_rule_mismatch"):
            self.load()

    def test_legacy_policy_cannot_silently_enable_portfolio_override(self):
        self.policy["schema"] = "hyperliquid-carry-forward-policy-v1"
        with self.assertRaisesRegex(ValueError, "require_policy_v2"):
            self.load()


if __name__ == "__main__":
    unittest.main()
