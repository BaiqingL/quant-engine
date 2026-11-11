from copy import deepcopy
from datetime import datetime, timezone
from email.utils import format_datetime
import fcntl
from fractions import Fraction
import hashlib
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from research.kraken_perpetual_paper import observe, paired_capture, source
from research.kraken_perpetual_paper.tests import test_paired_capture as fixtures
from research.kraken_perpetual_paper.tests.test_source import NOW_NS


SECOND = source.SECOND
HOUR = source.HOUR


def policy(created=NOW_NS - SECOND):
    return {
        'created_wall_ns': created, 'code_pins': {}, 'max_book_age_ns': 5 * SECOND,
        'historical_missing_rate_caps': {},
        'adverse_fractions': {'base': '0.0005', 'stress': '0.0025'},
        'maintenance_fractions': ['0.005', '0.25'],
        'primary_maintenance_fraction': '0.005',
        'spot_fee_fraction': '0.008', 'perpetual_fee_fraction': '0.0005',
    }


def clock(at):
    return {'wall_ns': at, 'monotonic_ns': at - NOW_NS + 10 * SECOND}


def iso(at):
    seconds, nanos = divmod(at, SECOND)
    return datetime.fromtimestamp(seconds, timezone.utc).strftime('%Y-%m-%dT%H:%M:%S') + f'.{nanos:09d}Z'


