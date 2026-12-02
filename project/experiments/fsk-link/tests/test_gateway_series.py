"""Offline tests for the ESP -> Pi maintenance runner; no serial, SSH, or HAL."""

import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
import gateway_series as series


NODE = "fsk-001122334455"
DEPLOY = "/home/pi4/fsk-link-bench/gateway-SlOX9Pwx"
BASIC = [
    "--location", "base A shielded bench", "--band-hz", "868900000", "--eirp-dbm", "-8.5",
    "--rf-attestation", "site RF-1", "--profile", "fixture", "--firmware-sha256", "a" * 64,
    "--node", NODE, "--antenna", "fixture pair", "--separation-cm", "10",
]


def args_for(*extra):
    return series.parser_for_cli().parse_args([*BASIC, *extra])


def execution_args(out, *extra):
    return args_for("--approve-rate", "50000", "--approve-rate", "100000", "--execute",
                    "--allow-tx", "--port", "/dev/fake", "--out", str(out), "--released",
                    "--restore-owner", "operator A", "--maintenance-seconds", "4000", "--pi-host",
                    "pi.example", "--control-path", "/run/ssh/test", "--remote-dir", DEPLOY, *extra)


def event_line(**event):
    return json.dumps(event).encode() + b"\n"


class FakePort:
    def __init__(self, trace, *, cold=False, rom=False, advance=1, implementation=None):
        self.trace, self.cold, self.rom = trace, cold, rom
        self.advance = advance
        self.implementation = implementation
        self.now = 5 if cold else 90_000_000
        self.closed = False
        self.pending = b""

    def write(self, data):
        assert not self.closed
        command = data.decode().split()
        self.trace.append(command[0])
        if command[0] == "INFO":
            if self.rom:
                self.pending += b"ESP-ROM:offline-test\r\nboot:0x0\r\n"
                self.rom = False
            info = dict(event="info", node=NODE, state="stopped", version="fsk-link-1",
                        hz=868900000, power_dbm=-9, t_us=self.now,
                        next_tx_us=69_000_000, boot_hold_us=69_000_000)
            if self.implementation is not None:
                info["implementation"] = self.implementation
            self.pending += event_line(**info)
            self.now += self.advance
        elif command[0] == "RUN":
            run, rate, count = (int(command[i]) for i in (1, 3, 5))
            dev, bw = series.bench.GATEWAY_TX_PROFILES[rate]
            self.pending += event_line(event="ready", node=NODE, run_id=run, rate=rate, count=count,
                                       role="TX", payload=192, mode="syn", sleep="awake", factor=110,
                                       ack=0, hz=868900000, power_dbm=-9, dev_hz=dev, bw_hz=bw)
            self.pending += event_line(event="start", run_id=run)
            for _ in range(count):
                self.pending += event_line(event="tx", run_id=run)
            self.pending += event_line(event="end", run_id=run, reason="complete", tx_done=count, rx_ok=0,
                                       log_drops=0, sleep_us=0, gpio_wakes=0, timer_wakes=0, fifo_overruns=0,
                                       max_service_us=0)
        return len(data)

    def read(self, size):
        output, self.pending = self.pending[:size], self.pending[size:]
        return output

    def close(self):
        assert not self.closed
        self.closed = True


