from contextlib import contextmanager, ExitStack
from dataclasses import replace
from types import SimpleNamespace
import importlib.util
import socket
import unittest
from unittest import mock
import warnings

from research.kraken_paper import lifecycle as l


class Clock:
    def __init__(self):
        self.now = 100 * l.SECOND
        self.end = None
        self.guards = []
        self.next_stamp_error = None

    def __call__(self):
        if self.next_stamp_error:
            error, self.next_stamp_error = self.next_stamp_error, None
            raise error
        return {"wall_ns": self.now + 10 * l.SECOND, "monotonic_ns": self.now}

    def advance(self, amount):
        self.now += amount
        if self.end is not None and self.now >= self.end:
            raise l.EmergencyDeadline("synthetic_emergency")

    @contextmanager
    def guard(self, end):
        if self.end is not None:
            raise AssertionError("overlapping alarms")
        self.end = end
        self.guards.append(end)
        try:
            yield
        finally:
            self.end = None


class Connection:
    def __init__(self, clock, events=(), *, close_delay=10, clean=True):
        self.clock, self.events = clock, list(events)
        self.close_delay, self.clean = close_delay, clean
        self.recv_calls, self.sent, self.enters, self.exits = [], [], 0, 0
        self.socket = mock.Mock()
        self.protocol = SimpleNamespace(state=SimpleNamespace(name="OPEN"), close_sent=None,
                                        close_rcvd=None, close_rcvd_then_sent=None)
        self.close_code, self.close_reason, self.connection_exc = None, None, None
        self.after_recv = None
        self.handshake_delay = 0
        self.close_error = None

    def __enter__(self):
        self.enters += 1
        self.clock.advance(self.handshake_delay)
        return self

    def __exit__(self, *args):
        self.exits += 1
        self.protocol.close_sent = SimpleNamespace(code=1000, reason="")
        self.clock.advance(self.close_delay)
        if self.close_error:
            raise self.close_error
        self.protocol.state.name = "CLOSED"
        if self.clean:
            self.protocol.close_rcvd = SimpleNamespace(code=1000, reason="")
            self.protocol.close_rcvd_then_sent = False
            self.close_code, self.close_reason = 1000, ""
        else:
            self.close_code, self.close_reason = 1006, ""
            self.connection_exc = TimeoutError("timed out while closing connection")

    def send(self, text):
        self.sent.append(text)

    def recv(self, timeout):
        timeout_ns = round(timeout * l.SECOND)
        self.recv_calls.append((self.clock.now, timeout_ns))
        if self.events and self.events[0][0] <= self.clock.now + timeout_ns:
            at, value = self.events.pop(0)
            self.clock.advance(max(0, at - self.clock.now))
            if self.after_recv:
                self.after_recv(self, value)
            return value
        self.clock.advance(timeout_ns)
        raise TimeoutError()


class LifecycleTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(mock.patch.object(socket.socket, "connect",
                                           side_effect=AssertionError("network forbidden")))
        self.enterContext(mock.patch.object(socket, "create_connection",
                                           side_effect=AssertionError("network forbidden")))
        self.clock = Clock()
        self.limits = l.Limits(observation_ns=1000, cleanup_ns=100,
                               connect_ns=100, poll_ns=100, close_ns=50,
                               max_message_bytes=100, max_payload_bytes=1000,
                               max_messages=100)

    def run_collect(self, ws=None, limits=None):
        ws = ws or Connection(self.clock)
        factory = mock.Mock(return_value=ws)
        result = l.collect(factory, limits=limits or self.limits,
                           clock=self.clock, guard=self.clock.guard)
        factory.assert_called_once()
        return result, ws

    def failures(self, result):
        return [item["message"] for item in result["failures"]]

    def test_stream_callback_precedes_next_receive_and_changes_subscriptions(self):
        from research.kraken_paper.execution import SUBSCRIPTIONS
        ws = Connection(self.clock, [(self.clock.now + 1, "first"), (self.clock.now + 2, "second")])
        callbacks = []
        def retained(record):
            callbacks.append((record["raw"], len(ws.recv_calls), record["complete"]))
            self.clock.advance(5)
        result = l.collect(lambda _limits: ws, limits=self.limits, clock=self.clock,
                           guard=self.clock.guard, subscriptions=SUBSCRIPTIONS, on_record=retained)
        self.assertEqual(callbacks, [(b"first", 1, True), (b"second", 2, True)])
        self.assertEqual(ws.sent, list(SUBSCRIPTIONS))
        self.assertEqual(result["status"], "lifecycle_complete_pending_source_validation")

    def test_tick_persistence_exhausts_window_without_post_cutoff_receive(self):
        ws = Connection(self.clock)
        def tick(_clock):
            self.clock.advance(1000)
        result = l.collect(lambda _limits: ws, limits=self.limits, clock=self.clock,
                           guard=self.clock.guard, on_tick=tick)
        self.assertFalse(ws.recv_calls)
        self.assertEqual(result["status"], "lifecycle_complete_pending_source_validation")

    def test_record_callback_failure_retains_raw_and_stops_receiving(self):
        ws = Connection(self.clock, [(self.clock.now + 1, "first"), (self.clock.now + 2, "second")])
        def fail(_record):
            raise OSError("synthetic storage failure")
        result = l.collect(lambda _limits: ws, limits=self.limits, clock=self.clock,
                           guard=self.clock.guard, on_record=fail)
        self.assertEqual([r["raw"] for r in result["records"]], [b"first"])
        self.assertEqual(len(ws.recv_calls), 1)
        self.assertEqual(result["status"], "failed")
        self.assertFalse(result["possible_unrecorded_message"])

    def test_silent_window_stops_before_emergency_and_closes_once(self):
        result, ws = self.run_collect()
        self.assertEqual(result["status"], "lifecycle_complete_pending_source_validation")
        self.assertEqual((ws.enters, ws.exits), (1, 1))
        self.assertEqual(result["close_before"]["monotonic_ns"], result["cutoff_ns"])
        self.assertLess(result["finished"]["monotonic_ns"], result["emergency_deadline_ns"])
        self.assertEqual(self.clock.guards,
                         [result["handshake_deadline_ns"], result["emergency_deadline_ns"]])
        self.assertEqual(ws.sent, list(l.SUBSCRIPTIONS))
        self.assertFalse(result["durable"])
        self.assertFalse(result["source_validated"])

    def test_high_rate_does_not_extend_cutoff(self):
        start = self.clock.now
        events = [(start + i * 10, "x") for i in range(1, 100)]
        result, ws = self.run_collect(Connection(self.clock, events))
        self.assertFalse(result["failures"])
        self.assertEqual(len(result["records"]), 99)
        self.assertEqual(result["cutoff_ns"], start + 1000)
        self.assertTrue(all(at < result["cutoff_ns"] for at, _ in ws.recv_calls))
        self.assertTrue(all(timeout <= 100 for _, timeout in ws.recv_calls))
        self.assertTrue(all(row["eligible"] for row in result["records"]))

    def test_message_returning_at_cutoff_is_retained_ineligible_no_next_recv(self):
        ws = Connection(self.clock, [(self.clock.now + 1000, "boundary")])
        result, ws = self.run_collect(ws)
        self.assertFalse(result["failures"])
        self.assertEqual(result["records"][0]["raw"], b"boundary")
        self.assertIs(result["records"][0]["eligible"], False)
        self.assertTrue(all(at < result["cutoff_ns"] for at, _ in ws.recv_calls))

    def test_inflight_return_after_cutoff_is_retained_ineligible(self):
        ws = Connection(self.clock, [(self.clock.now + 999, "late")])
        ws.after_recv = lambda *_: self.clock.advance(2)
        result, ws = self.run_collect(ws)
        self.assertFalse(result["failures"])
        self.assertEqual(result["records"][0]["after"]["monotonic_ns"], result["cutoff_ns"] + 1)
        self.assertFalse(result["records"][0]["eligible"])

    def test_early_timeout_continues_to_absolute_cutoff(self):
        ws = Connection(self.clock)
        original = ws.recv
        called = False

        def early(timeout):
            nonlocal called
            if not called:
                called = True
                self.clock.advance(1)
                raise TimeoutError()
            return original(timeout)

        ws.recv = early
        result, _ = self.run_collect(ws)
        self.assertFalse(result["failures"])
        self.assertEqual(result["close_before"]["monotonic_ns"], result["cutoff_ns"])

    def test_prior_alarm_after_three_acks_never_becomes_success(self):
        events = [(self.clock.now + i, value) for i, value in
                  enumerate(("ack1", "ack2", "ack3", "heartbeat"), 1)]
        ws = Connection(self.clock, events)

        def interrupt(_ws, value):
            if value == "heartbeat":
                self.clock.next_stamp_error = l.EmergencyDeadline("after_recv_interrupt")

        ws.after_recv = interrupt
        result, _ = self.run_collect(ws)
        self.assertEqual(result["status"], "failed")
        self.assertEqual([r["raw"] for r in result["records"]],
                         [b"ack1", b"ack2", b"ack3", b"heartbeat"])
        self.assertIsNone(result["records"][-1]["after"])
        self.assertIsNone(result["records"][-1]["eligible"])
        self.assertTrue(result["possible_unrecorded_message"])
        self.assertTrue(result["integrity_valid"])
        self.assertEqual(ws.exits, 0)  # No graceful close outside the expired guard.
        ws.socket.close.assert_called_once()

    def test_interrupt_before_retention_salvages_known_return_with_unknown_time(self):
        ws = Connection(self.clock, [(self.clock.now + 1, "retained")])
        original = l._retain
        interrupted = False

        def interrupt_once(*args):
            nonlocal interrupted
            if not interrupted:
                interrupted = True
                raise l.EmergencyDeadline("before_append")
            return original(*args)

        with mock.patch.object(l, "_retain", side_effect=interrupt_once):
            result, _ = self.run_collect(ws)
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["records"][0]["raw"], b"retained")
        self.assertIsNone(result["records"][0]["eligible"])

    def test_interruption_with_wholly_unknown_return_remains_failure(self):
        ws = Connection(self.clock, [(self.clock.now + 1, "dequeued")])

        def interrupt(*_args):
            raise l.EmergencyDeadline("before_assignment")

        ws.after_recv = interrupt
        result, _ = self.run_collect(ws)
        self.assertEqual(result["status"], "failed")
        self.assertTrue(result["possible_unrecorded_message"])
        self.assertEqual(result["records"], [])

    def test_keyboard_interrupt_during_receive_or_stamp_marks_possible_loss(self):
        for boundary in ("before_assignment", "receipt_stamp"):
            with self.subTest(boundary=boundary):
                self.clock = Clock()
                ws = Connection(self.clock, [(self.clock.now + 1, "dequeued")])

                def interrupt(*_args):
                    if boundary == "before_assignment":
                        raise KeyboardInterrupt("after_recv_before_assignment")
                    self.clock.next_stamp_error = KeyboardInterrupt("receipt_stamp")

                ws.after_recv = interrupt
                result, _ = self.run_collect(ws)
                self.assertEqual(result["status"], "failed")
                self.assertTrue(result["possible_unrecorded_message"])
                if boundary == "before_assignment":
                    self.assertEqual(result["records"], [])
                else:
                    self.assertEqual(result["records"][0]["raw"], b"dequeued")
                    self.assertIsNone(result["records"][0]["eligible"])

    def test_possible_loss_flag_survives_later_cleanup_deadline(self):
        ws = Connection(self.clock, [(self.clock.now + 1, "dequeued")], close_delay=2000)

        def interrupt(*_args):
            raise KeyboardInterrupt("before_assignment")

        ws.after_recv = interrupt
        result, _ = self.run_collect(ws)
        self.assertEqual(result["status"], "failed")
        self.assertIn("before_assignment", self.failures(result))
        self.assertIn("synthetic_emergency", self.failures(result))
        self.assertTrue(result["possible_unrecorded_message"])

    def test_interrupted_record_mutation_cannot_pass_hash_audit(self):
        ws = Connection(self.clock, [(self.clock.now + 1, "payload")])
        original = l._retain

        def damaged(*args):
            record = original(*args)
            record["bytes"] += 1
            raise l.EmergencyDeadline("partial_record")

        with mock.patch.object(l, "_retain", side_effect=damaged):
            result, _ = self.run_collect(ws)
        self.assertEqual(result["status"], "failed")
        self.assertFalse(result["integrity_valid"])

    def test_cleanup_backpressure_1006_fails_without_drain(self):
        result, ws = self.run_collect(Connection(self.clock, clean=False))
        self.assertEqual(result["status"], "failed")
        self.assertIn("cleanup_incomplete", self.failures(result))
        self.assertEqual(result["close"]["sent"]["code"], 1000)
        self.assertIsNone(result["close"]["received"])
        self.assertEqual(result["close"]["code"], 1006)
        self.assertEqual(result["close"]["connection_error"]["type"], "TimeoutError")
        self.assertTrue(all(at < result["cutoff_ns"] for at, _ in ws.recv_calls))

    def test_cleanup_reserve_exhaustion_is_failure(self):
        result, ws = self.run_collect(Connection(self.clock, close_delay=100))
        self.assertEqual(result["status"], "failed")
        self.assertIn("synthetic_emergency", self.failures(result))
        self.assertEqual(ws.exits, 1)
        ws.socket.close.assert_called_once()

    def test_context_close_exception_is_preserved(self):
        ws = Connection(self.clock)
        ws.close_error = RuntimeError("close failed")
        result, _ = self.run_collect(ws)
        self.assertIn("close failed", self.failures(result))
        self.assertEqual(ws.exits, 1)

    def test_shutdown_error_does_not_skip_socket_close(self):
        ws = Connection(self.clock, close_delay=100)
        ws.socket.shutdown.side_effect = OSError("already shut down")
        result, _ = self.run_collect(ws)
        self.assertEqual(result["status"], "failed")
        ws.socket.close.assert_called_once()
        self.assertEqual(result["abort_errors"][0]["message"], "already shut down")

    def test_subscription_overrun_is_explicit_failure(self):
        ws = Connection(self.clock)
        ws.send = lambda _text: self.clock.advance(350)
        result, _ = self.run_collect(ws)
        self.assertEqual(result["status"], "failed")
        self.assertIn("subscriptions_exhausted_observation", self.failures(result))
        self.assertFalse(ws.recv_calls)

    def test_handshake_has_its_own_absolute_guard(self):
        ws = Connection(self.clock)
        ws.handshake_delay = 101
        result, _ = self.run_collect(ws)
        self.assertEqual(result["status"], "failed")
        self.assertEqual(len(self.clock.guards), 1)
        self.assertNotIn("cutoff_ns", result)
        self.assertFalse(ws.recv_calls)

    def test_interrupt_after_context_entry_before_caller_assignment_aborts_socket(self):
        class InterruptedEntry(ExitStack):
            def enter_context(self, context):
                super().enter_context(context)
                raise l.EmergencyDeadline("after_enter_before_assignment")

        ws = Connection(self.clock)
        with mock.patch.object(l, "ExitStack", InterruptedEntry):
            result, _ = self.run_collect(ws)
        self.assertEqual(result["status"], "failed")
        self.assertEqual((ws.enters, ws.exits), (1, 0))
        ws.socket.shutdown.assert_called_once()
        ws.socket.close.assert_called_once()

    def test_interrupt_after_exit_remains_failed_and_aborts_retained_connection(self):
        class InterruptedExit(ExitStack):
            def close(self):
                super().close()
                raise l.EmergencyDeadline("after_context_exit")

        ws = Connection(self.clock)
        with mock.patch.object(l, "ExitStack", InterruptedExit):
            result, _ = self.run_collect(ws)
        self.assertEqual(result["status"], "failed")
        self.assertEqual(ws.exits, 1)
        ws.socket.close.assert_called_once()

    def test_absolute_cutoff_is_fixed_before_delayed_handshake(self):
        ws = Connection(self.clock)
        start = self.clock.now
        ws.handshake_delay = 80
        cutoff = start + 900
        result = l.collect(lambda _limits: ws, limits=self.limits, clock=self.clock,
                           guard=self.clock.guard, observation_cutoff_ns=cutoff)
        self.assertFalse(result["failures"])
        self.assertEqual(result["cutoff_ns"], cutoff)
        self.assertEqual(result["emergency_deadline_ns"], cutoff + self.limits.cleanup_ns)
        self.assertEqual(result["close_before"]["monotonic_ns"], cutoff)
        self.assertEqual(result["connected"]["monotonic_ns"], start + 80)

    def test_expired_or_unbounded_absolute_cutoff_fails_before_factory(self):
        for cutoff in (self.clock.now, self.clock.now - 1, self.clock.now + 1001,
                       True, 1.5):
            with self.subTest(cutoff=cutoff):
                factory = mock.Mock()
                result = l.collect(factory, limits=self.limits, clock=self.clock,
                                   guard=self.clock.guard, observation_cutoff_ns=cutoff)
                factory.assert_not_called()
                self.assertEqual(result["status"], "failed")
                self.assertIn("invalid_or_expired_observation_cutoff", self.failures(result))

    def test_handshake_crossing_absolute_cutoff_does_not_extend_it(self):
        ws = Connection(self.clock)
        cutoff = self.clock.now + 50
        ws.handshake_delay = 60
        result = l.collect(lambda _limits: ws, limits=self.limits, clock=self.clock,
                           guard=self.clock.guard, observation_cutoff_ns=cutoff)
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["cutoff_ns"], cutoff)
        self.assertEqual(result["emergency_deadline_ns"], cutoff + self.limits.cleanup_ns)
        self.assertFalse(ws.recv_calls)
        ws.socket.close.assert_called_once()

    def test_count_exhaustion_stops_before_another_receive(self):
        ws = Connection(self.clock, [(self.clock.now + i, "a") for i in range(1, 4)])
        result, ws = self.run_collect(ws, replace(self.limits, max_messages=2))
        self.assertIn("message_count_limit", self.failures(result))
        self.assertEqual(len(ws.recv_calls), 2)
        self.assertEqual(len(result["records"]), 2)

    def test_oversized_return_retains_bounded_prefix_and_fails(self):
        ws = Connection(self.clock, [(self.clock.now + 1, "abcd")])
        result, _ = self.run_collect(ws, replace(self.limits, max_message_bytes=3))
        self.assertEqual(result["records"][0]["raw"], b"abc")
        self.assertTrue(result["records"][0]["truncated"])
        self.assertIn("message_or_payload_byte_limit", self.failures(result))

    def test_total_byte_limit_retains_prefix_of_last_return(self):
        ws = Connection(self.clock, [(self.clock.now + 1, "abc"), (self.clock.now + 2, "def")])
        result, _ = self.run_collect(ws, replace(self.limits, max_message_bytes=3, max_payload_bytes=5))
        self.assertEqual([r["raw"] for r in result["records"]], [b"abc", b"de"])
        self.assertEqual(result["retained_bytes"], 5)
        self.assertEqual(result["status"], "failed")

    def test_binary_is_retained_before_rejection(self):
        result, _ = self.run_collect(Connection(self.clock, [(self.clock.now + 1, b"binary")]))
        self.assertEqual(result["records"][0]["raw"], b"binary")
        self.assertIn("unexpected_binary_message", self.failures(result))

    def test_invalid_limits_are_rejected(self):
        for field in vars(self.limits):
            for value in (0, -1, float("inf"), float("nan"), True, 1.5):
                with self.subTest(field=field, value=value), self.assertRaises(l.LifecycleError):
                    replace(self.limits, **{field: value})
        with self.assertRaises(l.LifecycleError):
            replace(self.limits, cleanup_ns=self.limits.close_ns)

    def test_real_guard_restores_alarm_without_connecting_or_sleeping(self):
        with mock.patch.object(l.signal, "getitimer", return_value=(0.0, 0.0)), \
             mock.patch.object(l.signal, "getsignal", return_value="old"), \
             mock.patch.object(l.signal, "signal") as handler, \
             mock.patch.object(l.signal, "setitimer") as timer, \
             mock.patch.object(l.time, "monotonic_ns", return_value=100):
            with self.assertRaises(l.EmergencyDeadline):
                with l.absolute_deadline(200):
                    handler.call_args_list[0].args[1](None, None)
            self.assertEqual(timer.call_args_list[-1].args, (l.signal.ITIMER_REAL, 0))
            self.assertEqual(handler.call_args_list[-1].args, (l.signal.SIGALRM, "old"))


