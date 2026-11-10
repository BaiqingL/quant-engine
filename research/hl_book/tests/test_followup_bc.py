from copy import deepcopy
from decimal import Decimal
import hashlib
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from research.hl_book.analyzer import canonical, strict_json
from research.hl_book.followup import ENTRY_KEYS, digest
from research.hl_book.followup_bc import (FROZEN_KEYS, TARGET_GRIDS, followup,
    run, validate_inventory, validate_launch)
from research.hl_book.momentum import PROPOSAL_SHA256, endpoint_outcome
from research.hl_book.tests.test_followup import decorate, serialize_capture
from research.hl_book.tests.test_momentum import capture


def fixture():
    b = decorate(capture(3600, base=38853.0), "B_fixture")
    c = decorate(capture(900, base=b["observed_until_epoch"]+334.2), "C_fixture")
    rows = []
    for grid in range(5, 60):
        control = endpoint_outcome(b, grid*60+1)
        if grid in (46, 50, 51, 54):
            control = dict(status="entry_capacity_unknown", entered_quote_benchmark=False)
        if grid == 30:
            control = dict(control, status="exit_unresolved_capacity", unresolved_exposure=True)
            control.pop("net_quoted_return_bps", None)
        candidate = deepcopy(control) if grid in (22, 28, 29, 31, 57) else dict(
            status="signal_nonqualifying", entered_quote_benchmark=False)
        rows.append(dict(grid_index=grid, scheduled_at_epoch=38853.0+grid*60,
            decision_features=dict(qualifies=grid in (22, 28, 29, 31, 57)),
            candidate=candidate, broad_long_control=control))
    report = dict(rows=rows)
    targets = []
    for row in rows:
        if row["grid_index"] not in TARGET_GRIDS:
            continue
        names = ["broad_long_control"] + (["candidate"] if row["grid_index"] == 57 else [])
        targets.append(dict(grid_index=row["grid_index"], scheduled_at_epoch=row["scheduled_at_epoch"],
            original_row_sha256=digest(row), candidate_original_status=row["candidate"]["status"],
            broad_control_original_status=row["broad_long_control"]["status"],
            affected_alternatives={name: {key: row[name][key] for key in FROZEN_KEYS} for name in names}))
    plan = dict(all_B_rows_sha256=digest(rows), B_finished_at_epoch=b["observed_until_epoch"],
        frozen_targets=targets, tail_grid_count=11, broad_control_tail_count=11,
        candidate_tail_count=1, alternative_endpoint_count=12)
    return plan, report, b, c


def serialized(data, script):
    records = [strict_json(line) for line in serialize_capture(data, script).splitlines()]
    records[0].update(maximum_output_bytes=16*1024*1024, poll_interval_seconds=.25)
    raw = b"".join(canonical(record)+b"\n" for record in records[:-1])
    records[-1].update(bytes_before_footer=len(raw), sha256_before_footer=hashlib.sha256(raw).hexdigest())
    return raw+canonical(records[-1])+b"\n"


