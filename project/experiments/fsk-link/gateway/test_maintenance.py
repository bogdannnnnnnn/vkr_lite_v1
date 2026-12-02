"""Offline tests: no sudo, SSH, radio, or systemd commands are executed."""

from contextlib import redirect_stdout
import io
from pathlib import Path
import subprocess
import types
import unittest
from unittest.mock import Mock, call


SCRIPT = Path(__file__).with_name("maintenance.sh").resolve()


def supervisor_program():
    source = SCRIPT.read_text().split("<<'PY'\n", 1)[1].split("\nPY\n", 1)[0]
    module = types.ModuleType("offline_supervisor")
    exec(compile(source, str(SCRIPT), "exec"), module.__dict__)
    return module


class ShellTests(unittest.TestCase):
    def test_help_requires_no_pi_path_or_elevation(self):
        result = subprocess.run(
            ["/bin/bash", str(SCRIPT), "--help"], cwd="/", capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        for expected in ("MAINTENANCE_READY", "--finish", "--status", "remaining_seconds"):
            self.assertIn(expected, result.stdout)

    def test_non_deployed_invocation_fails_before_running_any_helper(self):
        result = subprocess.run(
            ["/bin/bash", str(SCRIPT), "300"], cwd="/", capture_output=True, text=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("canonical absolute Pi deployment path", result.stderr)


class SupervisorTests(unittest.TestCase):
    def setUp(self):
        self.program = supervisor_program()
        self.clock = 0
        self.state = "active"
        self.enabled = "enabled"
        self.requests = []
        self.stdout = io.StringIO()
        self.program.now = lambda: self.clock
        self.program.time = types.SimpleNamespace(sleep=self.advance)
        self.program.os = types.SimpleNamespace(geteuid=lambda: 0, close=Mock())
        self.program.pwd = types.SimpleNamespace(
            getpwnam=lambda name: types.SimpleNamespace(pw_uid=1000))
        self.program.signal = types.SimpleNamespace(
            SIGTERM=15, SIGHUP=1, SIGINT=2, signal=Mock())
        self.server = Mock()
        self.server.__enter__ = Mock(return_value=self.server)
        self.server.__exit__ = Mock(return_value=None)
        self.server.accept.side_effect = self.accept
        self.program.socket = types.SimpleNamespace(
            AF_UNIX=1, SOCK_STREAM=1, socket=Mock(return_value=self.server))
        self.program.peer_uid = lambda connection: connection.uid
        self.program.fields = Mock(side_effect=self.fields)
        self.program.change = Mock(side_effect=self.change)
        self.program.device_present = Mock()
        self.program.open_lock = Mock(return_value=4)
        self.program.radio_busy = Mock(return_value=True)
        self.program.idle_radio = Mock()

    def advance(self, seconds):
        self.clock += seconds

    def accept(self):
        if self.requests:
            return self.requests.pop(0), None
        self.advance(0.5)
        raise TimeoutError

    def fields(self):
        return {
            "Id": self.program.UNIT, "LoadState": "loaded",
            "ActiveState": self.state,
            "SubState": {"active": "running", "inactive": "dead"}.get(self.state, "stop"),
            "UnitFileState": self.enabled,
        }

    def change(self, verb, _timeout):
        self.state = {"stop": "inactive", "start": "active"}[verb]

    def request(self, command, uid=1000):
        connection = Mock(uid=uid)
        connection.__enter__ = Mock(return_value=connection)
        connection.__exit__ = Mock(return_value=None)
        connection.recv.return_value = command + b"\n"
        self.requests.append(connection)
        return connection

    def supervise(self):
        with redirect_stdout(self.stdout):
            self.program.supervise(30)
        return self.stdout.getvalue()

    def verbs(self):
        return [args[0] for args, _ in self.program.change.call_args_list]

    def test_deadline_restores_active_without_any_client(self):
        text = self.supervise()
        self.assertEqual(self.verbs(), ["stop", "start"])
        self.assertGreaterEqual(self.clock, 30)
        self.assertIn("MAINTENANCE_READY original_state=active", text)
        self.assertIn("RESTORED active", text)

    def test_originally_inactive_disabled_never_changes(self):
        self.state, self.enabled = "inactive", "disabled"
        text = self.supervise()
        self.assertEqual(self.verbs(), [])
        self.assertIn("MAINTENANCE_READY original_state=inactive", text)
        self.assertIn("PRESERVED inactive", text)

    def test_active_disabled_and_transitional_are_rejected_without_changes(self):
        self.enabled = "disabled"
        with self.assertRaisesRegex(RuntimeError, "not enabled"):
            self.supervise()
        self.state, self.enabled = "deactivating", "enabled"
        with self.assertRaisesRegex(RuntimeError, "not stably"):
            self.supervise()
        self.assertEqual(self.verbs(), [])

    def test_failed_privileged_probe_does_not_stop_unit(self):
        self.program.radio_busy.side_effect = RuntimeError("owner probe failed")
        with self.assertRaisesRegex(RuntimeError, "owner probe failed"):
            self.supervise()
        self.assertEqual(self.verbs(), [])

    def test_failed_stop_with_side_effect_still_restores(self):
        def partial_stop(verb, timeout):
            self.change(verb, timeout)
            if verb == "stop":
                raise subprocess.TimeoutExpired("fake stop", timeout)

        self.program.change.side_effect = partial_stop
        with self.assertRaises(subprocess.TimeoutExpired):
            self.supervise()
        self.assertEqual(self.verbs(), ["stop", "start"])
        self.assertNotIn("MAINTENANCE_READY", self.stdout.getvalue())

    def test_term_during_stop_restores_without_announcing_ready(self):
        def signal_during_stop(verb, timeout):
            self.change(verb, timeout)
            if verb == "stop":
                handler = self.program.signal.signal.call_args_list[0].args[1]
                handler(15, None)

        self.program.change.side_effect = signal_during_stop
        text = self.supervise()
        self.assertEqual(self.verbs(), ["stop", "start"])
        self.assertNotIn("MAINTENANCE_READY", text)

    def test_early_finish_is_pi_only_and_refused_while_capture_lock_is_held(self):
        foreign = self.request(b"finish", uid=1001)
        busy = self.request(b"finish")
        status = self.request(b"status")
        finished = self.request(b"finish")
        finished.sendall.side_effect = BrokenPipeError  # SSH/client vanishes on reply
        self.program.idle_radio.side_effect = [None, RuntimeError("capture lock is held"), None, None]
        text = self.supervise()
        foreign.recv.assert_not_called()
        busy.sendall.assert_called_once_with(b"FINISH_REFUSED capture lock is held\n")
        self.assertTrue(status.sendall.call_args.args[0].startswith(b"MAINTENANCE_READY "))
        self.assertTrue(finished.sendall.call_args.args[0].startswith(b"FINISH_ACCEPTED;"))
        self.assertEqual(self.verbs(), ["stop", "start"])
        self.assertLess(self.clock, 30)
        self.assertIn("RESTORED active", text)

    def test_release_failure_or_busy_radio_cannot_cause_an_unsafe_start(self):
        self.program.idle_radio.side_effect = RuntimeError("SPI is busy")
        with self.assertRaisesRegex(RuntimeError, "RESTORE_FAILED: SPI is busy"):
            self.supervise()
        self.assertEqual(self.verbs(), ["stop"])
        self.assertLessEqual(self.clock, self.program.RESTORE_SECONDS)
        self.assertNotIn("MAINTENANCE_READY", self.stdout.getvalue())

    def test_expiry_waits_for_capture_cleanup_then_restores(self):
        def lock_held_during_cleanup():
            if 30 <= self.clock < 34:
                raise RuntimeError("capture lock is held")

        self.program.idle_radio.side_effect = lock_held_during_cleanup
        self.assertIn("RESTORED active", self.supervise())
        self.assertEqual(self.verbs(), ["stop", "start"])
        self.assertGreaterEqual(self.clock, 34)

    def test_privileged_fuser_checks_actual_owner_not_only_exit_status(self):
        program = supervisor_program()
        probe = Mock(side_effect=[
            types.SimpleNamespace(returncode=1, stdout=b"", stderr=b""),
            types.SimpleNamespace(returncode=0, stdout=b" 123 456", stderr=b"PID USER"),
            types.SimpleNamespace(returncode=1, stdout=b"", stderr=b"probe error"),
        ])
        program.subprocess = types.SimpleNamespace(run=probe)
        self.assertFalse(program.radio_busy())
        self.assertTrue(program.radio_busy())
        with self.assertRaisesRegex(RuntimeError, "ownership check failed"):
            program.radio_busy()
        self.assertEqual(probe.call_args_list, [
            call(["/usr/bin/fuser", "-v", "/dev/spidev0.0"], capture_output=True, timeout=5)
        ] * 3)

    def test_client_refuses_non_root_readiness_endpoint(self):
        connection = self.request(b"", uid=1001)
        self.program.socket.socket.return_value = connection
        with self.assertRaisesRegex(RuntimeError, "not owned by root"):
            self.program.client("status", wait=False)
        connection.sendall.assert_not_called()


if __name__ == "__main__":
    unittest.main()
