from copy import deepcopy
from dataclasses import replace
from fractions import Fraction as F
import json
import unittest

from research.hyperliquid_carry import ledger as l
from research.kraken_perpetual_paper.carry import Book


HOUR = l.HOUR_NS
LOT = F("0.01")


def fill(operation, leg, side, stamp, quantity, price, mark=None, market="HYPE"):
    return l.Trade(operation, leg, side, stamp, F(quantity), F(price), F(price),
                   F(0), None if mark is None else F(mark), market)


def entered():
    ledger = l.Ledger(F(5000), F(2500), market="HYPE",
                      margin_mode=l.MARKED_LEVERAGE, selected_leverage=2)
    ledger = l.apply_trade(ledger, fill("spot", "spot", "buy", HOUR + 10, 100, 50))
    ledger = l.apply_trade(ledger, fill("short", "perpetual", "sell", HOUR + 11, 100, 50, 50))
    return l.merge_funding(ledger, (l.FundingEvent(HOUR, F(0), None, None, HOUR + 12,
                                                 market="HYPE"),))


def withdrawal(operation, stamp, amount, mark=25):
    return l.Transfer(operation, "derivative_to_spot", stamp, F(amount), F(mark), "HYPE")


class SelectedLeverageTests(unittest.TestCase):
    def test_native_integer_leverage_range_and_legacy_modes(self):
        for market, maximum in (("HYPE", 10), ("BTC", 40)):
            for leverage in range(1, maximum + 1):
                ledger = l.Ledger(market=market, margin_mode=l.MARKED_LEVERAGE,
                                  selected_leverage=leverage)
                self.assertEqual(ledger.initial_margin_fraction, F(1, leverage))
                self.assertEqual(ledger.transfer_margin_fraction, max(F(1, leverage), F(1, 10)))
            for leverage in (True, False, 2.0, F(2), "2", 0, -1, maximum + 1):
                with self.subTest(market=market, leverage=leverage), self.assertRaises(ValueError):
                    l.Ledger(market=market, margin_mode=l.MARKED_LEVERAGE,
                             selected_leverage=leverage)
        for mode in (l.LEGACY_MARGIN, l.MARKED_MARGIN):
            with self.assertRaisesRegex(ValueError, "One-times"):
                l.Ledger(margin_mode=mode, selected_leverage=2)

    def test_v4_roundtrip_is_explicit_including_selected_one(self):
        for market in ("BTC", "HYPE"):
            for leverage in (1, 2):
                ledger = l.Ledger(market=market, margin_mode=l.MARKED_LEVERAGE,
                                  selected_leverage=leverage)
                encoded = l.to_dict(ledger)
                self.assertEqual(encoded["schema"], "hyperliquid-carry-ledger-v4")
                self.assertEqual(encoded["market"], market)
                self.assertEqual(encoded["margin_mode"], l.MARKED_LEVERAGE)
                self.assertEqual(encoded["selected_leverage"], leverage)
                self.assertEqual(encoded["transfers"], [])
                self.assertEqual(l.from_dict(json.loads(json.dumps(encoded))), ledger)
        transferred = l.apply_transfer(entered(), withdrawal("withdraw", HOUR + 20, 3750))
        self.assertEqual(l.from_dict(json.loads(json.dumps(l.to_dict(transferred)))), transferred)

    def test_persisted_leverage_cannot_be_omitted_or_silently_downgraded(self):
        encoded = l.to_dict(entered())
        for key in ("market", "margin_mode", "selected_leverage", "transfers"):
            changed = deepcopy(encoded)
            del changed[key]
            with self.subTest(key=key), self.assertRaises((KeyError, ValueError)):
                l.from_dict(changed)
        for leverage in (True, 2.0, "2", 0, 11):
            with self.subTest(leverage=leverage), self.assertRaises(ValueError):
                l.from_dict({**encoded, "selected_leverage": leverage})
        with self.assertRaises(ValueError):
            l.from_dict({**encoded, "margin_mode": l.MARKED_MARGIN})
        for legacy in (l.Ledger(), l.Ledger(market="HYPE"),
                       l.Ledger(margin_mode=l.MARKED_MARGIN)):
            old = l.to_dict(legacy)
            with self.assertRaises(ValueError):
                l.from_dict({**old, "selected_leverage": 1})
            with self.assertRaises(ValueError):
                l.from_dict({**old, "margin_mode": l.MARKED_LEVERAGE})

    def test_old_default_serialization_shapes_remain_exact(self):
        base = {"schema": "hyperliquid-carry-ledger-v1", "initial_spot_cash": "5000",
                "initial_derivative_cash": "5000", "trades": [], "funding_events": []}
        self.assertEqual(l.to_dict(l.Ledger()), base)
        self.assertEqual(l.to_dict(l.Ledger(market="HYPE")),
                         {**base, "schema": "hyperliquid-carry-ledger-v2", "market": "HYPE"})
        self.assertEqual(l.to_dict(l.Ledger(margin_mode=l.MARKED_MARGIN)),
                         {**base, "schema": "hyperliquid-carry-ledger-v3", "market": "BTC",
                          "margin_mode": l.MARKED_MARGIN, "transfers": []})

    def test_two_times_initial_margin_accepts_equality_and_rejects_extra_lot(self):
        ledger = entered()
        balance = l.balances(ledger)
        self.assertEqual(balance.derivative_cash_without_funding, 2500)
        extra_spot = fill("extra-spot", "spot", "buy", HOUR + 20, LOT, 1)
        prefunded = replace(ledger, initial_spot_cash=F(5001))
        prefunded = l.apply_trade(prefunded, extra_spot)
        with self.assertRaisesRegex(ValueError, "selected-leverage"):
            l.apply_trade(prefunded, fill("extra-short", "perpetual", "sell", HOUR + 21,
                                          LOT, 50, 50))

    def test_hedge_maximal_quantity_fees_incremental_cap_and_empty_fast_path(self):
        ledger = replace(entered(), trades=entered().trades[:1])
        book = Book(((F(50), F(1000)),), ((F(51), F(1000)),))
        trade = l.hedge_trade(ledger, book, F(50), HOUR + 20, "hedge")
        expected = (F(2500) / (F(25) + F(50) * l.PERPETUAL_FEE) // LOT) * LOT
        self.assertEqual(trade.quantity, expected)
        l.apply_trade(ledger, trade)
        with self.assertRaisesRegex(ValueError, "selected-leverage"):
            l.apply_trade(ledger, replace(trade, quantity=trade.quantity + LOT))
        self.assertEqual(l.hedge_trade(ledger, book, F(50), HOUR + 20, "cap",
                                      max_quantity=F(10)).quantity, 10)
        self.assertIsNone(l.hedge_trade(entered(), None, None, HOUR + 20, "done"))

    def test_initial_plans_match_exhaustive_exact_margin_for_36_cases(self):
        spot_book = Book(((F(49), F(1)),), ((F(50), F(1)),))
        for leverage in (1, 2, 5):
            for cash in (F(1), F(5), F(10)):
                for bid in (F("49.999"), F("50.001"), F("75.001"), F("120.001")):
                    ledger = l.Ledger(F(20), cash, market="HYPE",
                                      margin_mode=l.MARKED_LEVERAGE, selected_leverage=leverage)
                    book = Book(((bid, F(1)),), ((bid + 1, F(1)),))
                    feasible = [F(0)]
                    for lots in range(1, 41):
                        gross = lots * LOT
                        quantity = (gross * (1 - l.SPOT_FEE) // LOT) * LOT
                        price = l.outward_price(bid, "sell", "perpetual", "HYPE")
                        equity = cash + quantity * (price * (1 - l.PERPETUAL_FEE) - 50)
                        if equity >= quantity * 50 / leverage:
                            feasible.append(gross)
                    with self.subTest(leverage=leverage, cash=cash, bid=bid):
                        plan = l.plan_entry(ledger, spot_book, book, F(50), 1)
                        self.assertEqual(plan["gross_spot_quantity"], max(feasible))

    def test_two_times_withdrawal_equality_allows_signed_cash(self):
        ledger = entered()
        movement = withdrawal("withdraw", HOUR + 20, 3750)
        after = l.apply_transfer(ledger, movement)
        balance = l.balances(after)
        self.assertEqual(balance.derivative_cash_without_funding, -1250)
        self.assertEqual(balance.derivative_cash_without_funding + balance.short_entry_notional
                         - balance.short_quantity * 25, balance.short_quantity * F(25, 2))
        self.assertIs(l.apply_transfer(after, movement), after)
        with self.assertRaisesRegex(ValueError, "selected-leverage"):
            l.apply_transfer(ledger, replace(movement, amount=movement.amount + F("0.000001")))

    def test_btc_twenty_times_withdrawal_keeps_ten_percent_floor(self):
        ledger = l.Ledger(F(100000), F(5000), margin_mode=l.MARKED_LEVERAGE,
                          selected_leverage=20)
        ledger = l.apply_trade(ledger, fill("spot", "spot", "buy", HOUR + 10, 1, 100000,
                                            market="BTC"))
        ledger = l.apply_trade(ledger, fill("short", "perpetual", "sell", HOUR + 11,
                                            1, 100000, 100000, market="BTC"))
        ledger = l.merge_funding(ledger, (l.FundingEvent(HOUR, F(0), None, None, HOUR + 12),))
        move = l.Transfer("withdraw", "derivative_to_spot", HOUR + 20, F(50000), F(50000))
        self.assertEqual(ledger.initial_margin_fraction, F(1, 20))
        self.assertEqual(ledger.transfer_margin_fraction, F(1, 10))
        self.assertEqual(l.balances(l.apply_transfer(ledger, move)).derivative_cash_without_funding,
                         -45000)
        with self.assertRaisesRegex(ValueError, "selected-leverage"):
            l.apply_transfer(ledger, replace(move, amount=F(52500)))

    def test_negative_funding_uses_causal_lower_and_blocks_pending_withdrawal(self):
        event = l.FundingEvent(2 * HOUR, F("-0.01"), F(40), F(50), 2 * HOUR + 10,
                               market="HYPE")
        ledger = l.merge_funding(entered(), (event,))
        with self.assertRaises(l.UnresolvedFunding):
            l.apply_transfer(ledger, withdrawal("pending", 2 * HOUR + 9, 1))
        move = withdrawal("funded", 2 * HOUR + 10, 3700)
        after = l.apply_transfer(ledger, move)
        self.assertEqual(l.funding_summary(after, move.timestamp_ns)["cash_lower"], -50)
        with self.assertRaisesRegex(ValueError, "selected-leverage"):
            l.apply_transfer(ledger, replace(move, amount=F(3701)))
        # Reconciliation retains each withdrawal's original evidence clock.
        self.assertEqual(l.from_dict(l.to_dict(after)), after)

    def test_pending_positive_funding_does_not_finance_an_increase(self):
        event = l.FundingEvent(2 * HOUR, F("0.01"), None, None, 2 * HOUR, market="HYPE")
        ledger = l.merge_funding(entered(), (event,))
        move = withdrawal("zero-lower", 2 * HOUR + 1, 3750)
        l.apply_transfer(ledger, move)
        with self.assertRaisesRegex(ValueError, "selected-leverage"):
            l.apply_transfer(ledger, replace(move, amount=F(3751)))

    def test_existing_initial_margin_shortfall_allows_cover_and_rejects_new_short(self):
        ledger = replace(entered(), initial_spot_cash=F(5001))
        ledger = l.apply_trade(ledger, fill("extra-spot", "spot", "buy", HOUR + 20, LOT, 1))
        balance = l.balances(ledger)
        equity = balance.derivative_cash_without_funding + balance.short_entry_notional - 100 * 60
        self.assertLess(equity, 100 * 60 * ledger.initial_margin_fraction)
        self.assertGreater(equity, 100 * 60 * F(1, 20))
        with self.assertRaisesRegex(ValueError, "selected-leverage"):
            l.apply_trade(ledger, fill("new-risk", "perpetual", "sell", HOUR + 21, LOT, 60, 60))
        reduced = l.apply_trade(ledger, fill("cover", "perpetual", "buy", HOUR + 21, 50, 60, 60))
        self.assertEqual(l.balances(reduced).short_quantity, 50)


if __name__ == "__main__":
    unittest.main()
