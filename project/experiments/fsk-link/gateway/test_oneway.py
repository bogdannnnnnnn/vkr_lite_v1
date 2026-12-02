"""Hardware-free tests for the sealed TX / RX-only HAL archive boundary."""

import contextlib
import csv
import hashlib
import io
import json
from pathlib import Path
import struct
import tempfile
import unittest

from analyze_oneway import DUTY10_SHA256, analyze, main


# Firmware cross-check vectors: deviation, SX1262 BW, and unguarded airtime
# for payload sizes 0 (ACK), 48, 96, and 192.
TX_VECTORS = {
    25000: (6250, 58600, (7360, 22720, 38080, 68800)),
    50000: (25000, 117300, (3680, 11360, 19040, 34400)),
    75000: (18750, 156200, (2454, 7574, 12694, 22935)),
    100000: (25000, 187200, (1840, 5680, 9520, 17200)),
    125000: (31250, 234300, (1472, 4544, 7616, 13760)),
    150000: (37500, 312000, (1227, 3787, 6347, 11468)),
    175000: (43750, 312000, (1052, 3247, 5441, 9830)),
    200000: (50000, 373600, (920, 2840, 4760, 8600)),
    225000: (56250, 373600, (818, 2525, 4232, 7646)),
    250000: (62500, 467000, (736, 2272, 3808, 6880)),
}


