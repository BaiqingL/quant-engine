"""Source recovery and retained intrahour risk regressions for the observer."""
from copy import deepcopy
from fractions import Fraction
import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from research.kraken_perpetual_paper import observe, source
from research.kraken_perpetual_paper.tests import test_paired_capture as paired_fixtures
from research.kraken_perpetual_paper.tests.test_observe import NOW_NS, capture_fixture, clock, collector, policy


class ObservationSourceRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.study = self.root / 'study'
        self.policy_path = self.root / 'policy.json'
        self.policy_path.write_text(json.dumps(policy()))
        self.policy_hash = hashlib.sha256(self.policy_path.read_bytes()).hexdigest()

    def run_observation(self, at, *, capture_options=None):
        underlying = collector(at)

        def collect(output, **options):
            if capture_options is not None:
                capture_options.append(options)
            return underlying(output, **options)

        stamps = iter((clock(at), clock(at + 2 * source.SECOND)))
        return observe.run_once(self.study, self.policy_path, self.policy_hash,
                                collector=collect, clock=lambda: next(stamps))[1]

    def test_resume_with_missing_held_funding_refreshes_history_within_same_day(self):
        first = self.run_observation(NOW_NS)
        self.assertIsNotNone(first['entry'])
        options = []
        self.run_observation(NOW_NS + 3 * source.HOUR, capture_options=options)
        self.assertEqual(len(options), 1)
        self.assertTrue(options[0]['include_funding'])

    def test_resume_beyond_recent_window_requests_oldest_missing_held_mark(self):
        first = self.run_observation(NOW_NS)
        first_hour_seconds = first['entry']['entry_at_ns'] // source.HOUR * 3600
        options = []
        self.run_observation(NOW_NS + 50 * source.HOUR, capture_options=options)
        self.assertEqual(len(options), 1)
        self.assertLessEqual(options[0]['mark_from_epoch'], first_hour_seconds)
        self.assertGreaterEqual(options[0]['mark_to_epoch'], first_hour_seconds)
        self.assertLess(options[0]['mark_to_epoch'] - options[0]['mark_from_epoch'], 500 * 3600)

    def test_prior_intrahour_sampled_breach_survives_a_later_mark_recovery(self):
        first = self.run_observation(NOW_NS)
        ordinary_ticker = paired_fixtures.ticker()
        high_ticker = deepcopy(ordinary_ticker)
        high_ticker['ticker']['markPrice'] = '10000'
        with mock.patch.object(paired_fixtures, 'ticker', return_value=high_ticker):
            breached = self.run_observation(NOW_NS + 60 * source.SECOND)
        recovered = self.run_observation(NOW_NS + 120 * source.SECOND)
        self.assertEqual(first['entry'], recovered['entry'])
        for name, model in breached['models'].items():
            self.assertEqual(model['status'], 'liquidation_outcome_unresolved')
            self.assertEqual(recovered['models'][name]['status'], 'liquidation_outcome_unresolved')
            self.assertIsNone(recovered['models'][name]['net_liquidation_wealth_usd'])
            self.assertIsNone(recovered['models'][name]['net_liquidation_pnl_usd'])

    def test_retained_margin_samples_accrue_funding_only_through_each_sample(self):
        _, entry = capture_fixture(self.root)
        start = entry['completed']['wall_ns']
        hour = start // source.HOUR * source.HOUR
        sample_times = (start + 10 * source.SECOND, hour + source.HOUR,
                        hour + source.HOUR + 10 * source.SECOND)
        current = deepcopy(entry)
        current['completed']['wall_ns'] = hour + source.HOUR + 20 * source.SECOND
        samples = [{'at_ns': at, 'mark': Fraction(1500), 'capture_sha256': str(index)}
                   for index, at in enumerate(sample_times)]
        rates = {hour: Fraction(2), hour + source.HOUR: Fraction(-1)}
        report = observe.evaluate(entry, current, rates, {}, policy(), sampled_marks=samples)
        for model in report['models'].values():
            perpetual_fill = model['entry_fills'][1]
            quantity = model['quantity_btc']
            self.assertEqual(len(model['retained_sampled_margin']), len(samples))
            for row, at in zip(model['retained_sampled_margin'], sample_times):
                first_elapsed = min(at, hour + source.HOUR) - start
                second_elapsed = max(0, at - hour - source.HOUR)
                funding = quantity * Fraction(2 * first_elapsed - second_elapsed, source.HOUR)
                expected_equity = (5000 - perpetual_fill.fee_usd + funding
                                   + quantity * (perpetual_fill.executed_price - 1500))
                for schedule in policy()['maintenance_fractions']:
                    self.assertEqual(row['headroom_usd'][schedule],
                                     expected_equity - Fraction(schedule) * perpetual_fill.gross_usd)

    def test_retained_mark_revisions_do_not_block_later_missing_hour_recovery(self):
        first = self.run_observation(NOW_NS)
        first_hour = first['entry']['entry_at_ns'] // source.HOUR * source.HOUR
        self.run_observation(NOW_NS + 2 * source.HOUR)
        original_marks = paired_fixtures.marks

        def revised_marks(*args, **kwargs):
            payload = original_marks(*args, **kwargs)
            for row in payload['candles']:
                if row['time'] * 1_000_000 == first_hour:
                    row['high'] = '103'
            return payload

        with mock.patch.object(paired_fixtures, 'marks', side_effect=revised_marks):
            self.run_observation(NOW_NS + 3 * source.HOUR)
        first_recovery, next_recovery = [], []
        self.run_observation(NOW_NS + 600 * source.HOUR, capture_options=first_recovery)
        report = self.run_observation(NOW_NS + 600 * source.HOUR + 60 * source.SECOND,
                                      capture_options=next_recovery)
        self.assertEqual(first_recovery[0]['mark_from_epoch'], first_hour // source.SECOND + 3 * 3600)
        self.assertEqual(next_recovery[0]['mark_from_epoch'],
                         first_recovery[0]['mark_from_epoch'] + 500 * 3600)
        self.assertEqual(first['entry'], report['entry'])


if __name__ == '__main__':
    unittest.main()
