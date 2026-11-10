import copy
from datetime import datetime, timedelta, timezone
from contextlib import redirect_stdout
import io
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch

from research.policy_panel.study import PolicyPanel
from research.whale_flow.collector import Observer, PolicyBridge, main, pack_input, unpack_input
from research.whale_flow.storage import Journal
from research.whale_flow.study import WhaleStudy
from research.whale_flow.tests.test_collector import ImmediateExecutor


def snapshot(at):
    candidate = dict(chain="solana", pool_address="pool1", token_address="token1", symbol="TEST",
                     price_usd=1.0, liquidity_usd=500000.0, price_change_5m_pct=2.0,
                     price_change_1h_pct=5.0, buys_5m=40, sells_5m=10)
    quote = dict(pool_address="pool1", token_address="token1", slot=int(at * 10),
                 price_usd=1.0, liquidity_usd=500000.0, trade_fee_bps=30.0,
                 updated_at_epoch=at, source="SOLANA_RPC_SNAPSHOT", execution_liquidity_supported=True,
                 momentum_10s=dict(return_pct=2.0, reference_observed_at_epoch=at-10.0, actual_span_seconds=10.0),
                 entry_flow_confirmed=True,
                 m5_chg_pct=2.0, h1_chg_pct=5.0, m5_buys=40.0, m5_sells=10.0,
                 m5_bs_ratio=3.0, h1_bs_ratio=3.0, cabal_slots_delta=0)
    security = dict(chain="solana", token_address="token1", is_safe=True, mint_authority=None,
                    freeze_authority=None, rugcheck_normalised_score=1, lp_locked_pct=100.0,
                    verdict="PASSED_SOLANA_CONTRACT_SHIELD", checked_at_epoch=at)
    return dict(mode="PAPER", captured_at_epoch=at, release_revision="daemon-v1", latest_solana_slot=quote["slot"],
                sensor=dict(updated_at_epoch=at, sol_mid_px_usd=100.0, impulse_window_seconds=3.0,
                            sol_perp_3s_impulse_pct=0.1, sol_perp_l2_obi=0.1),
                candidates=[dict(candidate=candidate, quote=quote, security_check=security)])


def decisions(at):
    row = copy.deepcopy(snapshot(at)["candidates"][0])
    entry = WhaleStudy._entry(row["quote"])
    flat = WhaleStudy._liquidation(dict(entry=entry, entry_quote=row["quote"]), row["quote"])
    row.update(allow_entry=True, quote_rejection=None, control_rejection=None, entry=entry,
               features=dict(current_signal_before_cost_gate=True, current_entry=True,
                             signal_rejection=None, cost_rejection=None,
                             modeled_flat_net_pnl_usd=flat["net_pnl_usd"],
                             modeled_flat_cost_bps=-flat["net_return_bps_on_notional"]))
    return dict(schema_version=1, requested_rows=1, evaluated_at_epoch=at, rows=[row],
                shortlisted_markets=[["pool1", "token1"]])


def record(at):
    return dict(id=f"policy:{at}", kind="input_policy_panel", received_at_epoch=at,
                registration_cutoff_epoch=100.0, release_revision="daemon-v1",
                observer_revision="observer-v1", helper_sha256="native-v1", response=decisions(at))