def disk_inputs(folder, plan, report, b, c):
    paths = {key: Path(folder)/key for key in ("plan", "report", "launch", "B", "C")}
    raw_b, raw_c = serialized(b, "b"*64), serialized(c, "c"*64)
    paths["B"].write_bytes(raw_b)
    paths["C"].write_bytes(raw_c)
    source_folder = Path(__file__).resolve().parents[1]
    report = deepcopy(report)
    report.update(method_sha256=PROPOSAL_SHA256,
        implementation_sha256=hashlib.sha256((source_folder/"momentum.py").read_bytes()).hexdigest(),
        loader_sha256=hashlib.sha256((source_folder/"analyzer.py").read_bytes()).hexdigest(),
        capture=dict(input_sha256=hashlib.sha256(raw_b).hexdigest()))
    paths["report"].write_bytes(canonical(report))
    plan = deepcopy(plan)
    plan.update(B_report_sha256=hashlib.sha256(paths["report"].read_bytes()).hexdigest(),
        B_capture_sha256=hashlib.sha256(raw_b).hexdigest(), B_method_sha256=report["method_sha256"],
        B_momentum_source_sha256=report["implementation_sha256"], B_loader_sha256=report["loader_sha256"],
        output="/frozen/C", source=b["header"]["source_path"], recorder_path="/frozen/recorder.py",
        duration_seconds=900.0, poll_seconds=.25, maximum_output_bytes=16*1024*1024,
        recorder_sha256="c"*64, recorder_version="existing-hl-book-capture-v1",
        not_before=c["header"]["capture_started_at_epoch"]-1)
    paths["plan"].write_bytes(canonical(plan))
    plan_hash = hashlib.sha256(paths["plan"].read_bytes()).hexdigest()
    launch = dict(plan_sha256=plan_hash, frozen_plan_sha256=plan_hash,
        output=plan["output"], header=strict_json(raw_c.splitlines()[0]),
        header_sha256=hashlib.sha256(raw_c.splitlines(keepends=True)[0]).hexdigest(),
        started_at_epoch=c["header"]["capture_started_at_epoch"], due_at_epoch=c["observed_until_epoch"],
        command=["python3", plan["recorder_path"], "--source", plan["source"], "--output", plan["output"],
                 "--duration-seconds", "900", "--poll-seconds", "0.25", "--max-output-mib", "16"])
    paths["launch"].write_bytes(canonical(launch))
    return paths, plan_hash, hashlib.sha256(paths["launch"].read_bytes()).hexdigest(), hashlib.sha256(raw_c).hexdigest()