class SeriesTest(unittest.TestCase):
    def test_dry_run_and_full_grid(self):
        approvals = [word for rate in range(25000, 250001, 25000) for word in ("--approve-rate", str(rate))]
        with patch.object(series.subprocess, "run") as run, patch.object(series.subprocess, "Popen") as popen, \
                patch.object(series.bench, "open_port") as port, contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(series.main([*BASIC, *approvals, "--full-matrix"]), 0)
        run.assert_not_called()
        popen.assert_not_called()
        port.assert_not_called()
        result = json.loads(out.getvalue())
        self.assertFalse(result["executed"])
        self.assertEqual(result["offered_rates"], list(range(25000, 250001, 25000)))
        self.assertEqual(result["cases"][0]["phase"], "baseline")
        self.assertEqual(result["cases"][0]["count"], 1)
        screen = [row for row in result["cases"] if row["phase"] == "screen"]
        self.assertEqual([row["rate"] for row in screen], [50000, 25000, *range(75000, 250001, 25000)])
        self.assertTrue(all((r["mode"], r["count"], r["sleep"], r["ack"]) == ("syn", 30, "awake", False)
                            for r in screen))
        self.assertTrue(screen[3]["outside_nominal_rx_bandwidth"])
        self.assertEqual(screen[3]["disposition"], "planned")
        for row in result["cases"]:
            if row["disposition"] == "planned":
                self.assertLessEqual(row["listen_s"], series.gateway.MAX_CAPTURE_SECONDS)
        self.assertTrue(any(r["disposition"] == "over_worker_limit" for r in result["cases"]))

    def test_baseline_only_budget_and_default_xyz_sleep_pair(self):
        baseline_args = args_for("--approve-rate", "50000", "--approve-rate", "75000", "--baseline-only")
        baseline_rows = series.plan(baseline_args)
        self.assertEqual(len(baseline_rows), 1)
        self.assertEqual((baseline_rows[0]["tx_budget_s"], baseline_rows[0]["listen_s"]), (37, 111))
        self.assertEqual(series.maintenance_needed(baseline_rows), 242)
        default = series.plan(args_for("--approve-rate", "50000"))
        pair = [r for r in default if (r["mode"], r["rate"], r["payload"]) == ("xyz", 50000, 192)]
        self.assertEqual([(r["sleep"], r["count"], r["ack"]) for r in pair],
                         [("awake", 50, False), ("light", 50, False)])

    def test_pinned_duty10_dry_run_cases_budgets_and_skips(self):
        duty = series.analyze_oneway
        flags = [*BASIC, "--approve-rate", "50000", "--approve-rate", "75000",
                 "--duty10-benchmark", "--firmware-sha256", duty.DUTY10_SHA256]
        with patch.object(series.bench, "open_port") as port, patch.object(series.subprocess, "run") as ssh, \
                contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(series.main(flags), 0)
        port.assert_not_called()
        ssh.assert_not_called()
        plan = json.loads(out.getvalue())
        self.assertEqual(plan["metadata"]["expected_implementation"], "fsk-link-duty10-1")
        self.assertTrue(plan["metadata"]["duty10_benchmark"])
        cases = plan["cases"]
        self.assertEqual([(r["phase"], r["rate"], r["count"], r["factor"], r["disposition"]) for r in cases],
                         [("baseline", 50000, 1, 110, "planned"), ("screen", 50000, 30, 9, "planned"),
                          ("screen", 75000, 30, 9, "planned"), ("screen", 100000, 30, 9, "not_approved"),
                          ("xyz", 50000, 50, 9, "planned")])
        self.assertTrue(all((r["payload"], r["sleep"], r["ack"]) == (192, "awake", False) for r in cases))
        args = series.parser_for_cli().parse_args([*flags, "--port", "/dev/fake"])
        for case in cases:
            parsed = series.bench.parser_for_cli().parse_args(series.tx_cli(args, case, 1))
            self.assertTrue(parsed.duty10_benchmark)
            self.assertEqual(parsed.factor, case["factor"])
        for case in cases[1:]:
            self.assertLess(series.budget_for(case)[0], series.budget_for(dict(case, factor=110))[0])

    def test_duty10_wrong_pin_has_no_dedicated_baseline_or_hardware_access(self):
        for extra in ([], ["--execute"]):
            with self.subTest(extra=extra), patch.object(series.bench, "open_port") as port, \
                    patch.object(series.subprocess, "run") as ssh, contextlib.redirect_stderr(io.StringIO()) as err:
                with self.assertRaises(SystemExit) as exit_code:
                    series.main([*BASIC, "--approve-rate", "50000", "--duty10-benchmark", *extra])
                port.assert_not_called()
                ssh.assert_not_called()
                self.assertIn("requires the pinned DUTY10_SHA256", err.getvalue())
                self.assertEqual(exit_code.exception.code, 2)

    def test_speed_only_matrix_and_highest_observed_not_inferred(self):
        args = args_for("--speed-only", "--approve-rate", "25000", "--approve-rate", "50000",
                        "--approve-rate", "75000", "--approve-rate", "250000")
        rows = series.plan(args)
        self.assertEqual([(r["rate"], r["count"], r["phase"]) for r in rows],
                         [(50000, 1, "baseline"), *((r, 30, "screen")
                           for r in (50000, 25000, *range(75000, 250001, 25000)))])
        self.assertTrue(all((r["mode"], r["payload"], r["sleep"], r["ack"]) == ("syn", 192, "awake", False)
                            for r in rows))
        observed = [
            dict(phase="baseline", rate=50000, state="closed_all_matched"),
            dict(phase="screen", rate=25000, state="closed_all_matched"),
            dict(phase="screen", rate=50000, state="closed_some_matches"),
            dict(phase="screen", rate=75000, state="partial"),
        ]
        result = series.summarize_speed(rows, observed)
        self.assertEqual(result["highest_all_30_matched_rate_bps"], 25000)
        self.assertEqual(result["highest_any_matched_rate_bps"], 50000)
        self.assertFalse(result["all_planned_screen_rows_closed"])
        self.assertEqual(result["rate_outcomes"][250000], "not_run")
        self.assertEqual(result["rate_outcomes"][100000], "not_approved")

    def test_pinned_firmware_implementation_is_bijective_for_known_variant(self):
        pinned = "5f450fbdf28eac9f479c8c712d32d4ee0b3b43c33fb78fcb85ff2cd28409d7f1"
        self.assertEqual(series.TXDIAG_SHA256, pinned)
        for sha, implementation, allowed in (
            (pinned, "fsk-link-txdiag-1", True), (pinned, None, False),
            (pinned, "fsk-link-txdiag-2", False), ("a" * 64, "fsk-link-txdiag-1", False),
            ("a" * 64, None, True),
            (series.analyze_oneway.DUTY10_SHA256, "fsk-link-duty10-1", True),
            (series.analyze_oneway.DUTY10_SHA256, "fsk-link-txdiag-1", False),
            ("a" * 64, "fsk-link-duty10-1", False),
        ):
            with self.subTest(sha=sha, implementation=implementation):
                lease = series.EspLease(FakePort([], implementation=implementation), NODE, sha)
                if allowed:
                    self.assertTrue(lease.gate_open(lease.query(1)))
                else:
                    with self.assertRaisesRegex(series.SeriesError, "implementation"):
                        lease.query(1)

    def test_same_handle_clock_detects_reset_even_if_new_uptime_exceeds_previous_sample(self):
        lease = series.EspLease(FakePort([], advance=1_000_000), NODE)
        ticks = [0]
        with patch.object(series.time, "monotonic", side_effect=lambda: ticks[0]):
            lease.query(1)
            ticks[0] += 100
            with self.assertRaisesRegex(series.SeriesError, "continuity"):
                lease.query(1)

    def test_actual_bench_and_capture_argparse(self):
        args = execution_args("unused")
        rows = series.plan(args)
        for row in (rows[0], next(r for r in rows if r["mode"] == "xyz" and r["payload"] == 48)):
            cli = series.tx_cli(args, row, 17)
            tx = series.bench.parser_for_cli().parse_args(cli)
            with patch.object(series.bench, "collect",
                              return_value=(Path("archive"), {"status": "complete", "reasons": []})) as collect:
                self.assertEqual(series.bench.execute(tx)[1], 0)
            config = collect.call_args.args[0]
            self.assertEqual(config["topology"], series.bench.GATEWAY_TOPOLOGY)
            self.assertEqual(config["count"], row["count"])
            self.assertFalse(config["ack"])
            self.assertEqual(config["rx_node"], "pi4-e106")
            cmd = series.capture_command(DEPLOY, row, 17)
            with patch.object(sys, "argv", cmd[2:]), \
                    patch.object(series.gateway, "runtime", return_value=Path("work")), \
                    patch.object(series.gateway, "hal_inputs", return_value={}), \
                    patch.object(series.gateway, "run", return_value=0) as capture:
                self.assertEqual(series.gateway.main(), 0)
            self.assertEqual(capture.call_args.args[-2:], (17, row["listen_s"]))
            self.assertEqual(capture.call_args.kwargs["rate"], row["rate"])

    def test_rejects_bad_execution_and_remote_inputs(self):
        with self.assertRaisesRegex(series.SeriesError, "at least"):
            args = execution_args("unused", "--maintenance-seconds", "10")
            series.require_execution(args, series.plan(args))
        with self.assertRaisesRegex(series.SeriesError, "allowed deployment"):
            args = execution_args("unused", "--remote-dir", DEPLOY + ";id")
            series.require_execution(args, series.plan(args))
        args = execution_args("unused", "--control-path", "/tmp/%h")
        with self.assertRaisesRegex(series.SeriesError, "literal"):
            series.require_execution(args, series.plan(args))
        for invalid in ("--allow-tx", "--released"):
            args = execution_args("unused")
            setattr(args, invalid[2:].replace("-", "_"), False)
            with self.assertRaisesRegex(series.SeriesError, "execution needs"):
                series.require_execution(args, series.plan(args))
        args = execution_args("unused")
        args.approve_rate = [100000]
        with self.assertRaisesRegex(series.SeriesError, "baseline"):
            series.require_execution(args, series.plan(args))
        with self.assertRaises(series.SeriesError):
            series.capture_command(DEPLOY, dict(rate=50000, listen_s=901), 17)

    def test_warm_tx_deadline_allows_stop_and_drain(self):
        trace = []
        wrapper = series.GuardedPort(FakePort(trace), NODE, Mock(), {}, Mock())
        wrapper.arm_attempted = True
        wrapper.tx_deadline = 20
        with patch.object(series.time, "monotonic", return_value=21):
            with self.assertRaisesRegex(series.SeriesError, "exceeded warm-run budget"):
                wrapper.read(4096)
            self.assertEqual(wrapper.write(b"STOP\n"), 5)
            self.assertEqual(wrapper.read(4096), b"")
        self.assertEqual(trace, ["STOP"])

    def test_failed_baseline_stops_but_closed_exploratory_zero_continues(self):
        for state, expected, code in (("closed_no_matches", 1, 1), ("closed_all_matched", 3, 1)):
            with self.subTest(state=state), tempfile.TemporaryDirectory() as temp:
                args = execution_args(Path(temp) / "new")
                document = {"cases": series.plan(args)}
                results = [dict(state=s, reason=s, run_id=i + 1) for i, s in enumerate(
                    (state, "closed_no_matches", "partial"))]
                with patch.object(series.subprocess, "run") as ssh, \
                        patch.object(series.bench, "open_port", return_value=FakePort([])), \
                        patch.object(series, "run_row", side_effect=results) as row:
                    self.assertEqual(series.execute_series(args, document), code)
                self.assertEqual(row.call_count, expected)
                self.assertEqual(len(document["attempts"]), expected)
                ssh_flags = ssh.call_args.args[0]
                self.assertIn("BatchMode=yes", ssh_flags)
                self.assertIn("StrictHostKeyChecking=yes", ssh_flags)
                self.assertIn("ProxyCommand=/usr/bin/false", ssh_flags)

    def test_owner_only_fresh_release_json(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "release.json"
            self.assertIsNone(series.read_release(path, 0))
            path.write_text('{"operator":"owner","remaining_seconds":300}')
            path.chmod(0o644)
            with self.assertRaisesRegex(series.SeriesError, "owner-only"):
                series.read_release(path, 0)
            path.chmod(0o600)
            with self.assertRaisesRegex(series.SeriesError, "fresh"):
                series.read_release(path, path.stat().st_mtime_ns + 1)
            with self.assertRaisesRegex(series.SeriesError, "must not exist"):
                series.require_absent(path)
            self.assertEqual(series.read_release(path, 0)[0]["remaining_seconds"], 300)
            link = path.with_suffix(".link")
            link.symlink_to(path)
            with self.assertRaises(OSError):
                series.read_release(link, 0)

    def test_await_release_end_to_end_single_lease_and_status_gate(self):
        for scenario in ("success", "timeout", "short-pi-window", "changed-prearm", "post-identification-noise",
                         "wrong-warm-identity", "changed-prearm-identity"):
            with self.subTest(scenario=scenario), tempfile.TemporaryDirectory() as temp:
                out, marker = Path(temp) / "series", Path(temp) / "release.json"
                args = execution_args(out, "--speed-only", "--firmware-sha256", series.TXDIAG_SHA256)
                args.released = False
                args.restore_owner = args.maintenance_seconds = None
                args.await_release = marker
                trace = []
                port = FakePort(trace, cold=True, rom=True, advance=35_000_000,
                                implementation=None if scenario == "wrong-warm-identity" else "fsk-link-txdiag-1")
                doc = {"cases": series.plan(args)[:2]}
                clock = [0]
                ready_count = 0
                release_polls = 0
                status_queries = 0
                read_release = series.read_release

                def release(path, warm_ns):
                    nonlocal release_polls
                    if release_polls < 2:
                        self.assertTrue((out / "warm.json").is_file())
                        self.assertFalse(any(command in trace for command in ("RUN", "capture", "ssh")))
                    release_polls += 1
                    if scenario == "post-identification-noise":
                        port.pending += b"late noise: must fail without raw output\n"
                    if release_polls == 2 and scenario not in ("timeout", "post-identification-noise"):
                        with os.fdopen(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "w") as stream:
                            json.dump({"operator": "owner", "remaining_seconds": 2000}, stream)
                    return read_release(path, warm_ns)

                def ssh(cmd, **kwargs):
                    nonlocal status_queries
                    trace.append("ssh")
                    self.assertTrue(marker.exists())
                    if "-O" in cmd:
                        return subprocess.CompletedProcess(cmd, 0, stdout=b"")
                    self.assertEqual(cmd[-3:], ["/bin/bash", f"{DEPLOY}/maintenance.sh", "--status"])
                    status_queries += 1
                    seconds = 100 if scenario == "short-pi-window" else 2000
                    original = "inactive" if scenario == "changed-prearm" and status_queries > 1 else "active"
                    if scenario == "changed-prearm-identity" and status_queries > 1:
                        port.implementation = None
                    stdout = (f"MAINTENANCE_READY original_state={original} remaining_seconds={seconds} "
                              "deadline_utc=2026-12-01T22:00:00+00:00\n").encode()
                    return subprocess.CompletedProcess(cmd, 0, stdout=stdout)

                def receiver(_args, case, _run_id, _directory, _evidence):
                    nonlocal ready_count
                    trace.append("capture")
                    ready_count += 1
                    result = Mock(case=case, started=clock[0])
                    result.archive.return_value = []
                    result.can_arm.return_value = True
                    return result

                def analyze(tx, _pi):
                    count = json.loads((tx / "manifest.json").read_text())["count"]
                    return dict(archive_integrity_ok=True, tx_done_records_validated=count,
                                rx_unique_payload_matched=count)

                with patch.object(series.subprocess, "run", side_effect=ssh), \
                        patch.object(series.bench, "open_port", return_value=port) as opened, \
                        patch.object(series, "PiCapture", side_effect=receiver), \
                        patch.object(series, "read_release", side_effect=release), \
                        patch.object(series.analyze_oneway, "analyze", side_effect=analyze), \
                        patch.object(series.time, "monotonic", side_effect=lambda: clock[0]), \
                        patch.object(series.time, "sleep", side_effect=lambda s: clock.__setitem__(0, clock[0] + s)), \
                        patch.object(series, "RELEASE_TIMEOUT", 4), contextlib.redirect_stderr(io.StringIO()) as err:
                    code = series.execute_series(args, doc)
                opened.assert_called_once_with("/dev/fake")
                self.assertTrue(port.closed)
                if scenario == "wrong-warm-identity":
                    self.assertEqual(code, 1)
                    self.assertNotIn("WARM_READY", err.getvalue())
                    self.assertIn("implementation", doc["reason"])
                    self.assertEqual(trace, ["INFO"])
                    continue
                self.assertIn("WARM_READY", err.getvalue())
                self.assertNotIn("late noise", err.getvalue() + (doc["reason"] or ""))
                warm = json.loads((out / "warm.json").read_text())
                self.assertLess(warm["initial_info"]["t_us"], warm["warm_info"]["t_us"])
                self.assertEqual(code, 0 if scenario == "success" else 1, doc["reason"])
                self.assertEqual(trace.count("RUN"), 2 if scenario == "success" else 0)
                self.assertEqual(ready_count, {"success": 2, "changed-prearm": 1,
                                              "changed-prearm-identity": 1}.get(scenario, 0), doc["reason"])
                if scenario != "success":
                    self.assertIn({
                        "timeout": "manual release timed out",
                        "short-pi-window": "insufficient time",
                        "changed-prearm": "supervisor window changed",
                        "post-identification-noise": "unexpected data during ESP guard query",
                        "changed-prearm-identity": "does not match pinned firmware",
                    }[scenario], doc["reason"])
                if scenario in ("timeout", "post-identification-noise"):
                    self.assertNotIn("ssh", trace)
                self.assertEqual(doc["speed_result"]["highest_all_30_matched_rate_bps"],
                                 50000 if scenario == "success" else None)

    def test_same_port_guard_ready_and_archive_order(self):
        for fault in (None, "cold", "unsafe-path", "hal-reset"):
            with self.subTest(fault=fault), tempfile.TemporaryDirectory() as temp:
                args = execution_args(Path(temp) / "new")
                case = series.plan(args)[0]
                trace = []
                dataset = f"{DEPLOY}/.runtime/{series.gateway.TOPOLOGY}-20261202T101112Z-00000011-abcdefgh"
                ready = event_line(type="ready", bitrate_bps=50000)
                raw = {
                    "run.json": event_line(run_id=17, state="error" if fault == "hal-reset" else "complete",
                                           bitrate_bps=50000, ended_unix_ns=1),
                    "rx.jsonl": ready,
                    "hal.log": b"original Pi capture output\n",
                }

                def popen(cmd, **kwargs):
                    trace.append("capture")
                    self.assertIn(f"{DEPLOY}/capture.py", cmd)
                    kwargs["stdout"].write((dataset + (";id" if fault == "unsafe-path" else "") + "\n").encode())
                    proc = Mock()
                    proc.poll.return_value = None
                    proc.wait.side_effect = lambda **_: trace.append("closed") or int(fault == "hal-reset")
                    return proc

                def ssh(cmd, *, stdout, **kwargs):
                    self.assertTrue(cmd[-1].startswith(dataset + "/"))
                    if "/usr/bin/head" in cmd:
                        trace.append("ready")
                        return subprocess.CompletedProcess(cmd, 0, stdout=ready)
                    trace.append("copy")
                    stdout.write(raw[cmd[-1].rsplit("/", 1)[-1]])
                    return subprocess.CompletedProcess(cmd, 0)

                report = dict(archive_integrity_ok=True, tx_done_records_validated=1, rx_unique_payload_matched=1)
                directory = Path(temp) / "attempt"
                with patch.object(series.subprocess, "Popen", side_effect=popen) as launch, \
                        patch.object(series.subprocess, "run", side_effect=ssh) as run, \
                        patch.object(series.bench, "open_port", return_value=FakePort(trace, cold=fault == "cold")), \
                        patch.object(series.analyze_oneway, "analyze", return_value=report) as analyze:
                    result = series.run_row(args, case, 17, directory)
                self.assertTrue((directory / "tx" / "17" / "manifest.json").is_file())
                self.assertEqual(json.loads((directory / "capture.json").read_text())["state"], result["state"])
                if fault in ("cold", "unsafe-path"):
                    self.assertNotIn("RUN", trace)
                    self.assertEqual(result["state"], "partial")
                    run.assert_not_called()
                    analyze.assert_not_called()
                    if fault == "cold":
                        launch.assert_not_called()
                else:
                    self.assertEqual(trace, ["INFO", "capture", "ready", "INFO", "RUN", "closed", "copy", "copy", "copy"])
                    for name, contents in raw.items():
                        self.assertEqual((directory / "pi" / name).read_bytes(), contents)
                    if fault == "hal-reset":
                        self.assertEqual(result["state"], "partial")
                        analyze.assert_not_called()
                    else:
                        self.assertEqual(result["state"], "closed_all_matched")
                        analyze.assert_called_once()

    def test_stats_abstain_on_missing_tx_or_bad_archive(self):
        row = dict(count=30, mode="syn")
        report = dict(archive_integrity_ok=True, tx_done_records_validated=30, rx_unique_payload_matched=0)
        result = series.classify(row, report)
        self.assertEqual(result["state"], "closed_no_matches")
        self.assertFalse(result["stats"]["rf_loss_measured"])
        result = series.classify(row, dict(report, rx_unique_payload_matched=19))
        self.assertEqual(result["stats"]["unobserved"], 11)
        for bad in (dict(archive_integrity_ok=False), dict(tx_done_records_validated=29),
                    dict(nominal_window_shorter_than_tx_done_span=True)):
            result = series.classify(row, dict(report, **bad))
            self.assertEqual(result["state"], "partial")
            self.assertNotIn("stats", result)


if __name__ == "__main__":
    unittest.main()
