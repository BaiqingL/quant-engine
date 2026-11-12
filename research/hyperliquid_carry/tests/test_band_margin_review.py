from fractions import Fraction as F
import json
import unittest

from research.hyperliquid_carry import ledger, source
from research.hyperliquid_carry.tests import test_band_recovery as recovery


class BandMarginReviewTests(unittest.TestCase):
    def setUp(self):
        self.fixture = recovery.BandRecoveryTests(methodName="runTest")
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        policy = self.fixture.fixture.policy
        self.name = "band50_stress"
        policy["scenarios"] = {self.name: policy["scenarios"][self.name]}
        policy["portfolios"] = {self.name: policy["portfolios"][self.name]}
        path = self.fixture.fixture.root / "policy.json"
        path.write_text(json.dumps(policy))
        self.fixture.fixture.policy_pin = source.pin(path)
        self.fixture.restart()

    def test_complete_hedge_remainder_uses_adverse_native_price_for_minimum(self):
        self.fixture.targeted("increase")

        def leave_small_remainder(payload, now_ms):
            model = self.fixture.study.models[self.name]
            remaining = F(model["rebalance"]["attempt_target"]) - ledger.balances(model["ledger"]).short_quantity
            body = self.fixture.book(payload, now_ms)
            body["levels"][0][0]["sz"] = str(remaining - F("0.20"))
            return body

        self.fixture.observe({"second_book": leave_small_remainder})
        model = self.fixture.study.models[self.name]
        self.assertEqual(F(model["rebalance"]["attempt_target"])
                         - ledger.balances(model["ledger"]).short_quantity, F("0.20"))
        before = len(model["ledger"].trades)
        self.fixture.restart()
        self.fixture.price = F("50.02")

        def funded_mark(payload, now_ms):
            body = self.fixture.metadata(payload, now_ms)
            body[1][-1]["markPx"] = "30"
            return body

        report = self.fixture.observe({"context_before": funded_mark, "context_between": funded_mark})
        self.assertEqual(report["executions"][0]["errors"], [])
        model = self.fixture.study.models[self.name]
        self.assertEqual(len(model["ledger"].trades), before)
        self.assertIsNone(model["rebalance"])
        events = [source.read_pin(reference) for reference in self.fixture.study.events]
        progress = [event["payload"][self.name] for event in events
                    if event["kind"] == "band_progress" and self.name in event["payload"]]
        self.assertEqual(progress[-1]["reason"], "remaining_hedge_below_order_minimum")
        self.assertGreater(F("0.20") * F("50.01"), 10)
        self.assertLess(F("0.20") * F("49.884"), 10)
        self.assertEqual(self.fixture.fixture.reload().models, self.fixture.study.models)


if __name__ == "__main__":
    unittest.main()
