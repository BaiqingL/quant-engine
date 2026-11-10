import unittest

from research.event_momentum.replay import ExecutionReplay, newer
from research.whale_flow.study import WhaleStudy


MARKET = ("pool", "token")


def frame(now, flag, *, market=MARKET, price=1.0, source=None, slot=None, fee=25.0):
    quote = dict(pool_address=market[0], token_address=market[1], price_usd=price,
                 liquidity_usd=400000.0, trade_fee_bps=fee,
                 updated_at_epoch=now if source is None else source,
                 slot=int(now * 10) if slot is None else slot,
                 source="SOLANA_RPC_SNAPSHOT", execution_liquidity_supported=True)
    return {market: quote}, {market: dict(quote=quote, entry=WhaleStudy._entry(quote),
                                         features={"past_300s_above_cost": flag})}


def observe(model, now, flag, **kwargs):
    quotes, entries = frame(now, flag, **kwargs)
    model.observe(now, "release1", quotes, entries)


def pending(model):
    observe(model, 100.0, False)
    observe(model, 101.0, True)


def entered():
    model = ExecutionReplay()
    pending(model)
    observe(model, 102.0, True)
    return model


class ReplayTests(unittest.TestCase):
    def test_startup_true_and_unknown_do_not_invent_crossing(self):
        model = ExecutionReplay()
        observe(model, 100.0, None)
        observe(model, 101.0, True)
        observe(model, 102.0, True)
        self.assertEqual(model.counts["observed_crossings"], 0)
        self.assertEqual(model.counts["unarmed_qualifying_receipts"], 2)
        self.assertFalse(model.orders)

    def test_missing_entry_disarms_false_state(self):
        model = ExecutionReplay()
        observe(model, 100.0, False)
        model.observe(101.0, "release1", {}, {})
        observe(model, 102.0, True)
        self.assertFalse(model.orders)

    def test_gap_without_input_does_not_preserve_expired_false_state(self):
        model = ExecutionReplay()
        observe(model, 100.0, False)
        observe(model, 105.0, True)
        self.assertFalse(model.orders)
        self.assertEqual(model.counts["armed_state_expired_during_observation_gap"], 1)
        self.assertEqual(model.counts["unarmed_qualifying_receipts"], 1)

    def test_intent_quote_never_fills_even_after_delay(self):
        model = ExecutionReplay()
        pending(model)
        observe(model, 102.0, True, source=101.0, slot=1010)
        self.assertFalse(model.positions)
        self.assertEqual(len(model.orders), 1)
        observe(model, 102.1, True)
        self.assertEqual(len(model.positions), 1)
        self.assertEqual(model.cash, 9899.55)

    def test_equal_timestamp_newer_slot_can_fill(self):
        model = ExecutionReplay()
        pending(model)
        observe(model, 102.0, True, source=101.0, slot=1011)
        self.assertEqual(len(model.positions), 1)

    def test_timestamp_or_slot_regression_is_not_new(self):
        self.assertFalse(newer({"updated_at_epoch": 100.0, "slot": 12}, (101.0, 11)))
        self.assertFalse(newer({"updated_at_epoch": 102.0, "slot": 10}, (101.0, 11)))

    def test_minimum_delay_and_repricing_at_first_valid_quote(self):
        model = ExecutionReplay()
        pending(model)
        observe(model, 101.9, True, price=2.0)
        self.assertFalse(model.positions)
        observe(model, 102.0, True, price=3.0, fee=150.0)
        position = model.positions[MARKET]
        self.assertGreater(position["entry"]["effective_price_usd"], 3.0)
        self.assertEqual(position["entry"]["fee_usd"], 1.7)
        self.assertEqual(model.cash, 9898.3)

    def test_false_or_unknown_at_first_postdelay_quote_cancels(self):
        for value in (False, None):
            with self.subTest(value=value):
                model = ExecutionReplay()
                pending(model)
                observe(model, 102.0, value)
                self.assertFalse(model.orders)
                self.assertEqual(model.counts["order_cancelled_signal"], 1)
                observe(model, 102.1, True)
                self.assertFalse(model.positions)

    def test_quote_gap_expires_order_without_cash_debit(self):
        model = ExecutionReplay()
        pending(model)
        model.observe(106.01, "release1", {}, {})
        self.assertFalse(model.orders)
        self.assertEqual(model.cash, 10000.0)
        self.assertEqual(model.counts["order_expired"], 1)

    def test_capture_clock_expires_pending_order_without_new_input(self):
        model = ExecutionReplay()
        pending(model)
        report = model.report(107.0)
        self.assertFalse(report["open_orders"])
        self.assertEqual(report["reserved_order_cash_usd"], 0)
        self.assertEqual(report["cash_usd"], 10000)
        self.assertEqual(model.report(107.0)["counts"]["order_expired"], 1)

    def test_capacity_and_tie_order_include_pending_orders(self):
        model = ExecutionReplay()
        markets = [("pool" + token, token) for token in "dcba"]
        for now, flag in ((100.0, False), (101.0, True)):
            quotes, entries = {}, {}
            for market in markets:
                q, e = frame(now, flag, market=market)
                quotes.update(q); entries.update(e)
            model.observe(now, "release1", quotes, entries)
        self.assertEqual([market[1] for market in model.orders], list("abc"))
        self.assertEqual(model.counts["crossing_blocked_capacity"], 1)
        self.assertEqual(model._reserved(), 301.35)

    def test_same_token_in_different_pool_cannot_overlap(self):
        model = ExecutionReplay()
        markets = [("pool1", "token"), ("pool2", "token")]
        for now, flag in ((100.0, False), (101.0, True)):
            pairs = [frame(now, flag, market=market) for market in markets]
            model.observe(now, "release1", {k:v for q,_ in pairs for k,v in q.items()},
                          {k:v for _,e in pairs for k,v in e.items()})
        self.assertEqual(len(model.orders), 1)
        self.assertEqual(model.counts["crossing_blocked_token_exposure"], 1)

    def test_reprice_cannot_spend_cash_reserved_for_another_order(self):
        model = ExecutionReplay()
        model.cash = 200.9
        for now, flag in ((100.0, False), (101.0, True)):
            pairs = [frame(now, flag, market=("pool" + token, token)) for token in "ab"]
            model.observe(now, "release1", {k:v for q,_ in pairs for k,v in q.items()},
                          {k:v for _,e in pairs for k,v in e.items()})
        observe(model, 102.0, True, market=("poola", "a"), fee=150)
        self.assertFalse(model.positions)
        self.assertEqual(len(model.orders), 1)
        self.assertEqual(model.counts["order_rejected_cash_at_fill"], 1)

    def test_exit_waits_for_delay_and_new_quote_without_erasing_position(self):
        model = entered()
        model.observe(1002.0, "release1", {}, {})
        self.assertEqual(len(model.positions), 1)
        observe(model, 1002.9, False)
        self.assertEqual(len(model.positions), 1)
        observe(model, 1003.0, False)
        self.assertFalse(model.positions)
        report = model.report(1003.0)
        self.assertLess(report["realized_pnl_usd"], 0)
        self.assertEqual(report["cash_usd"], round(10000 + report["realized_pnl_usd"], 2))

    def test_unavailable_overdue_exit_remains_open_and_unvalued(self):
        model = entered()
        model.observe(1100.0, "release1", {}, {})
        report = model.report(1100.0)
        self.assertEqual(len(report["open_positions"]), 1)
        self.assertIsNone(report["terminal_net_liquidation_equity_usd"])
        self.assertEqual(report["cash_usd"], 9899.55)

    def test_long_outage_does_not_forget_held_position_slot_watermark(self):
        model = entered()
        model.observe(1500.0, "release1", {}, {})
        observe(model, 1501.0, False, slot=1019)
        self.assertEqual(len(model.positions), 1)
        self.assertEqual(model.counts["execution_watermark_rejections"], 1)
        self.assertEqual(model.last_quotes[MARKET][1]["slot"], 1020)
        observe(model, 1502.0, False)
        self.assertFalse(model.positions)

    def test_conflicting_same_source_observation_does_not_replace_quote(self):
        model = entered()
        observe(model, 103.0, False, source=102.0, slot=1020, price=4)
        self.assertEqual(model.counts["execution_watermark_rejections"], 1)
        self.assertEqual(model.last_quotes[MARKET][1]["price_usd"], 1)

    def test_security_failure_intent_waits_for_executable_quote(self):
        model = entered()
        ordinary = entered()
        model.observe(103.0, "release1", {}, {}, unsafe_tokens={"token"})
        self.assertEqual(model.positions[MARKET]["exit_reason"], "security_failed")
        observe(model, 104.0, False)
        self.assertFalse(model.positions)
        observe(ordinary, 1002.0, False)
        observe(ordinary, 1003.0, False)
        security_cost = [e["result"]["exit_recorded_cost_usd"] for e in model.events if e["kind"] == "exit"][0]
        normal_cost = [e["result"]["exit_recorded_cost_usd"] for e in ordinary.events if e["kind"] == "exit"][0]
        self.assertAlmostEqual(security_cost - normal_cost, 0.47, places=2)

    def test_security_failure_escalates_existing_exit_without_restarting_delay(self):
        model = entered()
        model.observe(1002.0, "release1", {}, {})
        model.observe(1003.0, "release1", {}, {}, unsafe_tokens={"token"})
        position = model.positions[MARKET]
        self.assertEqual(position["exit_intent_at"], 1002.0)
        self.assertEqual(position["exit_reason"], "security_failed")
        quote, _ = frame(1003.1, False)
        expected = WhaleStudy._liquidation(position, quote[MARKET], slippage_bps=65.0)
        observe(model, 1003.1, False)
        self.assertFalse(model.positions)
        closed = [event for event in model.events if event["kind"] == "exit"]
        self.assertEqual(closed[0]["result"], expected)

    def test_release_halts_and_retains_open_exposure(self):
        model = entered()
        cash = model.cash
        quotes, entries = frame(103.0, False, price=3)
        model.observe(103.0, "release2", quotes, entries)
        model.observe(1100.0, "release1", quotes, entries)
        report = model.report(1100.0)
        self.assertTrue(report["halted_on_release"])
        self.assertEqual(report["cash_usd"], cash)
        self.assertEqual(len(report["open_positions"]), 1)
        self.assertIsNone(report["terminal_net_liquidation_equity_usd"])

    def test_dust_proceeds_floor_is_unresolved_not_fictitious_exit(self):
        model = entered()
        observe(model, 1002.0, False, price=0.0001)
        observe(model, 1003.0, False, price=0.00009)
        self.assertEqual(len(model.positions), 1)
        self.assertGreater(model.counts["unresolved_exit_cost_or_arithmetic"], 0)
        self.assertIsNone(model.report(1003.0)["terminal_net_liquidation_equity_usd"])

    def test_report_does_not_turn_fresh_terminal_mark_into_realized_pnl(self):
        model = entered()
        observe(model, 103.0, False, price=2)
        report = model.report(103.0)
        self.assertGreater(report["terminal_net_liquidation_equity_usd"], 10000)
        self.assertEqual(report["closed_trade_net_pnl_usd"], 0)
        self.assertEqual(report["realized_pnl_usd"], -0.45)
        self.assertEqual(len(report["open_positions"]), 1)

    def test_closed_profit_and_open_entry_fee_reconcile_separately(self):
        model = entered()
        other = ("otherpool", "othertoken")
        observe(model, 103.0, False, market=other)
        observe(model, 104.0, True, market=other)
        observe(model, 105.0, True, market=other)
        observe(model, 1002.0, False)
        observe(model, 1003.0, False)
        report = model.report(1003.0)
        self.assertEqual(len(report["open_positions"]), 1)
        self.assertEqual(report["realized_pnl_usd"], round(report["closed_trade_net_pnl_usd"] - 0.45, 2))
        self.assertEqual(report["cash_usd"], round(10000 + report["realized_pnl_usd"] - 100, 2))

    def test_regressed_clock_fails(self):
        model = ExecutionReplay()
        observe(model, 100.0, False)
        with self.assertRaisesRegex(ValueError, "regressed_replay_clock"):
            observe(model, 99.0, True)


if __name__ == "__main__":
    unittest.main()
