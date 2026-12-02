import json
import os
from pathlib import Path
import struct
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch


sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
import operator_live as live


CFG = dict(pi_host="192.0.2.7", remote_dir="/home/pi4/fsk-link-bench/gateway-Abc12345",
           control_path="/unused/socket")


def received(run_id, seq=0, attempt=0):
    frame = struct.pack("<BBBBIHBB", 0xf5, 1, 1, attempt, run_id, seq, 2, 0) + b"ab"
    return dict(type="rx", run_id=run_id, seq=seq, attempt=attempt, kind="data", payload_bytes=2,
                frame_hex=frame.hex(), crc_ok=True, crc_status=16, rssi_uncalibrated=-42.0)


def report(run_id):
    return dict(run_id=run_id, intended_count=3, payload_bytes=2, rx_unique_payload_matched=1,
                archive_integrity_ok=True, tx_integrity_ok=True, hal_integrity_ok=True,
                tx_raw_hash_verified=True)


class OperatorLiveTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.messages = []

    def save(self, path, value):
        file = self.root / path
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(json.dumps(value), encoding="utf-8")
        return file

    def series(self, *runs, state="partial"):
        self.save("capture/series.json", dict(
            state=state, executed=True, metadata=CFG,
            cases=[dict(phase="lbt", rate=50000, count=3, disposition="planned") for _ in runs],
            attempts=[dict(run_id=run, phase="lbt", rate=50000, state="partial") for run in runs]))

    def viewer(self):
        return live.Viewer(self.root, cfg=CFG, emit=lambda text, **_: self.messages.append(text))

    def test_partial_series_rotation_failed_ssh_and_local_analysis(self):
        viewer = self.viewer()
        with patch.object(live, "trusted_socket", return_value=True), \
                patch.object(live, "LiveRxFeed") as factory:
            feed = factory.return_value
            feed.pump.return_value = SimpleNamespace(
                state="streaming", error=None, records_seen=2,
                events=(received(41), received(41, attempt=1)))
            self.series(41)
            self.assertFalse(viewer.poll())
            factory.assert_called_once_with(self.root, 41, **CFG)
            self.assertTrue(any("уникальных 1/3, дубликатов 1" in line for line in self.messages))

            self.series(41, 42)
            self.save("capture/41/analysis.json", report(41))
            feed.pump.return_value = SimpleNamespace(
                state="unavailable", error="failed", records_seen=None, events=())
            self.assertFalse(viewer.poll())
            feed.close.assert_called_once_with()
            factory.assert_called_with(self.root, 42, **CFG)
            self.assertTrue(any("Pi stream unavailable" in line for line in self.messages))
            self.assertTrue(any("запуск 41 | сверено совпавших данных 2/6" in line for line in self.messages))

            self.save("capture/42/analysis.json", report(42))
            self.save("series-exited.json", {"returncode": 1})
            self.assertTrue(viewer.poll())
            feed.pump.assert_called_with(terminal=True)
            self.assertTrue(any("returncode=1" in line for line in self.messages))
            self.assertTrue(any("запуск 42 | сверено совпавших данных 2/6" in line for line in self.messages))

    def test_watch_catches_late_row_after_exit_without_reopening_stream(self):
        viewer = self.viewer()
        self.series(41)
        self.save("series-exited.json", {"returncode": 1})
        clock = 0.0

        def sleep(amount):
            nonlocal clock
            clock += amount
            (self.root / "series-exited.json").unlink(missing_ok=True)
            self.series(41, 42)
            self.save("capture/42/analysis.json", report(42))

        with patch.object(live.time, "monotonic", side_effect=lambda: clock), \
                patch.object(live.time, "sleep", side_effect=sleep), \
                patch.object(live, "LiveRxFeed") as factory:
            self.assertEqual(viewer.watch(), 0)
        factory.assert_not_called()
        self.assertGreaterEqual(clock, live.CATCHUP_S)
        self.assertTrue(any("запуск 42 | сверено" in line for line in self.messages))

    def test_complete_series_without_exit_marker_does_not_open_ssh(self):
        self.series(41, state="complete")
        with patch.object(live, "LiveRxFeed") as factory:
            self.assertTrue(self.viewer().poll())
        factory.assert_not_called()

    def test_ctrl_c_only_closes_observer_feed(self):
        self.series(41)
        viewer = self.viewer()
        with patch.object(live, "trusted_socket", return_value=True), \
                patch.object(live, "LiveRxFeed") as factory, \
                patch.object(live.time, "sleep", side_effect=KeyboardInterrupt):
            factory.return_value.pump.return_value = SimpleNamespace(
                state="waiting", error=None, records_seen=None, events=())
            with self.assertRaises(KeyboardInterrupt):
                viewer.watch()
            factory.return_value.close.assert_called_once_with()
        self.assertFalse((self.root / "series-exited.json").exists())

    def test_replay_cli_uses_real_isolated_python_and_only_local_evidence(self):
        self.series(41, 42, state="complete")
        self.save("capture/41/analysis.json", report(41))
        archive = self.root / "capture/41/pi/rx.jsonl"
        archive.parent.mkdir()
        archive.write_text("\n".join(map(json.dumps, (received(41), received(41, attempt=1)))) + "\n")
        output = subprocess.run(
            ["/usr/bin/python3", "-I", "-B", str(live.SCRIPT), "--series-dir", str(self.root), "--replay"],
            stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=5, check=True).stdout
        self.assertTrue(all(line.startswith("[REPLAY] ") for line in output.splitlines()))
        self.assertIn("Offline archive records only; not live telemetry", output)
        self.assertIn("уникальных 1/3, дубликатов 1", output)
        self.assertIn("сверено совпавших данных 2/6", output)
        self.assertIn("run 42: archived RX records missing or incomplete", output)
        self.assertNotIn("CCA", output)

    def test_evidence_reader_disallows_fifo_and_nested_symlink(self):
        self.series(41)
        file = self.root / "series-exited.json"
        os.mkfifo(file)
        self.assertIsNone(live.exit_code(self.root))
        source = self.save("elsewhere/analysis.json", report(41))
        (self.root / "capture/41").symlink_to(source.parent, target_is_directory=True)
        self.assertEqual(live.document(self.root, "capture", "41", "analysis.json"), {})

    def setup_launcher(self):
        home = Path("/home/synthetic")
        override = patch.object(live.pwd, "getpwuid", return_value=SimpleNamespace(pw_dir=str(home)))
        override.start()
        self.addCleanup(override.stop)
        self.save("inputs.json", dict(CFG, control_path=str(home / ".ssh" / ("vkr-fsk-" + "0" * 40))))
        launcher = self.root / "allow-radio.py"
        launcher.write_text("raise AssertionError('mock must not run this')\n")
        return launcher

    def test_approval_no_capture_and_exec_only_after_published_release(self):
        launcher = self.setup_launcher()

        def successful(*args, **kwargs):
            self.assertEqual(args, ([sys.executable, "-I", "-B", str(launcher)],))
            self.assertEqual(kwargs, {})  # real stdin/stdout/stderr, no password relay
            self.save("operator-release.json", dict(operator="owner", remaining_seconds=200))
            return SimpleNamespace(returncode=0)

        with patch.object(live.os, "isatty", return_value=True), \
                patch.object(live.subprocess, "run", side_effect=successful), \
                patch.object(live.os, "dup2") as dup2, \
                patch.object(live.os, "execv", side_effect=RuntimeError("mock exec")) as execute:
            with self.assertRaisesRegex(RuntimeError, "mock exec"):
                live.approve(self.root)
        self.assertEqual(dup2.call_args.args[1], 0)
        execute.assert_called_once_with(sys.executable, [
            sys.executable, "-I", "-B", str(live.SCRIPT), "--after-approval", "--series-dir", str(self.root)])

    def test_approval_rejects_non_tty_stale_or_unsafe_launcher(self):
        launcher = self.setup_launcher()
        with patch.object(live.subprocess, "run") as run:
            with patch.object(live.os, "isatty", return_value=False), self.assertRaisesRegex(ValueError, "terminal"):
                live.approve(self.root)
            with patch.object(live.os, "isatty", return_value=True):
                marker = self.save("series-exited.json", {"returncode": 0})
                with self.assertRaisesRegex(ValueError, "fresh series"):
                    live.approve(self.root)
                marker.unlink()
                launcher.chmod(0o622)
                with self.assertRaisesRegex(ValueError, "untrusted owner file"):
                    live.approve(self.root)
                launcher.unlink()
                launcher.symlink_to(self.root / "inputs.json")
                with self.assertRaisesRegex(ValueError, "untrusted owner file"):
                    live.approve(self.root)
            run.assert_not_called()

    def test_failed_or_unpublished_approval_never_execs_observer(self):
        self.setup_launcher()
        with patch.object(live.os, "isatty", return_value=True), \
                patch.object(live.subprocess, "run", return_value=SimpleNamespace(returncode=9)) as run, \
                patch.object(live.os, "execv") as execute:
            self.assertEqual(live.approve(self.root), 9)
            run.return_value.returncode = 0
            with self.assertRaisesRegex(ValueError, "did not publish"):
                live.approve(self.root)
        execute.assert_not_called()

    def test_approval_paths_reject_other_roots_writable_ancestors_and_symlinks(self):
        verification = self.root / ".local/verification/fsk"
        run = verification / "future-lbt"
        run.mkdir(mode=0o700, parents=True)
        with patch.object(live, "VERIFICATION_ROOT", verification):
            with self.assertRaisesRegex(ValueError, "direct run directory"):
                live.trusted_run(self.root)
        verification.chmod(0o777)
        with self.assertRaisesRegex(ValueError, "unprotected directory"):
            live.protected_dirs(run)
        verification.chmod(0o700)
        alias = verification / "alias"
        alias.symlink_to(run, target_is_directory=True)
        with self.assertRaisesRegex(ValueError, "unprotected directory"):
            live.protected_dirs(alias)


if __name__ == "__main__":
    unittest.main()
