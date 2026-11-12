from copy import deepcopy
from dataclasses import replace
from fractions import Fraction as F
import json
from types import SimpleNamespace
import unittest

from research.hyperliquid_carry import ledger as l
from research.kraken_perpetual_paper.carry import Book


HOUR = l.HOUR_NS
LOT = F("0.01")


def fill(operation, leg, side, stamp, quantity, price, mark=None):
    return l.Trade(operation, leg, side, stamp, F(quantity), F(price), F(price),
                   F(0), None if mark is None else F(mark), "HYPE")


def entered():
    ledger = l.Ledger(market="HYPE", margin_mode=l.MARKED_MARGIN)
    ledger = l.apply_trade(ledger, fill("spot", "spot", "buy", HOUR + 10, 100, 50))
    ledger = l.apply_trade(ledger, fill("short", "perpetual", "sell", HOUR + 11, 100, 50, 50))
    return l.merge_funding(ledger, (l.FundingEvent(HOUR, F(0), None, None, HOUR + 12,
                                                 market="HYPE"),))


def transfer(operation, stamp, amount, mark=25, direction="derivative_to_spot"):
    return l.Transfer(operation, direction, stamp, F(amount),
                      None if mark is None else F(mark), "HYPE")


class TransferTests(unittest.TestCase):
    def test_transfer_preserves_total_cash_and_historical_balances(self):
        ledger = entered()
        before = l.balances(ledger)
        movement = transfer("withdraw", HOUR + 20, 2500)
        after = l.apply_transfer(ledger, movement)
        current = l.balances(after)
        self.assertEqual(l.balances(after, HOUR + 19), before)
        self.assertEqual(current.spot_cash, F(2500))
        self.assertEqual(current.derivative_cash_without_funding, F(2500))
        self.assertEqual(current.spot_quantity, before.spot_quantity)
        self.assertEqual(current.short_quantity, before.short_quantity)
        self.assertEqual(after.initial_spot_cash + after.initial_derivative_cash, 10000)
        self.assertIs(l.apply_transfer(after, movement), after)
        returned = l.apply_transfer(after, transfer("deposit", HOUR + 21, 2500,
                                                   direction="spot_to_derivative"))
        self.assertEqual(l.balances(returned), before)

    def test_unrealized_gains_can_support_signed_derivative_cash(self):
        ledger = entered()
        for index, (price, additional) in enumerate(((25, 100), (F("12.5"), 200),
                                                    (F("6.25"), 400))):
            stamp = HOUR + 20 + index * 3
            ledger = l.apply_transfer(ledger, transfer(f"withdraw-{index}", stamp, 2500, price))
            ledger = l.apply_trade(ledger, fill(f"buy-{index}", "spot", "buy", stamp + 1,
                                                additional, price))
            ledger = l.apply_trade(ledger, fill(f"hedge-{index}", "perpetual", "sell", stamp + 2,
                                                additional, price, price))
            balance = l.balances(ledger)
            equity = (balance.derivative_cash_without_funding + balance.short_entry_notional
                      - balance.short_quantity * price)
            self.assertEqual(equity, balance.short_quantity * price)
            self.assertEqual(balance.spot_cash + balance.spot_quantity * price + equity, 10000)
        self.assertEqual(balance.derivative_cash_without_funding, -2500)
        self.assertEqual(balance.short_quantity, 800)
        self.assertEqual(l.from_dict(json.loads(json.dumps(l.to_dict(ledger)))), ledger)

    def test_withdrawal_uses_marked_equity_and_accepts_exact_equality(self):
        ledger = entered()
        accepted = l.apply_transfer(ledger, transfer("equal", HOUR + 20, 5000))
        self.assertEqual(l.balances(accepted).derivative_cash_without_funding, 0)
        with self.assertRaisesRegex(ValueError, "marked one-times"):
            l.apply_transfer(ledger, transfer("too-much", HOUR + 20, F("5000.000001")))
        with self.assertRaisesRegex(ValueError, "funded spot cash"):
            l.apply_transfer(ledger, transfer("unfunded", HOUR + 20, 1,
                                              direction="spot_to_derivative"))

    def test_deposit_remains_possible_with_unknown_negative_funding(self):
        ledger = l.apply_transfer(entered(), transfer("withdraw", HOUR + 20, 100))
        event = l.FundingEvent(2 * HOUR + 1, F("-0.01"), None, None, 2 * HOUR + 2,
                               market="HYPE")
        ledger = l.merge_funding(ledger, (event,))
        with self.assertRaises(l.UnresolvedFunding):
            l.apply_transfer(ledger, transfer("pending", 2 * HOUR + 3, 1))
        after = l.apply_transfer(ledger, transfer("deposit", 2 * HOUR + 3, 100,
                                                  direction="spot_to_derivative"))
        self.assertEqual(l.balances(after).derivative_cash_without_funding, 5000)

    def test_pending_positive_oracle_uses_zero_lower_cash(self):
        ledger = entered()
        event = l.FundingEvent(2 * HOUR + 1, F("0.01"), None, None, 2 * HOUR + 2,
                               market="HYPE")
        ledger = l.merge_funding(ledger, (event,))
        l.apply_transfer(ledger, transfer("equal", 2 * HOUR + 3, 5000))
        with self.assertRaisesRegex(ValueError, "marked one-times"):
            l.apply_transfer(ledger, transfer("assumed-income", 2 * HOUR + 3, 5001))

    def test_negative_completed_payment_reduces_transfer_capacity(self):
        ledger = entered()
        event = l.FundingEvent(2 * HOUR + 1, F("-0.01"), F(40), F(50),
                               3 * HOUR, market="HYPE")
        current_hour = l.FundingEvent(3 * HOUR, F(0), None, None, 3 * HOUR, market="HYPE")
        ledger = l.merge_funding(ledger, (event, current_hour))
        l.apply_transfer(ledger, transfer("equal", 3 * HOUR + 1, 4950))
        with self.assertRaisesRegex(ValueError, "marked one-times"):
            l.apply_transfer(ledger, transfer("too-much", 3 * HOUR + 1, 4951))
        with self.assertRaises(l.UnresolvedFunding):
            l.apply_transfer(ledger, transfer("future-evidence", 2 * HOUR + 2, 1))

    def test_operation_ids_and_mixed_clocks_are_global(self):
        ledger = entered()
        with self.assertRaisesRegex(ValueError, "Operation ID"):
            l.apply_transfer(ledger, transfer("short", HOUR + 20, 1))
        with self.assertRaisesRegex(ValueError, "distinct clock"):
            l.apply_transfer(ledger, transfer("equal-time", HOUR + 11, 1))
        moved = l.apply_transfer(ledger, transfer("withdraw", HOUR + 20, 1))
        with self.assertRaisesRegex(ValueError, "Operation ID"):
            l.apply_trade(moved, fill("withdraw", "spot", "buy", HOUR + 21, LOT, 25))
        with self.assertRaisesRegex(ValueError, "distinct clock"):
            l.apply_trade(moved, fill("same-time", "spot", "buy", HOUR + 20, LOT, 25))
        with self.assertRaisesRegex(ValueError, "distinct chronological"):
            replace(ledger, transfers=(transfer("same-time", HOUR + 11, 1),))
        with self.assertRaisesRegex(ValueError, "Operation ID"):
            l.apply_transfer(moved, replace(moved.transfers[0], amount=F(2)))

    def test_invalid_transfer_and_market_inputs_rejected(self):
        valid = transfer("withdraw", HOUR + 20, 1)
        for changes in ({"operation_id": ""}, {"amount": F(0)}, {"amount": 1.0},
                        {"timestamp_ns": -1}, {"direction": "external"},
                        {"mark": None}, {"mark": 0.1}):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                replace(valid, **changes)
        with self.assertRaisesRegex(ValueError, "ledger market"):
            l.apply_transfer(entered(), replace(valid, market="BTC"))
        with self.assertRaisesRegex(ValueError, "margin mode"):
            l.Ledger(margin_mode="unknown")

    def test_v3_requires_explicit_mode_market_and_exact_transfer_values(self):
        ledger = l.apply_transfer(entered(), transfer("withdraw", HOUR + 20, 1))
        encoded = l.to_dict(ledger)
        self.assertEqual(encoded["schema"], "hyperliquid-carry-ledger-v3")
        self.assertEqual(encoded["margin_mode"], l.MARKED_MARGIN)
        self.assertEqual(l.from_dict(encoded), ledger)
        for key in ("market", "margin_mode", "transfers"):
            changed = deepcopy(encoded)
            del changed[key]
            with self.subTest(key=key), self.assertRaises((ValueError, KeyError)):
                l.from_dict(changed)
        for changes in ({"amount": 1}, {"market": "BTC"}):
            changed = deepcopy(encoded)
            changed["transfers"][0].update(changes)
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                l.from_dict(changed)
        changed = deepcopy(encoded)
        del changed["transfers"][0]["market"]
        with self.assertRaises(ValueError):
            l.from_dict(changed)

    def test_old_schema_cannot_silently_discard_transfer_or_margin_fields(self):
        for market in ("BTC", "HYPE"):
            for fields in ({"transfers": []}, {"margin_mode": l.MARKED_MARGIN}):
                encoded = l.to_dict(l.Ledger(market=market))
                encoded.update(fields)
                with self.subTest(market=market, fields=fields), self.assertRaises(ValueError):
                    l.from_dict(encoded)

    def test_marked_mode_preserves_legacy_guard_choice(self):
        ledger = entered()
        ledger = l.apply_transfer(ledger, transfer("withdraw", HOUR + 20, 2500))
        ledger = l.apply_trade(ledger, fill("new-spot", "spot", "buy", HOUR + 21, 100, 25))
        trade = fill("new-short", "perpetual", "sell", HOUR + 22, 100, 25, 25)
        l.apply_trade(ledger, trade)
        with self.assertRaisesRegex(ValueError, "one-times"):
            l.apply_trade(replace(ledger, margin_mode=l.LEGACY_MARGIN), trade)

    def test_marked_hedge_is_maximal_and_respects_incremental_cap(self):
        ledger = entered()
        ledger = l.apply_transfer(ledger, transfer("withdraw", HOUR + 20, 2500))
        ledger = l.apply_trade(ledger, fill("new-spot", "spot", "buy", HOUR + 21, 100, 25))
        book = Book(((F(25), F(500)),), ((F("25.01"), F(500)),))
        hedge = l.hedge_trade(ledger, book, F(25), HOUR + 22, "hedge")
        self.assertEqual(hedge.quantity, F("99.95"))
        l.apply_trade(ledger, hedge)
        with self.assertRaisesRegex(ValueError, "one-times"):
            l.apply_trade(ledger, replace(hedge, quantity=hedge.quantity + LOT))
        capped = l.hedge_trade(ledger, book, F(25), HOUR + 22, "capped", max_quantity=F(10))
        self.assertEqual(capped.quantity, 10)
        self.assertIsNone(l.hedge_trade(ledger, book, F(25), HOUR + 22, "zero", max_quantity=F(0)))

    def test_marked_hedge_can_use_unrealized_equity_after_signed_cash_transfer(self):
        ledger = entered()
        ledger = l.apply_transfer(ledger, transfer("withdraw", HOUR + 20, 7500, mark=F("12.5")))
        ledger = l.apply_trade(ledger, fill("new-spot", "spot", "buy", HOUR + 21, 600, F("12.5")))
        book = Book(((F("12.5"), F(1000)),), ((F("12.51"), F(1000)),))
        self.assertEqual(l.balances(ledger).derivative_cash_without_funding, -2500)
        self.assertIsNone(l.hedge_trade(ledger, book, F("12.5"), HOUR + 22, "unfunded"))
        # A further price decrease creates marked headroom without changing cash.
        cheaper = Book(((F(5), F(1000)),), ((F("5.01"), F(1000)),))
        hedge = l.hedge_trade(ledger, cheaper, F(5), HOUR + 22, "funded")
        self.assertEqual(hedge.quantity, F("299.86"))
        l.apply_trade(ledger, hedge)

    def test_initial_plan_marked_constraint_matches_exhaustive_sizes(self):
        spot_book = Book(((F("49.99"), F(100)),), ((F(50), F(100)),))
        perp_book = Book(((F(75), F(100)),), ((F(76), F(100)),))
        ledger = l.Ledger(F(20), F(10), market="HYPE", margin_mode=l.MARKED_MARGIN)
        plan = l.plan_entry(ledger, spot_book, perp_book, F(50), 1)
        feasible = []
        for lots in range(1, 41):
            spot = l.quote_trade(spot_book, "spot", "buy", lots * LOT, 1, "spot", market="HYPE")
            quantity = ((spot.quantity - spot.fee_amount) // LOT) * LOT
            try:
                state = l.apply_trade(ledger, spot)
                if quantity:
                    hedge = l.quote_trade(perp_book, "perpetual", "sell", quantity, 2,
                                          "hedge", mark=F(50), market="HYPE")
                    l.apply_trade(state, hedge)
            except ValueError:
                continue
            feasible.append(spot.quantity)
        self.assertEqual(plan["gross_spot_quantity"], max(feasible))

    def test_empty_execution_sides_return_zero_plans_and_no_fills(self):
        liquid = Book(((F(49), F(100)),), ((F(50), F(100)),))
        no_bids = SimpleNamespace(bids=(), asks=liquid.asks)
        no_asks = SimpleNamespace(bids=liquid.bids, asks=())
        ledger = l.Ledger(market="HYPE", margin_mode=l.MARKED_MARGIN)
        for spot, perpetual in ((no_asks, liquid), (liquid, no_bids), (no_asks, no_bids)):
            with self.subTest(spot=spot, perpetual=perpetual):
                plan = l.plan_entry(ledger, spot, perpetual, F(50), 1)
                self.assertEqual(plan["gross_spot_quantity"], 0)
                self.assertEqual(plan["planned_hedge_quantity"], 0)
        self.assertIsNone(l.spot_buy_trade(ledger, no_asks, F(1), 1, "empty-spot"))
        self.assertIsNone(l.hedge_trade(entered(), no_bids, F(50), HOUR + 20, "empty-hedge"))
        self.assertEqual(l._hedge_upper_bound(l.balances(ledger), F(5000), no_bids,
                                               F(50), F(0), F(1), "HYPE", l.MARKED_MARGIN), 0)


if __name__ == "__main__":
    unittest.main()
