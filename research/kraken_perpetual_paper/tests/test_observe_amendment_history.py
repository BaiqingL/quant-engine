"""Amendment chronology and append-only history survive retries and restarts."""
import json
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from research.kraken_perpetual_paper import observe, source
from research.kraken_perpetual_paper.tests.test_observe import (
    NOW_NS, clock, collector, policy,
)


SECOND = source.SECOND


class AmendmentHistoryTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.study = self.root / 'study'
        self.policy_path = self.root / 'policy.json'
        self.rules = policy()
        repository = Path(observe.__file__).resolve().parents[2]
        self.rules['code_pins'] = {
            name: observe.pin(repository / name)['sha256']
            for name in ('research/kraken_perpetual_paper/observe.py',
                         'research/kraken_perpetual_paper/carry.py')
        }
        self.policy_path.write_text(json.dumps(self.rules))
        self.policy_hash = observe.pin(self.policy_path)['sha256']
        self.document_number = 0

    def save(self, document):
        self.document_number += 1
        path = self.root / f'amendment-{self.document_number}.json'
        path.write_text(json.dumps(document, indent=self.document_number % 3 + 1))
        return path, observe.pin(path)['sha256']

    def document(self, created, predecessor=None):
        entry_path = self.study / 'entry.json'
        value = {
            'schema': 'kraken-carry-implementation-amendment-v1',
            'policy_sha256': self.policy_hash,
            'entry_sha256': observe.pin(entry_path)['sha256'] if entry_path.exists() else '0' * 64,
            'created_wall_ns': created,
            'reason': 'Correct observer interpretation with immutable entry.',
            'code_pins': dict(self.rules['code_pins']),
        }
        if predecessor is not None:
            value['previous_amendment_sha256'] = json.loads(predecessor.read_text())['sha256']
            value['previous_record_sha256'] = observe.pin(predecessor)['sha256']
        return value

    def run_observation(self, offset=0, amendment=None, fetch=None):
        at = NOW_NS + offset * SECOND
        stamps = iter((clock(at), clock(at + 2 * SECOND)))
        options = {} if amendment is None else {
            'implementation_amendment': amendment[0],
            'implementation_amendment_sha256': amendment[1],
        }
        return observe.run_once(
            self.study, self.policy_path, self.policy_hash,
            collector=fetch or collector(at), clock=lambda: next(stamps), **options)[1]

    def first_amendment(self):
        self.run_observation()
        amendment = self.save(self.document(NOW_NS + 2 * SECOND))
        report = self.run_observation(3, amendment)
        return amendment, Path(report['implementation_amendment']['path'])

    def snapshot(self):
        return {path: path.read_bytes() for path in self.study.rglob('*') if path.is_file()}

    def assert_rejected_without_writes(self, expression, offset, amendment):
        previous = self.snapshot()
        fetch = mock.Mock()
        with self.assertRaisesRegex(ValueError, expression):
            self.run_observation(offset, amendment, fetch)
        fetch.assert_not_called()
        self.assertEqual(self.snapshot(), previous)

    def test_amendment_for_new_study_does_not_publish_policy(self):
        amendment = self.save(self.document(NOW_NS))
        with self.assertRaisesRegex(ValueError, 'fixed entry binding mismatch'):
            self.run_observation(3, amendment)
        self.assertFalse(self.study.exists())

    def test_amendment_predating_entry_rejected_before_policy_publication(self):
        self.run_observation()
        (self.study / 'policy.json').unlink()
        amendment = self.save(self.document(NOW_NS))
        self.assert_rejected_without_writes('predates the fixed entry', 3, amendment)
        self.assertFalse((self.study / 'policy.json').exists())
        self.assertFalse((self.study / 'implementation-amendment.json').exists())

    def test_corrupt_retained_capture_rejected_before_policy_or_amendment(self):
        self.run_observation()
        (self.study / 'policy.json').unlink()
        body = next((self.study / 'observations').glob('*/spot_book.body'))
        body.chmod(0o600)
        body.write_bytes(body.read_bytes() + b' ')
        amendment = self.save(self.document(NOW_NS + 2 * SECOND))
        self.assert_rejected_without_writes('Capture evidence hash mismatch', 3, amendment)
        self.assertFalse((self.study / 'policy.json').exists())
        self.assertFalse((self.study / 'implementation-amendment.json').exists())

    def test_backward_clock_rejected_before_policy_or_amendment(self):
        self.run_observation()
        self.run_observation(6)
        (self.study / 'policy.json').unlink()
        amendment = self.save(self.document(NOW_NS + 2 * SECOND))
        self.assert_rejected_without_writes('precedes a retained completed capture', 5, amendment)
        self.assertFalse((self.study / 'policy.json').exists())
        self.assertFalse((self.study / 'implementation-amendment.json').exists())

    def test_changed_entry_capture_binding_rejected_before_publication(self):
        self.run_observation()
        (self.study / 'policy.json').unlink()
        entry_path = self.study / 'entry.json'
        entry = json.loads(entry_path.read_text())
        entry['capture']['sha256'] = '0' * 64
        entry_path.chmod(0o600)
        entry_path.write_text(json.dumps(entry))
        amendment = self.save(self.document(NOW_NS + 2 * SECOND))
        self.assert_rejected_without_writes('Fixed entry evidence changed', 3, amendment)
        self.assertFalse((self.study / 'policy.json').exists())

    def test_successor_and_restart_preserve_first_record_and_entry(self):
        first, first_path = self.first_amendment()
        original = self.snapshot()
        document = self.document(NOW_NS + 5 * SECOND, first_path)
        successor = self.save(document)
        report = self.run_observation(6, successor)
        active_path = self.study / 'implementation-amendments' / (successor[1] + '.json')
        self.assertEqual(report['implementation_amendment'], observe.pin(active_path))
        record = json.loads(active_path.read_text())
        self.assertEqual(record['source_json'], successor[0].read_text())
        self.assertEqual(record['document'], document)
        self.assertEqual(record['sha256'], successor[1])
        restarted = self.run_observation(9, successor)
        self.assertEqual(restarted['implementation_amendment'], report['implementation_amendment'])
        for path, raw in original.items():
            self.assertEqual(path.read_bytes(), raw)
        self.assertEqual(json.loads(first_path.read_text())['sha256'], first[1])

    def test_successor_with_utf8_bom_restarts_from_identical_bytes(self):
        _, first_path = self.first_amendment()
        path, _ = self.save(self.document(NOW_NS + 5 * SECOND, first_path))
        path.write_bytes(b'\xef\xbb\xbf' + path.read_bytes())
        successor = path, observe.pin(path)['sha256']
        first = self.run_observation(6, successor)
        restarted = self.run_observation(9, successor)
        self.assertEqual(first['implementation_amendment'], restarted['implementation_amendment'])
        record = json.loads(Path(first['implementation_amendment']['path']).read_text())
        self.assertEqual(record['source_json'].encode('utf-8'), path.read_bytes())

    def test_successor_after_first_amendment_capture_failure(self):
        self.run_observation()
        first = self.save(self.document(NOW_NS + 2 * SECOND))
        with self.assertRaisesRegex(OSError, 'capture failed'):
            self.run_observation(3, first, mock.Mock(side_effect=OSError('capture failed')))
        first_path = self.study / 'implementation-amendment.json'
        retained = first_path.read_bytes()
        self.assertEqual(len(list((self.study / 'reports').glob('*.json'))), 1)
        successor = self.save(self.document(NOW_NS + 5 * SECOND, first_path))
        report = self.run_observation(6, successor)
        self.assertEqual(first_path.read_bytes(), retained)
        self.assertEqual(Path(report['implementation_amendment']['path']).name, successor[1] + '.json')

    def test_successor_report_failure_restarts_from_published_record(self):
        _, first_path = self.first_amendment()
        successor = self.save(self.document(NOW_NS + 5 * SECOND, first_path))
        original_publish = observe.publish

        def fail_report(path, value):
            if path.parent.name == 'reports':
                raise OSError('report failed')
            return original_publish(path, value)

        with mock.patch.object(observe, 'publish', side_effect=fail_report):
            with self.assertRaisesRegex(OSError, 'report failed'):
                self.run_observation(6, successor)
        active = self.study / 'implementation-amendments' / (successor[1] + '.json')
        retained = active.read_bytes()
        report = self.run_observation(9, successor)
        self.assertEqual(active.read_bytes(), retained)
        self.assertEqual(report['implementation_amendment'], observe.pin(active))

    def test_omission_rollback_fork_and_skipped_predecessor_are_rejected(self):
        first, first_path = self.first_amendment()
        successor = self.save(self.document(NOW_NS + 5 * SECOND, first_path))
        self.run_observation(6, successor)
        self.assert_rejected_without_writes('changed or omitted', 9, None)
        self.assert_rejected_without_writes('rollback', 9, first)
        fork = self.save(self.document(NOW_NS + 8 * SECOND, first_path))
        self.assert_rejected_without_writes('current tip', 9, fork)
        skipped = self.document(NOW_NS + 8 * SECOND, first_path)
        skipped['previous_amendment_sha256'] = '1' * 64
        self.assert_rejected_without_writes('current tip', 9, self.save(skipped))

    def test_successor_requires_predecessor_record_hash_and_increasing_time(self):
        _, first_path = self.first_amendment()
        wrong_hash = self.document(NOW_NS + 5 * SECOND, first_path)
        wrong_hash['previous_record_sha256'] = '1' * 64
        self.assert_rejected_without_writes('predecessor record hash mismatch', 6, self.save(wrong_hash))
        same_time = self.document(NOW_NS + 2 * SECOND, first_path)
        self.assert_rejected_without_writes('strictly increase', 6, self.save(same_time))
        missing_pin = self.document(NOW_NS + 5 * SECOND, first_path)
        del missing_pin['previous_record_sha256']
        self.assert_rejected_without_writes('both predecessor hashes', 6, self.save(missing_pin))

    def test_future_amendment_rejected_without_publication(self):
        self.run_observation()
        (self.study / 'policy.json').unlink()
        future = self.save(self.document(NOW_NS + 10 * SECOND))
        self.assert_rejected_without_writes('dated after this observation', 3, future)
        self.assertFalse((self.study / 'policy.json').exists())

    def test_existing_history_fork_and_tampered_source_are_rejected(self):
        _, first_path = self.first_amendment()
        successor = self.save(self.document(NOW_NS + 5 * SECOND, first_path))
        self.run_observation(6, successor)
        fork = self.save(self.document(NOW_NS + 8 * SECOND, first_path))
        history = self.study / 'implementation-amendments'
        fork_path = history / (fork[1] + '.json')
        observe.publish(fork_path, {
            'sha256': fork[1], 'document': json.loads(fork[0].read_text()),
            'source_json': fork[0].read_text(),
        })
        self.assert_rejected_without_writes('history forks', 9, successor)
        fork_path.unlink()
        active = history / (successor[1] + '.json')
        record = json.loads(active.read_text())
        record['document']['reason'] = 'Altered after publication'
        active.chmod(0o600)
        active.write_text(json.dumps(record))
        self.assert_rejected_without_writes('history content hash mismatch', 9, successor)

    def test_invalid_amendment_shapes_and_code_pin_types(self):
        for document, message in (([], 'must be an object'),
                                  ({**self.document(NOW_NS), 'code_pins': []}, 'every code pin')):
            path, digest = self.save(document)
            with self.assertRaisesRegex(ValueError, message):
                observe.verify_implementation(self.rules, self.policy_hash, path, digest)
        document = self.document(NOW_NS)
        document['code_pins'][next(iter(document['code_pins']))] = 7
        path, digest = self.save(document)
        with self.assertRaisesRegex(ValueError, 'must be SHA256 hashes'):
            observe.verify_implementation(self.rules, self.policy_hash, path, digest)


if __name__ == '__main__':
    unittest.main()