class OneWayTests(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.root = Path(work.name)
        self.tx_dir, self.hal_dir = self.root / "sender", self.root / "gateway"
        self.tx_dir.mkdir()
        self.hal_dir.mkdir()

    def fixture(self, *, xyz=False, count=3, omit=(), duration=30, spacing_us=1_000_000,
                rate=50000, payload=None):
        run = 0x1234abcd
        n = payload if payload is not None else (192 if xyz else 48)
        count = 9600 // n if xyz else count
        node = "fsk-001122334455"
        tx_data = (struct.pack("<hhh", -1200, 0, 32600) * 1600 if xyz else b"".join(
            bytes((run + seq * 31 + i * 17) & 255 for i in range(n)) for seq in range(count)))
        dev, bw, air_vector = TX_VECTORS[rate]
        ack_air, air = air_vector[0], air_vector[(0, 48, 96, 192).index(n)]
        done = [1_000_000 + air + seq * spacing_us for seq in range(count)]
        ready = dict(event="ready", node=node, run_id=run, t_us=800_000, role="TX",
                     rate=rate, payload=n, count=count, mode="xyz" if xyz else "syn",
                     sleep="light", ack=0, factor=110, hz=868900000, power_dbm=-9,
                     bw_hz=bw, dev_hz=dev, air_us=air, ack_air_us=ack_air)
        end = dict(event="end", run_id=run, t_us=done[-1] + 30, state="stopped",
                   reason="complete", tx_done=count, rx_ok=0, log_drops=0, fifo_overruns=0,
                   sleep_us=2500, gpio_wakes=2, timer_wakes=1, max_service_us=116,
                   acquire_us=15000 if xyz else 0, rx_crc=0, tx_failed=0, acks_received=0)
        self.tx = [dict(event="info", node=node, version="fsk-link-1", state="stopped",
                        hz=868900000, power_dbm=-9, t_us=750_000), ready]
        self.rx = [{"type": "ready"}]
        if rate != 50000:
            self.rx[0]["bitrate_bps"] = rate
        blocks = [tx_data[i:i + n] for i in range(0, len(tx_data), n)]
        if xyz:
            self.tx.extend(dict(event="source", run_id=run, n=n, t_us=990_000, seq=seq,
                                hex=data.hex(), count=count, source_bytes=9600)
                           for seq, data in enumerate(blocks))
        self.tx.append(dict(event="start", run_id=run, t_us=1_000_000))
        for seq, data in enumerate(blocks):
            self.tx.append(dict(event="tx", run_id=run, seq=seq, attempt=1, n=n,
                                t_us=done[seq], air_us=air, hex=data.hex()))
            if seq not in omit:
                # The HAL batch and wrapping concentrator clocks are not ESP time.
                frame = bytes.fromhex("f5010101cdab3412") + struct.pack("<HBB", seq, n, 0) + data
                self.rx.append(dict(type="rx", kind="data", run_id=run, attempt=1, seq=seq,
                                    payload_bytes=n, crc_ok=True, crc_status=16, hal_crc=0,
                                    rf_chain=0, if_chain=9, freq_hz=868900000,
                                    count_us=(0xffffff00 + seq * spacing_us) & 0xffffffff,
                                    host_monotonic_ns=20_000_000_000 + seq * spacing_us * 1000,
                                    host_realtime_unix_ns=1_700_000_000_000_000_000 + seq * spacing_us * 1000,
                                    rssic_uncalibrated=-75.25, frame_hex=frame.hex()))
        self.tx.append(end)
        self.rx.append(dict(type="summary", matched=len(self.rx) - 1, wrong_radio=0,
                            crc_rejected=2, frame_rejected=1, hal_stopped=True, signal=0))
        self.meta = {key: ready[key] for key in ("run_id", "rate", "payload", "count", "mode", "sleep", "factor")}
        self.meta.update(topology="sx1262-to-e106-fsk", capture_role="TX", direction="A-to-B",
                         tx_node=node, rx_node="pi4-e106", ack=False, band_hz=868900000, status="complete",
                         reasons=[], tx_authorized=True, profile="E106", firmware_sha256="b" * 64,
                          approved_rates=[rate], devices={"TX": "/dev/sample"},
                         endpoints={"TX": dict(identified=True, start_seen=True, node=node,
                                               device="/dev/sample", ready=ready, end=end,
                                               event_counts=dict(source=count if xyz else 0, tx=count,
                                                                 ack=0, rx=0))})
        reset = dict(status=0, stdout="", stderr="", timed_out=False)
        self.hal = dict(topology="pi-sx1302-sx1250-fsk-rx-only", run_id=run, duration_s=duration,
                        spi="/dev/spidev0.0", rf_chain=0, if_chain=9, frequency_hz=868900000,
                         bitrate_bps=rate, bandwidth_hz=125000, sync_hex="c194c1", crc=True,
                        whitening=True, variable_length=True, tx_enabled=False, state="complete",
                        signal=0, errors=[], rx_worker_exit=0, reset_start=dict(reset), reset_stop=dict(reset),
                        binary_sha256="c" * 64, hal_version="Version: 2.1.0;",
                        started_unix_ns=1_699_999_999_000_000_000,
                        ended_unix_ns=1_699_999_999_000_000_000 + (duration + 3) * 1_000_000_000)
        self.commit()
        return tx_data

    def commit(self):
        tx_raw = "".join(json.dumps(event) + "\r\n" for event in self.tx).encode()
        (self.tx_dir / "tx.jsonl").write_bytes(tx_raw)
        self.meta["raw_sha256"] = {"tx.jsonl": hashlib.sha256(tx_raw).hexdigest()}
        (self.tx_dir / "manifest.json").write_text(json.dumps(self.meta), encoding="utf-8")
        (self.hal_dir / "run.json").write_text(json.dumps(self.hal), encoding="utf-8")
        (self.hal_dir / "rx.jsonl").write_text("".join(json.dumps(e) + "\n" for e in self.rx),
                                               encoding="utf-8")

    def duty10_fixture(self, *, xyz=False, rate=50000, omit=(), spacing_us=400_000, baseline=False):
        self.fixture(xyz=xyz, rate=rate, omit=omit, payload=192, spacing_us=spacing_us,
                     count=1 if baseline else 30)
        factor = 110 if baseline else 9
        self.meta.update(duty10_benchmark=True, firmware_sha256=DUTY10_SHA256, factor=factor, sleep="awake")
        self.tx[0]["implementation"] = "fsk-link-duty10-1"
        self.tx[1].update(factor=factor, sleep="awake")
        if not baseline:
            self.tx[1]["implementation"] = "fsk-link-duty10-1"
        self.tx[-1].update(sleep_us=0, gpio_wakes=0, timer_wakes=0)
        self.commit()

    def report(self, **kwargs):
        return analyze(self.tx_dir, self.hal_dir, **kwargs)

    def assert_invalid(self, detail):
        result = self.report()
        self.assertFalse(result["archive_integrity_ok"])
        self.assertTrue(any(detail in i["detail"] for i in result["issues"]), result["issues"])
        self.assertIsNone(result["observed_delivery_fraction"])
        self.assertIsNone(result["observed_goodput_sender_wall_bps"])
        self.assertIsNone(result["rf_lost"])
        return result

    def test_synthetic_complete_local_clocks_and_goodput(self):
        self.fixture()
        result = self.report()
        self.assertTrue(result["archive_integrity_ok"], result["issues"])
        self.assertTrue(result["tx_raw_hash_verified"])
        self.assertFalse(result["hal_rx_hash_sealed_by_producer"])
        self.assertFalse(result["time_window_truncation_possible"])
        self.assertEqual(result["rx_unique_payload_matched"], 3)
        self.assertEqual(result["tx_first_done_local_us"], 1_011_360)
        self.assertEqual(result["rx_first_observed_host_monotonic_ns"], 20_000_000_000)
        self.assertEqual(result["rx_observation_span_ns"], 2_000_000_000)
        self.assertEqual(result["sender_wall_us"], 2_011_390)
        self.assertEqual(result["tx_data_airtime_estimate_us"], 34_080)
        self.assertEqual(result["sender_sleep_us"], 2500)
        self.assertEqual(result["sender_gpio_wakes"], 2)
        self.assertEqual(result["sender_timer_wakes"], 1)
        self.assertAlmostEqual(result["observed_goodput_sender_wall_bps"], 3 * 48 * 8 / 2.011390)
        self.assertAlmostEqual(result["observed_goodput_tx_airtime_bps"], 3 * 48 * 8 / .034080)
        self.assertIsNone(result["rf_lost"])
        self.assertIsNone(result["one_way_latency_us"])
        self.assertIsNone(result["energy_j"])

    def test_pinned_duty10_guard_threshold_is_sender_local(self):
        self.duty10_fixture(spacing_us=347_636)
        result = self.report()
        self.assertTrue(result["archive_integrity_ok"], result["issues"])
        self.assertTrue(result["tx_done_gap_consistent"])
        self.assertEqual(result["guarded_min_off_us"], 313_236)
        self.assertEqual(result["min_tx_done_gap_us"], 347_636)
        self.assertIn("driver overhead", result["tx_done_gap_basis"])
        self.assertIn("not a direct RF", result["tx_done_gap_basis"])
        self.assertGreater(result["observed_goodput_sender_wall_bps"], 0)
        self.duty10_fixture(spacing_us=347_635)
        result = self.assert_invalid("TxDone gap")
        self.assertFalse(result["tx_done_gap_consistent"])
        self.assertEqual(result["min_tx_done_gap_us"], 347_635)

    def test_duty10_requires_pinned_identity_and_matching_fast_factor(self):
        self.assertEqual(DUTY10_SHA256, "b706498c3d0bdafd5b6712b2182fc5c89406bb167900f2df3ce057edded12f6e")
        for target, key, value, issue in (
            ("info", "implementation", "wrong", "info.implementation"),
            ("ready", "implementation", "wrong", "ready.implementation"),
            ("ready", "factor", 110, "ready.factor"),
            ("manifest", "firmware_sha256", "a" * 64, "pinned duty10"),
            ("manifest", "firmware_sha256",
             "b3d2630f7918428cb4ecd6d303eb206191d76e0483eaf60577931351284cb689", "pinned duty10"),
            ("manifest", "duty10_benchmark", False, "throttle factor"),
        ):
            with self.subTest(target=target, key=key, value=value):
                self.duty10_fixture()
                {"info": self.tx[0], "ready": self.tx[1], "manifest": self.meta}[target][key] = value
                self.commit()
                self.assert_invalid(issue)

    def test_duty10_baseline_needs_info_but_no_fast_ready_or_gap(self):
        self.duty10_fixture(baseline=True)
        result = self.report()
        self.assertTrue(result["archive_integrity_ok"], result["issues"])
        self.assertIsNone(result["tx_done_gap_consistent"])
        self.assertEqual(result["factor"], 110)

    def test_xyz_verified_hashes_and_non_overwriting_exports(self):
        data = self.fixture(xyz=True, duration=900, spacing_us=4_000_000)
        out = self.root / "derived"
        snapshot = {p: p.read_bytes() for d in (self.tx_dir, self.hal_dir) for p in d.iterdir()}
        result = self.report(output_dir=out, samples=True)
        self.assertTrue(result["archive_integrity_ok"], result["issues"])
        self.assertEqual(result["hal_nominal_listen_us"], 900_000_000)
        self.assertTrue(result["xyz_reconstruction_verified"])
        for side in ("source", "tx", "rx"):
            self.assertEqual(result[f"xyz_{side}_sha256"], hashlib.sha256(data).hexdigest())
        self.assertEqual(json.loads((out / "summary.json").read_bytes()), result)
        with (out / "samples.csv").open(newline="") as stream:
            rows = list(csv.DictReader(stream))
        self.assertEqual(len(rows), 1600)
        self.assertEqual(rows[1599]["rx_x"], "-1200")
        self.assertEqual(rows[1599]["rx_matches_source"], "True")
        with (out / "packets.csv").open(newline="") as stream:
            row = next(csv.DictReader(stream))
        self.assertEqual(row["rx_concentrator_count_us"], str(0xffffff00))
        self.assertNotEqual(row["rx_host_monotonic_ns"], row["tx_done_local_us"])
        with self.assertRaises(FileExistsError):
            self.report(output_dir=out)
        with self.assertRaises(ValueError):
            self.report(output_dir=self.tx_dir / "derived")
        self.assertEqual({p: p.read_bytes() for p in snapshot}, snapshot)

    def test_missing_is_unobserved_even_with_clean_local_archives(self):
        self.fixture(omit=(0, 2), duration=1)
        result = self.report()
        self.assertTrue(result["archive_integrity_ok"], result["issues"])
        self.assertTrue(result["nominal_window_shorter_than_tx_done_span"])
        self.assertTrue(result["time_window_truncation_possible"])
        self.assertEqual(result["observation"], "partial_delivery_observed")
        self.assertEqual(result["tx_sequences_without_valid_rx"], [0, 2])
        self.assertEqual(result["observed_delivery_fraction"], 1 / 3)
        self.assertEqual(result["hal_summary"]["crc_rejected"], 2)
        self.assertFalse(result["rf_loss_measured"])
        self.assertIsNone(result["rf_lost"])

    def test_empty_clean_hal_is_inconclusive_even_with_long_window(self):
        self.fixture(omit=(0, 1, 2))
        result = self.report()
        self.assertTrue(result["archive_integrity_ok"], result["issues"])
        self.assertEqual(result["observation"], "no_delivery_observed")
        self.assertFalse(result["nominal_window_shorter_than_tx_done_span"])
        self.assertEqual(result["window_evidence"], "coverage_unknown")
        self.assertIsNone(result["rx_first_observed_host_monotonic_ns"])
        self.assertIsNone(result["rf_lost"])

    def test_gateway_validated_profile_and_run_identity(self):
        for key, value in (("run_id", 9), ("tx_enabled", True), ("sync_hex", "abcdef"),
                           ("crc", False), ("whitening", 1), ("bitrate_bps", 25000),
                           ("duration_s", 901)):
            with self.subTest(key=key):
                self.fixture()
                self.hal[key] = value
                self.commit()
                self.assert_invalid(key)

    def test_gateway_grid_airtime_profiles_and_nominal_bandwidth(self):
        for rate, (dev, bw, airs) in TX_VECTORS.items():
            for payload, air in zip((48, 96, 192), airs[1:]):
                with self.subTest(rate=rate, payload=payload):
                    self.fixture(xyz=True, rate=rate, payload=payload, duration=900)
                    result = self.report()
                    self.assertTrue(result["archive_integrity_ok"], result["issues"])
                    self.assertTrue(result["xyz_reconstruction_verified"])
                    self.assertEqual(result["tx_data_airtime_estimate_us"], (9600 // payload) * air)
                    self.assertEqual(result["tx_first_done_local_us"], 1_000_000 + air)
                    self.assertEqual(result["tx_radio_profile"]["bw_hz"], bw)
                    self.assertEqual(result["hal_radio_profile"]["bandwidth_hz"], 125000)
                    self.assertEqual(result["tx_occupied_bandwidth_estimate_hz"], rate + 2 * dev)
                    self.assertIs(result["outside_nominal_rx_bandwidth"], rate >= 100000)
                    self.assertIsNone(result["rf_lost"])

    def test_gateway_outside_nominal_bandwidth_empty_rx_is_not_measured_loss(self):
        self.fixture(rate=250000, omit=(0, 1, 2))
        result = self.report()
        self.assertTrue(result["archive_integrity_ok"], result["issues"])
        self.assertTrue(result["outside_nominal_rx_bandwidth"])
        self.assertEqual(result["observation"], "no_delivery_observed")
        self.assertFalse(result["rf_loss_measured"])
        self.assertIsNone(result["rf_lost"])

    def test_gateway_rejects_mismatched_rate_evidence(self):
        for tx_rate, rx_rate in ((50000, 75000), (75000, 50000)):
            with self.subTest(tx_rate=tx_rate, rx_rate=rx_rate):
                self.fixture(rate=tx_rate)
                self.hal["bitrate_bps"] = rx_rate
                self.rx[0]["bitrate_bps"] = rx_rate
                self.commit()
                self.assert_invalid("run.bitrate_bps must match TX manifest.rate")
        for rate, value in ((50000, 75000), (75000, 50000), (75000, 75000.0)):
            with self.subTest(rate=rate, ready_rate=value):
                self.fixture(rate=rate)
                self.rx[0]["bitrate_bps"] = value
                self.commit()
                self.assert_invalid("HAL ready.bitrate_bps")
        for rate in TX_VECTORS.keys() - {50000}:
            with self.subTest(missing_ready_rate=rate):
                self.fixture(rate=rate)
                del self.rx[0]["bitrate_bps"]
                self.commit()
                self.assert_invalid("HAL ready.bitrate_bps")
        for entry, detail in ((1, "rx.jsonl:2.bitrate_bps"), (-1, "HAL summary.bitrate_bps")):
            with self.subTest(entry=entry):
                self.fixture(rate=75000)
                self.rx[entry]["bitrate_bps"] = 50000
                self.commit()
                self.assert_invalid(detail)

    def test_gateway_75k_sender_profile_approval_and_airtime_are_exact(self):
        for key, value in (("rate", 50000), ("dev_hz", 25000), ("bw_hz", 125000),
                           ("air_us", 22934), ("ack_air_us", 3680)):
            with self.subTest(key=key):
                self.fixture(rate=75000, payload=192)
                self.tx[1][key] = value
                self.commit()
                self.assert_invalid(f"ready.{key}")
        self.fixture(rate=75000, payload=192)
        self.tx[3]["air_us"] = 22934
        self.commit()
        self.assert_invalid("out-of-order no-ACK TxDone")
        self.fixture(rate=75000)
        self.meta["approved_rates"] = [50000]
        self.commit()
        self.assert_invalid("lacks approved 75000")
        self.fixture(rate=75000)
        self.hal["bandwidth_hz"] = 156200
        self.commit()
        self.assert_invalid("run.bandwidth_hz")

    def test_gateway_rejects_off_grid_rates_even_if_both_manifests_agree(self):
        for rate, dev, bw in ((37500, 9375, 78200), (275000, 68750, 467000), (300000, 75000, 467000)):
            with self.subTest(rate=rate):
                self.fixture(rate=250000)
                self.meta.update(rate=rate, approved_rates=[rate])
                self.tx[1].update(rate=rate, dev_hz=dev, bw_hz=bw)
                self.hal["bitrate_bps"] = rate
                self.rx[0]["bitrate_bps"] = rate
                self.commit()
                result = self.assert_invalid("manifest.rate")
                self.assertFalse(result["hal_integrity_ok"])

    def test_frame_header_length_crc_payload_and_duplicate(self):
        def mutate_frame(event, index):
            data = bytearray.fromhex(event["frame_hex"])
            data[index] ^= 0x01
            event["frame_hex"] = data.hex()

        for ix in range(12):
            with self.subTest(header_byte=ix):
                self.fixture()
                mutate_frame(self.rx[1], ix)
                self.commit()
                self.assert_invalid("parent header")
        self.fixture()
        mutate_frame(self.rx[1], 12)
        self.commit()
        self.assert_invalid("data differs from source")
        for update in ({"crc_ok": False}, {"crc_status": 17}, {"hal_crc": 65536},
                       {"attempt": 2}, {"kind": "ack"}, {"payload_bytes": 1}, {"frame_hex": "00"}):
            with self.subTest(update=update):
                self.fixture()
                self.rx[1].update(update)
                self.commit()
                self.assert_invalid("invalid HAL data frame")
        self.fixture()
        self.rx.insert(2, dict(self.rx[1]))
        self.rx[-1]["matched"] += 1
        self.commit()
        self.assert_invalid("duplicate no-ACK RX")

    def test_sender_topology_attempts_counts_and_seal(self):
        for key, value in (("topology", "sx1262-pair"), ("capture_role", "RX"), ("direction", "B-to-A"),
                           ("rx_node", "other"), ("ack", True), ("status", "partial")):
            with self.subTest(key=key):
                self.fixture()
                self.meta[key] = value
                self.commit()
                self.assert_invalid(f"manifest.{key}")
        self.fixture()
        self.tx[3]["attempt"] = 2
        self.commit()
        self.assert_invalid("out-of-order no-ACK TxDone")
        self.fixture()
        self.tx.pop(3)
        self.commit()
        self.assert_invalid("does not reconcile with TX archive")
        self.fixture()
        with (self.tx_dir / "tx.jsonl").open("ab") as stream:
            stream.write(b"\n")
        self.assert_invalid("SHA-256")

    def test_bad_hal_cleanup_or_truncated_archive_never_promoted(self):
        self.fixture()
        self.hal["reset_stop"]["stderr"] = "reset failed"
        self.commit()
        self.assert_invalid("reset_stop")
        self.fixture()
        self.rx[-1]["matched"] += 1
        self.commit()
        self.assert_invalid("HAL summary.matched")
        self.fixture()
        self.hal.update(state="interrupted", rx_worker_exit=-15, signal=15)
        self.rx[-1]["signal"] = 15
        self.commit()
        self.assertEqual(self.assert_invalid("rx_worker_exit")["window_evidence"], "interrupted")
        self.fixture()
        path = self.hal_dir / "rx.jsonl"
        path.write_bytes(path.read_bytes()[:-1])
        self.assert_invalid("unterminated record")

    def test_partial_xyz_does_not_invent_complete_reconstruction(self):
        self.fixture(xyz=True, omit=(1,))
        result = self.report()
        self.assertTrue(result["archive_integrity_ok"], result["issues"])
        self.assertIsNotNone(result["xyz_source_sha256"])
        self.assertIsNone(result["xyz_rx_sha256"])
        self.assertFalse(result["xyz_reconstruction_verified"])
        self.assertIsNone(result["xyz_source_equals_rx"])

    def test_cli_returns_archive_failure_not_for_unobserved_deliveries(self):
        self.fixture(omit=(0, 1, 2))
        args = [str(self.tx_dir), str(self.hal_dir)]
        with contextlib.redirect_stdout(io.StringIO()) as stdout:
            self.assertEqual(main(args), 0)
        self.assertEqual(json.loads(stdout.getvalue())["observation"], "no_delivery_observed")
        (self.hal_dir / "run.json").unlink()
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(main(args), 1)


if __name__ == "__main__":
    unittest.main()
