from copy import deepcopy
from dataclasses import replace
from fractions import Fraction as F
import json
import unittest

from research.hyperliquid_carry import ledger as l
from research.kraken_perpetual_paper.carry import Book, InsufficientDepth


HOUR = l.HOUR_NS


def book(bid="70000", ask="70010", depth="10"):
    return Book(((F(bid), F(depth)),), ((F(ask), F(depth)),))


SPOT = book("70000", "70010")
PERP = book("70100", "70110")


def entered(quantity=F("0.05"), short_quantity=None):
    ledger = l.Ledger()
    spot = l.quote_trade(SPOT, "spot", "buy", quantity, HOUR + 10, "entry-spot")
    ledger = l.apply_trade(ledger, spot)
    if short_quantity is None:
        short_quantity = ((quantity * (1 - l.SPOT_FEE)) // l.LOT) * l.LOT
    short = l.quote_trade(PERP, "perpetual", "sell", short_quantity,
                          HOUR + 11, "entry-short", mark=F(70110))
    ledger = l.apply_trade(ledger, short)
    return l.merge_funding(ledger, (l.FundingEvent(HOUR + 1, F("0.00001"), None, None, HOUR + 2),))


def payment(rate="0.00001", lower="69000", upper="71000", available=3 * HOUR + 1):
    return l.FundingEvent(2 * HOUR + 1, F(rate),
                          None if lower is None else F(lower),
                          None if upper is None else F(upper), available)


class LedgerTests(unittest.TestCase):
    def test_spot_buy_fee_is_base_and_sale_fee_is_quote(self):
        ledger = entered()
        balance = l.balances(ledger)
        spot = ledger.trades[0]
        self.assertEqual(spot.fee_asset, "UBTC")
        self.assertEqual(balance.spot_cash, F(5000) - spot.notional)
        self.assertEqual(balance.spot_quantity, F("0.049965"))
        sell = l.quote_trade(SPOT, "spot", "sell", F("0.01"), HOUR + 12, "sale")
        after = l.balances(l.apply_trade(ledger, sell))
        self.assertEqual(sell.fee_asset, "USDC")
        self.assertEqual(after.spot_cash, balance.spot_cash + sell.notional * (1 - l.SPOT_FEE))
        self.assertEqual(after.spot_quantity, balance.spot_quantity - sell.quantity)

    def test_vwap_then_adverse_then_outward_integer_rounding(self):
        depth = Book(((F("100.9"), F(1)), (F("100.1"), F(1))),
                     ((F("101.1"), F(1)), (F("101.9"), F(1))))
        buy = l.quote_trade(depth, "spot", "buy", F(2), 1, "buy", F("0.0005"))
        sell = l.quote_trade(depth, "perpetual", "sell", F(2), 2, "sell", F("0.0005"))
        self.assertEqual(buy.raw_price, F("101.5"))
        self.assertEqual(sell.raw_price, F("100.5"))
        self.assertEqual(buy.price, F(102))
        self.assertEqual(sell.price, F(100))
        self.assertEqual(buy.fee_amount, buy.quantity * l.SPOT_FEE)
        self.assertEqual(sell.fee_amount, sell.quantity * sell.price * l.PERPETUAL_FEE)

    def test_decision_plan_funds_both_wallets_and_retains_fee_dust(self):
        ledger = l.Ledger()
        plan = l.plan_entry(ledger, SPOT, PERP, F(70110), HOUR + 10, F("0.0005"))
        spot = l.spot_buy_trade(ledger, SPOT, plan["gross_spot_quantity"], HOUR + 11, "spot", F("0.0005"))
        ledger = l.apply_trade(ledger, spot)
        short = l.hedge_trade(ledger, PERP, F(70110), HOUR + 12, "short", F("0.0005"))
        ledger = l.apply_trade(ledger, short)
        balance = l.balances(ledger)
        self.assertEqual(short.quantity, plan["planned_hedge_quantity"])
        self.assertGreaterEqual(balance.spot_cash, 0)
        self.assertLess(balance.spot_quantity - balance.short_quantity, l.LOT)
        self.assertGreaterEqual(min(l._short_headrooms(l.balances(replace(ledger, trades=ledger.trades[:-1])), F(0), short).values()), 0)

    def test_actual_spot_is_clamped_to_frozen_target_cash_and_depth(self):
        ledger = l.Ledger()
        dear = book("100000", "100001")
        trade = l.spot_buy_trade(ledger, dear, F("0.08"), 1, "spot")
        self.assertEqual(trade.quantity, F("0.04999"))
        shallow = book(depth="0.001")
        trade = l.spot_buy_trade(ledger, shallow, F("0.08"), 1, "spot")
        self.assertEqual(trade.quantity, F("0.001"))
        trade = l.spot_buy_trade(ledger, SPOT, F("0.002"), 1, "spot")
        self.assertEqual(trade.quantity, F("0.002"))

    def test_failed_second_leg_preserves_first_leg_after_restart(self):
        spot = l.quote_trade(SPOT, "spot", "buy", F("0.05"), HOUR + 10, "spot")
        ledger = l.apply_trade(l.Ledger(), spot)
        before = l.to_dict(ledger)
        with self.assertRaises(InsufficientDepth):
            l.quote_trade(book(depth="0.001"), "perpetual", "sell", F("0.04996"), HOUR + 11, "short")
        restarted = l.from_dict(json.loads(json.dumps(before)))
        self.assertEqual(restarted, ledger)
        self.assertEqual(l.balances(restarted).spot_quantity, F("0.049965"))
        self.assertEqual(l.balances(restarted).short_quantity, 0)

    def test_fresh_mark_clamps_hedge_and_keeps_unhedged_spot(self):
        ledger = l.apply_trade(l.Ledger(), l.quote_trade(SPOT, "spot", "buy", F("0.05"), 1, "spot"))
        short = l.hedge_trade(ledger, PERP, F(150000), 2, "short")
        after = l.apply_trade(ledger, short)
        self.assertLess(short.quantity, F("0.04996"))
        self.assertGreater(l.balances(after).spot_quantity - short.quantity, l.LOT)
        too_much = replace(short, quantity=short.quantity + l.LOT)
        with self.assertRaisesRegex(ValueError, "one-times"):
            l.apply_trade(ledger, too_much)

    def test_sell_integer_price_steps_do_not_break_greatest_funded_size(self):
        spot = l.quote_trade(book("0.9", "1", "100"), "spot", "buy", F(100), 1, "spot")
        ledger = l.apply_trade(l.Ledger(), spot)
        stepped = Book(((F(100), F("55.52780")), (F(99), F(100))), ((F(101), F(100)),))
        short = l.hedge_trade(ledger, stepped, F(90), 2, "short")
        expected = (F(5000) / (F(90) + l.PERPETUAL_FEE * 99) // l.LOT) * l.LOT
        self.assertEqual(short.quantity, expected)
        self.assertGreater(short.quantity, F("55.52780"))
        self.assertEqual(short.price, F(99))
        l.apply_trade(ledger, short)

    def test_partial_cover_realizes_proportional_entry_basis(self):
        ledger = entered()
        before = l.balances(ledger)
        cover = l.quote_trade(book("69990", "70000"), "perpetual", "buy", F("0.01"), HOUR + 12, "cover")
        after = l.balances(l.apply_trade(ledger, cover))
        removed = before.short_entry_notional * cover.quantity / before.short_quantity
        self.assertEqual(after.short_entry_notional, before.short_entry_notional - removed)
        self.assertEqual(after.derivative_cash_without_funding,
                         before.derivative_cash_without_funding + removed - cover.notional - cover.fee_amount)

    def test_losing_cover_preserves_negative_derivative_cash_and_separate_wallet_risk(self):
        ledger = entered()
        held = l.balances(ledger).short_quantity
        cover = l.quote_trade(book("199990", "200000"), "perpetual", "buy", held, HOUR + 12, "cover")
        ledger = l.apply_trade(ledger, cover)
        balance = l.balances(ledger)
        self.assertLess(balance.derivative_cash_without_funding, 0)
        value = l.liquidation_value(ledger, SPOT, None, None, HOUR + 13)
        self.assertGreater(value["cash_lower"], 0)
        self.assertLess(value["maintenance_headroom_lower"], 0)
        self.assertEqual(value["balances"].short_quantity, 0)

    def test_close_with_unknown_funding_then_reconcile_actual_event_membership(self):
        ledger = entered()
        held = l.balances(ledger).short_quantity
        cover = l.quote_trade(PERP, "perpetual", "buy", held, 2 * HOUR + 1, "cover")
        closed = l.apply_trade(ledger, cover)
        self.assertFalse(l.funding_summary(closed, 2 * HOUR + 2)["resolved"])
        reconciled = l.merge_funding(closed, (payment(),))
        summary = l.funding_summary(reconciled, 2 * HOUR + 2, evidence_at_ns=3 * HOUR + 1)
        self.assertTrue(summary["resolved"])
        self.assertEqual(summary["payments"][0]["quantity"], held)
        self.assertEqual(l.balances(reconciled).short_quantity, 0)
        self.assertEqual(reconciled.trades, closed.trades)

    def test_historical_quote_matures_with_later_evidence_without_mutating_fills(self):
        ledger = l.merge_funding(entered(), (payment(),))
        stamp = 2 * HOUR + 10
        pending = l.liquidation_value(ledger, SPOT, PERP, F(70110), stamp)
        matured = l.liquidation_value(ledger, SPOT, PERP, F(70110), stamp, evidence_at_ns=3 * HOUR + 1)
        self.assertIsNone(pending["cash_lower"])
        self.assertIsNotNone(matured["cash_lower"])
        self.assertEqual(pending["spot_exit"], matured["spot_exit"])
        self.assertEqual(pending["perpetual_cover"], matured["perpetual_cover"])
        with self.assertRaisesRegex(ValueError, "Evidence time"):
            l.funding_summary(ledger, stamp, stamp - 1)

    def test_opening_at_funding_timestamp_does_not_earn_that_payment(self):
        ledger = entered()
        short = ledger.trades[-1]
        exact_open = l.FundingEvent(short.timestamp_ns, F("0.01"), F(70000), F(70000), short.timestamp_ns)
        ledger = replace(ledger, funding_events=(exact_open,))
        summary = l.funding_summary(ledger, short.timestamp_ns + 1)
        self.assertEqual(summary["cash_lower"], 0)
        self.assertEqual(summary["payments"], [])

    def test_negative_funding_orders_bounds_and_retains_payment_error(self):
        event = replace(payment(rate="-0.00001"), payment_error_usdc=F("0.02"))
        ledger = l.merge_funding(entered(), (event,))
        summary = l.funding_summary(ledger, 2 * HOUR + 2, 3 * HOUR + 1)
        quantity = l.balances(ledger).short_quantity
        self.assertEqual(summary["cash_lower"], quantity * event.rate * event.oracle_upper - event.payment_error_usdc)
        self.assertEqual(summary["cash_upper"], quantity * event.rate * event.oracle_lower + event.payment_error_usdc)

    def test_zero_rate_has_no_oracle_dependency(self):
        event = replace(payment(rate="0", lower=None, upper=None), payment_error_usdc=F("0.02"))
        summary = l.funding_summary(l.merge_funding(entered(), (event,)), 2 * HOUR + 2, 3 * HOUR + 1)
        self.assertTrue(summary["resolved"])
        self.assertEqual((summary["cash_lower"], summary["cash_upper"]), (F("-0.02"), F("0.02")))

    def test_positive_pending_oracle_provides_lower_bound_for_retry(self):
        ledger = entered(short_quantity=F("0.02"))
        event = replace(payment(lower=None, upper=None, available=2 * HOUR + 2), payment_error_usdc=F("0.02"))
        ledger = l.merge_funding(ledger, (event,))
        summary = l.funding_summary(ledger, 2 * HOUR + 3)
        self.assertFalse(summary["resolved"])
        self.assertTrue(summary["lower_bound_resolved"])
        self.assertEqual(summary["cash_lower"], F("-0.02"))
        self.assertIsNone(summary["cash_upper"])
        short = l.hedge_trade(ledger, PERP, F(70110), 2 * HOUR + 3, "retry")
        self.assertIsNotNone(short)
        l.apply_trade(ledger, short)

    def test_negative_pending_oracle_has_upper_bound_and_blocks_new_risk(self):
        ledger = entered(short_quantity=F("0.02"))
        event = replace(payment(rate="-0.00001", lower=None, upper=None, available=2 * HOUR + 2), payment_error_usdc=F("0.02"))
        ledger = l.merge_funding(ledger, (event,))
        summary = l.funding_summary(ledger, 2 * HOUR + 3)
        self.assertIsNone(summary["cash_lower"])
        self.assertEqual(summary["cash_upper"], F("0.02"))
        with self.assertRaises(l.UnresolvedFunding):
            l.hedge_trade(ledger, PERP, F(70110), 2 * HOUR + 3, "retry")
        cover = l.quote_trade(PERP, "perpetual", "buy", F("0.02"), 2 * HOUR + 3, "cover")
        l.apply_trade(ledger, cover)

    def test_missing_event_blocks_new_short_even_with_identified_positive_terms(self):
        ledger = entered(short_quantity=F("0.02"))
        with self.assertRaises(l.UnresolvedFunding):
            l.hedge_trade(ledger, PERP, F(70110), 2 * HOUR + 3, "retry")

    def test_oracle_revisions_union_intervals_and_never_double_count(self):
        original = payment()
        revised = replace(original, oracle_lower=F(68000), oracle_upper=F(72000), available_at_ns=4 * HOUR)
        ledger = l.merge_funding(entered(), (original, revised))
        earlier = l.funding_summary(ledger, 2 * HOUR + 2, 3 * HOUR + 1)
        later = l.funding_summary(ledger, 2 * HOUR + 2, 4 * HOUR)
        self.assertEqual(len(later["payments"]), 1)
        self.assertLess(later["cash_lower"], earlier["cash_lower"])
        self.assertGreater(later["cash_upper"], earlier["cash_upper"])
        self.assertEqual(later["payments"][0]["oracle_lower"], F(68000))

    def test_conflicting_rate_or_native_timestamp_is_explicitly_unresolved(self):
        original = payment()
        for conflicting in (replace(original, rate=F("0.00002")), replace(original, timestamp_ns=original.timestamp_ns + 1)):
            with self.subTest(event=conflicting):
                ledger = l.merge_funding(entered(), (original, conflicting))
                summary = l.funding_summary(ledger, 2 * HOUR + 3, 3 * HOUR + 1)
                self.assertEqual(summary["unknown_hours"][0]["reason"], "conflicting_event")
                self.assertIsNone(summary["cash_lower"])
                self.assertIsNone(summary["cash_upper"])

    def test_exact_funding_recapture_is_idempotent_and_keeps_first_availability(self):
        event = payment()
        ledger = l.merge_funding(entered(), (event,))
        self.assertIs(l.merge_funding(ledger, (replace(event, available_at_ns=4 * HOUR),)), ledger)
        earlier = replace(event, available_at_ns=3 * HOUR)
        merged = l.merge_funding(ledger, (earlier,))
        self.assertEqual(len(merged.funding_events), 2)
        self.assertEqual(merged.funding_events[-1], earlier)

    def test_exact_trade_retry_is_idempotent_conflict_rejected(self):
        ledger = entered()
        self.assertIs(l.apply_trade(ledger, ledger.trades[0]), ledger)
        with self.assertRaisesRegex(ValueError, "conflicts"):
            l.apply_trade(ledger, replace(ledger.trades[0], price=F(70011)))

    def test_replay_roundtrip_retains_exact_fills_evidence_and_immutable_balances(self):
        ledger = l.merge_funding(entered(), (payment(),))
        decoded = l.from_dict(json.loads(json.dumps(l.to_dict(ledger))))
        self.assertEqual(decoded, ledger)
        self.assertEqual(l.balances(decoded), l.balances(ledger))
        self.assertEqual(l.funding_summary(decoded, 2 * HOUR + 2, 3 * HOUR + 1),
                         l.funding_summary(ledger, 2 * HOUR + 2, 3 * HOUR + 1))

    def test_loading_rejects_inexact_values_duplicate_ids_and_reversed_clocks(self):
        encoded = l.to_dict(entered())
        for value in (0.05, True, "nan", "1/0"):
            malformed = deepcopy(encoded)
            malformed["trades"][0]["quantity"] = value
            with self.subTest(value=value), self.assertRaises((ValueError, ZeroDivisionError)):
                l.from_dict(malformed)
        for field, value in (("operation_id", "entry-spot"), ("timestamp_ns", HOUR + 9)):
            malformed = deepcopy(encoded)
            malformed["trades"][1][field] = value
            with self.subTest(field=field), self.assertRaises(ValueError):
                l.from_dict(malformed)

    def test_sizing_rejects_past_timestamp_and_valuation_uses_past_inventory(self):
        ledger = entered()
        for sizing in (
            lambda: l.plan_entry(ledger, SPOT, PERP, F(70110), HOUR + 9),
            lambda: l.spot_buy_trade(ledger, SPOT, F("0.001"), HOUR + 9, "past"),
            lambda: l.hedge_trade(ledger, PERP, F(70110), HOUR + 9, "past"),
        ):
            with self.assertRaisesRegex(ValueError, "precedes"):
                sizing()
        before = l.liquidation_value(ledger, None, None, None, HOUR + 9)
        self.assertEqual(before["cash_lower"], F(10000))
        self.assertEqual(before["dust_quantity"], 0)

    def test_flat_valuation_requires_no_source_or_funding_observation(self):
        value = l.liquidation_value(l.Ledger(), None, None, None, 4 * HOUR)
        self.assertEqual(value["cash_pnl_lower"], 0)
        self.assertEqual(value["maintenance_requirement"], 0)
        self.assertEqual(value["maintenance_headroom_lower"], F(5000))

    def test_complete_hedge_needs_no_new_funding_or_mark_for_empty_retry(self):
        self.assertIsNone(l.hedge_trade(entered(), None, None, 4 * HOUR, "empty-retry"))

    def test_closed_cash_can_reconcile_while_dust_quote_is_unavailable(self):
        ledger = entered()
        balance = l.balances(ledger)
        ledger = l.apply_trade(ledger, l.quote_trade(PERP, "perpetual", "buy", balance.short_quantity, HOUR + 12, "cover"))
        ledger = l.apply_trade(ledger, l.quote_trade(SPOT, "spot", "sell", (balance.spot_quantity // l.LOT) * l.LOT, HOUR + 13, "sale"))
        value = l.liquidation_value(ledger, None, None, None, 4 * HOUR)
        self.assertIsNotNone(value["cash_lower"])
        self.assertIsNone(value["dust_value"])
        self.assertEqual(value["dust_quantity"], F("0.000005"))

    def test_spot_only_valuation_has_no_derivative_mark_dependency(self):
        spot = l.quote_trade(SPOT, "spot", "buy", F("0.05"), 1, "spot")
        ledger = l.apply_trade(l.Ledger(), spot)
        value = l.liquidation_value(ledger, SPOT, None, None, 2)
        self.assertEqual(value["dust_quantity"], F("0.000005"))
        self.assertEqual(value["dust_value"], F("0.35"))
        self.assertIsNone(value["perpetual_cover"])

    def test_subminimum_partial_fill_is_recordable(self):
        trade = l.quote_trade(SPOT, "spot", "buy", l.LOT, 1, "partial-ioc")
        self.assertLess(trade.notional, 10)
        ledger = l.apply_trade(l.Ledger(), trade)
        self.assertEqual(l.balances(ledger).spot_quantity, l.LOT * (1 - l.SPOT_FEE))

    def test_overspending_overselling_overcover_and_naked_short_are_rejected(self):
        ledger = entered()
        for trade in (
            l.quote_trade(SPOT, "spot", "buy", F(1), HOUR + 12, "overspend"),
            l.quote_trade(SPOT, "spot", "sell", F(1), HOUR + 12, "oversell"),
            l.quote_trade(PERP, "perpetual", "buy", F(1), HOUR + 12, "overcover"),
            l.quote_trade(PERP, "perpetual", "sell", F(1), HOUR + 12, "naked", mark=F(70110)),
        ):
            with self.subTest(trade=trade.operation_id), self.assertRaises(ValueError):
                l.apply_trade(ledger, trade)


if __name__ == "__main__":
    unittest.main()