@unittest.skipUnless(importlib.util.find_spec("websockets"), "pinned optional dependency absent")
class PinnedLibraryTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(mock.patch.object(socket.socket, "connect", side_effect=AssertionError("network forbidden")))
        self.enterContext(mock.patch.object(socket, "create_connection", side_effect=AssertionError("network forbidden")))

    def test_lazy_no_redirect_context_enters_and_exits_once_without_warning(self):
        from websockets.sync.client import ClientConnection, reconnect
        limits = l.Limits()
        connector = l.public_connection_factory(limits)
        self.assertIsNone(connector.proxy)
        self.assertEqual(connector.uri, l.WS_URL)
        error = RuntimeError("redirect")
        self.assertIs(connector.process_redirect(error), error)
        connection = ClientConnection.__new__(ClientConnection)
        connection.pending_legacy_warning = True
        connection.start_keepalive, connection.close = mock.Mock(), mock.Mock()
        with mock.patch.object(reconnect, "open_connection", return_value=connection) as opened:
            with warnings.catch_warnings(record=True) as captured:
                warnings.simplefilter("always")
                with connector as ws:
                    ws.maybe_raise_legacy_warning()
            self.assertFalse(captured)
        opened.assert_called_once()
        connection.close.assert_called_once()

    def test_actual_no_redirect_error_is_not_retried(self):
        from websockets.sync.client import reconnect
        connector = l.public_connection_factory(l.Limits())
        with mock.patch.object(reconnect, "open_connection", side_effect=RuntimeError("redirect")) as opened:
            with self.assertRaisesRegex(RuntimeError, "redirect"):
                with connector:
                    self.fail("must not connect")
        opened.assert_called_once()

    def test_owned_connection_survives_interrupted_initialization(self):
        from websockets.sync.client import ClientConnection, reconnect
        clock, raw_socket = Clock(), mock.Mock()
        connector = l.public_connection_factory(l.Limits())

        def initialize(_connector, _deadline):
            return connector.create_connection(raw_socket, object())

        with mock.patch.object(reconnect, "open_connection", initialize), \
             mock.patch.object(ClientConnection, "__init__",
                               side_effect=l.EmergencyDeadline("during_initialization")):
            result = l.collect(lambda _limits: connector, clock=clock, guard=clock.guard)
        self.assertEqual(result["status"], "failed")
        self.assertIs(connector.owned_connection.socket, raw_socket)
        raw_socket.shutdown.assert_called_once()
        raw_socket.close.assert_called_once()

    def test_handshake_emergency_bypasses_library_unbounded_exception_cleanup(self):
        from websockets.sync.client import ClientConnection
        clock = Clock()
        raw_socket = mock.Mock(family=socket.AF_UNIX)
        connector = l.public_connection_factory(l.Limits())
        connector.open_socket = mock.Mock(return_value=raw_socket)
        connector.enable_tls = mock.Mock(return_value=raw_socket)
        with mock.patch.object(ClientConnection, "__init__", return_value=None), \
             mock.patch.object(ClientConnection, "handshake",
                               side_effect=l.EmergencyDeadline("during_handshake")), \
             mock.patch.object(ClientConnection, "close_socket") as library_cleanup:
            result = l.collect(lambda _limits: connector, clock=clock, guard=clock.guard)
        self.assertEqual(result["status"], "failed")
        library_cleanup.assert_not_called()  # Nor its subsequent unbounded join.
        raw_socket.shutdown.assert_called_once()
        raw_socket.close.assert_called_once()

    def test_emergency_during_tls_aborts_tcp_before_connection_hook(self):
        from websockets.sync.client import reconnect
        clock = Clock()
        raw_socket = mock.Mock(family=socket.AF_UNIX)
        connector = l.public_connection_factory(l.Limits())
        with mock.patch.object(reconnect, "open_socket", return_value=raw_socket), \
             mock.patch.object(reconnect, "enable_tls",
                               side_effect=l.EmergencyDeadline("during_tls")):
            result = l.collect(lambda _limits: connector, clock=clock, guard=clock.guard)
        self.assertEqual(result["status"], "failed")
        self.assertIsNone(connector.owned_connection)
        raw_socket.shutdown.assert_called_once()
        raw_socket.close.assert_called_once()
        self.assertEqual(result["socket_abort_count"], 1)

    def test_interrupt_after_tls_aborts_both_owned_socket_objects(self):
        from websockets.sync.client import ClientConnection, reconnect
        clock = Clock()
        raw_socket, tls_socket = mock.Mock(family=socket.AF_UNIX), mock.Mock()
        connector = l.public_connection_factory(l.Limits())
        with mock.patch.object(reconnect, "open_socket", return_value=raw_socket), \
             mock.patch.object(reconnect, "enable_tls", return_value=tls_socket), \
             mock.patch.object(ClientConnection, "__init__",
                               side_effect=l.EmergencyDeadline("after_tls")):
            result = l.collect(lambda _limits: connector, clock=clock, guard=clock.guard)
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["socket_abort_count"], 2)
        raw_socket.close.assert_called_once()
        tls_socket.shutdown.assert_called_once()
        tls_socket.close.assert_called_once()

    def test_owned_reference_survives_context_exit_deleting_active_connection(self):
        from websockets.sync.client import ClientConnection, reconnect
        clock, raw_socket = Clock(), mock.Mock()
        connector = l.public_connection_factory(l.Limits())
        connection = ClientConnection.__new__(ClientConnection)
        connection.socket = raw_socket
        connection.pending_legacy_warning = True
        connection.start_keepalive = mock.Mock()
        connection.close = mock.Mock(side_effect=l.EmergencyDeadline("context_exit"))
        connector.owned_connection = connection
        with mock.patch.object(reconnect, "open_connection", return_value=connection):
            connector.__enter__()
            with self.assertRaises(l.EmergencyDeadline):
                connector.__exit__(None, None, None)
        self.assertFalse(hasattr(connector, "connection"))
        self.assertIs(connector.owned_connection, connection)

    def test_actual_assembler_backpressure_requires_drain(self):
        from websockets.frames import Frame, TEXT
        from websockets.sync.messages import Assembler
        pause, resume = mock.Mock(), mock.Mock()
        assembler = Assembler(high=1, pause=pause, resume=resume)
        assembler.put(Frame(TEXT, b"one"))
        assembler.put(Frame(TEXT, b"two"))
        pause.assert_called_once()
        self.assertEqual(assembler.get(timeout=0), "one")
        resume.assert_not_called()
        self.assertEqual(assembler.get(timeout=0), "two")
        resume.assert_called_once()


if __name__ == "__main__":
    unittest.main()