class BCFollowupTests(unittest.TestCase):
    def setUp(self):
        self.plan, self.report, self.b, self.c = fixture()

    def test_complete_frozen_inventory_and_original_inputs_preserved(self):
        before = deepcopy((self.plan, self.report, self.b, self.c))
        result = followup(self.plan, self.report, self.b, self.c)
        self.assertEqual((self.plan, self.report, self.b, self.c), before)
        self.assertEqual((result["affected_grid_count"], result["affected_endpoint_count"]), (11, 12))
        self.assertEqual([item["grid_index"] for item in result["changes"]], list(TARGET_GRIDS))
        self.assertEqual(len(result["rows"]), 55)
        for original, row in zip(self.report["rows"], result["rows"]):
            if row["grid_index"] not in TARGET_GRIDS:
                self.assertEqual(row, original)
            else:
                for name in ("candidate", "broad_long_control"):
                    if not original[name]["entered_quote_benchmark"]:
                        self.assertEqual(row[name], original[name])
                    else:
                        self.assertEqual({key: row[name][key] for key in ENTRY_KEYS},
                                         {key: original[name][key] for key in ENTRY_KEYS})
        self.assertEqual(result["supplemental_summary"]["paired_common_eligibility"]["identity_mismatch_count"], 0)
        self.assertEqual(result["rows"][57-5]["candidate"], result["rows"][57-5]["broad_long_control"])
        self.assertNotIn("total_pnl", result)

    def test_all_four_missed_exit_windows_stay_unresolved(self):
        result = followup(self.plan, self.report, self.b, self.c)
        for grid in (45, 47, 48, 49):
            item = result["rows"][grid-5]["broad_long_control"]
            self.assertEqual(item["status"], "exit_unresolved_capture_gap")
            self.assertTrue(item["unresolved_exposure"])
            self.assertNotIn("net_quoted_return_bps", item)

    def test_both_hour_crossing_endpoints_keep_funding_unknown(self):
        result = followup(self.plan, self.report, self.b, self.c)
        for grid in (58, 59):
            item = result["rows"][grid-5]["broad_long_control"]
            self.assertEqual(item["status"], "funding_unknown")
            self.assertIsNone(item["total_net_quoted_return_bps"])
            self.assertNotIn("net_quoted_return_bps", item)
        self.assertEqual(result["rows"][30-5], self.report["rows"][30-5])

    def test_capture_roles_correct_and_no_A_provenance(self):
        result = followup(self.plan, self.report, self.b, self.c)
        item = result["rows"][57-5]["candidate"]
        self.assertEqual((item["entry_capture_id"], item["exit_capture_id"]), ("B", "C"))
        self.assertIn("last_B_distinct_book_observed_epoch", result["boundary"])
        self.assertIn("first_C_distinct_book_observed_epoch", result["boundary"])
        self.assertNotIn("source_highwater_A", result["boundary"])

    def test_invalid_or_shallow_first_exit_never_retried(self):
        original = self.report["rows"][57-5]["candidate"]
        for invalid in (False, True):
            c = deepcopy(self.c)
            first = next(book for book in c["books"] if book["source"] >= original["exit_deadline_epoch"])
            if invalid:
                first["valid"] = False
            else:
                first["values"]["bid_q"] = Decimal("0.01")
            result = followup(self.plan, self.report, self.b, c)["rows"][57-5]["candidate"]
            self.assertEqual(result["exit_poll"], first["poll_sequence"])
            self.assertEqual(result["status"], "exit_unresolved_invalid" if invalid else "exit_unresolved_capacity")

    def test_inventory_omission_duplicate_mature_or_extra_alternative_rejected(self):
        for mode in ("omit", "duplicate", "mature", "extra"):
            plan = deepcopy(self.plan)
            if mode == "omit":
                plan["frozen_targets"].pop()
            elif mode == "duplicate":
                plan["frozen_targets"].append(plan["frozen_targets"][0])
            elif mode == "mature":
                plan["frozen_targets"][0]["grid_index"] = 30
            else:
                plan["frozen_targets"][0]["affected_alternatives"]["other"] = {}
            with self.assertRaisesRegex(ValueError, "inventory|alternatives"):
                validate_inventory(plan, self.report, self.b)

    def test_frozen_entry_or_nontarget_signal_cannot_change(self):
        for mode in ("entry", "feature", "frozen_snapshot"):
            plan, report = deepcopy(self.plan), deepcopy(self.report)
            if mode == "entry":
                report["rows"][57-5]["candidate"]["hypothetical_unrounded_quantity"] = "2"
            elif mode == "feature":
                report["rows"][0]["decision_features"]["qualifies"] = True
            else:
                plan["frozen_targets"][0]["affected_alternatives"]["broad_long_control"]["entry_price"] = "2"
            with self.assertRaisesRegex(ValueError, "rows_changed|entry_changed"):
                validate_inventory(plan, report, self.b)

    def test_run_validates_real_disk_bytes_without_mutating_inputs(self):
        with tempfile.TemporaryDirectory() as folder:
            paths, ph, lh, ch = disk_inputs(folder, self.plan, self.report, self.b, self.c)
            before = {key: path.read_bytes() for key, path in paths.items()}
            with patch("research.hl_book.followup_bc.PLAN_SHA256", ph), patch("research.hl_book.followup_bc.LAUNCH_SHA256", lh):
                result = run(paths["plan"], paths["B"], paths["report"], paths["launch"], paths["C"], ch)
            self.assertEqual(result["capture_C_sha256"], ch)
            self.assertEqual(result["affected_endpoint_count"], 12)
            self.assertEqual(before, {key: path.read_bytes() for key, path in paths.items()})

    def test_run_rejects_changed_plan_launch_report_or_capture(self):
        for key in ("plan", "launch", "report", "C"):
            with self.subTest(key=key), tempfile.TemporaryDirectory() as folder:
                paths, ph, lh, ch = disk_inputs(folder, self.plan, self.report, self.b, self.c)
                paths[key].write_bytes(paths[key].read_bytes()+b" ")
                with patch("research.hl_book.followup_bc.PLAN_SHA256", ph), patch("research.hl_book.followup_bc.LAUNCH_SHA256", lh):
                    with self.assertRaises(ValueError):
                        run(paths["plan"], paths["B"], paths["report"], paths["launch"], paths["C"], ch)

    def test_run_rejects_unreviewed_helpers(self):
        with tempfile.TemporaryDirectory() as folder:
            paths, ph, lh, ch = disk_inputs(folder, self.plan, self.report, self.b, self.c)
            with patch("research.hl_book.followup_bc.PLAN_SHA256", ph), patch("research.hl_book.followup_bc.LAUNCH_SHA256", lh), patch("research.hl_book.followup_bc.HELPERS_SHA256", "0"*64):
                with self.assertRaisesRegex(ValueError, "helpers_changed"):
                    run(paths["plan"], paths["B"], paths["report"], paths["launch"], paths["C"], ch)


if __name__ == "__main__":
    unittest.main()
