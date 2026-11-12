"""Independent endpoint arithmetic for incomplete candle-high qualification."""
from copy import deepcopy
from fractions import Fraction as F
import tempfile
import unittest

from research.kraken_perpetual_paper import carry, observe, source
from research.kraken_perpetual_paper.tests.test_observe import capture_fixture, policy


def endpoint_upper_bound(ledger, variants, funding_change, maintenance_fraction, *, partial_entry):
    position = ledger.position
    required = maintenance_fraction * position.quantity * position.perpetual_entry_price
    bounds = []
    for candle in variants:
        opening_mark = position.entry_perpetual_mark if partial_entry else candle['open']
        opening = (ledger.derivative_cash + position.quantity *
                   (position.perpetual_entry_price - opening_mark) - required)
        closing = (ledger.derivative_cash + funding_change + position.quantity *
                   (position.perpetual_entry_price - candle['close']) - required)
        bounds.append(min(opening, closing))
    return max(bounds)


class EndpointBoundMathTests(unittest.TestCase):
    def ledger(self, derivative_cash=100):
        return carry.CarryLedger(F(100), F(derivative_cash),
            carry.CarryPosition(F(1), F(100), F(100), F(100), 0, 0))

    def test_candidate_minima_are_computed_before_the_union_maximum(self):
        variants = ({'open': F(151), 'close': F(149)}, {'open': F(149), 'close': F(151)})
        result = observe.mark_endpoint_bounds(self.ledger(), {'variants': variants}, F(0), F('.5'), full_hour=True)
        self.assertEqual(result['opening_headroom_upper'], 1)
        self.assertEqual(result['closing_headroom_upper'], 1)
        self.assertEqual(result['minimum_endpoint_headroom_upper'], -1)
        self.assertEqual(result['minimum_endpoint_headroom_upper'], endpoint_upper_bound(
            self.ledger(), variants, F(0), F('.5'), partial_entry=False))

    def test_partial_entry_uses_entry_mark_and_retains_exact_zero_bound(self):
        variants = ({'open': F(1), 'close': F(98)}, {'open': F(200), 'close': F(99)})
        result = observe.mark_endpoint_bounds(self.ledger(), {'variants': variants}, F(-52), F('.5'), full_hour=False)
        self.assertEqual((result['opening_headroom_lower'], result['opening_headroom_upper']), (50, 50))
        self.assertEqual((result['closing_headroom_lower'], result['closing_headroom_upper']), (-1, 0))
        self.assertEqual(result['minimum_endpoint_headroom_upper'], 0)
        self.assertEqual(result['minimum_endpoint_headroom_upper'], endpoint_upper_bound(
            self.ledger(), variants, F(-52), F('.5'), partial_entry=True))

    def test_positive_funding_cannot_remove_an_opening_breach(self):
        variants = ({'open': F(100), 'close': F(98)}, {'open': F(100), 'close': F(99)})
        ledger = self.ledger(40)
        result = observe.mark_endpoint_bounds(ledger, {'variants': variants}, F(100), F('.5'), full_hour=False)
        self.assertGreater(result['closing_headroom_lower'], 0)
        self.assertEqual(result['minimum_endpoint_headroom_upper'], -10)
        self.assertEqual(result['minimum_endpoint_headroom_upper'], endpoint_upper_bound(
            ledger, variants, F(100), F('.5'), partial_entry=True))


