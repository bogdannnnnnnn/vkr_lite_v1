"""Hardware-free tests: python3 -m unittest discover -s project/experiments/fsk-link/tests -p test_bench.py"""

import argparse
import contextlib
import io
import json
from pathlib import Path
import sys
import tempfile
import types
import unittest
from unittest.mock import patch


sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
import bench


GATEWAY_READY_PROFILES = {
    25000: (58600, 6250), 50000: (117300, 25000), 75000: (156200, 18750),
    100000: (187200, 25000), 125000: (234300, 31250), 150000: (312000, 37500),
    175000: (312000, 43750), 200000: (373600, 50000), 225000: (373600, 56250),
    250000: (467000, 62500),
}


class Clock:
    now = 0.0

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.now += max(seconds, 0.25)


class Port:
    def __init__(self, node, config, commands, *, fault=None):
        self.node = node
        self.config = config
        self.commands = commands
        self.fault = fault
        self.queue = bytearray()
        self.emitted = bytearray()
        self.closed = False

    def event(self, name, **fields):
        data = (json.dumps(dict(event=name, **fields)) + "\r\n").encode()
        self.queue.extend(data)
        self.emitted.extend(data)

    def end(self, tx=0, rx=0, drops=0):
        counters = dict.fromkeys(bench.END_COUNTERS, 0)
        counters.update(tx_done=tx, rx_ok=rx, log_drops=drops)
        self.event("end", run_id=self.config["run_id"], **counters)

    def write(self, data):
        command = data.decode()
        self.commands.append((self.node, command))
        c = self.config
        ident = c["run_id"]
        if command == "INFO\n":
            extra = {}
            if c.get("duty10_benchmark"):
                extra = dict(version="fsk-link-1", implementation=(
                    "wrong" if self.fault == "wrong INFO implementation" else "fsk-link-duty10-1"))
            self.event("info", node="C" if self.fault == "wrong node" else self.node,
                       state="stopped", hz=bench.BAND_HZ,
                       power_dbm=0 if self.fault == "wrong INFO power" else -9, **extra)
        elif command.startswith("RUN"):
            role = command.split()[2]
            assert command == bench.run_command(c, role)
            settings = {key: c[key] for key in ("rate", "payload", "mode", "sleep", "factor", "count")}
            settings.update(role=role, ack=int(c["ack"]), power_dbm=-9)
            if self.fault and self.fault.startswith("missing ready "):
                settings.pop(self.fault.split()[-1])
            if self.fault == "wrong ready power":
                settings["power_dbm"] = 0
            bw, dev = GATEWAY_READY_PROFILES.get(c["rate"], (234300, 25000))
            if self.fault == "wrong BW":
                bw += 1
            if self.fault == "wrong deviation":
                dev += 1
            if self.fault == "wrong ready rate":
                settings["rate"] = 50000
            if c.get("duty10_benchmark") and c["factor"] == 9:
                settings["implementation"] = ("wrong" if self.fault == "wrong ready implementation"
                                              else "fsk-link-duty10-1")
            if self.fault == "wrong ready factor":
                settings["factor"] = 110
            self.event("ready", run_id=ident + (self.fault == "wrong id"), node=self.node,
                       hz=bench.BAND_HZ, bw_hz=bw, dev_hz=dev, **settings)
            if self.fault == "interrupt":
                raise KeyboardInterrupt
            if role == "TX":
                if self.fault == "disconnect":
                    self.queue.clear()
                    raise OSError("USB disconnected")
                self.event("start", run_id=ident)
                for seq in range(c["count"]):
                    if c["mode"] == "xyz":
                        self.event("source", run_id=ident, seq=seq)
                    self.event("tx", run_id=ident, seq=seq)
                if c["ack"]:
                    self.event("tx", run_id=ident, seq=0)
                if self.fault != "missing end":
                    self.end(tx=c["count"] + c["ack"], drops=int(self.fault == "drop"))
        elif command == "STOP\n":
            self.end(rx=0)
        else:
            raise AssertionError(f"unrecognized command: {command}")
        return len(data)

    def read(self, length):
        # Deliberately split many lines across reads, while draining normal bursts.
        n = min(length, 137)
        data = bytes(self.queue[:n])
        del self.queue[:n]
        return data

    def close(self):
        self.closed = True


class CollectorTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.config = dict(
            run_id=41, tx_node="A", rx_node="B", direction="A-to-B", rate=25000,
            payload=48, count=2, mode="syn", sleep="awake", ack=False, factor=110,
            firmware_sha256="b" * 64, topology="sx1262-pair", band_hz=bench.BAND_HZ,
            profile="example", antenna="stock pair", separation_cm=10,
        )
        self.commands = []
        self.ports = {}

    def capture(self, roles=("TX", "RX"), *, fault=None, faulty="A", root=None):
        devices = {r: self.config[r.lower() + "_node"] for r in roles}
        config = dict(self.config)
        if len(roles) == 1:
            config["capture_role"] = roles[0]
        self.clock = clock = Clock()

        def open_device(device):
            port = Port(device, config, self.commands, fault=fault if device == faulty else None)
            self.ports[device] = port
            return port

        return bench.collect(config, devices, root=root or self.root, opener=open_device,
                             clock=clock, sleep=clock.sleep, hold=bench.budget(config))

    def verify_seal(self, path, manifest):
        self.assertEqual(json.loads((path / "manifest.json").read_bytes()), manifest)
        self.assertFalse((path / ".manifest.tmp").exists())
        self.assertTrue(all(port.closed for port in self.ports.values()))
        for name, checksum in manifest["raw_sha256"].items():
            self.assertEqual(bench.digest(path / name), checksum)

    def test_pair_arms_rx_before_tx_and_keeps_raw_log(self):
        path, manifest = self.capture()
        self.assertEqual(manifest["status"], "complete")
        self.assertEqual(path, self.root / "41")
        self.assertEqual(self.commands, [
            ("A", "INFO\n"), ("B", "INFO\n"), ("B", bench.run_command(self.config, "RX")),
            ("A", bench.run_command(self.config, "TX")), ("B", "STOP\n"),
        ])
        self.assertEqual((path / "tx.jsonl").read_bytes(), self.ports["A"].emitted)
        self.assertEqual((path / "rx.jsonl").read_bytes(), self.ports["B"].emitted)
        self.verify_seal(path, manifest)
        with self.assertRaises(FileExistsError):
            self.capture()

    def test_wrong_node_never_sends_run(self):
        path, manifest = self.capture(fault="wrong node")
        self.assertEqual(manifest["status"], "partial")
        self.assertIn("INFO identity mismatch", manifest["reasons"][0])
        self.assertEqual(self.commands, [("A", "INFO\n"), ("B", "INFO\n")])
        self.verify_seal(path, manifest)

    def test_wrong_ready_run_id_prevents_tx(self):
        path, manifest = self.capture(fault="wrong id", faulty="B")
        self.assertEqual(manifest["status"], "partial")
        self.assertIn("run_id mismatch", manifest["reasons"][0])
        self.assertNotIn(("A", bench.run_command(self.config, "TX")), self.commands)
        self.assertIn(("B", "STOP\n"), self.commands)
        self.verify_seal(path, manifest)

    def test_strict_info_ready_and_50k_profile(self):
        self.config["rate"] = 50000
        _, manifest = self.capture()
        self.assertEqual(manifest["status"], "complete")
        for offset, (fault, reason) in enumerate((
            ("wrong INFO power", "INFO power_dbm"),
            ("wrong ready power", "ready power_dbm"),
            ("missing ready role", "ready role"),
            ("missing ready count", "ready count"),
            ("missing ready ack", "ready ack"),
            ("wrong BW", "ready RF mismatch for 50000"),
            ("wrong deviation", "ready RF mismatch for 50000"),
        )):
            with self.subTest(fault=fault):
                self.config["run_id"] = 300 + offset
                self.commands.clear()
                path, manifest = self.capture(fault=fault, faulty="B")
                self.assertEqual(manifest["status"], "partial")
                self.assertIn(reason, manifest["reasons"][0])
                self.assertNotIn(("A", bench.run_command(self.config, "TX")), self.commands)
                self.verify_seal(path, manifest)

    def test_paired_ready_rf_must_match_at_other_rates(self):
        _, manifest = self.capture(fault="wrong BW", faulty="A")
        self.assertEqual(manifest["status"], "partial")
        self.assertIn("TX/RX ready bw_hz mismatch", manifest["reasons"][0])

    def test_gateway_grid_ready_requires_selected_rate_and_exact_sx1262_profile(self):
        self.config.update(topology="sx1262-to-e106-fsk", rx_node="pi4-e106")
        for rate, (bw, dev) in GATEWAY_READY_PROFILES.items():
            with self.subTest(rate=rate):
                self.config.update(rate=rate, run_id=rate)
                path, manifest = self.capture(("TX",))
                self.assertEqual(manifest["status"], "complete")
                ready = manifest["endpoints"]["TX"]["ready"]
                self.assertEqual((manifest["rate"], ready["rate"], ready["bw_hz"], ready["dev_hz"]),
                                 (rate, rate, bw, dev))
                self.assertEqual(manifest["tx_occupied_bandwidth_estimate_hz"], rate + 2 * dev)
                self.assertIs(manifest["outside_nominal_rx_bandwidth"], rate >= 100000)
                self.verify_seal(path, manifest)
        self.config["rate"] = 75000
        for offset, (fault, reason) in enumerate((
            ("wrong ready rate", "ready rate mismatch"),
            ("wrong BW", "ready RF mismatch for 75000"),
            ("wrong deviation", "ready RF mismatch for 75000"),
        )):
            with self.subTest(fault=fault):
                self.config["run_id"] = 100 + offset
                path, manifest = self.capture(("TX",), fault=fault)
                self.assertEqual(manifest["status"], "partial")
                self.assertIn(reason, manifest["reasons"][0])
                self.verify_seal(path, manifest)

    def test_gateway_grid_uses_rate_specific_tx_timeout(self):
        self.config.update(topology="sx1262-to-e106-fsk", rx_node="pi4-e106", payload=192, count=10)
        previous = float("inf")
        for rate in GATEWAY_READY_PROFILES:
            with self.subTest(rate=rate):
                self.config.update(rate=rate, run_id=rate)
                deadline = bench.budget(self.config)
                self.assertLess(deadline, previous)
                previous = deadline
                path, manifest = self.capture(("TX",), fault="missing end")
                self.assertEqual(manifest["status"], "partial")
                self.assertIn("timeout waiting for TX end", manifest["reasons"][0])
                self.assertGreaterEqual(self.clock.now, deadline)
                self.assertLess(self.clock.now, deadline + 5)
                self.verify_seal(path, manifest)

    def test_abort_disconnect_and_uart_drop_seal_partial(self):
        for offset, (fault, reason) in enumerate((
            ("interrupt", "interrupted"), ("disconnect", "USB disconnected"), ("drop", "log_drops=1"),
        )):
            with self.subTest(fault=fault):
                self.config["run_id"] = 80 + offset
                self.commands.clear()
                path, manifest = self.capture(fault=fault)
                self.assertEqual(manifest["status"], "partial")
                self.assertIn(reason, manifest["reasons"][0])
                self.assertIn(("B", "STOP\n"), self.commands)
                self.verify_seal(path, manifest)

    def test_ack_retry_and_missing_rf_data_are_not_log_loss(self):
        self.config["ack"] = True
        path, manifest = self.capture()
        self.assertEqual(manifest["status"], "complete")
        self.assertEqual(manifest["endpoints"]["TX"]["end"]["tx_done"], 3)
        self.assertEqual(manifest["endpoints"]["RX"]["end"]["rx_ok"], 0)
        self.verify_seal(path, manifest)

    def test_independent_merge_preserves_logs_and_checks_hashes(self):
        tx, _ = self.capture(("TX",), root=self.root / "host1")
        rx, _ = self.capture(("RX",), root=self.root / "host2")
        path, manifest = bench.merge(tx, rx, root=self.root / "merged")
        self.assertEqual(manifest["status"], "complete")
        for source, name in ((tx, "tx.jsonl"), (rx, "rx.jsonl")):
            self.assertEqual((source / name).read_bytes(), (path / name).read_bytes())
        self.verify_seal(path, manifest)
        with (rx / "rx.jsonl").open("ab") as log:
            log.write(b"damaged")
        _, damaged = bench.merge(tx, rx, root=self.root / "damaged")
        self.assertEqual(damaged["status"], "partial")
        self.assertIn("SHA-256", damaged["reasons"][0])

    def test_analyzer_observes_durable_seal_only(self):
        def analyze(path):
            saved = json.loads((path / "manifest.json").read_bytes())
            self.assertIn("log_drops=1", saved["reasons"][0])
            self.verify_seal(path, saved)
            return {"status": saved["status"], "integrity_ok": False}

        path, manifest = self.capture(fault="drop")
        with patch.dict(sys.modules, {"analyze": types.SimpleNamespace(analyze=analyze)}):
            result, code = bench.finish(path, manifest, analyze_run=True)
        self.assertEqual(code, 1)
        self.assertEqual(result["analysis"], {"status": "partial", "integrity_ok": False})

    def test_invalid_analyzer_report_fails_complete_capture(self):
        path, manifest = self.capture()
        with patch.dict(sys.modules, {"analyze": types.SimpleNamespace(
            analyze=lambda _: {"status": "complete", "integrity_ok": False}
        )}):
            output, code = bench.finish(path, manifest, analyze_run=True)
        self.assertEqual(output["manifest"]["status"], "complete")
        self.assertFalse(output["analysis"]["integrity_ok"])
        self.assertEqual(code, 1)

    def test_sweep_dry_run_approvals_and_exact_window(self):
        args = argparse.Namespace(
            command="sweep", execute=False, profile="example", antenna="stock pair",
            phase="all", direction=None, candidate_rate=[25000, 300000], payload=[192],
            mode=None, approve_rate=[25000], sleep="awake", ack=0, factor=110,
            firmware_sha256="b" * 64, band_hz=bench.BAND_HZ, separation_cm=10, allow_tx=False,
            node_a="fsk-001122334455", node_b="fsk-001122334466",
        )
        with patch.object(bench, "collect") as collect:
            output, code = bench.execute(args)
        collect.assert_not_called()
        self.assertEqual(code, 0)
        cases = output["cases"]
        self.assertEqual(len(cases), 24)
        self.assertEqual(len([c for c in cases if c["disposition"] == "skipped"]), 12)
        for case in cases:
            if case["mode"] == "xyz":
                self.assertEqual(case["phase"], "window")
                self.assertEqual(case["count"] * case["payload"], 9600)
            tx_node = args.node_a if case["direction"] == "A-to-B" else args.node_b
            self.assertEqual(case["tx_node"], tx_node)

    def test_default_initial_coarse_192_and_optional_refinements(self):
        base = ["sweep", "--band-hz", str(bench.BAND_HZ), "--profile", "example",
                "--approve-rate", "25000", "--approve-rate", "37500", "--firmware-sha256", "a" * 64,
                "--node-a", "id-A", "--node-b", "id-B", "--antenna", "stock", "--separation-cm", "10"]
        parser = bench.parser_for_cli()
        cases = list(bench.plan_sweep(parser.parse_args(base)))
        self.assertEqual({case["rate"] for case in cases}, {25000, 50000, 100000, 150000, 200000, 250000, 300000})
        self.assertEqual({case["payload"] for case in cases}, {192})
        cases = list(bench.plan_sweep(parser.parse_args(base + [
            "--candidate-rate", "37500", "--candidate-rate", "75000", "--payload", "48",
        ])))
        self.assertEqual({(case["rate"], case["payload"], case["disposition"]) for case in cases},
                         {(37500, 48, "planned"), (75000, 48, "skipped")})

    def test_deadline_uses_factor_as_multiplier_and_reserves_ack_retries(self):
        long_run = dict(self.config, rate=50000, payload=192, count=300)
        no_ack = bench.budget(long_run)
        self.assertGreater(no_ack, 1073)
        self.assertGreater(bench.budget(dict(long_run, ack=True)), 3 * no_ack)

    def test_gateway_capture_cannot_impersonate_second_esp_or_send_acks(self):
        opts = ["capture", "--gateway-rx", "--band-hz", "868900000", "--profile", "gateway",
                "--approve-rate", "50000", "--firmware-sha256", "a" * 64, "--node-a", "fsk-tx",
                "--node-b", "pi4-e106", "--antenna", "test fixture", "--separation-cm", "10",
                "--role", "TX", "--direction", "A-to-B", "--rate", "50000", "--payload", "48",
                "--count", "1", "--mode", "syn", "--run-id", "123", "--port", "/not-a-port",
                "--allow-tx", "--rx-ready"]
        parser = bench.parser_for_cli()
        with patch.object(bench, "collect") as collect, patch.object(bench, "finish"):
            collect.return_value = (None, None)
            for rate in GATEWAY_READY_PROFILES:
                for payload in (48, 96, 192):
                    with self.subTest(rate=rate, payload=payload):
                        bench.execute(parser.parse_args(opts + [
                            "--approve-rate", str(rate), "--rate", str(rate), "--payload", str(payload),
                        ]))
                        config = collect.call_args.args[0]
                        self.assertEqual((config["topology"], config["rate"], config["payload"]),
                                         ("sx1262-to-e106-fsk", rate, payload))
                        self.assertIs(config["outside_nominal_rx_bandwidth"], rate >= 100000)
            for extra in (["--node-b", "other"], ["--ack", "1"], ["--role", "RX"]):
                with self.assertRaises(bench.BenchError):
                    bench.execute(parser.parse_args(opts + extra))
            for rate in ("37500", "275000", "300000"):
                with self.subTest(rate=rate), self.assertRaisesRegex(bench.BenchError, "E106 HAL supports"):
                    bench.execute(parser.parse_args(opts + ["--approve-rate", rate, "--rate", rate]))
            for rate in ("75000", "250000"):
                with self.assertRaisesRegex(bench.BenchError, "not approved"):
                    bench.execute(parser.parse_args(opts + ["--rate", rate]))
            for flag, error in (("--allow-tx", "requires --allow-tx"), ("--rx-ready", "requires --rx-ready")):
                with self.assertRaisesRegex(bench.BenchError, error):
                    bench.execute(parser.parse_args([opt for opt in opts if opt != flag]))
            for extra in (["--factor", "9"], ["--duty10-benchmark", "--factor", "9",
                                             "--firmware-sha256", bench.analyze_oneway.DUTY10_SHA256]):
                with self.assertRaisesRegex(bench.BenchError, "guarded gateway_series"):
                    bench.execute(parser.parse_args(opts + extra))
            self.assertEqual(collect.call_count, 30)

    def test_pinned_duty10_collector_requires_settings_and_info_ready(self):
        self.config.update(topology=bench.GATEWAY_TOPOLOGY, duty10_benchmark=True, rx_node="pi4-e106",
                           firmware_sha256=bench.analyze_oneway.DUTY10_SHA256, rate=50000, payload=192, count=30,
                           factor=9, sleep="awake", approved_rates=[50000], tx_authorized=True)
        for i, (fault, error) in enumerate((
            ("wrong INFO implementation", "INFO implementation"),
            ("wrong ready implementation", "ready implementation"),
            ("wrong ready factor", "ready factor"),
            (None, None),
        )):
            self.config["run_id"] = i + 1
            self.commands.clear()
            _, manifest = self.capture(("TX",), fault=fault)
            self.assertEqual(manifest["factor"], 9)
            self.assertEqual(manifest["status"], "complete" if error is None else "partial")
            if error is not None:
                self.assertIn(error, manifest["reasons"][0])
            if fault == "wrong INFO implementation":
                self.assertEqual(self.commands, [("A", "INFO\n")])
            else:
                self.assertTrue(self.commands[1][1].endswith(" 0 9\n"))
        with self.assertRaisesRegex(bench.BenchError, "pinned duty10"):
            self.config["firmware_sha256"] = "a" * 64
            self.capture(("TX",))

    def test_gateway_off_grid_rates_are_rejected_before_collection(self):
        self.config["topology"] = "sx1262-to-e106-fsk"
        for rate in (37500, 275000, 300000):
            with self.subTest(rate=rate), self.assertRaisesRegex(bench.BenchError, "E106 HAL supports"):
                self.config["rate"] = rate
                self.capture(("TX",))
        self.assertFalse(self.ports)
        self.assertFalse(list(self.root.iterdir()))

    def test_paired_sx1262_still_accepts_rates_above_gateway_grid(self):
        for rate in (275000, 300000):
            with self.subTest(rate=rate):
                self.config.update(rate=rate, run_id=rate)
                _, manifest = self.capture()
                self.assertEqual(manifest["status"], "complete")
                self.assertNotIn("outside_nominal_rx_bandwidth", manifest)

    def test_wrong_band_rejected_before_open_or_run_directory(self):
        self.config["band_hz"] = 915000000
        with self.assertRaisesRegex(bench.BenchError, "fixed"):
            self.capture()
        self.assertFalse(self.commands)
        self.assertFalse(list(self.root.iterdir()))
        with self.assertRaises(SystemExit) as exc, contextlib.redirect_stderr(io.StringIO()):
            bench.parser_for_cli().parse_args(["sweep", "--band-hz", "915000000"])
        self.assertEqual(exc.exception.code, 2)


if __name__ == "__main__":
    unittest.main()
