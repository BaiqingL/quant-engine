import unittest

from research.hyperliquid_carry import ledger as l, observe as o, source as s
from research.hyperliquid_carry.tests import test_observe as fixtures
from research.hyperliquid_carry.tests.test_source import candle, funding


class ReconcileTests(unittest.TestCase):
    def test_multiple_pending_quotes_mature_after_later_history_recovery(self):
        fixture = fixtures.ObserveTests("test_real_capture_plan_execution_and_restart_replay")
        fixture.setUp()
        self.addCleanup(fixture.tearDown)
        fixture.entered()
        original_trades = fixture.study.models["base"]["ledger"].trades

        fixture.clock.advance(l.HOUR_NS)
        first_manifest, first_path = fixture.decision("first-gap", {"funding_00": []})
        first_value = o.valuation(fixture.study, first_manifest,
                                  first_manifest["completed"]["wall_ns"], fixture.clock()["wall_ns"])
        self.assertFalse(first_value["models"]["base"]["funding"]["resolved"])
        first_report = o.publish(fixture.root / "reports/001.json", {
            "valuation_capture": s.pin(first_path), "current": first_value, "pending_quote_pins": []})

        fixture.clock.advance(l.HOUR_NS)
        second_manifest, second_path = fixture.decision("second-gap", {"funding_00": []})
        _, pending = o.reconcile_prior_quotes(fixture.study, fixture.clock()["wall_ns"])
        self.assertEqual(pending, [first_report])
        second_value = o.valuation(fixture.study, second_manifest,
                                   second_manifest["completed"]["wall_ns"], fixture.clock()["wall_ns"])
        second_report = o.publish(fixture.root / "reports/002.json", {
            "valuation_capture": s.pin(second_path), "current": second_value, "pending_quote_pins": pending})

        fixture.clock.advance(l.HOUR_NS)
        fixture.decision("recovery", {
            "funding_00": [funding(hour * s.HOUR_MS) for hour in (801, 802, 803)],
            "perpetual_candles": [candle(hour * s.HOUR_MS) for hour in (800, 801, 802, 803)],
        })
        recovered_at = fixture.clock()["wall_ns"]
        reconciled, pending = o.reconcile_prior_quotes(fixture.study, recovered_at)
        self.assertEqual(pending, [])
        self.assertEqual({row["original_report"]["sha256"] for row in reconciled},
                         {first_report["sha256"], second_report["sha256"]})
        originals = {first_report["sha256"]: first_value, second_report["sha256"]: second_value}
        for row in reconciled:
            value = row["valuation"]
            self.assertTrue(value["models"]["base"]["funding"]["resolved"])
            self.assertIsNotNone(value["models"]["base"]["cash_lower"])
            self.assertEqual(value["quote_at_ns"], originals[row["original_report"]["sha256"]]["quote_at_ns"])
            self.assertEqual(value["funding_evidence_at_ns"], recovered_at)
        self.assertFalse(s.read_pin(first_report)["current"]["models"]["base"]["funding"]["resolved"])
        self.assertEqual(fixture.study.models["base"]["ledger"].trades, original_trades)


if __name__ == "__main__":
    unittest.main()