def collector(at, *, shallow_exit=False, below_lot=False, invalid_pair_clock=False):
    """Publish real capture files from deterministic public-response fixtures."""
    def collect(output, include_funding=False, mark_from_epoch=None, mark_to_epoch=None):
        index = 0

        def fetch(kind, **window):
            nonlocal index
            received = fixtures.response(kind, index)
            received['before'] = clock(at + index * SECOND // 10)
            received['after'] = clock(at + (index + 1) * SECOND // 10)
            payload = json.loads(received['raw'])
            if 'serverTime' in payload:
                payload['serverTime'] = iso(at)
            if kind == 'spot_time':
                payload['result']['unixtime'] = at // SECOND
            if kind == 'perpetual_ticker':
                payload['ticker']['fundingRate'] = '1.5'
                payload['ticker']['relativeFundingRate'] = '0.015'
            if kind == 'perpetual_funding':
                payload['rates'] = [{'timestamp': iso(at // HOUR * HOUR),
                                     'fundingRate': '1.5', 'relativeFundingRate': '0.015'}]
            if kind == 'perpetual_mark':
                payload = fixtures.marks(window['mark_from_epoch'], window['mark_to_epoch'])
            if kind == 'spot_book' and shallow_exit:
                payload['result']['XXBTZUSD']['bids'] = [['99', '0.0001', at // SECOND]]
            if kind == 'perpetual_book' and below_lot:
                payload['orderBook']['bids'] = [['99', '0.00001']]
            raw = json.dumps(payload).encode()
            date = format_datetime(datetime.fromtimestamp(at // SECOND, timezone.utc), usegmt=True)
            received.update(raw=raw,
                            headers={'date': date, 'content-length': str(len(raw)), 'age': '0'},
                            header_pairs=[['Date', date], ['Content-Length', str(len(raw))], ['Age', '0']])
            if kind == 'perpetual_book' and invalid_pair_clock:
                received['after']['monotonic_ns'] = 'invalid'
            index += 1
            return received

        stamps = iter((clock(at), clock(at + SECOND)))
        return paired_capture.capture_paired(
            output, include_funding=include_funding,
            mark_from_epoch=mark_from_epoch, mark_to_epoch=mark_to_epoch,
            fetcher=fetch, clock=lambda: next(stamps))

    return collect


def capture_fixture(parent, at=NOW_NS, **kwargs):
    destination = Path(parent) / str(at)
    collector(at, **kwargs)(destination, include_funding=True)
    return destination / 'manifest.json', json.loads((destination / 'manifest.json').read_text())


class ObservationMathTests(unittest.TestCase):
    def test_capture_reparse_and_hash_verification(self):
        with tempfile.TemporaryDirectory() as parent:
            path, expected = capture_fixture(parent)
            self.assertEqual(observe.read_capture(path), expected)
            body = path.parent / 'spot_book.body'
            body.chmod(0o600)
            body.write_bytes(body.read_bytes() + b' ')
            with self.assertRaisesRegex(ValueError, 'hash mismatch'):
                observe.read_capture(path)

    def test_failed_pair_clock_capture_remains_readable(self):
        with tempfile.TemporaryDirectory() as parent:
            path, expected = capture_fixture(parent, invalid_pair_clock=True)
            self.assertIsNone(expected['pair_clock'])
            observed = observe.read_capture(path)
            self.assertEqual(observed['pair_clock_error'], expected['pair_clock_error'])
            self.assertTrue(observe.eligibility(observed, policy()))

    def test_entry_clock_spread_status_and_rule_qualification(self):
        with tempfile.TemporaryDirectory() as parent:
            _, manifest = capture_fixture(parent)
            self.assertEqual(observe.eligibility(manifest, policy()), [])
            variants = []
            changed = deepcopy(manifest)
            changed['pair_clock']['book_request_span_ns'] = 6 * SECOND
            variants.append(changed)
            changed = deepcopy(manifest)
            changed['sources']['perpetual_ticker']['parsed']['suspended'] = True
            variants.append(changed)
            changed = deepcopy(manifest)
            changed['sources']['perpetual_ticker']['qualification']['current_funding_period_start_ns'] = None
            variants.append(changed)
            changed = deepcopy(manifest)
            changed['sources']['spot_metadata']['parsed']['rules']['qty_min'] = '1'
            variants.append(changed)
            for changed in variants:
                self.assertTrue(observe.eligibility(changed, policy()))

    def test_conflicting_funding_is_excluded_and_prediction_is_separate(self):
        with tempfile.TemporaryDirectory() as parent:
            path, manifest = capture_fixture(parent)
            hour = manifest['completed']['wall_ns'] // HOUR * HOUR
            altered = deepcopy(manifest)
            altered['sources']['perpetual_funding']['parsed']['rows'][0]['absolute_rate_usd_per_btc_hour'] = '2'
            rates, _, conflicts = observe.merge_observations([(path, altered)])
            self.assertNotIn(hour, rates)
            self.assertEqual(conflicts['funding'][hour], [Fraction('1.5'), Fraction(2)])
            rates, _, conflicts = observe.merge_observations([(path, manifest)])
            self.assertEqual(rates[hour], Fraction('1.5'))
            self.assertEqual(conflicts['funding'], {})

    def test_incomplete_mark_hours_are_excluded(self):
        with tempfile.TemporaryDirectory() as parent:
            path, manifest = capture_fixture(parent)
            hour = manifest['completed']['wall_ns'] // HOUR * HOUR
            manifest['sources']['perpetual_mark'] = {
                'qualification': {'server_clock_qualified': True, 'server_time_ns': hour + HOUR // 2},
                'parsed': {'candles': [
                    {'time': when // 1_000_000, 'open': '100', 'high': '102', 'low': '99', 'close': '101'}
                    for when in (hour - HOUR, hour)]},
            }
            _, marks, _ = observe.merge_observations([(path, manifest)])
            self.assertIn(hour - HOUR, marks)
            self.assertNotIn(hour, marks)

    def test_thirty_complete_days_use_720_hours_and_explicit_cap(self):
        at = NOW_NS
        end = at // observe.DAY * observe.DAY
        first = end - 30 * observe.DAY
        missing = first + 13 * HOUR
        rates = {hour: Fraction(2) for hour in range(first, end, HOUR) if hour != missing}
        rules = policy()
        rules['historical_missing_rate_caps'][str(missing)] = '5'
        report = observe.funding_diagnostic(rates, at, rules)
        self.assertEqual(report['known_hours'], 719)
        self.assertEqual(report['missing_hours'], [missing])
        self.assertEqual(report['known_rate_sum_usd_per_btc'], Fraction(1438))
        self.assertEqual(report['conditional_mean_lower'], Fraction(1433, 720))
        self.assertEqual(report['conditional_mean_upper'], Fraction(1443, 720))
        rules['historical_missing_rate_caps'] = {}
        self.assertIsNone(observe.funding_diagnostic(rates, at, rules)['conditional_mean_lower'])

    def test_partial_hour_funding_and_liquidation_value_are_exact(self):
        with tempfile.TemporaryDirectory() as parent:
            _, entry = capture_fixture(parent)
            current = deepcopy(entry)
            start = entry['completed']['wall_ns']
            hour = start // HOUR * HOUR
            end = hour + HOUR + HOUR // 4
            current['completed']['wall_ns'] = end
            rates = {hour: Fraction(2), hour + HOUR: Fraction(-1)}
            report = observe.evaluate(entry, current, rates, {}, policy())
            for model in report['models'].values():
                quantity = model['quantity_btc']
                expected = quantity * (2 * Fraction(hour + HOUR - start, HOUR) - Fraction(1, 4))
                self.assertEqual(model['cumulative_funding_usd'], expected)
                self.assertEqual(model['net_liquidation_wealth_usd'],
                                 10000 - model['initial_round_trip_cost_usd'] + expected)
                self.assertEqual(model['funding_accrued_through_ns'], end)

    def test_missing_held_funding_keeps_prefix_and_wealth_unknown(self):
        with tempfile.TemporaryDirectory() as parent:
            _, entry = capture_fixture(parent)
            current = deepcopy(entry)
            hour = entry['completed']['wall_ns'] // HOUR * HOUR
            current['completed']['wall_ns'] = hour + HOUR + HOUR // 2
            report = observe.evaluate(entry, current, {hour: Fraction(2)}, {}, policy())
            for model in report['models'].values():
                self.assertEqual(model['status'], 'open_funding_unresolved')
                self.assertEqual(model['funding_accrued_through_ns'], hour + HOUR)
                self.assertEqual(model['first_missing_funding_hour_ns'], hour + HOUR)
                self.assertIsNone(model['net_liquidation_wealth_usd'])

    def test_same_timestamp_has_zero_funding(self):
        with tempfile.TemporaryDirectory() as parent:
            _, entry = capture_fixture(parent)
            report = observe.evaluate(entry, entry, {}, {}, policy())
            for model in report['models'].values():
                self.assertEqual(model['cumulative_funding_usd'], 0)
                self.assertEqual(model['net_liquidation_wealth_usd'],
                                 10000 - model['initial_round_trip_cost_usd'])

    def test_completed_full_hour_high_breach_suppresses_financial_wealth(self):
        with tempfile.TemporaryDirectory() as parent:
            _, entry = capture_fixture(parent)
            for kind in ('spot_book', 'perpetual_book'):
                entry['sources'][kind]['parsed'].update(bids=[['99', '1000']], asks=[['101', '1000']])
            current = deepcopy(entry)
            first = entry['completed']['wall_ns'] // HOUR * HOUR
            current['completed']['wall_ns'] = first + 2 * HOUR
            ordinary = {'open': Fraction(100), 'high': Fraction(102),
                        'low': Fraction(99), 'close': Fraction(100)}
            high = {**ordinary, 'high': Fraction(300)}
            report = observe.evaluate(entry, current, {first: Fraction(0), first + HOUR: Fraction(0)},
                                      {first: ordinary, first + HOUR: high}, policy())
            for model in report['models'].values():
                self.assertEqual(model['status'], 'liquidation_outcome_unresolved')
                self.assertIsNone(model['net_liquidation_wealth_usd'])
                self.assertIsNone(model['net_liquidation_pnl_usd'])
                self.assertIsNotNone(model['hypothetical_fixed_hold_liquidation_wealth_usd'])
                self.assertEqual(model['margin_qualification']['0.005'],
                                 'margin_threshold_observed_liquidation_outcome_unresolved')

    def test_partial_entry_hour_high_has_unknown_attainment(self):
        with tempfile.TemporaryDirectory() as parent:
            _, entry = capture_fixture(parent)
            for kind in ('spot_book', 'perpetual_book'):
                entry['sources'][kind]['parsed'].update(bids=[['99', '1000']], asks=[['101', '1000']])
            current = deepcopy(entry)
            first = entry['completed']['wall_ns'] // HOUR * HOUR
            current['completed']['wall_ns'] = first + HOUR
            bar = {'open': Fraction(100), 'high': Fraction(300),
                   'low': Fraction(99), 'close': Fraction(100)}
            report = observe.evaluate(entry, current, {first: Fraction(0)}, {first: bar}, policy())
            for model in report['models'].values():
                self.assertEqual(model['margin_qualification']['0.005'], 'completed_margin_path_unresolved')
                self.assertIsNotNone(model['net_liquidation_wealth_usd'])
                self.assertEqual(model['completed_hour_risk'][0]['envelopes']['0.005'].status,
                                 'unknown_intrahour_funding_and_high_timing')

    def test_current_sampled_breach_suppresses_financial_wealth(self):
        with tempfile.TemporaryDirectory() as parent:
            _, entry = capture_fixture(parent)
            for kind in ('spot_book', 'perpetual_book'):
                entry['sources'][kind]['parsed'].update(bids=[['99', '1000']], asks=[['101', '1000']])
            current = deepcopy(entry)
            current['completed']['wall_ns'] += SECOND
            current['sources']['perpetual_ticker']['parsed']['mark_price'] = '300'
            hour = entry['completed']['wall_ns'] // HOUR * HOUR
            report = observe.evaluate(entry, current, {hour: Fraction(0)}, {}, policy())
            for model in report['models'].values():
                self.assertEqual(model['status'], 'liquidation_outcome_unresolved')
                self.assertIsNone(model['net_liquidation_wealth_usd'])

    def test_missing_completed_mark_makes_margin_path_unresolved(self):
        with tempfile.TemporaryDirectory() as parent:
            _, entry = capture_fixture(parent)
            current = deepcopy(entry)
            hour = entry['completed']['wall_ns'] // HOUR * HOUR
            current['completed']['wall_ns'] = hour + HOUR
            report = observe.evaluate(entry, current, {hour: Fraction(0)}, {}, policy())
            for model in report['models'].values():
                self.assertEqual(model['missing_completed_mark_hours'], [hour])
                self.assertEqual(model['valuation_qualification'], 'completed_margin_path_unresolved')

    def test_observation_preceding_fixed_entry_is_rejected(self):
        with tempfile.TemporaryDirectory() as parent:
            _, entry = capture_fixture(parent)
            current = deepcopy(entry)
            current['completed']['wall_ns'] -= 1
            with self.assertRaisesRegex(ValueError, 'precedes the fixed entry'):
                observe.evaluate(entry, current, {}, {}, policy())


class ObservationPersistenceTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.parent = Path(self.temp.name)
        self.study = self.parent / 'study'
        self.policy_path = self.parent / 'source_policy.json'
        self.policy_path.write_text(json.dumps(policy()))
        self.expected_hash = hashlib.sha256(self.policy_path.read_bytes()).hexdigest()

    def tearDown(self):
        self.temp.cleanup()

    def run_once(self, at=NOW_NS, **kwargs):
        stamps = iter((clock(at), clock(at + 2 * SECOND)))
        return observe.run_once(self.study, self.policy_path, self.expected_hash,
                                collector=collector(at, **kwargs), clock=lambda: next(stamps))

    def test_restart_retains_single_entry_with_semantic_policy_equality(self):
        _, first = self.run_once()
        saved = (self.study / 'entry.json').read_bytes()
        _, second = self.run_once(NOW_NS + 3 * SECOND)
        self.assertEqual((self.study / 'entry.json').read_bytes(), saved)
        self.assertEqual(first['entry'], second['entry'])
        self.assertEqual(len(list((self.study / 'reports').glob('*.json'))), 2)
        for model in second['models'].values():
            self.assertEqual(model['cumulative_funding_usd'],
                             model['quantity_btc'] * Fraction('1.5') * Fraction(3 * SECOND, HOUR))

    def test_publish_failure_cannot_leave_partial_final_file(self):
        destination = self.parent / 'entry.json'
        def fail_after_partial(descriptor, name, raw):
            handle = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=descriptor)
            os.write(handle, raw[:3])
            os.close(handle)
            raise OSError('synthetic partial write')

        with mock.patch.object(observe.capture, '_write', side_effect=fail_after_partial):
            with self.assertRaises(OSError):
                observe.publish(destination, {'one': 1})
        self.assertFalse(destination.exists())
        observe.publish(destination, {'one': 1})
        self.assertEqual(json.loads(destination.read_text()), {'one': 1})
        with self.assertRaises(FileExistsError):
            observe.publish(destination, {'one': 2})
        self.assertEqual(json.loads(destination.read_text()), {'one': 1})

    def test_report_failure_recovers_committed_entry(self):
        original = observe.publish

        def fail_report(path, value):
            if path.parent.name == 'reports':
                raise OSError('synthetic report failure')
            return original(path, value)

        with mock.patch.object(observe, 'publish', side_effect=fail_report):
            with self.assertRaisesRegex(OSError, 'report failure'):
                self.run_once()
        saved = (self.study / 'entry.json').read_bytes()
        _, report = self.run_once(NOW_NS + 3 * SECOND)
        self.assertEqual((self.study / 'entry.json').read_bytes(), saved)
        self.assertIsNotNone(report['entry'])

    def test_incomplete_capture_is_retained_and_retry_uses_new_directory(self):
        def interrupted(output, **kwargs):
            output.mkdir()
            (output / 'partial.body').write_bytes(b'partial')
            raise OSError('synthetic interrupted capture')

        with self.assertRaisesRegex(OSError, 'interrupted capture'):
            observe.run_once(self.study, self.policy_path, self.expected_hash,
                             collector=interrupted, clock=lambda: clock(NOW_NS))
        _, report = self.run_once(NOW_NS + 3 * SECOND)
        self.assertTrue((self.study / 'observations' / str(NOW_NS) / 'partial.body').exists())
        self.assertEqual(report['entry']['entry_at_ns'], NOW_NS + 4 * SECOND)

    def test_single_writer_rejects_concurrent_invocation_before_capture(self):
        self.study.mkdir()
        handle = os.open(self.study / '.writer.lock', os.O_RDWR | os.O_CREAT, 0o600)
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        probe = mock.Mock()
        try:
            with self.assertRaises(BlockingIOError):
                observe.run_once(self.study, self.policy_path, self.expected_hash,
                                 collector=probe, clock=lambda: clock(NOW_NS))
            probe.assert_not_called()
        finally:
            os.close(handle)

    def test_unquotable_exit_is_explicit_and_recovers_without_changing_entry(self):
        _, first = self.run_once(shallow_exit=True)
        self.assertIsNotNone(first['entry'])
        for model in first['models'].values():
            self.assertEqual(model['status'], 'open_liquidation_quote_unresolved')
            self.assertIsNone(model['initial_round_trip_cost_usd'])
            self.assertIsNone(model['net_liquidation_wealth_usd'])
        _, second = self.run_once(NOW_NS + 3 * SECOND)
        self.assertEqual(second['entry'], first['entry'])
        for model in second['models'].values():
            self.assertIsNone(model['initial_round_trip_cost_usd'])
            self.assertIsNotNone(model['net_liquidation_wealth_usd'])

    def test_first_source_capture_below_lot_does_not_freeze_zero_position(self):
        _, first = self.run_once(below_lot=True)
        self.assertIsNone(first['entry'])
        self.assertFalse((self.study / 'entry.json').exists())

    def test_policy_hash_mismatch_fails_before_study_creation(self):
        with self.assertRaisesRegex(ValueError, 'Policy hash mismatch'):
            observe.run_once(self.study, self.policy_path, '0' * 64)
        self.assertFalse(self.study.exists())

    def test_capture_created_before_policy_cannot_become_entry(self):
        observations = self.study / 'observations'
        observations.mkdir(parents=True)
        earlier = NOW_NS - 5 * SECOND
        capture_fixture(observations, earlier)
        _, report = self.run_once()
        self.assertEqual(report['entry']['entry_at_ns'], NOW_NS + SECOND)
        self.assertEqual(len(report['capture_pins']), 2)


if __name__ == '__main__':
    unittest.main()
