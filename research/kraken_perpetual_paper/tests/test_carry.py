from dataclasses import FrozenInstanceError, replace
from fractions import Fraction as F
import unittest

from research.kraken_perpetual_paper import carry as c


HOUR = c.HOUR_NS


def book(bid='99999', ask='100001', quantity='100'):
    return c.Book(((F(bid), F(quantity)),), ((F(ask), F(quantity)),))


def open_fixture(**kwargs):
    initial = c.CarryLedger(F(5000), F(5000))
    return c.open_carry(initial, book(), book(), F(100000), HOUR, **kwargs)


class BookTests(unittest.TestCase):
    def test_parsed_books_convert_exact_decimals(self):
        parsed = {'bids': [['99.2', '0.3']], 'asks': [['100.1', '1.2']]}
        actual = c.Book.from_parsed(parsed)
        self.assertEqual(actual.bids, ((F('99.2'), F('.3')),))
        parsed['bids'][0][1] = '500'
        self.assertEqual(actual.bids[0][1], F('.3'))

    def test_parsed_float_rejected(self):
        with self.assertRaises(ValueError):
            c.Book.from_parsed({'bids': [[99.2, '1']], 'asks': [['100', '1']]})

    def test_invalid_parsed_envelope_rejected(self):
        for parsed in (None, [], {}, {'bids': [['99', '1']]}):
            with self.subTest(parsed=parsed), self.assertRaises(ValueError):
                c.Book.from_parsed(parsed)

    def test_books_require_sorted_positive_exact_uncrossed_sides(self):
        bad = [
            ((), ((F(100), F(1)),)),
            (((F(100), F(1)),), ((F(100), F(1)),)),
            (((F(99), F(1)), (F(99), F(2))), ((F(100), F(1)),)),
            (((F(98), F(1)), (F(99), F(2))), ((F(100), F(1)),)),
            (((F(99), F(1)),), ((F(101), F(1)), (F(100), F(1)))),
            (((F(99), F(0)),), ((F(100), F(1)),)),
            (((99.0, F(1)),), ((F(100), F(1)),)),
        ]
        for bids, asks in bad:
            with self.subTest(bids=bids, asks=asks), self.assertRaises(ValueError):
                c.Book(bids, asks)

    def test_multilevel_buy_and_sell_vwap_and_fee(self):
        depth = c.Book(((F(99), F(1)), (F(95), F(2))),
                       ((F(101), F(1)), (F(105), F(2))))
        buy = c.quote_book(depth, 'BTCUSD', 'buy', F(2), F('.01'), F('.02'), HOUR)
        sell = c.quote_book(depth, 'PF_XBTUSD', 'sell', F(2), F('.01'), F('.02'), HOUR)
        self.assertEqual(buy.raw_price, F(103))
        self.assertEqual(sell.raw_price, F(97))
        self.assertEqual(buy.executed_price, F(103) * F('1.01'))
        self.assertEqual(sell.executed_price, F(97) * F('.99'))
        self.assertEqual(buy.fee_usd, F(2) * F(103) * F('1.01') * F('.02'))

    def test_exact_depth_boundary_and_shortfall(self):
        depth = book(quantity='.1')
        fill = c.quote_book(depth, 'BTCUSD', 'buy', F('.1'), F(0), F(0), HOUR)
        self.assertEqual(fill.quantity, F('.1'))
        with self.assertRaises(c.InsufficientDepth):
            c.quote_book(depth, 'BTCUSD', 'buy', F('.10000001'), F(0), F(0), HOUR)

    def test_invalid_quote_side_quantity_and_rate(self):
        for side, quantity, adverse, fee in [
            ('hold', F(1), F(0), F(0)), ('buy', F(0), F(0), F(0)),
            ('sell', F(1), F(1), F(0)), ('buy', F(1), F(0), F(-1)),
        ]:
            with self.subTest(side=side, quantity=quantity), self.assertRaises(ValueError):
                c.quote_book(book(), 'BTCUSD', side, quantity, adverse, fee, HOUR)


