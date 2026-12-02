import csv
import hashlib
import importlib.util
import io
import json
import struct
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path


MODULE = Path(__file__).resolve().parents[1] / "tools" / "analyze.py"
SPEC = importlib.util.spec_from_file_location("fsk_analyze", MODULE)
analyzer = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(analyzer)


def fixture(directory, *, run_id=51, count=4, missing=(), retry=False, **override):
    """Create temporary protocol evidence, not measurements."""
    manifest = {
        "run_id": run_id, "tx_node": "A", "rx_node": "B", "rate": 50_000,
        "payload": 48, "count": count, "mode": "syn", "sleep": "awake", "ack": int(retry),
        "factor": 110, "firmware_sha256": "f" * 64, "topology": "sx1262-pair",
        "status": "complete", **override,
    }
    xyz = (
        b"".join(struct.pack("<hhh", -32768 + i, 32000 - i, i - 800) for i in range(1600))
        if manifest["mode"] == "xyz" else None
    )

    def event(kind, **fields):
        return {"event": kind, "run_id": run_id, **fields}

    tx = [{"event": "info", "node": manifest["tx_node"]},
          event("ready", node=manifest["tx_node"], t_us=1_000), event("start", t_us=5_000)]
    rx = [{"event": "info", "node": manifest["rx_node"]},
          event("ready", node=manifest["rx_node"], t_us=901_000)]
    tx_count = rx_count = 0
    for seq in range(count):
        n = manifest["payload"]
        data = (
            xyz[seq * n:(seq + 1) * n] if xyz
            else bytes((run_id + 31 * seq + 17 * offset) % 256 for offset in range(n))
        )
        t_us = 105_000 + seq * 100_000
        if xyz:
            tx.append(event("source", seq=seq, n=n, hex=data.hex(), t_us=t_us - 2500))
        for attempt in range(1, (2 if retry and seq == 0 else 1) + 1):
            wire = {"seq": seq, "attempt": attempt, "n": n, "hex": data.hex(), "air_us": 35_000}
            tx.append(event("tx", t_us=t_us + 40_000 * (attempt - 1), **wire))
            tx_count += 1
            if seq not in missing:
                # Receiver's USB capture has an unrelated microsecond epoch.
                rx.append(event("rx", t_us=t_us + 900_000 + 40_000 * (attempt - 1),
                                rssi=-50 - attempt, **wire))
                rx_count += 1
        if manifest["ack"] and seq not in missing:
            tx.append(event("ack", seq=seq, t_us=t_us + (45_000 if retry and seq == 0 else 5000)))
    tx.append(event("end", t_us=20_000 + count * 100_000, tx_done=tx_count, rx_ok=0, log_drops=0))
    rx.append(event("end", t_us=920_000 + count * 100_000, tx_done=0, rx_ok=rx_count, log_drops=0))
    write_fixture(directory, manifest, tx, rx)
    return manifest, tx, rx, xyz


