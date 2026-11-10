from copy import deepcopy
from decimal import Decimal
import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from research.hl_book.analyzer import canonical
from research.hl_book.followup import (boundary_evidence, complete_capture,
    digest, followup, read_immutable, resolve_endpoint, run, validate_inventory)
from research.hl_book.momentum import PROPOSAL_SHA256, endpoint_outcome
from research.hl_book.tests.test_analyzer import event, raw_capture
from research.hl_book.tests.test_momentum import capture, point


def decorate(data, name):
    data["header"]["source_path"] = "/dev/shm/test-SOL-book.json"
    data["footer"] = dict(capture_finished_at_epoch=data["observed_until_epoch"])
    data["input_sha256"] = name
    data["capture_complete"] = True
    data["raw_events"] = [dict(kind="book_observation", poll_sequence=book["poll_sequence"],
        collector_received_at_epoch=book["observed"], mirror_received_at_epoch=book["receipt"],
        book_source_time_ms=book["source"]*1000,
        source_sha256=digest(dict(source=book["source"], bid=str(book["values"]["bid"]))),
        elapsed_monotonic_seconds=book["observed"]-data["header"]["capture_started_at_epoch"])
        for book in data["books"]]
    return data


def fixture():
    # A spans hh:47:14 -> hh+1:47:14. Grid59 crosses the following funding hour.
    a = decorate(capture(3600, base=38834.0), "A_fixture")
    b = decorate(capture(1000, base=a["observed_until_epoch"]+18.5), "B_fixture")
    rows = []
    for grid in range(5, 60):
        control = endpoint_outcome(a, grid*60+1)
        if grid == 58:
            control = dict(status="entry_capacity_unknown", entered_quote_benchmark=False)
        if grid == 30:
            control = dict(control, status="exit_unresolved_capacity", unresolved_exposure=True)
            control.pop("net_quoted_return_bps", None)
        candidate = deepcopy(control) if grid in (19, 49, 50, 51, 52) else dict(
            status="entry_cancelled_signal_false" if grid == 48 else "signal_nonqualifying",
            entered_quote_benchmark=False)
        rows.append(dict(grid_index=grid, scheduled_at_epoch=38834.0+grid*60,
            decision_features=dict(qualifies=grid in (19, 48, 49, 50, 51, 52)),
            candidate=candidate, broad_long_control=control))
    report = dict(rows=rows)
    targets = []
    for row in rows:
        names = [name for name in ("candidate", "broad_long_control")
                 if row[name]["entered_quote_benchmark"] and row[name]["status"] == "exit_unresolved_missing"
                 and row[name]["exit_deadline_epoch"] > a["footer"]["capture_finished_at_epoch"]]
        if names:
            targets.append(dict(grid_index=row["grid_index"], affected_alternatives=names,
                frozen_original_row=deepcopy(row), frozen_original_row_sha256=digest(row)))
    design = dict(inputs=dict(all_A_rows_sha256=digest(rows)), frozen_targets=targets,
        inventory=dict(A_capture_finished_at_epoch=a["footer"]["capture_finished_at_epoch"],
            affected_grid_indices=[item["grid_index"] for item in targets], distinct_grid_rows=14,
            broad_control_tail_count=14, candidate_tail_count=4, alternative_endpoint_records_in_scope=18))
    return design, report, a, b


def original(report, grid=49):
    return next(row["broad_long_control"] for row in report["rows"] if row["grid_index"] == grid)


def selected_book(b, entry):
    return next(book for book in b["books"] if book["source"] >= entry["exit_deadline_epoch"])


def resolve(report, a, b, grid=49):
    return resolve_endpoint(original(report, grid), a, b, boundary_evidence(a, b))


def serialize_capture(data, script):
    header = dict(kind="capture_start", version="existing-hl-book-capture-v1",
        capture_started_at_epoch=data["header"]["capture_started_at_epoch"],
        duration_limit_seconds=data["observed_until_epoch"]-data["header"]["capture_started_at_epoch"],
        source_path=data["header"]["source_path"], script_sha256=script)
    events = []
    for item in data["books"]:
        values = item["values"]
        record = event(item["observed"], item["poll_sequence"], source=item["source"],
            bid=str(values["bid"]), ask=str(values["ask"]), bid_q=str(values["bid_q"]), ask_q=str(values["ask_q"]))
        record["elapsed_monotonic_seconds"] = item["observed"]-header["capture_started_at_epoch"]
        events.append(record)
    raw = b"".join(canonical(row)+b"\n" for row in [header]+events)
    footer = dict(kind="capture_complete", version=header["version"],
        capture_finished_at_epoch=data["observed_until_epoch"], records_before_footer=len(events)+1,
        bytes_before_footer=len(raw), sha256_before_footer=hashlib.sha256(raw).hexdigest(),
        stop_reason="duration_complete", elapsed_monotonic_seconds=header["duration_limit_seconds"],
        counters=dict(book_observation=len(events)), attempted_polls=len(events),
        distinct_observed_book_fingerprints=len(events))
    return raw+canonical(footer)+b"\n"


