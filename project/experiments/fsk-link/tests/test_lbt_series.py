"""Hardware-free tests for the pinned LBT series plan and live collector."""

from contextlib import redirect_stderr
from io import StringIO
import itertools
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from test_gateway_series import DEPLOY, NODE, FakePort, args_for, event_line, execution_args, series


one = series.analyze_oneway
PIN = "c" * 64


def clear_probe(nonce, t_us):
    return dict(event="lbt_probe", nonce=nonce, t_us=t_us, node=NODE,
                implementation=one.LBT_IMPLEMENTATION, xosc_us=20450, decision="clear",
                samples=32, peak_dbm_x2=-185, listen_us=5000, threshold_dbm_x2=-180,
                stage="probe_complete", no_tx=True, ok=True, raw_status=0x54, raw_rssi=191,
                xosc_status=0x32, xosc_mode=3, xosc_busy=0, xosc_device_errors=0)


class LbtSeriesTests(unittest.TestCase):
    def setUp(self):
        configured = patch.object(one.lbt_image, "LBT_SHA256", PIN)
        configured.start()
        self.addCleanup(configured.stop)

    def test_exact_plan_and_fit(self):
        args = args_for("--approve-rate", "50000", "--lbt10-benchmark",
                        "--firmware-sha256", PIN, "--await-release", "/fake/release.json")
        rows = series.plan(args)
        self.assertEqual([(r["phase"], r["count"], r["mode"], r["factor"]) for r in rows], [
            ("baseline", 1, "syn", 110), ("screen", 30, "syn", 9), ("xyz", 50, "xyz", 9)])
        self.assertTrue(all((r["rate"], r["payload"], r["sleep"], r["ack"], r["disposition"])
                            == (50000, 192, "awake", False, "planned") for r in rows))
        self.assertLess(series.maintenance_needed(rows, True), 1200)
        for row in rows:
            legacy = dict(row, lbt10_benchmark=False)
            self.assertGreaterEqual(series.budget_for(row)[0] - series.budget_for(legacy)[0], row["count"])

    def test_reject_fixed_pin_with_wrong_modes_or_mutated_plan(self):
        with redirect_stderr(StringIO()), self.assertRaises(SystemExit):
            args_for("--approve-rate", "50000", "--lbt10-benchmark", "--duty10-benchmark")
        with self.assertRaises(series.SeriesError):
            series.plan(args_for("--approve-rate", "50000", "--lbt10-benchmark"))
        with self.assertRaises(series.SeriesError):
            series.plan(args_for("--approve-rate", "50000", "--firmware-sha256", PIN))
        with patch.object(one.lbt_image, "LBT_SHA256", ""):
            self.assertFalse(one.lbt_pinned(""))
        with patch.object(one.lbt_image, "LBT_SHA256", one.LBT_LEGACY_SHA256):
            self.assertFalse(one.lbt_pinned(one.LBT_LEGACY_SHA256))
        for mode in ((), ("--lbt10-benchmark",)):
            with self.assertRaisesRegex(series.SeriesError, "archive analysis only"):
                series.plan(args_for("--approve-rate", "50000", "--firmware-sha256",
                                     one.LBT_LEGACY_SHA256, *mode))
        opts = execution_args(Path("/nonexistent"), "--lbt10-benchmark", "--firmware-sha256", PIN)
        rows = series.plan(opts)
        with self.assertRaisesRegex(series.SeriesError, "requires --await-release"):
            series.require_execution(opts, rows)
        rows[0]["lbt10_benchmark"] = False
        with self.assertRaises(series.SeriesError):
            series.require_execution(opts, rows)

    def test_live_canonical_journal_exists_before_run_and_matches_archive(self):
        for info_impl, ready_impl, guarded, expected in (
                (one.LBT_IMPLEMENTATION, one.LBT_IMPLEMENTATION, True, "complete"),
                (one.LBT_LEGACY_IMPLEMENTATION, one.LBT_IMPLEMENTATION, True, "partial"),
                (one.LBT_IMPLEMENTATION, "wrong", True, "partial"),
                (one.LBT_IMPLEMENTATION, one.LBT_IMPLEMENTATION, False, "partial")):
            with self.subTest(info=info_impl, ready=ready_impl), tempfile.TemporaryDirectory() as tmp:
                root, run_id = Path(tmp), 17
                tx_dir = root / str(run_id)
                journal = tx_dir / one.CCA_FILE
                args = execution_args(root, "--lbt10-benchmark", "--firmware-sha256", PIN)
                case = series.plan(args)[0]
                opts = series.bench.parser_for_cli().parse_args(series.tx_cli(args, case, run_id))
                config = series.bench.config_for(opts, opts.direction, opts.rate, opts.payload,
                                                 opts.count, opts.mode, opts.run_id)
                config.update(topology=series.bench.GATEWAY_TOPOLOGY, capture_role=opts.role)
                native = dict(event="cca", run_id=run_id, seq=0, check=1, decision="clear",
                              samples=8, peak_dbm_x2=-185, threshold_dbm_x2=-180, listen_us=5000, t_us=6000)
                canonical = one.cca_line(one.cca_record(native, run_id, 1))
                commands = []
                pending = []

                class FakePort:
                    def write(_self, data):
                        commands.append(data)
                        if data == b"INFO\n":
                            pending.append(event_line(event="info", node=NODE, state="stopped",
                                                      version="fsk-link-1", hz=one.HZ, power_dbm=one.POWER_DBM,
                                                      implementation=info_impl))
                        if data.startswith(b"RUN "):
                            self.assertEqual(journal.read_bytes(), b"")
                            pending.append(event_line(event="ready", node=NODE, run_id=run_id, role="TX",
                                                      rate=50000, payload=192, count=1, mode="syn", sleep="awake",
                                                      factor=110, ack=0, hz=one.HZ, power_dbm=one.POWER_DBM,
                                                      bw_hz=117300, dev_hz=25000, implementation=ready_impl)
                                           + event_line(event="start", run_id=run_id) + event_line(**native))
                            if ready_impl == one.LBT_IMPLEMENTATION:
                                pending.append(None)
                        return len(data)

                    def read(_self, _size):
                        if not pending:
                            return b""
                        item = pending.pop(0)
                        if item is not None:
                            return item
                        self.assertEqual(journal.read_bytes(), canonical)
                        return (event_line(event="tx", run_id=run_id) +
                                event_line(event="end", run_id=run_id, reason="complete", tx_done=1, rx_ok=0,
                                           log_drops=0, fifo_overruns=0, max_service_us=0,
                                           sleep_us=0, gpio_wakes=0, timer_wakes=0))

                    def close(_self):
                        pass

                clock = itertools.count(step=0.1)
                port = FakePort()
                if guarded:
                    port.require_lbt_arm = lambda: None  # serial interlock tested separately below
                _, manifest = series.bench.collect(config, {"TX": "/dev/fake"}, root=root,
                                                    opener=lambda _: port, clock=lambda: next(clock),
                                                    sleep=lambda _: None)
                self.assertEqual(manifest["status"], expected, manifest["reasons"])
                if expected == "complete":
                    self.assertIn(event_line(**native), (tx_dir / "tx.jsonl").read_bytes())
                    self.assertEqual(journal.read_bytes(), canonical)
                    self.assertEqual(manifest["raw_sha256"][one.CCA_FILE], series.bench.digest(journal))
                elif info_impl != one.LBT_IMPLEMENTATION or not guarded:
                    self.assertEqual(commands, [b"INFO\n"])
                else:
                    self.assertEqual(journal.read_bytes(), b"")
                    self.assertIn(b"STOP\n", commands)

    def test_probe_release_interlock_and_terminal_evidence(self):
        busy = dict(decision="busy", samples=1, listen_us=0, peak_dbm_x2=-180, raw_rssi=180)
        for name, changes, status in (
                ("clear", {}, "clear"),
                ("reset_after_warm", {}, "clear"),
                ("busy", busy, "busy"),
                ("wrong_nonce", {"nonce": 0}, "error"),
                ("old_revision", {"implementation": one.LBT_LEGACY_IMPLEMENTATION}, "error"),
                ("not_continuous", {"samples": 20}, "error"),
                ("wrong_xosc_mode", {"xosc_status": 0x22}, "error"),
                ("wrong_rssi_status", {"raw_status": 0x52 | 0x08}, "error"),
                ("rail_rssi", {"raw_rssi": 255}, "error"),
                ("stale", {"t_us": 100}, "error"),
                ("no_tx_false", {"no_tx": False}, "error"),
                ("invalid_json", {}, "error"),
                ("no_data", {}, "error")):
            with self.subTest(name=name), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                out = root / "capture"
                release_path = root / "release.json"
                args = args_for("--approve-rate", "50000", "--execute", "--allow-tx", "--port", "/dev/fake",
                                "--out", str(out), "--await-release", str(release_path), "--pi-host",
                                "pi.example", "--control-path", "/run/ssh/test", "--remote-dir", DEPLOY,
                                "--lbt10-benchmark", "--firmware-sha256", PIN)
                document = dict(cases=series.plan(args))
                commands = []

                class ProbePort(FakePort):
                    def write(_self, data):
                        if data.startswith(b"LBT_PROBE "):
                            self.assertFalse((out / "warm.json").exists())
                            self.assertFalse(release_path.exists())
                            commands.append("LBT_PROBE")
                            nonce = int(data.split()[1])
                            self.assertEqual(nonce, 4294967295)
                            sample = dict(clear_probe(nonce, _self.now - 1), **changes)
                            _self.pending += (b'{\"nonce\":1,\"nonce\":2}\n' if name == "invalid_json" else
                                              b"" if name == "no_data" else event_line(**sample))
                            return len(data)
                        return super().write(data)

                port = ProbePort(commands, implementation=one.LBT_IMPLEMENTATION, advance=100_000)

                def release(_path, _ns):
                    self.assertTrue((out / "warm.json").is_file())
                    self.assertTrue((out / "lbt_probe.json").is_file())
                    if name == "reset_after_warm":
                        port.now = 12
                    return {"remaining_seconds": 2000}, 0

                def run_row(_args, _case, _run_id, _directory, *, lease, before_arm):
                    self.assertIs(lease.port, port)
                    lease.require_lbt_arm(port)
                    with self.assertRaises(series.SeriesError):
                        lease.require_lbt_arm(object())
                    self.assertTrue(lease.lbt_released)
                    return dict(state="closed_all_matched", reason=None)

                clock = itertools.count(step=0.1)
                with patch.object(series.bench, "open_port", return_value=port) as opened, \
                        patch.object(series.lbt_probe.secrets, "randbits", return_value=4294967295), \
                        patch.object(series.time, "monotonic", side_effect=lambda: next(clock)), \
                        patch.object(series.time, "sleep"), \
                        patch.object(series.subprocess, "run") as ssh, \
                        patch.object(series, "maintenance_status", return_value=({}, 2000)), \
                        patch.object(series, "run_row", side_effect=run_row) as rows, \
                        patch.object(series, "read_release", side_effect=release) as read_release, \
                        redirect_stderr(StringIO()) as events:
                    code = series.execute_series(args, document)

                opened.assert_called_once_with(args.port)
                self.assertTrue(port.closed)
                self.assertEqual(commands.count("LBT_PROBE"), 1)
                receipt = json.loads((out / "lbt_probe.json").read_text())
                self.assertEqual(receipt["status"], status)
                self.assertEqual(receipt["nonce"], 4294967295)
                self.assertEqual(receipt, document["lbt_probe"])
                self.assertEqual(bool(receipt["raw_reply_hex"]), name != "no_data")
                self.assertIn("SERIES_END ", events.getvalue())
                self.assertEqual("WARM_READY" in events.getvalue(), status == "clear")
                if name == "clear":
                    self.assertEqual((code, document["state"]), (0, "complete"))
                    self.assertEqual(rows.call_count, 3)
                    ssh.assert_called_once()
                else:
                    expected = (0, "blocked") if name == "busy" else (1, "partial")
                    self.assertEqual((code, document["state"]), expected)
                    self.assertTrue(document["terminal"]["zero_transmissions"])
                    self.assertTrue(document["terminal"]["reason"])
                    self.assertEqual(document["attempts"], [])
                    rows.assert_not_called()
                    ssh.assert_not_called()
                    if status != "clear":
                        read_release.assert_not_called()

    def test_run_write_refuses_unreleased_or_stale_lease(self):
        for released in (False, True):
            with self.subTest(released=released):
                args = args_for("--approve-rate", "50000", "--lbt10-benchmark", "--firmware-sha256", PIN)
                case = series.plan(args)[0]
                commands = []
                raw = FakePort(commands, implementation=one.LBT_IMPLEMENTATION)
                lease = series.EspLease(raw, NODE, PIN)
                now = 0
                evidence = {"tx_arm_attempted": False}
                receiver = Mock(case=case)

                def persist():
                    nonlocal now
                    if evidence["tx_arm_attempted"]:
                        now += series.ARM_CHECK

                guard = series.GuardedPort(raw, NODE, receiver, evidence, persist, lease=lease)
                with patch.object(series.time, "monotonic", side_effect=lambda: now):
                    lease.query(3)
                    lease.lbt_probe_clear = True
                    lease.lbt_released = released
                    guard.write(b"INFO\n")
                    guard.read(4096)
                    reason = "became stale" if released else "operator release"
                    with self.assertRaisesRegex(series.SeriesError, reason):
                        guard.write(b"RUN 1 TX 50000 192 1 syn awake 0 110\n")
                self.assertNotIn("RUN", commands)
                self.assertFalse(evidence["tx_arm_attempted"])