class PolicyPanelIntegrationTests(unittest.TestCase):
    def test_rollback_checkpoint_recovers_panel_from_independent_anchor(self):
        with tempfile.TemporaryDirectory() as directory, Journal(directory) as journal:
            observer = Observer(journal, revision="observer-v1")
            observer.apply(record(101.0))
            expected = PolicyPanel.from_state(observer.policy_panel.to_state())
            extra = record(102.0)
            journal.append(pack_input(extra))
            expected.observe(extra["response"], 102.0, expected.revision)
            # Old collectors can decode response, ignore the unknown input kind,
            # then advance their shared cursor while dropping unknown fields.
            legacy = journal.load_checkpoint()
            legacy.pop("policy_panel_state")
            legacy.pop("policy_panel_summary")
            legacy["last_input_id"] = extra["id"]
            journal.checkpoint(legacy)
            recovered = Observer(journal, revision="new-observer-version", policy_panel=True)
            self.assertEqual(recovered.policy_panel.to_state(), expected.to_state())
            self.assertEqual(recovered.policy_panel.registration_cutoff_epoch, 100.0)
            self.assertEqual(len([r for r in journal.iter_records() if r["kind"] == "policy_panel_start"]), 3)

    def test_rollback_with_pruned_anchor_cursor_fails_explicitly(self):
        day = [datetime(2026, 1, 1, tzinfo=timezone.utc)]
        with tempfile.TemporaryDirectory() as directory, Journal(directory, retention_days=1, clock=lambda: day[0]) as journal:
            observer = Observer(journal, revision="observer-v1")
            observer.apply(record(101.0))
            legacy = journal.load_checkpoint()
            legacy.pop("policy_panel_state")
            legacy.pop("policy_panel_summary")
            day[0] += timedelta(days=2)
            journal.append(dict(id="legacy-later", kind="input_timer", received_at_epoch=200000.0))
            legacy["last_input_id"] = "legacy-later"
            journal.checkpoint(legacy)
            with self.assertRaisesRegex(ValueError, "incomplete_policy_panel_recovery_pruned_cursor"):
                Observer(journal, policy_panel=True)

    def test_missing_anchor_does_not_silently_reset_known_panel_history(self):
        with tempfile.TemporaryDirectory() as directory, Journal(directory) as journal:
            observer = Observer(journal)
            observer.apply(record(101.0))
            legacy = journal.load_checkpoint()
            legacy.pop("policy_panel_state")
            legacy.pop("policy_panel_summary")
            journal.checkpoint(legacy)
            load = journal.load_checkpoint
            with patch.object(journal, "load_checkpoint", side_effect=lambda **kwargs: None if kwargs else load()):
                with self.assertRaisesRegex(ValueError, "incomplete_policy_panel_recovery_missing_anchor"):
                    Observer(journal, policy_panel=True)

    def test_partial_native_response_cannot_block_the_observer(self):
        with tempfile.TemporaryDirectory() as directory:
            helper = Path(directory) / "stalled_helper"
            helper.write_text("#!/usr/bin/env python3\nimport sys,time\nsys.stdin.readline()\nsys.stdout.write('{')\nsys.stdout.flush()\ntime.sleep(60)\n")
            helper.chmod(0o755)
            bridge = PolicyBridge(helper, Path(directory))
            bridge.TIMEOUT_SECONDS = 0.2
            started = time.monotonic()
            response = bridge.fetch(dict(received_at_epoch=100.0, rows=[]))
            self.assertEqual(response["error"], "TimeoutError")
            self.assertLess(time.monotonic() - started, 1.5)
            self.assertIsNone(bridge.process)

    def test_frozen_native_input_recovers_without_reclassification_or_cutoff_reset(self):
        with tempfile.TemporaryDirectory() as directory, Journal(directory) as journal:
            observer = Observer(journal, revision="observer-v1")
            observer.apply(record(101.0))
            self.assertEqual(len(observer.policy_panel.pending), 3)
            saved = observer.policy_panel.to_state()
            after_crash = record(102.0)
            journal.append(pack_input(after_crash))
            expected = PolicyPanel.from_state(saved)
            expected.observe(after_crash["response"], 102.0, expected.revision)
            with patch.object(PolicyBridge, "fetch", side_effect=AssertionError("must not rerun native policy")):
                recovered = Observer(journal, revision="new-observer-version", policy_panel=True)
            self.assertEqual(recovered.policy_panel.registration_cutoff_epoch, 100.0)
            self.assertEqual(recovered.policy_panel.to_state(), expected.to_state())
            # A full rebuild uses the first frozen cutoff and original helper/
            # observer revision, not the code currently recovering the journal.
            with patch.object(journal, "load_checkpoint", return_value=None):
                rebuilt = Observer(journal, revision="new-observer-version", policy_panel=True)
            self.assertEqual(rebuilt.policy_panel.to_state(), expected.to_state())
            self.assertEqual(len([r for r in journal.iter_records() if r["kind"] == "policy_panel_start"]), 3)

    def test_native_decision_payload_compression_is_lossless(self):
        value = record(101.0)
        value["response"]["uninterpreted_metadata"] = "z" * 5000
        packed = pack_input(value)
        self.assertEqual(packed["payload_field"], "response")
        self.assertEqual(unpack_input(packed), value)

    def test_panel_pending_does_not_accelerate_polling_or_add_quote_requests(self):
        clock = [100.0]
        calls = dict(snapshot=[], rpc=[], policy=[])
        def source(*_):
            calls["snapshot"].append(clock[0])
            return snapshot(clock[0])
        def rpc_call(_self, _task):
            calls["rpc"].append(clock[0])
            return {"result": [], "received_at_epoch": clock[0]}
        def classify(bridge, request):
            bridge.helper_sha256 = "native-v1"
            calls["policy"].append(clock[0])
            return decisions(request["received_at_epoch"])
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / ".dashboard_credentials").write_text("USERNAME=test\nPASSWORD=test\n")
            helper = root / "research_policy"
            helper.touch()
            with patch("research.whale_flow.collector.time.time", side_effect=lambda: clock[0]), \
                 patch("research.whale_flow.collector.time.monotonic", side_effect=lambda: clock[0]), \
                 patch("research.whale_flow.collector.time.sleep", side_effect=lambda seconds: clock.__setitem__(0, clock[0] + seconds)), \
                 patch("research.whale_flow.collector.signal.signal"), \
                 patch("research.whale_flow.collector.ThreadPoolExecutor", ImmediateExecutor), \
                 patch("research.whale_flow.collector.dashboard_snapshot", side_effect=source), \
                 patch("research.whale_flow.collector.RpcReader.call", rpc_call), \
                 patch.object(PolicyBridge, "fetch", classify), \
                 patch("research.whale_flow.collector.QuoteBridge.fetch", side_effect=AssertionError("no extra quotes")), \
                 redirect_stdout(io.StringIO()):
                main(["--root", str(root), "--data-dir", str(root / "observer"),
                      "--policy-panel", "--policy-helper", str(helper), "--duration", "3"])
            self.assertEqual(calls["snapshot"], [100.0, 101.0, 102.0])
            self.assertEqual(calls["policy"], calls["snapshot"])
            self.assertEqual(calls["rpc"], [100.0])
            with Journal(root / "observer") as journal:
                state = journal.load_checkpoint()
                self.assertEqual(state["policy_panel_summary"]["pending_samples"], 3)
                self.assertEqual(state["summary"]["pending_endpoints"], 0)


if __name__ == "__main__":
    unittest.main()
