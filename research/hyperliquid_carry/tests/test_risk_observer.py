import unittest

from research.hyperliquid_carry import capture, observe
from research.hyperliquid_carry.tests import test_observe as observe_fixtures
from research.hyperliquid_carry.tests.test_source import perpetual_metadata


class ObserverRiskTimingTests(unittest.TestCase):
    def setUp(self):
        self.fixture = observe_fixtures.ObserveTests(methodName="runTest")
        self.fixture.setUp()
        self.addCleanup(self.fixture.tearDown)

    def test_failed_execution_mark_after_valuation_quote_is_reported_immediately(self):
        fixture = self.fixture
        fixture.entered()
        effective = fixture.clock.wall_ns + 100_000_000
        fixture.study.append("close_amendment", {
            "effective_at_ns": effective, "reason": "Prospective synthetic exit",
        }, fixture.clock)
        fixture.clock.advance(200_000_000)
        original_trades = fixture.study.models["base"]["ledger"].trades
        high_mark = perpetual_metadata()
        high_mark[1][0]["markPx"] = "10000"

        def failed_book(payload, now_ms):
            fixture.clock.advance(6_000_000_000)
            raise OSError("Execution book unavailable")

        def failed_execution(output, decision, **kwargs):
            fetcher = observe_fixtures.Fetcher(fixture.clock, {
                "context_before": high_mark, "first_book": failed_book,
            })
            return capture.capture_execution(output, decision, fetcher=fetcher, **kwargs)

        _, report = observe.observe(
            fixture.study, clock=fixture.clock,
            decision_capture=fixture.capture_decision,
            execution_capture=failed_execution,
        )
        self.assertEqual(fixture.study.models["base"]["ledger"].trades, original_trades)
        self.assertEqual(len(report["executions"]), 2)
        risk = report["risk"]["base"]
        quote_time = report["current"]["quote_at_ns"]
        crossings = [row for row in risk["lower_bound_crossings"]
                     if row["origin"] == "retained_mark_sample"]
        self.assertTrue(crossings)
        self.assertTrue(all(row["timestamp_ns"] > quote_time for row in crossings))
        self.assertEqual(risk["at_ns"], report["created_wall_ns"])
        self.assertGreater(risk["at_ns"], quote_time)
        self.assertIsNone(risk["current_mark_sample"])
        self.assertFalse(risk["conditional_survival_supported"])
        self.assertEqual(fixture.reload().mark_observations, fixture.study.mark_observations)


if __name__ == "__main__":
    unittest.main()