def write_fixture(directory, manifest, tx, rx):
    directory.mkdir(exist_ok=True)
    (directory / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    for side, records in (("tx", tx), ("rx", rx)):
        (directory / f"{side}.jsonl").write_text(
            "".join(json.dumps(record) + "\n" for record in records), encoding="utf-8"
        )


class AnalysisTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def test_known_loss_counters_wilson_crc_and_source_unchanged(self):
        _, _, rx, _ = fixture(self.root, missing=(1,))
        rx.insert(-1, {"event": "crc", "run_id": 51})
        rx[-1].update(rx_crc=1, rx_errors=0)
        with (self.root / "rx.jsonl").open("w", encoding="utf-8") as file:
            file.writelines(json.dumps(event) + "\n" for event in rx)
        raw = {name: (self.root / name).read_bytes() for name in ("manifest.json", "tx.jsonl", "rx.jsonl")}
        report = analyzer.analyze(self.root)
        self.assertTrue(report["integrity_ok"], report["issues"])
        self.assertEqual(report["loss_classification"], "rf_loss")
        self.assertEqual((report["tx_unique"], report["rx_unique_matched"], report["rf_lost"]), (4, 3, 1))
        self.assertEqual(report["pdr_percent"], 75)
        self.assertAlmostEqual(report["pdr_wilson_95_percent"][0], 30.064, places=2)
        self.assertAlmostEqual(report["pdr_wilson_95_percent"][1], 95.441, places=2)
        self.assertEqual(report["rx_crc_events"], 1)
        self.assertEqual(report["rssi_dbm"], {"min": -51, "mean": -51, "max": -51})
        self.assertEqual(report["phy_bps"], 50_000)
        self.assertEqual(report["sender_wall_us"], 415_000)
        self.assertIsNone(report["confirmed_window_us"])
        self.assertEqual(report["data_tx_airtime_us"], 140_000)
        self.assertEqual(report["total_airtime_us"], 140_000)
        self.assertAlmostEqual(report["delivered_payload_data_airtime_bps"], 1152e6 / 140_000)
        self.assertAlmostEqual(report["delivered_payload_wall_bps"], 1152e6 / 415_000)
        self.assertEqual(report["rx_first_packet_delay_us"], 104_000)
        self.assertIsNone(report["rx_sleep_us"])
        self.assertIsNone(report["rx_sleep_fraction"])
        self.assertEqual(raw, {name: (self.root / name).read_bytes() for name in raw})
        with (self.root / "summary.csv").open(newline="", encoding="utf-8") as file:
            self.assertEqual(next(csv.DictReader(file))["rf_lost"], "1")

    def test_retry_duplicate_delivery_and_matching_sender_ack_only(self):
        manifest, tx, rx, _ = fixture(self.root, count=2, retry=True)
        tx[1].update(air_us=35_000, ack_air_us=4_000)
        rx[1].update(air_us=35_000, ack_air_us=4_000)
        rx[-1]["acks_sent"] = 3  # Includes an initial ACK the sender missed.
        rx[-1]["sleep_us"] = 100_000
        tx.insert(-1, {"event": "ack", "run_id": 51, "seq": 999, "t_us": 218_000})
        write_fixture(self.root, manifest, tx, rx)
        report = analyzer.analyze(self.root)
        self.assertTrue(report["integrity_ok"], report["issues"])
        self.assertEqual(report["rx_duplicates"], 1)
        self.assertEqual(report["tx_retries"], 1)
        self.assertEqual(report["data_tx_airtime_us"], 105_000)
        self.assertEqual(report["ack_tx_airtime_us"], 12_000)
        self.assertEqual(report["total_airtime_us"], 117_000)
        self.assertAlmostEqual(report["delivered_payload_total_airtime_bps"], 768e6 / 117_000)
        self.assertEqual(report["ack_unique_matched"], 2)
        self.assertEqual(report["ack_events_ignored"], 1)
        self.assertEqual(report["confirmed_window_us"], 205_000)
        self.assertEqual(report["sender_wall_us"], 215_000)
        self.assertEqual(report["sender_wall_basis"], "start_to_end")
        self.assertAlmostEqual(report["rx_sleep_fraction"], 100_000 / 219_000)
        self.assertEqual(report["pdr_percent"], 100)

        tx[-2].update(seq=1, attempt=1)  # A repeated valid ACK does not extend confirmation.
        write_fixture(self.root, manifest, tx, rx)
        report = analyzer.analyze(self.root)
        self.assertTrue(report["integrity_ok"], report["issues"])
        self.assertEqual(report["confirmed_window_us"], 205_000)

        tx = [event for event in tx if not (event["event"] == "ack" and event["seq"] == 0)]
        write_fixture(self.root, manifest, tx, rx)
        report = analyzer.analyze(self.root)
        self.assertTrue(report["integrity_ok"], report["issues"])
        self.assertIsNone(report["confirmed_window_us"])
        self.assertAlmostEqual(report["delivered_payload_wall_bps"], 768e6 / 215_000)

    def test_payload_mismatch_or_orphan_is_not_rf_loss(self):
        manifest, tx, rx, _ = fixture(self.root, missing=(3,))
        rx[2]["hex"] = "00" * manifest["payload"]
        rx[3]["attempt"] = 2
        write_fixture(self.root, manifest, tx, rx)
        report = analyzer.analyze(self.root)
        self.assertEqual(report["rx_payload_mismatches"], 1)
        self.assertEqual(report["rx_orphans"], 1)
        self.assertEqual(report["loss_classification"], "untrusted_capture")
        self.assertEqual(report["rx_unique_observed"], 3)
        self.assertEqual(report["rx_unique_matched"], 1)
        self.assertIsNone(report["rf_lost"])
        self.assertIsNone(report["pdr_wilson_95_percent"])

    def test_sealed_hashes_detect_content_neutral_tampering_and_missing_seal(self):
        manifest, tx, rx, _ = fixture(self.root, missing=(0,))
        manifest["capture_role"] = None
        manifest["raw_sha256"] = {
            name: hashlib.sha256((self.root / name).read_bytes()).hexdigest()
            for name in ("tx.jsonl", "rx.jsonl")
        }
        write_fixture(self.root, manifest, tx, rx)
        report = analyzer.analyze(self.root)
        self.assertTrue(report["raw_hashes_verified"])
        self.assertEqual(report["rf_lost"], 1)

        with (self.root / "rx.jsonl").open("ab") as stream:
            stream.write(b"\n")
        report = analyzer.analyze(self.root)
        self.assertFalse(report["raw_hashes_verified"])
        self.assertIsNone(report["rf_lost"])
        self.assertTrue(any("SHA-256 differs" in issue["detail"] for issue in report["issues"]))

        manifest["raw_sha256"]["rx.jsonl"] = "not-a-hash"
        write_fixture(self.root, manifest, tx, rx)
        self.assertFalse(analyzer.analyze(self.root)["integrity_ok"])
        del manifest["raw_sha256"]
        write_fixture(self.root, manifest, tx, rx)
        self.assertFalse(analyzer.analyze(self.root)["raw_hashes_verified"])

    def test_untrusted_partial_truncated_missing_and_duplicate_evidence(self):
        for kind in ("partial", "truncated", "no-counters", "missing-file", "end-count",
                     "log-drops", "duplicate-frame", "foreign-run", "duplicate-ready", "wrong-side",
                     "fifo-overrun", "missing-crc", "rx-service-error", "unknown-event"):
            with self.subTest(kind=kind):
                directory = self.root / kind
                manifest, tx, rx, _ = fixture(directory, missing=(0,))
                if kind == "partial":
                    manifest["status"] = "partial"
                elif kind == "no-counters":
                    rx[-1].pop("rx_ok")
                elif kind == "end-count":
                    rx[-1]["rx_ok"] += 1
                elif kind == "log-drops":
                    rx[-1]["log_drops"] = 1
                elif kind == "duplicate-frame":
                    rx.insert(-1, rx[-2].copy())
                    rx[-1]["rx_ok"] += 1
                elif kind == "foreign-run":
                    rx[2]["run_id"] += 1
                elif kind == "duplicate-ready":
                    tx.insert(2, tx[1].copy())
                elif kind == "wrong-side":
                    rx[:] = tx
                elif kind == "fifo-overrun":
                    rx[-1]["fifo_overruns"] = 1
                elif kind == "missing-crc":
                    rx[-1]["rx_crc"] = 1
                elif kind == "rx-service-error":
                    rx[-1]["rx_errors"] = 1
                elif kind == "unknown-event":
                    rx.insert(-1, {"event": "unclassified_loss", "run_id": 51})
                write_fixture(directory, manifest, tx, rx)
                if kind == "truncated":
                    path = directory / "rx.jsonl"
                    path.write_bytes(path.read_bytes()[:-5])
                elif kind == "missing-file":
                    (directory / "rx.jsonl").unlink()
                report = analyzer.analyze(directory)
                self.assertFalse(report["integrity_ok"])
                self.assertTrue(report["issues"])
                self.assertIsNone(report["rf_lost"])
                self.assertIsNone(report["pdr_percent"])
                self.assertIsNone(report["delivered_payload_wall_bps"])

    def test_xyz_hash_and_per_sample_missing_and_mismatch(self):
        manifest, tx, rx, xyz = fixture(self.root, mode="xyz", payload=192, count=50)
        digest = hashlib.sha256(xyz).hexdigest()
        report = analyzer.analyze(self.root)
        self.assertTrue(report["integrity_ok"], report["issues"])
        self.assertEqual(report["source_sha256"], digest)
        self.assertEqual(report["tx_sha256"], digest)
        self.assertEqual(report["rx_sha256"], digest)
        self.assertTrue(report["xyz_source_equals_rx"])

        rx.pop(2)  # Lose the first entire block; counters prove this is not archive loss.
        rx[-1]["rx_ok"] -= 1
        write_fixture(self.root, manifest, tx, rx)
        report = analyzer.analyze(self.root)
        self.assertEqual(report["rf_lost"], 1, report["issues"])
        self.assertEqual(report["source_sha256"], digest)
        self.assertIsNone(report["rx_sha256"])
        with (self.root / "samples.csv").open(newline="", encoding="utf-8") as file:
            samples = list(csv.DictReader(file))
        self.assertEqual(len(samples), 1600)
        self.assertEqual(
            (samples[0]["source_x"], samples[0]["rx_x"], samples[0]["rx_state"]),
            ("-32768", "", "missing"),
        )
        self.assertEqual(
            (samples[32]["index"], samples[32]["rx_x"], samples[32]["rx_state"]),
            ("32", "-32736", "match"),
        )

        manifest, tx, rx, xyz = fixture(self.root, mode="xyz", payload=192, count=50)
        # TX and RX agree with one another but differ from the separately recorded source.
        altered = "0000" + tx[4]["hex"][4:]
        tx[4]["hex"] = rx[2]["hex"] = altered
        write_fixture(self.root, manifest, tx, rx)
        report = analyzer.analyze(self.root)
        self.assertFalse(report["integrity_ok"])
        self.assertEqual(report["source_sha256"], digest)
        self.assertEqual(report["tx_sha256"], report["rx_sha256"])
        self.assertFalse(report["xyz_source_equals_tx"])
        self.assertFalse(report["xyz_source_equals_rx"])
        with (self.root / "samples.csv").open(newline="", encoding="utf-8") as file:
            row = next(csv.DictReader(file))
        self.assertEqual((row["source_x"], row["rx_x"], row["rx_state"]), ("-32768", "0", "mismatch"))

    def test_comparison_threshold_independence_direction_and_sleep(self):
        runs = []
        configurations = [
            {"rate": 100_000, "missing": (0, 1, 2)},
            {"rate": 100_000},
            {"rate": 100_000},
            {"rate": 200_000},
            {"rate": 200_000},
            {"rate": 200_000, "missing": (0, 1, 2, 3)},
            {"rate": 100_000, "sleep": "light"},
            {"rate": 150_000, "tx_node": "B", "rx_node": "A"},
            {"rate": 150_000, "tx_node": "B", "rx_node": "A"},
            {"rate": 150_000, "tx_node": "B", "rx_node": "A"},
            {"rate": 250_000, "antenna": "A", "separation_cm": 10, "profile": "fsk"},
            {"rate": 250_000, "antenna": "B", "separation_cm": 10, "profile": "fsk"},
            {"rate": 250_000, "antenna": "A", "separation_cm": 20, "profile": "other"},
            {"rate": 100_000, "sleep": "light", "antenna": "B"},
        ]
        for run_id, config in enumerate(configurations, 1):
            directory = self.root / str(run_id)
            fixture(directory, run_id=run_id, count=300, **config)
            runs.append(analyzer.analyze(directory))
        comparison = analyzer.compare(runs)
        self.assertEqual(
            {(row["tx_node"], row["rx_node"]): row["max_confirmed_rate_bps"]
             for row in comparison["max_confirmed_rate_by_direction"]},
            {("A", "B"): 100_000, ("B", "A"): 150_000},
        )
        self.assertEqual(len(comparison["sleep_penalties"]), 1)
        deltas = comparison["sleep_penalties"][0]["light_minus_awake"]
        self.assertAlmostEqual(deltas["pdr_percent"], 1 / 3)
        self.assertIsNone(deltas["tx_sleep_us"])

        comparison = analyzer.compare(runs + [runs[0]])
        self.assertEqual(comparison["duplicate_run_ids_excluded"], [1])
        self.assertEqual([row["tx_node"] for row in comparison["max_confirmed_rate_by_direction"]], ["B"])

        output = io.StringIO()
        with redirect_stdout(output):
            analyzer.main([str(self.root / "1"), str(self.root / "2"), "--compare"])
        self.assertEqual(len(json.loads(output.getvalue())["runs"]), 2)

    def test_xyz_hash_match_fraction_counts_valid_rf_loss_but_not_partial(self):
        runs = []
        for run_id, options in enumerate(({}, {"missing": (0,)}, {"status": "partial"}), 1):
            directory = self.root / str(run_id)
            fixture(directory, run_id=run_id, count=50, payload=192, mode="xyz",
                    antenna="fixture", separation_cm=10, profile="fsk", **options)
            runs.append(analyzer.analyze(directory))
        window, = analyzer.compare(runs)["xyz_window_hash_matches"]
        self.assertEqual(window["complete_valid_run_ids"], [1, 2])
        self.assertEqual(window["hash_matched_run_ids"], [1])
        self.assertEqual(window["partial_run_ids"], [3])
        self.assertEqual(window["hash_match_fraction"], 0.5)
        self.assertEqual((window["antenna"], window["separation_cm"], window["profile"]),
                         ("fixture", 10, "fsk"))


if __name__ == "__main__":
    unittest.main()
