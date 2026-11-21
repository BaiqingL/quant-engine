import json
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from research.hyperliquid_carry import capture as c, implementation as i, observe as o, source as s
from research.hyperliquid_carry.tests import test_xmr as xmr


class ImplementationTests(unittest.TestCase):
    def setUp(self):
        self.case = xmr.XmrObserveTests(methodName="runTest")
        self.case.setUp()
        self.addCleanup(self.case.doCleanups)
        self.fixture = self.case.fixture
        self.root = Path(i.__file__).resolve().parents[2]
        self.counter = 0

    def amendment(self, changes=None, source_root=None):
        root = source_root or self.root
        created = self.fixture.clock.wall_ns
        record = {"schema": i.SCHEMA, "policy": self.fixture.policy_pin,
                  "created_wall_ns": created, "effective_at_ns": created + 1_000_000,
                  "source_directory": str(root), "git_commit": "b" * 40,
                  "reason": "Prospective offline implementation fixture",
                  "code_pins": [s.pin(path) for path in sorted((root / "research").rglob("*.py"))]}
        record.update(changes or {})
        self.counter += 1
        return c.write_record(self.fixture.root, f"implementation-{self.counter}.json", record)

    def activate(self, reference):
        self.fixture.clock.advance(2_000_000)
        self.fixture.study = o.Study(self.fixture.root, self.fixture.policy, self.fixture.policy_pin, reference)

    def test_active_amendment_preserves_policy_and_history_then_replays_read_only(self):
        self.case.observe()
        old_events = list(self.fixture.study.events)
        old_reports = {str(path): path.read_bytes() for path in (self.fixture.root / "reports").glob("*.json")}
        old_trades = self.fixture.study.models["base"]["ledger"].trades
        reference = self.amendment()
        self.activate(reference)
        _, report = self.case.observe()
        self.assertEqual(report["policy"], self.fixture.policy_pin)
        self.assertEqual(report["implementation_amendment"], reference)
        self.assertEqual(self.fixture.study.events[:len(old_events)], old_events)
        for path, raw in old_reports.items():
            self.assertEqual(Path(path).read_bytes(), raw)
        for pin in self.fixture.study.events[len(old_events):]:
            self.assertEqual(s.read_pin(pin)["implementation_amendment"], reference)
        replay = self.fixture.reload()
        self.assertEqual(replay.models, self.fixture.study.models)
        self.assertEqual(replay.models["base"]["ledger"].trades, old_trades)
        self.assertEqual(replay.latest_implementation_pin, reference)
        with self.assertRaisesRegex(ValueError, "amendment_required_for_write"):
            replay.append("marks", [], self.fixture.clock)
        decision = mock.Mock()
        with self.assertRaisesRegex(ValueError, "amendment_required_for_write"):
            o.observe(replay, clock=self.fixture.clock, decision_capture=decision)
        decision.assert_not_called()
        self.fixture.study = o.Study(self.fixture.root, self.fixture.policy, self.fixture.policy_pin, reference)
        self.case.observe()

    def test_effective_time_is_checked_before_capture_event_and_report(self):
        reference = self.amendment({"effective_at_ns": self.fixture.clock.wall_ns + 10_000_000_000})
        study = o.Study(self.fixture.root, self.fixture.policy, self.fixture.policy_pin, reference)
        capture = mock.Mock()
        with self.assertRaisesRegex(ValueError, "not_effective"):
            o.observe(study, clock=self.fixture.clock, decision_capture=capture)
        capture.assert_not_called()
        with self.assertRaisesRegex(ValueError, "not_effective"):
            study.append("marks", [], self.fixture.clock)
        with self.assertRaisesRegex(ValueError, "not_effective"):
            o.execute(study, Path("unused"), Path("unused"), clock=self.fixture.clock, execution_capture=capture)
        capture.assert_not_called()
        self.assertEqual(list((self.fixture.root / "events").iterdir()), [])
        self.assertEqual(list((self.fixture.root / "reports").iterdir()), [])

    def test_policy_schema_reason_commit_and_clock_validation(self):
        fields = (
            {"schema": "other"}, {"policy": {**self.fixture.policy_pin, "sha256": "0" * 64}},
            {"reason": " "}, {"git_commit": "short"}, {"created_wall_ns": True},
            {"effective_at_ns": self.fixture.clock.wall_ns - 1},
            {"source_directory": str(self.root / "research" / "..")},
        )
        for changes in fields:
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                i.validate(self.amendment(changes), self.fixture.policy_pin)

    def test_exact_code_coverage_rejects_missing_duplicate_and_external_pins(self):
        original = s.read_pin(self.amendment())
        for pins in (original["code_pins"][1:], original["code_pins"] + original["code_pins"][:1],
                     original["code_pins"] + [self.fixture.policy_pin]):
            with self.subTest(count=len(pins)), self.assertRaisesRegex(ValueError, "code_coverage_mismatch"):
                i.validate(self.amendment({"code_pins": pins}), self.fixture.policy_pin)

    def test_historical_source_hashes_and_coverage_are_verified_without_runtime_binding(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "research").mkdir()
            code = root / "research/example.py"
            code.write_text("VALUE = 1\n")
            reference = self.amendment(source_root=root)
            i.validate(reference, self.fixture.policy_pin)
            with self.assertRaisesRegex(ValueError, "runtime_root_mismatch"):
                i.validate(reference, self.fixture.policy_pin, active=True)
            code.write_text("VALUE = 2\n")
            with self.assertRaisesRegex(ValueError, "code_pin_mismatch"):
                i.validate(reference, self.fixture.policy_pin)
            code.write_text("VALUE = 1\n")
            (root / "research/addition.py").write_text("VALUE = 3\n")
            with self.assertRaisesRegex(ValueError, "code_coverage_mismatch"):
                i.validate(reference, self.fixture.policy_pin)

    def test_amendment_pin_tampering_and_mixed_runtime_imports_are_rejected(self):
        reference = self.amendment()
        with self.assertRaisesRegex(ValueError, "amendment_pin_mismatch"):
            i.validate({**reference, "sha256": "0" * 64}, self.fixture.policy_pin)
        foreign = mock.Mock(__file__=str(self.fixture.root / "foreign.py"))
        with mock.patch.dict(i.sys.modules, {"research.foreign": foreign}):
            with self.assertRaisesRegex(ValueError, "imported_module_mismatch"):
                i.validate(reference, self.fixture.policy_pin, active=True)

    def test_history_rejects_early_missing_and_rollback_amendments(self):
        first = self.amendment()
        effective = s.read_pin(first)["effective_at_ns"]
        second = self.amendment({"created_wall_ns": effective + 10, "effective_at_ns": effective + 11})
        self.assertEqual(i.history([(effective, first), (effective + 11, second)],
                                  self.fixture.policy_pin)[0], second)
        cases = (
            [(effective - 1, first)],
            [(effective, first), (effective + 1, None)],
            [(effective, first), (effective + 11, second), (effective + 12, first)],
        )
        for records in cases:
            with self.subTest(records=records), self.assertRaises(ValueError):
                i.history(records, self.fixture.policy_pin)

    def test_report_only_amendment_prevents_unamended_writes_on_restart(self):
        reference = self.amendment()
        effective = s.read_pin(reference)["effective_at_ns"]
        o.publish(self.fixture.root / "reports/001.json", {
            "created_wall_ns": effective, "implementation_amendment": reference})
        study = self.fixture.reload()
        self.fixture.clock.advance(10_000_000)
        with self.assertRaisesRegex(ValueError, "amendment_required_for_write"):
            study.append("marks", [], self.fixture.clock)

    def test_event_clock_regression_and_active_amendment_rollback_are_rejected(self):
        first = self.amendment()
        self.activate(first)
        self.fixture.study.append("marks", [], self.fixture.clock)
        last = self.fixture.study.last_write_wall_ns
        with self.assertRaisesRegex(ValueError, "write_clock_regressed"):
            self.fixture.study.require_write(last - 1)
        second = self.amendment()
        self.activate(second)
        self.fixture.study.append("marks", [], self.fixture.clock)
        old = o.Study(self.fixture.root, self.fixture.policy, self.fixture.policy_pin, first)
        with self.assertRaisesRegex(ValueError, "chronology_rollback"):
            old.append("marks", [], self.fixture.clock)
        path = self.fixture.root / "events/00000001.json"
        event = json.loads(path.read_text())
        event["created"]["wall_ns"] = last - 1
        path.chmod(0o600)
        path.write_text(json.dumps(event))
        with self.assertRaisesRegex(ValueError, "event_clock_regressed"):
            self.fixture.reload()

    def test_original_policy_code_pins_are_still_checked(self):
        source_file = self.fixture.root / "original.py"
        source_file.write_text("original\n")
        pinned = s.pin(source_file)
        path = self.case.policy_path("original-policy", changes={"code_pins": [pinned]})
        source_file.write_text("changed\n")
        with self.assertRaisesRegex(ValueError, "implementation_pin_mismatch"):
            o.load_policy(path)

    def test_cli_accepts_and_passes_amendment_pin(self):
        reference = self.amendment()
        with mock.patch("sys.argv", ["observe", "--study", str(self.fixture.root),
                                     "--implementation-amendment", reference["path"]]), \
             mock.patch.object(o, "load_policy", return_value=(self.fixture.policy, self.fixture.policy_pin)), \
             mock.patch.object(o, "Study") as study, \
             mock.patch.object(o, "observe", return_value=({"path": "fixture"}, {})), \
             mock.patch("builtins.print"):
            o.main()
        study.assert_called_once_with(self.fixture.root, self.fixture.policy, self.fixture.policy_pin, reference)