def disk_inputs(directory, design, report, a, b):
    paths = {key: Path(directory)/key for key in ("design", "report", "launch", "A", "B")}
    raw_a, raw_b = serialize_capture(a, "a"*64), serialize_capture(b, "b"*64)
    paths["A"].write_bytes(raw_a)
    paths["B"].write_bytes(raw_b)
    report = deepcopy(report)
    folder = Path(__file__).resolve().parents[1]
    report.update(method_sha256=PROPOSAL_SHA256,
        implementation_sha256=hashlib.sha256((folder/"momentum.py").read_bytes()).hexdigest(),
        loader_sha256=hashlib.sha256((folder/"analyzer.py").read_bytes()).hexdigest())
    paths["report"].write_bytes(canonical(report))
    launch = dict(header_sha256=hashlib.sha256(raw_b.splitlines(keepends=True)[0]).hexdigest(),
        output="/frozen/B", prior_capture=dict(sha256=hashlib.sha256(raw_a).hexdigest()))
    paths["launch"].write_bytes(canonical(launch))
    design = deepcopy(design)
    design["inputs"].update(A_report_sha256=hashlib.sha256(paths["report"].read_bytes()).hexdigest(),
        B_launch_manifest_sha256=hashlib.sha256(paths["launch"].read_bytes()).hexdigest(),
        A_method_sha256=report["method_sha256"], A_implementation_sha256=report["implementation_sha256"],
        A_loader_sha256=report["loader_sha256"], capture_A_sha256=hashlib.sha256(raw_a).hexdigest(),
        B_started_at_epoch=b["header"]["capture_started_at_epoch"], B_expected_recorder_sha256="b"*64,
        B_expected_due_at_epoch=b["observed_until_epoch"], B_capture_expected_path="/frozen/B")
    paths["design"].write_bytes(canonical(dict(design=design, design_sha256=digest(design))))
    return paths, digest(design), hashlib.sha256(raw_b).hexdigest()