class EntryTests(unittest.TestCase):
    def test_default_fee_inclusive_lot_and_separate_wallets(self):
        ledger, fills = open_fixture(adverse=F('.0005'))
        spot, perpetual = fills
        quantity = ledger.position.quantity
        self.assertEqual(quantity % c.LOT, 0)
        self.assertEqual(ledger.spot_cash, F(5000) - spot.gross_usd - spot.fee_usd)
        self.assertEqual(ledger.derivative_cash, F(5000) - perpetual.fee_usd)
        self.assertEqual(spot.fee_rate, F('.008'))
        self.assertEqual(perpetual.fee_rate, F('.0005'))
        self.assertEqual(spot.quantity, perpetual.quantity)
        self.assertGreaterEqual(ledger.derivative_cash, perpetual.gross_usd)
        self.assertLessEqual(c.marked_leverage(ledger, F(100000)), 1)
        self.assertEqual(ledger.position.entry_perpetual_mark, F(100000))

    def test_marked_constraint_can_bind_before_fill_notional(self):
        ledger, _ = c.open_carry(c.CarryLedger(F(5000), F(5000)), book('99', '100'),
                                book('80', '81'), F(100), HOUR, spot_fee=F(0), perpetual_fee=F(0))
        self.assertEqual(ledger.position.quantity, (F(5000, 120) // c.LOT) * c.LOT)
        self.assertLessEqual(c.marked_leverage(ledger, F(100)), 1)

    def test_above_mark_bid_preserves_funded_notional(self):
        ledger, fills = c.open_carry(c.CarryLedger(F(5000), F(5000)), book('99', '100'),
                                    book('150', '151'), F(100), HOUR,
                                    spot_fee=F(0), perpetual_fee=F(0))
        self.assertEqual(ledger.position.quantity, (F(5000, 150) // c.LOT) * c.LOT)
        self.assertGreaterEqual(ledger.derivative_cash, fills[1].gross_usd)

    def test_above_mark_bid_large_fee_cannot_make_entry_cash_negative(self):
        ledger, fills = c.open_carry(c.CarryLedger(F(5000), F(5000)), book('999', '1000'),
                                    book('1000000', '1000001'), F(100), HOUR,
                                    spot_fee=F(0), perpetual_fee=F('.9'))
        self.assertGreaterEqual(ledger.derivative_cash, 0)
        self.assertLessEqual(fills[1].gross_usd + fills[1].fee_usd, F(5000))
        self.assertLessEqual(c.marked_leverage(ledger, F(100)), 1)

    def test_different_side_depths_limit_shared_quantity(self):
        initial = c.CarryLedger(F(5000), F(5000))
        ledger, fills = c.open_carry(initial, book(quantity='.02'), book(quantity='.01'), F(100000), HOUR)
        self.assertEqual(ledger.position.quantity, F('.01'))
        self.assertEqual(tuple(fill.quantity for fill in fills), (F('.01'), F('.01')))

    def test_multilevel_quantity_matches_exhaustive_lot_search(self):
        spot = c.Book(((F(99), F(2)),), ((F(100), F('.006')), (F(130), F('.02'))))
        perpetual = c.Book(((F(120), F('.005')), (F(70), F('.02'))), ((F(121), F(2)),))
        initial = c.CarryLedger(F(2), F(2))
        adverse, spot_fee, perp_fee, mark = F('.0025'), F('.008'), F('.0005'), F(110)
        feasible = []
        for lots in range(1, 251):
            quantity = lots * c.LOT
            first = c.quote_book(spot, 'BTCUSD', 'buy', quantity, adverse, spot_fee, HOUR)
            second = c.quote_book(perpetual, 'PF_XBTUSD', 'sell', quantity, adverse, perp_fee, HOUR)
            if (first.gross_usd + first.fee_usd <= initial.spot_cash
                    and second.gross_usd + second.fee_usd <= initial.derivative_cash
                    and 2 * quantity * mark - second.gross_usd + second.fee_usd <= initial.derivative_cash):
                feasible.append(quantity)
        ledger, _ = c.open_carry(initial, spot, perpetual, mark, HOUR, adverse=adverse)
        self.assertEqual(ledger.position.quantity, max(feasible))

    def test_below_lot_and_minimum_notional_return_original_ledger(self):
        for initial, price in [(c.CarryLedger(F(0), F(5000)), '100000'),
                               (c.CarryLedger(F('.49'), F(5000)), '100')]:
            current, fills = c.open_carry(initial, book(str(F(price) - 1), price), book(), F(100000), HOUR)
            self.assertIs(current, initial)
            self.assertEqual(fills, ())

    def test_entry_requires_flat_state_and_funded_derivative_wallet(self):
        opened, _ = open_fixture()
        for ledger in (opened, c.CarryLedger(F(5000), F(-1))):
            with self.assertRaises(ValueError):
                c.open_carry(ledger, book(), book(), F(100000), HOUR)

    def test_position_and_ledger_validation(self):
        opened, _ = open_fixture()
        with self.assertRaises(FrozenInstanceError):
            opened.spot_cash = F(2)
        with self.assertRaises(ValueError):
            replace(opened.position, quantity=F('.00001'))
        with self.assertRaises(ValueError):
            replace(opened.position, funding_accrued_until_ns=HOUR - 1)
        with self.assertRaises(ValueError):
            c.CarryLedger(1.0, F(2))

    def test_backdated_reentry_rejected_and_same_clock_reentry_allowed(self):
        opened, _ = open_fixture()
        closed, _ = c.close_carry(opened, book(), book(), HOUR)
        with self.assertRaisesRegex(ValueError, 'precedes prior fills'):
            c.open_carry(closed, book(), book(), F(100000), HOUR - 1)
        reopened, fills = c.open_carry(closed, book(), book(), F(100000), HOUR)
        self.assertEqual(reopened.position.opened_at_ns, HOUR)
        self.assertEqual(len(fills), 2)

    def test_fill_history_clocks_and_position_entry_are_consistent(self):
        opened, _ = open_fixture()
        invalid_clock = replace(opened.fills[0], timestamp_ns=True)
        with self.assertRaises(ValueError):
            replace(opened, fills=(invalid_clock, opened.fills[1]))
        earlier_fill = replace(opened.fills[1], timestamp_ns=HOUR - 1)
        with self.assertRaisesRegex(ValueError, 'chronological'):
            replace(opened, fills=(opened.fills[0], earlier_fill))
        with self.assertRaisesRegex(ValueError, 'entry must match'):
            replace(opened, position=replace(opened.position, opened_at_ns=HOUR - 1))


class FundingTests(unittest.TestCase):
    def test_positive_short_funding_and_exact_partial_nanoseconds(self):
        ledger, _ = open_fixture()
        period = c.FundingPeriod(HOUR, F('.123456789'))
        updated, change = c.accrue_short(ledger, period, HOUR + 123456789)
        expected = ledger.position.quantity * period.absolute_usd_per_btc_hour * F(123456789, HOUR)
        self.assertEqual(change, expected)
        self.assertEqual(updated.derivative_cash, ledger.derivative_cash + expected)
        self.assertEqual(updated.cumulative_funding, expected)
        self.assertEqual(updated.position.funding_accrued_until_ns, HOUR + 123456789)
        self.assertEqual(updated.spot_cash, ledger.spot_cash)
        self.assertEqual(updated.fills, ledger.fills)

    def test_negative_funding_can_reduce_cash_below_zero(self):
        ledger, _ = open_fixture()
        updated, change = c.accrue_short(ledger, c.FundingPeriod(HOUR, F(-1000000000)), 2 * HOUR)
        self.assertLess(change, 0)
        self.assertLess(updated.derivative_cash, 0)
        self.assertLess(c.margin_headroom(updated, F(100000), F('.005')), 0)

    def test_repeated_endpoint_is_exact_noop_with_missing_rate(self):
        ledger, _ = open_fixture()
        updated, change = c.accrue_short(ledger, None, HOUR)
        self.assertIs(updated, ledger)
        self.assertEqual(change, 0)

    def test_missing_rate_preserves_input(self):
        ledger, _ = open_fixture()
        before = ledger
        with self.assertRaises(c.MissingFundingRate) as raised:
            c.accrue_short(ledger, None, HOUR + 1)
        self.assertEqual(raised.exception.period_start_ns, HOUR)
        self.assertEqual(ledger, before)

    def test_partial_updates_equal_single_full_hour(self):
        ledger, _ = open_fixture()
        period = c.FundingPeriod(HOUR, F('-2.3'))
        partial, first = c.accrue_short(ledger, period, HOUR + HOUR // 3)
        final, second = c.accrue_short(partial, period, 2 * HOUR)
        single, total = c.accrue_short(ledger, period, 2 * HOUR)
        self.assertEqual(final, single)
        self.assertEqual(first + second, total)

    def test_bad_funding_intervals_rejected(self):
        ledger, _ = open_fixture()
        for period, end in [(c.FundingPeriod(0, F(1)), HOUR + 1),
                            (c.FundingPeriod(HOUR, F(1)), HOUR - 1),
                            (c.FundingPeriod(HOUR, F(1)), 2 * HOUR + 1)]:
            with self.assertRaises(ValueError):
                c.accrue_short(ledger, period, end)

    def test_flat_funding_is_noop(self):
        ledger = c.CarryLedger(F(5000), F(5000))
        current, amount = c.accrue_short(ledger, None, HOUR)
        self.assertIs(current, ledger)
        self.assertEqual(amount, 0)


class CloseTests(unittest.TestCase):
    def test_four_fill_exact_cashflow_identity(self):
        opened, entries = open_fixture(adverse=F('.0025'))
        funded, funding = c.accrue_short(opened, c.FundingPeriod(HOUR, F(13)), 2 * HOUR)
        closed, exits = c.close_carry(funded, book('109990', '110010'), book('109950', '110050'),
                                      2 * HOUR, adverse=F('.0025'))
        quantity = opened.position.quantity
        all_fills = entries + exits
        basis_pnl = quantity * (entries[1].raw_price - entries[0].raw_price
                                - exits[1].raw_price + exits[0].raw_price)
        fees = sum((fill.fee_usd for fill in all_fills), F(0))
        adverse_cost = sum((abs(fill.executed_price - fill.raw_price) * quantity for fill in all_fills), F(0))
        self.assertEqual(c.equity(closed), F(10000) + basis_pnl + funding - fees - adverse_cost)
        self.assertIsNone(closed.position)
        self.assertEqual(closed.fills, all_fills)
        self.assertEqual(closed.cumulative_funding, funding)

    def test_close_requires_funding_cursor_at_close(self):
        ledger, _ = open_fixture()
        with self.assertRaisesRegex(ValueError, 'Settle funding'):
            c.close_carry(ledger, book(), book(), HOUR + 1)

    def test_missing_second_close_leg_preserves_both_wallets(self):
        ledger, _ = open_fixture()
        before = ledger
        with self.assertRaises(c.InsufficientDepth):
            c.close_carry(ledger, book(), book(quantity='.0001'), HOUR)
        self.assertEqual(ledger, before)
        self.assertEqual(len(ledger.fills), 2)

    def test_missing_first_close_leg_preserves_state(self):
        ledger, _ = open_fixture()
        with self.assertRaises(c.InsufficientDepth):
            c.close_carry(ledger, book(quantity='.0001'), book(), HOUR)
        self.assertIsNotNone(ledger.position)

    def test_close_below_spot_minimum_remains_unresolved(self):
        ledger, _ = open_fixture()
        with self.assertRaisesRegex(ValueError, 'minimum notional'):
            c.close_carry(ledger, book('.01', '.02'), book(), HOUR)

    def test_spot_cash_cannot_fund_derivative_close(self):
        ledger, _ = open_fixture()
        ledger = replace(ledger, spot_cash=F(100000000))
        with self.assertRaisesRegex(ValueError, 'Derivative wallet'):
            c.close_carry(ledger, book(), book('9999999', '10000000'), HOUR)

    def test_flat_close_rejected(self):
        with self.assertRaises(ValueError):
            c.close_carry(c.CarryLedger(F(5000), F(5000)), book(), book(), HOUR)


class MarginTests(unittest.TestCase):
    def setUp(self):
        self.ledger = c.CarryLedger(F(0), F(100), c.CarryPosition(F(1), F(100), F(100), F(100), HOUR, HOUR))

    def test_equity_and_headroom_decrease_when_short_mark_rises(self):
        self.assertEqual(c.derivative_equity(self.ledger, F(120)), F(80))
        self.assertEqual(c.equity(self.ledger, F(120), F(120)), F(200))
        self.assertEqual(c.margin_headroom(self.ledger, F(120), F('.25')), F(55))
        self.assertEqual(c.marked_leverage(self.ledger, F(120)), F(3, 2))

    def test_critical_mark_has_zero_headroom(self):
        mark = c.critical_mark(self.ledger, F('.25'))
        self.assertEqual(mark, F(175))
        self.assertEqual(c.margin_headroom(self.ledger, mark, F('.25')), F(0))

    def test_high_attainment_and_funding_timing_are_explicit(self):
        whole = c.margin_envelope(self.ledger, F(100), F(200), F(100), F(0), F('.25'))
        partial = c.margin_envelope(self.ledger, F(100), F(200), F(100), F(0), F('.25'),
                                    high_attained_while_held=False)
        self.assertEqual(whole.minimum_headroom_lower, F(-25))
        self.assertEqual(whole.minimum_headroom_upper, F(-25))
        self.assertEqual(whole.status, 'maintenance_breached_under_mark_and_funding_assumptions')
        self.assertEqual(partial.minimum_headroom_upper, F(75))
        self.assertEqual(partial.status, 'unknown_intrahour_funding_and_high_timing')

    def test_signed_funding_envelopes(self):
        positive = c.margin_envelope(self.ledger, F(100), F(160), F(110), F(50), F('.25'))
        negative = c.margin_envelope(self.ledger, F(100), F(160), F(110), F(-50), F('.25'))
        self.assertEqual(positive.minimum_headroom_lower, F(15))
        self.assertEqual(negative.minimum_headroom_lower, F(-35))
        self.assertEqual(positive.status, 'clear_under_mark_and_funding_assumptions')
        self.assertEqual(negative.status, 'unknown_intrahour_funding_and_high_timing')

    def test_threshold_and_insolvent_leverage(self):
        envelope = c.margin_envelope(self.ledger, F(100), F(175), F(100), F(0), F('.25'))
        self.assertEqual(envelope.status, 'maintenance_threshold_reached')
        self.assertIsNone(c.marked_leverage(self.ledger, F(200)))

    def test_bad_margin_inputs_rejected(self):
        for high, funding, attained in [(F(90), F(0), True), (F(100), 0.0, True), (F(100), F(0), 1)]:
            with self.assertRaises(ValueError):
                c.margin_envelope(self.ledger, F(100), high, F(100), funding, F('.25'),
                                  high_attained_while_held=attained)

    def test_flat_values(self):
        ledger = c.CarryLedger(F(5000), F(4000))
        self.assertEqual(c.equity(ledger), F(9000))
        self.assertEqual(c.margin_headroom(ledger, F(100), F('.25')), F(4000))
        self.assertIsNone(c.critical_mark(ledger, F('.25')))
        self.assertEqual(c.marked_leverage(ledger, F(100)), F(0))


if __name__ == '__main__':
    unittest.main()
