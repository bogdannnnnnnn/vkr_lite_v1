"""Verify CCA evidence against sealed sender logs without hardware."""

import hashlib
import json
import shutil
import unittest
from unittest.mock import patch

import analyze_oneway as one
import summarize_series as summary
import test_oneway as fixtures


PIN = "c" * 64


class LbtAnalysisTests(unittest.TestCase):
    def setUp(self):
        fixtures.OneWayTests.setUp(self)
        configured = patch.object(one.lbt_image, "LBT_SHA256", PIN)
        configured.start()
        self.addCleanup(configured.stop)

    def fixture(self, *, xyz=False, baseline=False, busy=False, pin=PIN):
        fixtures.OneWayTests.fixture(self, xyz=xyz, count=1 if baseline else 30,
                                     payload=192, spacing_us=400_000)
        factor = 110 if baseline else 9
        implementation = one.lbt_archive_implementation(pin)
        self.meta.update(lbt10_benchmark=True, firmware_sha256=pin, factor=factor, sleep="awake")
        self.tx[0]["implementation"] = implementation
        self.tx[1].update(implementation=implementation, factor=factor, sleep="awake")
        self.tx[-1].update(sleep_us=0, gpio_wakes=0, timer_wakes=0)
        tx = []
        for event in self.tx:
            if event["event"] == "tx":
                event["t_us"] += 20_000
                set_tx = event["t_us"] - event["air_us"]
                if busy and event["seq"] == 0:
                    tx.append(self.record(event["seq"], 1, set_tx - 11_000, "busy"))
                event.update(cca_check=2 if busy and event["seq"] == 0 else 1, set_tx_us=set_tx)
                tx.append(self.record(event["seq"], event["cca_check"], set_tx, "clear"))
            tx.append(event)
        self.tx = tx
        self.tx[-1]["t_us"] += 20_000
        self.commit()

    def record(self, seq, check, t_us, decision):
        samples, peak, listen = {"busy": (1, -180, 0), "clear": (2, -181, 5000),
                                 "error": (0, None, 1000)}[decision]
        return dict(event="cca", run_id=self.meta["run_id"], seq=seq, check=check, decision=decision,
                    samples=samples, peak_dbm_x2=peak, threshold_dbm_x2=-180, listen_us=listen, t_us=t_us)

    def commit(self):
        cca = [e for e in self.tx if e["event"] == "cca"]
        counts = self.meta["endpoints"]["TX"]["event_counts"]
        counts.update(cca=len(cca), tx=sum(e["event"] == "tx" for e in self.tx))
        fixtures.OneWayTests.commit(self)
        journal = b"".join(one.cca_line({"type": "cca", **{k: v for k, v in e.items() if k != "event"}})
                           for e in cca)
        (self.tx_dir / one.CCA_FILE).write_bytes(journal)
        self.meta["raw_sha256"][one.CCA_FILE] = hashlib.sha256(journal).hexdigest()
        (self.tx_dir / "manifest.json").write_text(json.dumps(self.meta), encoding="utf-8")

    def report(self):
        return one.analyze(self.tx_dir, self.hal_dir)

    def test_baseline_and_real_xyz_reconstruct(self):
        for opts, checks, busy in (({"baseline": True}, 1, 0), ({"xyz": True, "busy": True}, 51, 1)):
            self.fixture(**opts)
            report = self.report()
            self.assertTrue(report["archive_integrity_ok"], report["issues"])
            self.assertEqual(report["lbt_result"]["status"], "reconciled")
            self.assertEqual(report["lbt_result"]["checks"], checks)
            self.assertEqual(report["lbt_result"]["busy"], busy)
            if opts.get("xyz"):
                self.assertEqual(report["guarded_min_off_us"], 313236)
                self.assertTrue(report["tx_done_gap_consistent"])
                self.assertTrue(report["xyz_reconstruction_verified"])

    def test_missing_cca_not_reported_as_zero_busy(self):
        self.fixture(baseline=True)
        self.tx = [e for e in self.tx if e["event"] != "cca"]
        self.commit()
        report = self.report()
        self.assertFalse(report["archive_integrity_ok"])
        self.assertEqual(report["lbt_result"]["status"], "unavailable")
        self.assertIsNone(report["lbt_result"]["busy"])

    def test_summary_revalidates_cca_and_marks_unreached_as_unavailable(self):
        self.check_summary(PIN)

    def test_summary_preserves_legacy_reanalysis_without_active_pin(self):
        with patch.object(one.lbt_image, "LBT_SHA256", ""):
            self.check_summary(one.LBT_LEGACY_SHA256)

    def test_revision_and_archive_pin_cannot_be_mixed(self):
        self.fixture(baseline=True, pin=one.LBT_LEGACY_SHA256)
        self.assertTrue(self.report()["archive_integrity_ok"])
        self.tx[0]["implementation"] = one.LBT_IMPLEMENTATION
        self.tx[1]["implementation"] = one.LBT_IMPLEMENTATION
        self.commit()
        self.assertFalse(self.report()["archive_integrity_ok"])

    def check_summary(self, pin):
        self.fixture(baseline=True, pin=pin)
        self.rx[0]["bitrate_bps"] = 50000
        self.meta.update(antenna="bench pair", separation_cm=10.0)
        self.tx[0].update(boot_hold_us=700_000, next_tx_us=700_000)
        self.commit()
        report = self.report()
        run = self.meta["run_id"]
        rows = [dict(phase=phase, rate=50000, count=count, payload=192, mode=mode,
                     sleep="awake", factor=factor, ack=False, listen_s=30, disposition="planned",
                     lbt10_benchmark=True, tx_occupied_bandwidth_estimate_hz=100000,
                     outside_nominal_rx_bandwidth=False) for phase, count, mode, factor in one.LBT_ROWS]
        meta = {key: self.meta[key] for key in ("profile", "band_hz", "antenna", "separation_cm",
                                               "firmware_sha256", "approved_rates")}
        meta.update(node=self.meta["tx_node"], lbt10_benchmark=True,
                    expected_implementation=one.lbt_archive_implementation(pin))
        attempt = dict(run_id=run, phase="baseline", rate=50000, factor=110, count=1, mode="syn",
                       state="closed_all_matched", reason=None, lbt_result=report["lbt_result"],
                       verified_useful_bps=report["observed_goodput_sender_wall_bps"],
                       stats=dict(unique_tx_done=1, unique_payload_matches=1, unobserved=0,
                                  observed_fraction=1.0, rf_loss_measured=False))
        flags = ["capture", "--gateway-rx", "--role", "TX", "--direction", "A-to-B", "--node-b",
                 "pi4-e106", "--ack", "0", "--run-id", str(run), "--rate", "50000", "--payload", "192",
                 "--mode", "syn", "--sleep", "awake", "--factor", "110", "--count", "1",
                 "--profile", meta["profile"], "--node-a", meta["node"], "--band-hz", str(one.HZ),
                 "--firmware-sha256", pin, "--antenna", meta["antenna"], "--separation-cm", "10.0",
                 "--rx-ready", "--allow-tx", "--lbt10-benchmark", "--approve-rate", "50000"]
        capture = self.root / "capture"
        row = capture / str(run)
        (row / "tx").mkdir(parents=True)
        shutil.copytree(self.tx_dir, row / "tx" / str(run))
        hal = row / "pi"
        shutil.copytree(self.hal_dir, hal)
        (hal / "hal.log").touch()
        (row / "pi-ready.jsonl").write_bytes((hal / "rx.jsonl").read_bytes().splitlines(keepends=True)[0])
        evidence = dict(attempt, row=rows[0], bench_argv=flags, tx_arm_attempted=True,
                        pi_exit=0, pi_closed_metadata=True, pi_ready=self.rx[0],
                        esp_initial_info=self.tx[0], esp_prearm_info=dict(self.tx[0], t_us=760_000))
        (row / "analysis.json").write_text(json.dumps(report), encoding="utf-8")
        (row / "capture.json").write_text(json.dumps(evidence), encoding="utf-8")
        (capture / "series.json").write_text(json.dumps(dict(executed=True, state="partial", cases=rows,
                                                            metadata=meta, attempts=[attempt])),
                                            encoding="utf-8")
        results = summary.summarize(capture, self.root / "out")
        self.assertEqual([r["state"] for r in results], ["closed_all_matched", "not_reached", "not_reached"])
        self.assertEqual([r["lbt_result"]["busy"] for r in results], [0, None, None])
        with (row / "tx" / str(run) / one.CCA_FILE).open("ab") as stream:
            stream.write(b"\n")
        results = summary.summarize(capture, self.root / "tampered")
        self.assertEqual(results[0]["state"], "partial")
        self.assertIsNone(results[0]["lbt_result"]["busy"])

    def test_bad_clear_set_tx_or_live_journal_rejected(self):
        for target, key, value in (("ready", "implementation", "wrong"),
                                   ("cca", "listen_us", 4999), ("cca", "peak_dbm_x2", -180),
                                   ("cca", "samples", 1), ("tx", "cca_check", 2),
                                   ("tx", "set_tx_us", 1_019_999), ("journal", None, None)):
            with self.subTest(target=target, key=key):
                self.fixture(baseline=True)
                if target == "journal":
                    with (self.tx_dir / one.CCA_FILE).open("ab") as stream:
                        stream.write(b"\n")
                else:
                    next(e for e in self.tx if e["event"] == target)[key] = value
                    self.commit()
                report = self.report()
                self.assertFalse(report["archive_integrity_ok"])
                self.assertEqual(report["lbt_result"]["status"], "invalid")
                self.assertIsNone(report["lbt_result"]["busy"])

    def test_done_gap_alone_cannot_hide_early_set_tx(self):
        self.fixture()
        clear = next(e for e in self.tx if e["event"] == "cca" and e["seq"] == 1)
        second = next(e for e in self.tx if e["event"] == "tx" and e["seq"] == 1)
        first = next(e for e in self.tx if e["event"] == "tx" and e["seq"] == 0)
        clear["t_us"] = second["set_tx_us"] = first["t_us"] + 313235
        self.commit()
        report = self.report()
        self.assertEqual(report["lbt_result"]["status"], "invalid")
        self.assertTrue(any("SetTx before" in issue["detail"] for issue in report["issues"]))

    def test_set_tx_requires_clear_no_more_than_200_us_old(self):
        self.fixture()
        clear = next(e for e in self.tx if e["event"] == "cca")
        clear["t_us"] -= 200
        self.commit()
        self.assertTrue(self.report()["archive_integrity_ok"])
        clear["t_us"] -= 1
        self.commit()
        report = self.report()
        self.assertEqual(report["lbt_result"]["status"], "invalid")
        self.assertTrue(any("fresh clear" in issue["detail"] for issue in report["issues"]))

    def test_busy_error_and_transmit_failure_are_distinct(self):
        for reason, decisions in (("lbt_busy_exhausted", ("busy",) * 4),
                                  ("lbt_cca_error", ("busy", "error")),
                                  ("data_tx_failed", ("clear",))):
            with self.subTest(reason=reason):
                self.fixture(baseline=True)
                self.tx = [e for e in self.tx if e["event"] not in ("cca", "tx")]
                end = self.tx[-1]
                self.tx[-1:-1] = [self.record(0, i, 1_000_000 + i * 10_000, decision)
                                 for i, decision in enumerate(decisions, 1)]
                end.update(reason=reason, tx_done=0, tx_failed=int(reason == "data_tx_failed"))
                self.meta.update(status="partial", reasons=[f"TX/{self.meta['tx_node']}: sender ended: {reason}"])
                self.rx[1:-1] = []
                self.rx[-1]["matched"] = 0
                self.commit()
                report = self.report()
                self.assertTrue(report["tx_integrity_ok"], report["issues"])
                result = report["lbt_result"]
                self.assertEqual(result["status"], "reconciled")
                self.assertEqual(result["outcome"], reason)
                self.assertEqual(result["busy"], decisions.count("busy"))
                self.assertEqual(result["tx_with_clear"], 0)
                self.assertEqual(report["observation"], "sender_terminated_before_intended_count")
                self.assertTrue(report["time_window_truncation_possible"])
                self.tx.insert(-1, dict(event="tx", run_id=self.meta["run_id"], seq=0))
                self.commit()
                self.assertFalse(self.report()["tx_integrity_ok"])
