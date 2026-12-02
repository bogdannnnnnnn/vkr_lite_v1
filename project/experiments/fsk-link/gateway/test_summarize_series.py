"""Synthetic, offline-only tests of series archive reconciliation."""

import csv
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import summarize_series as series
import test_oneway as packet_fixtures


class SeriesTests(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.capture = Path(work.name) / "capture"
        self.capture.mkdir()
        self.out = self.capture.parent / "summary"

    @staticmethod
    def save(path, data):
        path.write_text(json.dumps(data), encoding="utf-8")

    def fixture(self, *, xyz=False, rate=50000, omit=(), duty10=False):
        # Reuse the production-schema packet fixture; run the real offline analyzer.
        packets = packet_fixtures.OneWayTests()
        packets.setUp()
        self.addCleanup(packets.doCleanups)
        if duty10:
            packets.duty10_fixture(xyz=xyz, rate=rate, omit=omit)
            packets.hal["duration_s"] = 400
        else:
            packets.fixture(xyz=xyz, rate=rate, omit=omit, duration=400, spacing_us=4_000_000)
        tx = packets.meta
        tx.update(antenna="bench pair", separation_cm=10.0, approved_rates=sorted({rate, 50000}))
        packets.rx[0]["bitrate_bps"] = rate
        packets.commit()
        run_id = tx["run_id"]
        row_dir = self.capture / str(run_id)
        (row_dir / "tx").mkdir(parents=True)
        tx_path = row_dir / "tx" / str(run_id)
        hal_path = row_dir / "pi"
        tx_path.mkdir()
        hal_path.mkdir()
        for source, dest in ((packets.tx_dir, tx_path), (packets.hal_dir, hal_path)):
            for path in source.iterdir():
                (dest / path.name).write_bytes(path.read_bytes())
        (hal_path / "hal.log").write_bytes(b"synthetic HAL log\n")
        (row_dir / "pi-ready.jsonl").write_bytes((hal_path / "rx.jsonl").read_bytes().splitlines(keepends=True)[0])
        report = series.one.analyze(tx_path, hal_path)
        self.assertTrue(report["archive_integrity_ok"], report["issues"])
        self.save(row_dir / "analysis.json", report)
        case = {key: tx[key] for key in series.CASE_KEYS}
        case.update(phase="xyz" if xyz else "screen", disposition="planned", skip_reason=None,
                    listen_s=400, tx_budget_s=375, maintenance_s=450,
                    tx_occupied_bandwidth_estimate_hz=report["tx_occupied_bandwidth_estimate_hz"],
                    outside_nominal_rx_bandwidth=report["outside_nominal_rx_bandwidth"])
        meta = {key: tx[key] for key in ("profile", "band_hz", "antenna", "separation_cm",
                                        "firmware_sha256", "approved_rates")}
        meta["node"] = tx["tx_node"]
        flags = ["capture", "--gateway-rx", "--role", "TX", "--direction", "A-to-B", "--node-b", "pi4-e106",
                 "--ack", "0", "--run-id", str(run_id), "--rate", str(rate), "--payload", str(case["payload"]),
                 "--mode", case["mode"], "--sleep", case["sleep"], "--factor", str(case["factor"]),
                 "--profile", meta["profile"], "--node-a", meta["node"], "--band-hz", str(meta["band_hz"]),
                 "--firmware-sha256", meta["firmware_sha256"], "--antenna", meta["antenna"],
                 "--separation-cm", str(meta["separation_cm"]), "--port", "/dev/not-live",
                 "--rx-ready", "--allow-tx"]
        flags.extend(["--window-9600"] if xyz else ["--count", str(case["count"])])
        for approved in meta["approved_rates"]:
            flags.extend(["--approve-rate", str(approved)])
        total, matched = case["count"], case["count"] - len(omit)
        state = "closed_all_matched" if matched == total else "closed_some_matches" if matched else "closed_no_matches"
        stats = dict(unique_tx_done=total, unique_payload_matches=matched, unobserved=len(omit),
                     observed_fraction=matched / total, rf_loss_measured=False)
        attempt = dict(run_id=run_id, state=state, stats=stats,
                       reason=None if matched == total else "synthetic missing delivery")
        if duty10:
            case["duty10_benchmark"] = True
            meta.update(duty10_benchmark=True, expected_implementation="fsk-link-duty10-1")
            flags.append("--duty10-benchmark")
            attempt.update({key: case[key] for key in ("phase", "rate", "factor", "count", "mode")})
            attempt["verified_useful_bps"] = report["observed_goodput_sender_wall_bps"]
        evidence = dict(**attempt, row=case, bench_argv=flags, tx_arm_attempted=True,
                        pi_exit=0, pi_closed_metadata=True, pi_ready=packets.rx[0],
                        tx_manifest="/unavailable/original/absolute/manifest.json",
                        pi_dataset="/unavailable/original/absolute/pi")
        self.series = dict(executed=True, state="complete", metadata=meta, cases=[case], attempts=[attempt])
        self.evidence, self.row_dir, self.tx_path, self.hal_path = evidence, row_dir, tx_path, hal_path
        self.write_documents()
        return report

    def write_documents(self):
        self.save(self.capture / "series.json", self.series)
        self.save(self.row_dir / "capture.json", self.evidence)

    def rows(self):
        self.assertEqual(series.main([str(self.capture), "--out", str(self.out)]), 0)
        with (self.out / "summary.csv").open(newline="", encoding="utf-8") as stream:
            return list(csv.DictReader(stream))

    def test_xyz_outputs_timing_hashes_and_no_input_writes(self):
        report = self.fixture(xyz=True)
        before = {p: p.read_bytes() for p in self.capture.rglob("*") if p.is_file()}
        row, = self.rows()
        self.assertEqual(row["state"], "closed_all_matched")
        self.assertEqual(row["phase"], "xyz")
        self.assertEqual(row["count_expected"], "50")
        self.assertEqual(row["matched_payload_bytes"], "9600")
        self.assertEqual(row["sender_wall_us"], str(report["sender_wall_us"]))
        self.assertEqual(row["sender_ready_to_end_us"], str(report["sender_ready_to_end_us"]))
        self.assertEqual(row["tx_done_span_us"], str(report["tx_done_span_us"]))
        self.assertEqual(row["sender_acquire_us"], "15000")
        self.assertEqual(row["sender_sleep_us"], "2500")
        self.assertEqual(row["hal_crc_rejected"], "2")
        self.assertEqual(row["current_ma"], "")
        self.assertEqual(row["energy_j"], "")
        self.assertEqual(row["observation_includes_all_deliveries"], "True")
        self.assertEqual(row["physical_crc_payload_match_observed"], "True")
        self.assertEqual(row["xyz_source_sha256"], row["xyz_rx_sha256"])
        self.assertEqual(row["xyz_reconstruction_verified"], "True")
        self.assertLess(float(row["wilson_95_low"]), 1)
        self.assertEqual(float(row["wilson_95_high"]), 1)
        self.assertIn("independent", row["wilson_caveat"])
        path = self.out / row["analysis_dir"]
        for name in ("summary.json", "summary.csv", "packets.csv", "samples.csv"):
            self.assertTrue((path / name).is_file())
        self.assertNotIn(str(self.capture), (self.out / "summary.csv").read_text())
        self.assertEqual({p: p.read_bytes() for p in self.capture.rglob("*") if p.is_file()}, before)
        with self.assertRaises(FileExistsError):
            series.summarize(self.capture, self.out)
        with self.assertRaisesRegex(series.EvidenceError, "outside"):
            series.summarize(self.capture, self.capture / "derived")

    def test_closed_some_matches_with_rx_if_caveat(self):
        self.fixture(rate=250000, omit=(1,))
        row, = self.rows()
        self.assertEqual(row["rate_bps"], "250000")
        self.assertEqual(row["state"], "closed_some_matches")
        self.assertEqual(row["tx_done_validated"], "3")
        self.assertEqual(row["unique_payload_matches"], "2")
        self.assertEqual(row["matched_payload_bytes"], "96")
        self.assertEqual(row["unobserved"], "1")
        self.assertEqual(row["rf_observation"], "physical_match_with_unobserved_deliveries")
        self.assertEqual(row["rf_loss_measured"], "False")
        self.assertEqual(row["observation_includes_all_deliveries"], "False")
        self.assertEqual(row["outside_nominal_rx_bandwidth"], "True")
        self.assertEqual(row["rx_if_bandwidth_hz"], "125000")
        self.assertGreater(float(row["wilson_95_high"]), 2 / 3)

    def test_duty10_partial_observation_not_reported_as_sustainable(self):
        report = self.fixture(rate=100000, omit=(1,), duty10=True)
        row, = self.rows()
        self.assertEqual(row["state"], "closed_some_matches")
        self.assertEqual(row["tx_done_gap_consistent"], "True")
        self.assertEqual(row["factor"], "9")
        result = json.loads((self.out / "duty10-result.json").read_text())
        self.assertIsNone(result["best_all_deliveries_observed"])
        self.assertEqual(result["best_partial_delivery_observed"]["verified_useful_bps"],
                         report["observed_goodput_sender_wall_bps"])
        self.assertEqual(result["best_observed"], result["best_partial_delivery_observed"])
        self.assertFalse(result["sustainable_throughput_verified"])

    def test_duty10_factor_mismatch_never_ranked(self):
        self.fixture(duty10=True)
        flags = self.evidence["bench_argv"]
        flags[flags.index("--factor") + 1] = "110"
        self.write_documents()
        row, = self.rows()
        self.assertEqual(row["state"], "partial")
        self.assertIn("--factor disagrees", row["reason"])
        result = json.loads((self.out / "duty10-result.json").read_text())
        self.assertIsNone(result["best_all_deliveries_observed"])
        self.assertIsNone(result["best_partial_delivery_observed"])

    def test_closed_no_matches_stays_inconclusive(self):
        self.fixture(omit=(0, 1, 2))
        row, = self.rows()
        self.assertEqual(row["state"], "closed_no_matches")
        self.assertEqual(row["matched_payload_bytes"], "0")
        self.assertEqual(row["physical_crc_payload_match_observed"], "False")
        self.assertEqual(row["rf_observation"], "no_validated_matches_inconclusive")
        self.assertEqual(row["rf_loss_measured"], "False")
        self.assertGreater(float(row["wilson_95_high"]), 0)

    def test_partial_and_unreached_cases_are_not_analyzed(self):
        self.fixture()
        case = self.series["cases"][0]
        self.series.update(state="partial", cases=[
            case, dict(case, rate=75000, disposition="not_approved"), dict(case, rate=100000)])
        self.series["attempts"][0].update(
            state="partial", reason=f"failure at {self.capture}: firmware error: {{'reason': 'data_tx_failed'}}")
        self.write_documents()
        with patch.object(series.one, "analyze") as analyze:
            rows = self.rows()
            analyze.assert_not_called()
        self.assertEqual([x["state"] for x in rows], ["partial", "not_approved", "not_reached"])
        self.assertEqual([x["rate_bps"] for x in rows], ["50000", "75000", "100000"])
        self.assertEqual(rows[0]["recorded_firmware_error"], "data_tx_failed")
        self.assertTrue(all(not row["matched_payload_bytes"] and not row["wilson_95_low"] for row in rows))
        self.assertNotIn(str(self.capture), (self.out / "summary.csv").read_text())

    def test_partial_series_retains_earlier_closed_row_and_skips_unreached_rate(self):
        self.fixture()
        case = self.series["cases"][0]
        self.series.update(state="partial", cases=[case, dict(case, rate=100000)])
        self.write_documents()
        closed, later = self.rows()
        self.assertEqual(closed["state"], "closed_all_matched")
        self.assertEqual(closed["unique_payload_matches"], "3")
        self.assertEqual(later["state"], "not_reached")
        self.assertEqual(later["rate_bps"], "100000")
        self.assertEqual(later["unique_payload_matches"], "")

    def test_closed_marker_requires_matching_run_case_command_and_pi(self):
        self.fixture()
        original = json.loads((self.row_dir / "capture.json").read_bytes())
        for key, wrong in (("run_id", 9), ("row", dict(original["row"], count=2)),
                           ("pi_exit", 1), ("pi_closed_metadata", False), ("tx_arm_attempted", False),
                           ("bench_argv", ["capture"])):
            with self.subTest(key=key):
                self.save(self.row_dir / "capture.json", dict(original, **{key: wrong}))
                self.out = self.out.parent / f"out-{key}"
                with patch.object(series.one, "analyze") as analyze:
                    row, = self.rows()
                    analyze.assert_not_called()
                self.assertEqual(row["state"], "partial")
                self.assertEqual(row["tx_done_validated"], "")

    def test_mismatching_reported_stats_become_partial(self):
        self.fixture()
        self.series["attempts"][0]["stats"]["observed_fraction"] = 0.75
        self.write_documents()
        row, = self.rows()
        self.assertEqual(row["state"], "partial")
        self.assertIn("stats disagree", row["reason"])
        self.assertEqual(row["wilson_95_low"], "")
        self.assertEqual(row["observation_includes_all_deliveries"], "")
        self.assertTrue((self.out / row["analysis_dir"] / "packets.csv").is_file())

    def test_corrupted_tx_seal_and_recorded_report_are_not_promoted(self):
        self.fixture()
        path = self.tx_path / "tx.jsonl"
        path.write_bytes(path.read_bytes() + b"\n")
        row, = self.rows()
        self.assertEqual(row["state"], "partial")
        self.assertIn("recorded analysis", row["reason"])
        self.assertEqual(row["unique_payload_matches"], "")

    def test_pi_mismatches_and_partial_copies_gate_analysis(self):
        self.fixture()
        (self.hal_path / "hal.log.partial").write_bytes(b"partial")
        with patch.object(series.one, "analyze") as analyze:
            row, = self.rows()
            analyze.assert_not_called()
        self.assertEqual(row["state"], "partial")
        self.assertIn("partial copy", row["reason"])

    def test_tx_profile_mismatch_gates_analysis(self):
        self.fixture()
        path = self.tx_path / "manifest.json"
        tx = json.loads(path.read_bytes())
        self.save(path, dict(tx, profile="wrong-profile"))
        with patch.object(series.one, "analyze") as analyze:
            row, = self.rows()
            analyze.assert_not_called()
        self.assertEqual(row["state"], "partial")
        self.assertIn("TX manifest.profile", row["reason"])


if __name__ == "__main__":
    unittest.main()
