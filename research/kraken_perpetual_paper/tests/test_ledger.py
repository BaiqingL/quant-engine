from dataclasses import FrozenInstanceError, replace
from fractions import Fraction as F
import unittest

from research.kraken_perpetual_paper import ledger as p


SYMBOL = "PF_XBTUSD"
HOUR = p.HOUR_NS
DAY = p.DAY_NS


class PerpetualLedgerTests(unittest.TestCase):
    def open(self, *, at_ns=0, cash=F(10000), price=F(100), adverse=F(0), volume=()):
        return p.open_long(p.Ledger(cash, volume=volume), SYMBOL, price, adverse, at_ns)

    def test_every_frozen_fee_threshold_and_final_strict_boundary(self):
        previous = None
        for threshold, bps in zip(p.FUTURES_THRESHOLDS, p.FUTURES_TAKER_BPS):
            expected = F(bps) / 10000
            self.assertEqual(p.futures_taker_rate(F(threshold)), expected)
            if threshold:
                self.assertEqual(p.futures_taker_rate(F(threshold) - F(1, 10)), previous)
            previous = expected
        self.assertEqual(p.futures_taker_rate(F(5_000_000_000)), F("1.3") / 10000)
        self.assertEqual(p.futures_taker_rate(F(5_000_000_000) + F(1, 10)), F("1.25") / 10000)

    def test_volume_window_expires_exact_boundary_and_counts_prior_same_time(self):
        at = 31 * DAY
        history = (
            p.Volume(at - 30 * DAY, F(100)),
            p.Volume(at - 30 * DAY + 1, F(200)),
            p.Volume(at, F(300)),
        )
        self.assertEqual(p.prior_volume(history, at), F(500))
        with self.assertRaisesRegex(ValueError, "future"):
            p.prior_volume(history + (p.Volume(at + 1, F(1)),), at)

    def test_entry_is_maximal_fee_funded_lot_with_post_fee_leverage_at_most_one(self):
        cash = F(10000)
        state, fill = self.open(cash=cash, price=F("74539.05956611138"), adverse=F(25, 10000))
        self.assertEqual(fill.quantity % p.FUTURES_LOT, 0)
        self.assertLessEqual(fill.gross_usd + fill.fee_usd, cash)
        self.assertGreater((fill.quantity + p.FUTURES_LOT) * fill.executed_price * (1 + fill.fee_rate), cash)
        self.assertEqual(state.cash, cash - fill.fee_usd)
        self.assertGreaterEqual(p.funding_residual(state), 0)
        self.assertLessEqual(p.mark_leverage(state, fill.executed_price), 1)
        self.assertEqual(state.position.funding_accrued_until_ns, fill.timestamp_ns)

    def test_zero_and_sub_lot_cash_preserve_state_without_fill(self):
        price, fee = F(100), F(5, 10000)
        minimum = p.FUTURES_LOT * price * (1 + fee)
        for cash in (F(0), minimum - F(1, 10**12)):
            initial = p.Ledger(cash)
            result, fill = p.open_long(initial, SYMBOL, price, F(0), 0)
            self.assertIs(result, initial)
            self.assertIsNone(fill)
        state, fill = self.open(cash=minimum)
        self.assertEqual(fill.quantity, p.FUTURES_LOT)
        self.assertEqual(p.funding_residual(state), 0)

    def test_each_portfolio_uses_own_volume_and_prior_order_only(self):
        initial_volume = (p.Volume(0, F(4_995_000)),)
        held, entry = self.open(volume=initial_volume)
        other, other_entry = self.open()
        self.assertEqual(entry.fee_rate, F(5, 10000))
        self.assertEqual(other_entry.fee_rate, F(5, 10000))
        closed, exit_fill = p.close_long(held, F(100), F(0), 0)
        _, other_exit = p.close_long(other, F(100), F(0), 0)
        self.assertEqual(exit_fill.fee_rate, F("4.5") / 10000)
        self.assertEqual(other_exit.fee_rate, F(5, 10000))
        self.assertEqual(p.prior_volume(closed.volume, 0), F(4_995_000) + entry.gross_usd + exit_fill.gross_usd)

    def test_partial_nanosecond_funding_uses_exact_overlap(self):
        period = p.FundingPeriod(HOUR, F(7, 3))
        quantity = F(11, 10)
        self.assertEqual(p.long_cashflow(quantity, period, HOUR - 1, HOUR + 1), -quantity * F(7, 3) / HOUR)
        self.assertEqual(p.long_cashflow(quantity, period, 2 * HOUR - 1, 2 * HOUR + 1), -quantity * F(7, 3) / HOUR)
        self.assertEqual(p.long_cashflow(quantity, period, 0, 3 * HOUR), -quantity * F(7, 3))
        self.assertEqual(p.long_cashflow(quantity, period, 0, HOUR), 0)
        self.assertEqual(p.long_cashflow(quantity, period, 2 * HOUR, 3 * HOUR), 0)

    def test_signed_absolute_funding_changes_cash_and_preserves_units_and_volume(self):
        initial, fill = self.open(at_ns=HOUR // 4)
        for amount in (F(-3), F(0), F(3)):
            with self.subTest(rate=amount):
                updated, change = p.accrue(initial, p.FundingPeriod(0, amount), 3 * HOUR // 4)
                self.assertEqual(change, -fill.quantity * amount / 2)
                self.assertEqual(updated.cash, initial.cash + change)
                self.assertEqual(updated.position.quantity, initial.position.quantity)
                self.assertEqual(updated.position.entry_price, initial.position.entry_price)
                self.assertIs(updated.volume, initial.volume)
                self.assertEqual(initial.position.funding_accrued_until_ns, HOUR // 4)

    def test_accrual_duplicate_endpoint_and_missing_zero_duration_are_noops(self):
        initial, _ = self.open()
        updated, first = p.accrue(initial, p.FundingPeriod(0, F(3)), HOUR)
        repeated, second = p.accrue(updated, p.FundingPeriod(0, F(3)), HOUR)
        self.assertIs(repeated, updated)
        self.assertEqual(second, 0)
        self.assertEqual(updated.cash, initial.cash + first)
        repeated, second = p.accrue(updated, None, HOUR)
        self.assertIs(repeated, updated)
        self.assertEqual(second, 0)
        with self.assertRaisesRegex(ValueError, "precedes"):
            p.accrue(updated, p.FundingPeriod(0, F(3)), HOUR - 1)

    def test_missing_held_rate_is_explicit_and_input_state_is_preserved(self):
        initial, _ = self.open(at_ns=HOUR + 17)
        before = initial
        with self.assertRaises(p.MissingFundingRate) as raised:
            p.accrue(initial, None, 2 * HOUR)
        self.assertEqual(raised.exception.period_start_ns, HOUR)
        self.assertEqual(initial, before)
        self.assertEqual(initial.position.funding_accrued_until_ns, HOUR + 17)
        flat = p.Ledger(F(100))
        result, change = p.accrue(flat, None, 2 * HOUR)
        self.assertIs(result, flat)
        self.assertEqual(change, 0)

    def test_cross_hour_entry_and_exit_settle_exact_partial_intervals(self):
        initial_cash = F(10000)
        held, entry = self.open(at_ns=HOUR - 1, cash=initial_cash)
        first, first_change = p.accrue(held, p.FundingPeriod(0, F(2)), HOUR)
        second, second_change = p.accrue(first, p.FundingPeriod(HOUR, F(-3)), HOUR + 1)
        closed, exit_fill = p.close_long(second, F(101), F(0), HOUR + 1)
        self.assertEqual(first_change, -entry.quantity * 2 / HOUR)
        self.assertEqual(second_change, entry.quantity * 3 / HOUR)
        self.assertEqual(closed.cash, initial_cash + entry.quantity + first_change + second_change - entry.fee_usd - exit_fill.fee_usd)
        self.assertIsNone(closed.position)
        self.assertEqual(len(closed.volume), 2)

    def test_crossed_hours_and_wrong_period_require_separate_accruals(self):
        initial, _ = self.open(at_ns=HOUR - 1)
        for period, endpoint in ((p.FundingPeriod(0, F(1)), HOUR + 1), (p.FundingPeriod(HOUR, F(1)), HOUR + 1)):
            with self.assertRaisesRegex(ValueError, "outside"):
                p.accrue(initial, period, endpoint)
        self.assertEqual(initial.position.funding_accrued_until_ns, HOUR - 1)

    def test_close_requires_funding_coverage_and_same_boundary_reentry_resets_cursor(self):
        held, entry = self.open()
        with self.assertRaisesRegex(ValueError, "Settle funding"):
            p.close_long(held, F(100), F(0), HOUR)
        settled, _ = p.accrue(held, p.FundingPeriod(0, F(1)), HOUR)
        closed, exit_fill = p.close_long(settled, F(100), F(0), HOUR)
        reopened, new_entry = p.open_long(closed, SYMBOL, F(100), F(0), HOUR)
        self.assertEqual(reopened.position.opened_at_ns, HOUR)
        self.assertEqual(reopened.position.funding_accrued_until_ns, HOUR)
        self.assertEqual(p.prior_volume(reopened.volume, HOUR), entry.gross_usd + exit_fill.gross_usd + new_entry.gross_usd)
        same, change = p.accrue(reopened, None, HOUR)
        self.assertIs(same, reopened)
        self.assertEqual(change, 0)

    def test_funding_debit_can_raise_fixed_unit_leverage_above_one(self):
        held, fill = self.open()
        funded, change = p.accrue(held, p.FundingPeriod(0, F(1)), HOUR)
        self.assertEqual(funded.position.quantity, fill.quantity)
        self.assertLess(change, 0)
        self.assertLess(p.funding_residual(funded), 0)
        self.assertGreater(p.mark_leverage(funded, F(100)), 1)
        self.assertGreater(p.mark_leverage_upper_bound(held, F(90), F(110), change), p.mark_leverage(funded, F(100)))

    def test_mark_equity_margin_and_accrued_value_identities(self):
        state = p.Ledger(F(110), p.LongPosition(SYMBOL, F(1), F(100), 0, 0))
        self.assertEqual(p.equity(state, F(90)), F(100))
        self.assertEqual(p.funding_residual(state), F(10))
        self.assertEqual(p.margin_headroom(state, F(90), F(1, 4)), F(75))
        self.assertEqual(p.critical_mark(state, F(1, 4)), F(15))
        self.assertEqual(p.value_with_accrued_funding(state, F(90), F(-3)), F(97))
        self.assertEqual(p.equity(p.Ledger(F(-1))), F(-1))
        with self.assertRaisesRegex(ValueError, "Flat state"):
            p.value_with_accrued_funding(p.Ledger(F(100)), None, F(1))

    def test_margin_envelope_accounts_for_partial_bar_low_attainment(self):
        state = p.Ledger(F(100), p.LongPosition(SYMBOL, F(1), F(100), 0, 0))
        complete = p.margin_envelope(state, F(100), F(1), F(100), F(0), F(1, 4))
        partial = p.margin_envelope(state, F(100), F(1), F(100), F(0), F(1, 4), low_attained_while_held=False)
        self.assertEqual(complete.minimum_headroom_lower, F(-24))
        self.assertEqual(complete.minimum_headroom_upper, F(-24))
        self.assertEqual(complete.status, "maintenance_breached_under_mark_and_funding_assumptions")
        self.assertEqual(partial.minimum_headroom_lower, F(-24))
        self.assertEqual(partial.minimum_headroom_upper, F(75))
        self.assertEqual(partial.status, "unknown_intrahour_funding_and_low_timing")

    def test_margin_and_leverage_envelopes_bound_linear_funding_paths(self):
        marks = (F(100), F(90), F(110), F(105))
        for residual in (F(-10), F(0), F(10)):
            state = p.Ledger(F(100) + residual, p.LongPosition(SYMBOL, F(1), F(100), 0, 0))
            for funding in (F(-12), F(0), F(12)):
                envelope = p.margin_envelope(state, marks[0], min(marks), marks[-1], funding, F(1, 4))
                leverage_bound = p.mark_leverage_upper_bound(state, min(marks), max(marks), funding)
                headrooms = []
                for index, mark in enumerate(marks):
                    accrued = funding * F(index, len(marks) - 1)
                    value = p.equity(state, mark) + accrued
                    headrooms.append(value - 25)
                    self.assertLessEqual(mark / value, leverage_bound)
                self.assertLessEqual(envelope.minimum_headroom_lower, min(headrooms))
                self.assertGreaterEqual(envelope.minimum_headroom_upper, min(headrooms))

    def test_nonpositive_equity_leaves_leverage_bound_unknown(self):
        state = p.Ledger(F(10), p.LongPosition(SYMBOL, F(1), F(100), 0, 0))
        self.assertIsNone(p.mark_leverage(state, F(90)))
        self.assertIsNone(p.mark_leverage_upper_bound(state, F(90), F(100), F(0)))
        self.assertEqual(p.mark_leverage(p.Ledger(F(1)), F(100)), 0)

    def test_exact_closed_cashflow_identity_with_costs_and_funding(self):
        cash, raw_entry, raw_exit, adverse = F(10000), F(100), F(110), F(25, 10000)
        held, entry = self.open(cash=cash, price=raw_entry, adverse=adverse)
        settled, funding = p.accrue(held, p.FundingPeriod(0, F(2)), HOUR)
        closed, exit_fill = p.close_long(settled, raw_exit, adverse, HOUR)
        reference_pnl = entry.quantity * (raw_exit - raw_entry)
        execution_cost = entry.quantity * adverse * (raw_entry + raw_exit)
        self.assertEqual(closed.cash, cash + reference_pnl + funding - execution_cost - entry.fee_usd - exit_fill.fee_usd)
        self.assertEqual(exit_fill.quantity, entry.quantity)

    def test_invalid_inputs_and_immutable_state(self):
        initial, _ = self.open()
        with self.assertRaises(FrozenInstanceError):
            initial.cash = F(1)
        with self.assertRaises(ValueError):
            p.Ledger(10000.0)
        with self.assertRaises(ValueError):
            p.Ledger(F(1), volume=[])
        with self.assertRaises(ValueError):
            p.FundingPeriod(1, F(0))
        with self.assertRaises(ValueError):
            p.FundingPeriod(0, 0.1)
        with self.assertRaises(ValueError):
            p.Volume(True, F(1))
        with self.assertRaises(ValueError):
            self.open(cash=F(-1))
        with self.assertRaises(ValueError):
            p.open_long(initial, SYMBOL, F(100), F(0), 0)
        with self.assertRaises(ValueError):
            p.close_long(p.Ledger(F(1)), F(100), F(0), 0)
        with self.assertRaises(ValueError):
            replace(initial.position, opened_at_ns=1)


if __name__ == "__main__":
    unittest.main()
