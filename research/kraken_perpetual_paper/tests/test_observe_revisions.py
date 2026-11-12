"""Published candle revisions must not create false liquidation certificates."""
from copy import deepcopy
from fractions import Fraction as F
import hashlib
import json
from pathlib import Path
import tempfile
import unittest

from research.kraken_perpetual_paper import carry, observe, source
from research.kraken_perpetual_paper.tests.test_observe import (
    NOW_NS, capture_fixture, clock, collector, policy,
)


def bar(high, *, opening=100, closing=100):
    return dict(open=F(opening), high=F(high), low=F(99), close=F(closing))


class RevisionEnvelopeTests(unittest.TestCase):
    def setUp(self):
        self.ledger = carry.CarryLedger(F(100), F(100),
            carry.CarryPosition(F(1), F(100), F(100), F(100), 0, 0))

    def envelope(self, variants, *, full_hour=True, funding=F(0)):
        return observe.mark_envelope(self.ledger, {'variants': variants}, funding,
                                     F('0.5'), full_hour=full_hour)

    def test_revision_union_distinguishes_clear_breach_and_unknown(self):
        cases = [
            ((140, 160), (-10, 10), 'unknown_intrahour_funding_high_timing_or_mark_revision'),
            ((150, 160), (-10, 0), 'maintenance_threshold_reached_or_crossed'),
            ((140, 150), (0, 10), 'unknown_intrahour_funding_high_timing_or_mark_revision'),
            ((155, 160), (-10, -5), 'maintenance_breached_under_mark_and_funding_assumptions'),
            ((140, 145), (5, 10), 'clear_under_mark_and_funding_assumptions'),
        ]
        for highs, bounds, status in cases:
            with self.subTest(highs=highs):
                result = self.envelope(tuple(bar(high) for high in highs))
                self.assertEqual((result.minimum_headroom_lower, result.minimum_headroom_upper), bounds)
                self.assertEqual(result.status, status)
                self.assertEqual(result.variant_count, 2)

    def test_partial_hour_high_does_not_prove_attainment(self):
        result = self.envelope((bar(160), bar(159)), full_hour=False)
        self.assertEqual((result.minimum_headroom_lower, result.minimum_headroom_upper), (-10, 50))
        self.assertTrue(result.status.startswith('unknown'))
        result = self.envelope((bar(160, closing=155), bar(159, closing=156)), full_hour=False)
        self.assertEqual((result.minimum_headroom_lower, result.minimum_headroom_upper), (-10, -5))
        self.assertTrue(result.status.startswith('maintenance_breached'))

    def test_endpoints_retain_ranges_and_signed_funding(self):
        result = self.envelope((bar(145, opening=101, closing=110),
                                bar(146, opening=102, closing=111)), funding=F(-3))
        self.assertEqual((result.opening_headroom_lower, result.opening_headroom_upper), (48, 49))
        self.assertEqual((result.closing_headroom_lower, result.closing_headroom_upper), (36, 37))
        self.assertEqual((result.minimum_headroom_lower, result.minimum_headroom_upper), (1, 5))

    def test_tiny_revisions_preserve_all_versions_without_rounding(self):
        with tempfile.TemporaryDirectory() as parent:
            path, manifest = capture_fixture(parent)
            hour = manifest['completed']['wall_ns'] // source.HOUR * source.HOUR - source.HOUR
            manifest['sources']['perpetual_mark'] = {
                'qualification': {'server_clock_qualified': True, 'server_time_ns': hour + source.HOUR},
                'parsed': {'candles': [{'time': hour // 1_000_000, 'open': '100',
                                       'high': '140', 'low': '99', 'close': '100'}]},
            }
            revised = deepcopy(manifest)
            revised['sources']['perpetual_mark']['parsed']['candles'][0]['high'] = '140.00000000001'
            _, marks, conflicts = observe.merge_observations([(path, manifest), (path, revised)])
            self.assertEqual(len(marks[hour]['variants']), 2)
            self.assertEqual(len(conflicts['marks'][hour]), 2)
            result = observe.mark_envelope(self.ledger, marks[hour], F(0), F('.5'), full_hour=True)
            self.assertEqual(result.minimum_headroom_lower, F('9.99999999999'))
            self.assertEqual(result.minimum_headroom_upper, 10)
            self.assertTrue(result.status.startswith('clear'))


class ImplementationAmendmentTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.study = self.root / 'study'
        self.policy_path = self.root / 'policy.json'
        self.rules = policy()
        self.observer_key = 'research/kraken_perpetual_paper/observe.py'
        self.ledger_key = 'research/kraken_perpetual_paper/carry.py'
        repository = Path(observe.__file__).resolve().parents[2]
        self.rules['code_pins'] = {key: observe.pin(repository / key)['sha256']
                                   for key in (self.observer_key, self.ledger_key)}
        self.policy_path.write_text(json.dumps(self.rules))
        self.policy_hash = observe.pin(self.policy_path)['sha256']
        self.amendment = {
            'schema': 'kraken-carry-implementation-amendment-v1',
            'policy_sha256': self.policy_hash, 'created_wall_ns': NOW_NS + 2 * source.SECOND,
            'reason': 'Retain revised candle envelopes.',
            'entry_sha256': '0' * 64,
            'code_pins': dict(self.rules['code_pins']),
        }
        self.amendment_path = self.root / 'amendment.json'

    def save_amendment(self):
        self.amendment_path.write_text(json.dumps(self.amendment))
        return observe.pin(self.amendment_path)['sha256']

    def run_observation(self, at, *, amended):
        stamps = iter((clock(at), clock(at + 2 * source.SECOND)))
        if amended and (self.study / 'entry.json').exists() and self.amendment['entry_sha256'] == '0' * 64:
            self.amendment['entry_sha256'] = observe.pin(self.study / 'entry.json')['sha256']
        options = {} if not amended else {
            'implementation_amendment': self.amendment_path,
            'implementation_amendment_sha256': self.save_amendment(),
        }
        return observe.run_once(self.study, self.policy_path, self.policy_hash,
                                collector=collector(at), clock=lambda: next(stamps), **options)[1]

    def test_amended_restart_preserves_entry_policy_and_original_reports(self):
        first = self.run_observation(NOW_NS, amended=False)
        retained = {path: path.read_bytes() for path in self.study.rglob('*.json')}
        second = self.run_observation(NOW_NS + 3 * source.SECOND, amended=True)
        third = self.run_observation(NOW_NS + 6 * source.SECOND, amended=True)
        self.assertEqual(first['entry'], second['entry'])
        self.assertEqual(first['entry'], third['entry'])
        self.assertEqual(second['policy_sha256'], self.policy_hash)
        self.assertEqual(second['implementation_amendment'], third['implementation_amendment'])
        for path, raw in retained.items():
            self.assertEqual(path.read_bytes(), raw)
        for name in first['models']:
            self.assertEqual(first['models'][name]['quantity_btc'], third['models'][name]['quantity_btc'])
        with self.assertRaisesRegex(ValueError, 'changed or omitted'):
            self.run_observation(NOW_NS + 9 * source.SECOND, amended=False)

    def test_sole_observer_replacement_is_allowed(self):
        prior_policy = deepcopy(self.rules)
        prior_policy['code_pins'][self.observer_key] = '0' * 64
        amended = observe.verify_implementation(prior_policy, self.policy_hash,
                                               self.amendment_path, self.save_amendment())
        self.assertEqual(amended['document'], self.amendment)

    def test_amendment_rejects_binding_missing_pin_and_economic_code_changes(self):
        changes = [
            ('policy binding', lambda value: value.update(policy_sha256='0' * 64)),
            ('every code pin', lambda value: value['code_pins'].pop(self.ledger_key)),
            ('only correct the observer', lambda value: value['code_pins'].update({self.ledger_key: '0' * 64})),
            ('valid time and reason', lambda value: value.update(created_wall_ns=True)),
        ]
        original = deepcopy(self.amendment)
        for error, mutate in changes:
            with self.subTest(error=error):
                self.amendment = deepcopy(original)
                mutate(self.amendment)
                with self.assertRaisesRegex(ValueError, error):
                    observe.verify_implementation(self.rules, self.policy_hash,
                                                  self.amendment_path, self.save_amendment())

    def test_hash_runtime_and_future_date_fail_closed(self):
        self.save_amendment()
        with self.assertRaisesRegex(ValueError, 'amendment hash mismatch'):
            observe.verify_implementation(self.rules, self.policy_hash, self.amendment_path, '0' * 64)
        with self.assertRaisesRegex(ValueError, 'both path and hash'):
            observe.verify_implementation(self.rules, self.policy_hash, self.amendment_path)
        self.amendment['code_pins'][self.observer_key] = '0' * 64
        with self.assertRaisesRegex(ValueError, 'implementation hash mismatch'):
            observe.verify_implementation(self.rules, self.policy_hash,
                                          self.amendment_path, self.save_amendment())
        self.amendment['code_pins'] = dict(self.rules['code_pins'])
        self.run_observation(NOW_NS, amended=False)
        self.amendment['created_wall_ns'] = NOW_NS + source.HOUR
        with self.assertRaisesRegex(ValueError, 'dated after'):
            self.run_observation(NOW_NS + 3 * source.SECOND, amended=True)
        self.assertEqual(len(list((self.study / 'reports').glob('*.json'))), 1)
        self.assertFalse((self.study / 'implementation-amendment.json').exists())

    def test_amendment_cannot_replace_fixed_entry(self):
        self.run_observation(NOW_NS, amended=False)
        self.amendment['entry_sha256'] = '1' * 64
        with self.assertRaisesRegex(ValueError, 'fixed entry binding mismatch'):
            self.run_observation(NOW_NS + 3 * source.SECOND, amended=True)
        self.assertEqual(len(list((self.study / 'reports').glob('*.json'))), 1)


if __name__ == '__main__':
    unittest.main()