class IncoherentHighEndpointTests(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        _, self.entry = capture_fixture(directory)
        for kind in ('spot_book', 'perpetual_book'):
            self.entry['sources'][kind]['parsed'].update(bids=[['99', '1000']], asks=[['101', '1000']])
        self.first = self.entry['completed']['wall_ns'] // source.HOUR * source.HOUR
        self.current = deepcopy(self.entry)
        self.current['completed']['wall_ns'] = self.first + source.HOUR + source.HOUR // 2
        self.rules = policy()

    def evaluate(self, variants, first_rate, recovery_rate):
        return observe.evaluate(self.entry, self.current,
            {self.first: F(first_rate), self.first + source.HOUR: F(recovery_rate)},
            {self.first: {'variants': tuple(variants)}}, self.rules)

    def entry_ledger(self, model_name):
        books = [carry.Book.from_parsed(self.entry['sources'][kind]['parsed'])
                 for kind in ('spot_book', 'perpetual_book')]
        return carry.open_carry(carry.CarryLedger(F(5000), F(5000)), *books,
            F(self.entry['sources']['perpetual_ticker']['parsed']['mark_price']),
            self.entry['completed']['wall_ns'], adverse=F(self.rules['adverse_fractions'][model_name]),
            spot_fee=F(self.rules['spot_fee_fraction']),
            perpetual_fee=F(self.rules['perpetual_fee_fraction']))[0]

    @staticmethod
    def invalid_high_candle():
        return {'open': F('99.8'), 'high': F('99.95'), 'low': F('99.5'), 'close': F('99.9')}

    def test_partial_hour_funding_breach_survives_high_error_and_later_recovery(self):
        bad = self.invalid_high_candle()
        good = {**bad, 'high': F('100.1')}
        for variants in ((bad,), (bad, good), (good, bad)):
            with self.subTest(variants=variants):
                report = self.evaluate(variants, -300, 400)
                for name, model in report['models'].items():
                    ledger = self.entry_ledger(name)
                    held = F(self.first + source.HOUR - self.entry['completed']['wall_ns'], source.HOUR)
                    funding = ledger.position.quantity * F(-300) * held
                    upper = endpoint_upper_bound(ledger, variants, funding, F('0.005'), partial_entry=True)
                    self.assertLess(upper, 0)
                    self.assertGreater(model['sampled_margin_headroom_usd']['0.005'], 0)
                    self.assertEqual(model['status'], 'liquidation_outcome_unresolved')
                    self.assertIsNone(model['net_liquidation_wealth_usd'])
                    self.assertIsNone(model['net_liquidation_pnl_usd'])
                    self.assertIsNotNone(model['hypothetical_fixed_hold_liquidation_wealth_usd'])
                    risk = model['completed_hour_risk'][0]
                    self.assertIn('error', risk)
                    self.assertEqual(risk['mark_variants'], tuple(variants))
                    self.assertEqual(risk['endpoint_bounds']['0.005']['minimum_endpoint_headroom_upper'], upper)

    def test_exact_zero_endpoint_bound_suppresses_primary_wealth_after_recovery(self):
        self.rules['adverse_fractions'] = {'base': self.rules['adverse_fractions']['base']}
        bad = self.invalid_high_candle()
        variants = (bad, {**bad, 'high': F('100.1')})
        ledger = self.entry_ledger('base')
        held = F(self.first + source.HOUR - self.entry['completed']['wall_ns'], source.HOUR)
        position = ledger.position
        closing_before_funding = (ledger.derivative_cash + position.quantity *
            (position.perpetual_entry_price - bad['close']) - F('.005') *
            position.quantity * position.perpetual_entry_price)
        first_rate = -closing_before_funding / (position.quantity * held)
        model = self.evaluate(variants, first_rate, 1000)['models']['base']
        self.assertEqual(model['completed_hour_risk'][0]['endpoint_bounds']['0.005']
                         ['minimum_endpoint_headroom_upper'], 0)
        self.assertGreater(model['sampled_margin_headroom_usd']['0.005'], 0)
        self.assertEqual(model['status'], 'liquidation_outcome_unresolved')
        self.assertIsNone(model['net_liquidation_wealth_usd'])

    def test_mixed_endpoint_candidates_preserve_uncertainty(self):
        bad = self.invalid_high_candle()
        adverse = {**bad, 'high': F(170), 'close': F(160)}
        variants = (bad, adverse)
        report = self.evaluate(variants, -100, 0)
        for name, model in report['models'].items():
            ledger = self.entry_ledger(name)
            held = F(self.first + source.HOUR - self.entry['completed']['wall_ns'], source.HOUR)
            funding = ledger.position.quantity * F(-100) * held
            self.assertGreater(endpoint_upper_bound(ledger, (bad,), funding, F('.005'), partial_entry=True), 0)
            self.assertLess(endpoint_upper_bound(ledger, (adverse,), funding, F('.005'), partial_entry=True), 0)
            self.assertGreater(endpoint_upper_bound(ledger, variants, funding, F('.005'), partial_entry=True), 0)
            self.assertEqual(model['valuation_qualification'], 'completed_margin_path_unresolved')
            self.assertEqual(model['status'], 'open')
            self.assertIsNotNone(model['net_liquidation_wealth_usd'])
            self.assertEqual(model['completed_hour_risk'][0]['mark_variants'], variants)
            self.assertIn('error', model['completed_hour_risk'][0])

    def test_invalid_high_with_positive_endpoints_cannot_certify_clear_path(self):
        variants = (self.invalid_high_candle(),)
        report = self.evaluate(variants, 0, 0)
        for name, model in report['models'].items():
            self.assertGreater(endpoint_upper_bound(self.entry_ledger(name), variants,
                                                    F(0), F('.005'), partial_entry=True), 0)
            self.assertEqual(model['valuation_qualification'], 'completed_margin_path_unresolved')
            self.assertIn('error', model['completed_hour_risk'][0])
            self.assertEqual(model['completed_hour_risk'][0]['mark_variants'], variants)


if __name__ == '__main__':
    unittest.main()