class FollowupTests(unittest.TestCase):
    def setUp(self):
        self.design, self.report, self.a, self.b = fixture()

    def test_all_fourteen_control_tails_and_four_candidate_tails_are_retained(self):
        before = canonical(self.report)
        result = followup(self.design, self.report, self.a, self.b)
        self.assertEqual(canonical(self.report), before)
        self.assertEqual(result["affected_grid_count"], 14)
        self.assertEqual(result["affected_endpoint_count"], 18)
        self.assertEqual(len(result["rows"]), 55)
        self.assertEqual([item["grid_index"] for item in result["changes"]], list(range(45, 58))+[59])
        for name in ("candidate", "broad_long_control"):
            self.assertEqual(result["original_summary"][name]["entered_quote_benchmarks"],
                             result["supplemental_summary"][name]["entered_quote_benchmarks"])
        self.assertEqual(result["supplemental_summary"]["paired_common_eligibility"]["identity_mismatch_count"], 0)
        self.assertNotIn("total_pnl", result)

    def test_missing_control_extra_mature_target_or_duplicate_target_rejected(self):
        for change in ("omit", "mature", "duplicate"):
            with self.subTest(change=change):
                design = deepcopy(self.design)
                if change == "omit":
                    design["frozen_targets"].pop(0)
                elif change == "duplicate":
                    design["frozen_targets"].append(deepcopy(design["frozen_targets"][0]))
                else:
                    design["frozen_targets"][0]["grid_index"] = 30
                with self.assertRaisesRegex(ValueError, "inventory"):
                    validate_inventory(design, self.report, self.a)

    def test_changed_feature_quantity_fee_deadline_or_nontarget_row_rejected(self):
        for mutation in ("feature", "quantity", "fee", "deadline", "other_row"):
            with self.subTest(mutation=mutation):
                report = deepcopy(self.report)
                target = next(row for row in report["rows"] if row["grid_index"] == 49)
                if mutation == "feature":
                    target["decision_features"]["qualifies"] = False
                elif mutation == "other_row":
                    report["rows"][0]["scheduled_at_epoch"] += 1
                else:
                    key = {"quantity": "hypothetical_unrounded_quantity", "fee": "entry_fee_quote_currency",
                           "deadline": "exit_deadline_epoch"}[mutation]
                    target["candidate"][key] = "999" if mutation != "deadline" else 999.0
                with self.assertRaisesRegex(ValueError, "rows_changed"):
                    followup(self.design, report, self.a, self.b)

    def test_recomputed_all_rows_hash_cannot_hide_frozen_target_change(self):
        report, design = deepcopy(self.report), deepcopy(self.design)
        row = next(row for row in report["rows"] if row["grid_index"] == 49)
        row["decision_features"]["qualifies"] = False
        design["inputs"]["all_A_rows_sha256"] = digest(report["rows"])
        with self.assertRaisesRegex(ValueError, "target_row_changed"):
            validate_inventory(design, report, self.a)

    def test_control_followup_preserves_nonqualification_cancellation_and_mature_outcomes(self):
        result = followup(self.design, self.report, self.a, self.b)
        original_rows = {row["grid_index"]: row for row in self.report["rows"]}
        for row in result["rows"]:
            grid = row["grid_index"]
            if grid not in self.design["inventory"]["affected_grid_indices"]:
                self.assertEqual(row, original_rows[grid])
            elif grid not in (49, 50, 51, 52):
                self.assertEqual(row["candidate"], original_rows[grid]["candidate"])
            else:
                self.assertEqual(row["candidate"], row["broad_long_control"])
        grid48 = next(row for row in result["rows"] if row["grid_index"] == 48)
        self.assertEqual(grid48["candidate"]["status"], "entry_cancelled_signal_false")

    def test_grid45_exit_window_crossing_capture_gap_never_uses_later_price(self):
        result = resolve(self.report, self.a, self.b, 45)
        self.assertEqual(result["status"], "exit_unresolved_capture_gap")
        self.assertTrue(result["unresolved_exposure"])
        self.assertNotIn("net_quoted_return_bps", result)
        self.assertEqual(result["exit_poll"], 0)  # Evidence retained, never called a valid exit.

    def test_ordinary_gap_inside_hold_preserves_endpoint_with_gap_disclosed(self):
        result = resolve(self.report, self.a, self.b)
        self.assertEqual(result["status"], "labeled")
        self.assertEqual(result["observed_gaps"]["maximum_distinct_book_collector_gap_seconds"], 18.5)
        self.assertIsNone(result["observed_gaps"]["all_publisher_updates_observed"])
        self.assertEqual(result["exit_capture_id"], "B")
        self.assertEqual(result["exit_source_sha256"], self.b["raw_events"][result["exit_poll"]]["source_sha256"])

    def test_first_invalid_or_shallow_exit_is_never_replaced(self):
        for mode in ("invalid", "shallow"):
            with self.subTest(mode=mode):
                b = deepcopy(self.b)
                book = selected_book(b, original(self.report))
                first_poll = book["poll_sequence"]
                if mode == "invalid":
                    book["valid"] = False
                    b["quality_breaks"].append(dict(poll_sequence=first_poll, observed=book["observed"], reasons=["locked_or_crossed_book"]))
                else:
                    book["values"]["bid_q"] = Decimal("0.01")
                b["books"][first_poll+1]["values"]["bid"] = Decimal("100000")
                result = resolve(self.report, self.a, b)
                self.assertEqual(result["exit_poll"], first_poll)
                self.assertEqual(result["status"], "exit_unresolved_coverage_or_invalid_frame" if mode == "invalid" else "exit_unresolved_capacity")
                self.assertTrue(result["unresolved_exposure"])

    def test_missing_poll_in_exit_window_is_not_ignored(self):
        item = original(self.report)
        book = selected_book(self.b, item)
        self.b["quality_breaks"].append(dict(poll_sequence=book["poll_sequence"]-1,
            observed=item["exit_intent_epoch"], reasons=["source_missing"]))
        self.assertEqual(resolve(self.report, self.a, self.b)["status"], "exit_unresolved_coverage_or_invalid_frame")

    def test_opaque_payload_fault_during_hold_vetoes_endpoint(self):
        self.b["quality_breaks"].append(dict(poll_sequence=1, observed=self.b["books"][1]["observed"], reasons=["invalid_source_payload"]))
        self.assertEqual(resolve(self.report, self.a, self.b)["status"], "exit_unresolved_clock_identity_or_payload_fault")

    def test_fault_after_selected_exit_does_not_erase_earlier_endpoint(self):
        book = selected_book(self.b, original(self.report))
        later = self.b["books"][book["poll_sequence"]+1]
        self.b["quality_breaks"].append(dict(poll_sequence=later["poll_sequence"], observed=later["observed"], reasons=["invalid_source_payload"]))
        self.assertEqual(resolve(self.report, self.a, self.b)["status"], "labeled")

    def test_first_endpoint_lateness_and_freshness_are_enforced(self):
        for mode in ("late", "stale"):
            with self.subTest(mode=mode):
                b = deepcopy(self.b)
                entry = original(self.report)
                book = selected_book(b, entry)
                if mode == "late":
                    b["books"] = [item for item in b["books"] if item["source"] < entry["exit_deadline_epoch"] or item["source"] > entry["exit_deadline_epoch"]+1.5]
                else:
                    book["observed"] = book["source"]+1.5001
                result = resolve(self.report, self.a, b)
                self.assertEqual(result["status"], "exit_unresolved_late" if mode == "late" else "exit_unresolved_invalid")

    def test_original_quantity_and_subcent_actual_notional_fee_preserved(self):
        original_item = original(self.report)
        result = resolve(self.report, self.a, self.b)
        self.assertEqual(result["hypothetical_unrounded_quantity"], original_item["hypothetical_unrounded_quantity"])
        self.assertEqual(result["entry_fee_quote_currency"], "0.045")
        quantity = Decimal(result["hypothetical_unrounded_quantity"])
        self.assertAlmostEqual(float(result["exit_fee_quote_currency"]), float(quantity*Decimal(result["exit_price"])*Decimal("0.00045")), places=15)
        self.assertNotEqual(Decimal(result["fees_per_100"]), Decimal(result["fees_per_100"]).quantize(Decimal("0.01")))

    def test_grid59_crossing_funding_hour_remains_unknown(self):
        result = resolve(self.report, self.a, self.b, 59)
        self.assertEqual(result["status"], "funding_unknown")
        self.assertFalse(result["unresolved_exposure"])
        self.assertIn("gross_quoted_return_bps", result)
        self.assertNotIn("net_quoted_return_bps", result)
        self.assertIsNone(result["total_net_quoted_return_bps"])

    def test_source_mirror_wall_or_source_path_boundary_regression_vetoes(self):
        for field in ("book_source_time_ms", "mirror_received_at_epoch", "collector_received_at_epoch", "path"):
            with self.subTest(field=field):
                b = deepcopy(self.b)
                if field == "path":
                    b["header"]["source_path"] = "/another/source"
                else:
                    b["raw_events"][0][field] = self.a["raw_events"][-1][field]-1
                result = resolve(self.report, self.a, b)
                self.assertEqual(result["status"], "exit_unresolved_clock_identity_or_payload_fault")

    def test_same_source_timestamp_conflicting_content_is_not_new_identity(self):
        self.b["raw_events"][0]["book_source_time_ms"] = self.a["raw_events"][-1]["book_source_time_ms"]
        self.assertEqual(resolve(self.report, self.a, self.b)["status"], "exit_unresolved_clock_identity_or_payload_fault")

    def test_global_duplicate_boundary_book_excluded_and_monotonic_reset_allowed(self):
        last_a = self.a["raw_events"][-1]
        first = self.b["raw_events"][0]
        first.update(source_sha256=last_a["source_sha256"], book_source_time_ms=last_a["book_source_time_ms"])
        self.b["books"][0]["source"] = self.a["books"][-1]["source"]
        boundary = boundary_evidence(self.a, self.b)
        self.assertEqual(boundary["globally_duplicate_B_book_polls"], [0])
        self.assertEqual(boundary["faults"], [])
        self.assertEqual(boundary["first_B_distinct_book_observed_epoch"], self.b["books"][1]["observed"])
        self.assertEqual(resolve(self.report, self.a, self.b)["status"], "labeled")

    def test_unobserved_tail_retains_exposure_and_never_zero_imputes(self):
        entry = original(self.report)
        self.b["books"] = [book for book in self.b["books"] if book["source"] < entry["exit_deadline_epoch"]]
        result = resolve(self.report, self.a, self.b)
        self.assertEqual(result["status"], "exit_unresolved_missing")
        self.assertTrue(result["unresolved_exposure"])
        self.assertNotIn("net_quoted_return_bps", result)

    def test_b_standalone_books_and_anchor_never_mutated(self):
        before = deepcopy(self.b)
        followup(self.design, self.report, self.a, self.b)
        self.assertEqual(self.b, before)

    def test_complete_capture_rejects_corruption_incomplete_and_wrong_hash(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder)/"capture.jsonl"
            valid = raw_capture([event(3601.0), event(3601.5, 1)])
            path.write_bytes(valid)
            value = complete_capture(path, hashlib.sha256(valid).hexdigest())
            self.assertEqual(len(value["raw_events"]), 2)
            with self.assertRaisesRegex(ValueError, "hash_mismatch"):
                complete_capture(path, "0"*64)
            for corruption in ("prefix", "footer", "sequence", "counter"):
                with self.subTest(corruption=corruption):
                    rows = [json.loads(line) for line in valid.splitlines()]
                    if corruption == "prefix":
                        rows.pop()
                    elif corruption == "footer":
                        rows[-1]["sha256_before_footer"] = "0"*64
                    else:
                        if corruption == "sequence":
                            rows[1]["poll_sequence"] = 99
                        else:
                            rows[-1]["counters"]["book_observation"] += 1
                        prefix = b"".join(canonical(row)+b"\n" for row in rows[:-1])
                        rows[-1].update(bytes_before_footer=len(prefix), sha256_before_footer=hashlib.sha256(prefix).hexdigest())
                    bad = b"".join(canonical(row)+b"\n" for row in rows)
                    path.write_bytes(bad)
                    with self.assertRaises(ValueError):
                        complete_capture(path, hashlib.sha256(bad).hexdigest())

    def test_input_reader_rejects_device_and_oversized_file(self):
        with self.assertRaisesRegex(ValueError, "bounded_regular"):
            read_immutable("/dev/zero")
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder)/"big"
            path.write_bytes(b"12345")
            with self.assertRaisesRegex(ValueError, "bounded_regular"):
                read_immutable(path, maximum=4)

    def test_run_validates_complete_disk_inputs_without_changing_sources(self):
        with tempfile.TemporaryDirectory() as folder:
            paths, frozen, b_hash = disk_inputs(folder, self.design, self.report, self.a, self.b)
            before = {key: path.read_bytes() for key, path in paths.items()}
            with patch("research.hl_book.followup.DESIGN_SHA256", frozen):
                result = run(paths["design"], paths["A"], paths["report"], paths["launch"], paths["B"], b_hash)
            self.assertEqual(result["affected_endpoint_count"], 18)
            self.assertEqual(result["capture_B_sha256"], b_hash)
            self.assertEqual({key: path.read_bytes() for key, path in paths.items()}, before)

    def test_run_rejects_changed_pinned_report_launch_design_and_B_header(self):
        for field in ("report", "launch", "design", "B_header"):
            with self.subTest(field=field), tempfile.TemporaryDirectory() as folder:
                paths, frozen, b_hash = disk_inputs(folder, self.design, self.report, self.a, self.b)
                if field == "B_header":
                    rows = [json.loads(line) for line in paths["B"].read_bytes().splitlines()]
                    rows[0]["script_sha256"] = "c"*64
                    prefix = b"".join(canonical(row)+b"\n" for row in rows[:-1])
                    rows[-1].update(bytes_before_footer=len(prefix), sha256_before_footer=hashlib.sha256(prefix).hexdigest())
                    raw = prefix+canonical(rows[-1])+b"\n"
                    paths["B"].write_bytes(raw)
                    b_hash = hashlib.sha256(raw).hexdigest()
                else:
                    value = json.loads(paths[field].read_bytes())
                    value["changed"] = True
                    if field == "design":
                        value["design"]["changed"] = True
                    paths[field].write_bytes(canonical(value))
                with patch("research.hl_book.followup.DESIGN_SHA256", frozen), self.assertRaises(ValueError):
                    run(paths["design"], paths["A"], paths["report"], paths["launch"], paths["B"], b_hash)

    def test_run_rejects_current_implementation_different_from_frozen_report(self):
        with tempfile.TemporaryDirectory() as folder:
            paths, _, b_hash = disk_inputs(folder, self.design, self.report, self.a, self.b)
            report = json.loads(paths["report"].read_bytes())
            report["implementation_sha256"] = "0"*64
            paths["report"].write_bytes(canonical(report))
            document = json.loads(paths["design"].read_bytes())
            document["design"]["inputs"].update(A_implementation_sha256="0"*64,
                A_report_sha256=hashlib.sha256(paths["report"].read_bytes()).hexdigest())
            frozen = digest(document["design"])
            document["design_sha256"] = frozen
            paths["design"].write_bytes(canonical(document))
            with patch("research.hl_book.followup.DESIGN_SHA256", frozen), self.assertRaisesRegex(ValueError, "current_frozen_source_changed"):
                run(paths["design"], paths["A"], paths["report"], paths["launch"], paths["B"], b_hash)


if __name__ == "__main__":
    unittest.main()
