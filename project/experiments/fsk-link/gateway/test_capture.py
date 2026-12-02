from contextlib import redirect_stderr
import errno
import fcntl
import io
import json
from pathlib import Path
import shutil
import signal
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import capture


class CaptureTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(dir=capture.runtime())
        self.addCleanup(temporary.cleanup)
        self.work = Path(temporary.name)
        self.lock = self.work / "lock"
        self.lock.write_bytes(b"maintainer")
        self.binary = capture.binary_path(self.work, {})
        self.binary.touch()
        script = self.work / "libloragw/reset_lgw.sh"
        script.parent.mkdir()
        script.touch(mode=0o700)

    def invoke(self, *, reset_side_effect=None, capture_side_effect=None, **options):
        def verify_lock(*_args, **_kwargs):
            with self.lock.open("rb") as stream:
                with self.assertRaises(OSError) as exc:
                    fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
                self.assertIn(exc.exception.errno, (errno.EAGAIN, errno.EACCES))

        with patch.object(capture, "LOCK", self.lock), \
                patch.object(capture, "linked_version", return_value=capture.HAL_VERSION), \
                patch.object(capture, "check_spi", side_effect=verify_lock), \
                patch.object(capture, "reset", side_effect=reset_side_effect or verify_lock) as reset, \
                patch.object(capture, "capture", side_effect=capture_side_effect or verify_lock):
            try:
                return capture.run(self.work, self.work, {}, 0x1234abcd, 1, **options)
            finally:
                self.assertEqual([call.args[1] for call in reset.call_args_list], ["start", "stop"])
                with self.lock.open("rb") as stream:
                    fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    self.assertEqual(stream.read(), b"maintainer")

    def results(self):
        return [json.loads(p.read_text()) for p in self.work.glob(f"{capture.TOPOLOGY}-*/run.json")]

    def test_cli_duration_default_and_bounds(self):
        argv = ["capture.py", "--hal-root", str(self.work), "run", "--run-id", "0x1234abcd"]
        with patch.object(capture, "runtime", return_value=self.work), \
                patch.object(capture, "hal_inputs", return_value={}), \
                patch.object(capture, "run", return_value=0) as run:
            for value, expected in ((None, 30), ("1", 1), ("600", 600), ("900", 900)):
                with self.subTest(seconds=value), \
                        patch("sys.argv", argv + ([] if value is None else ["--seconds", value])):
                    self.assertEqual(capture.main(), 0)
                    run.assert_called_once_with(self.work, self.work, {}, 0x1234abcd,
                                                expected, rate=50000)
                    run.reset_mock()
            for value in ("0", "901"):
                stderr = io.StringIO()
                with self.subTest(seconds=value), patch("sys.argv", argv + ["--seconds", value]), \
                        redirect_stderr(stderr), self.assertRaises(SystemExit) as exc:
                    capture.main()
                self.assertEqual(exc.exception.code, 2)
                self.assertIn("--seconds must be 1..900", stderr.getvalue())
                run.assert_not_called()

    def test_cli_rx_rate_grid(self):
        argv = ["capture.py", "--hal-root", str(self.work), "run", "--run-id", "123"]
        with patch.object(capture, "runtime", return_value=self.work) as runtime, \
                patch.object(capture, "hal_inputs", return_value={}), \
                patch.object(capture, "run", return_value=0) as run:
            for value in range(25000, 250001, 25000):
                with self.subTest(rate=value), patch("sys.argv", argv + ["--rate", str(value)]):
                    self.assertEqual(capture.main(), 0)
                    run.assert_called_once_with(self.work, self.work, {}, 123, 30, rate=value)
                    run.reset_mock()
            runtime.reset_mock()
            for value in ("0", "24999", "37500", "75001", "250001", "275000", "300000", "bad"):
                with self.subTest(rate=value), patch("sys.argv", argv + ["--rate", value]), \
                        redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as exc:
                    capture.main()
                self.assertEqual(exc.exception.code, 2)
            for other_rate in ("75000", "250000"):
                stderr = io.StringIO()
                with self.subTest(other_rate=other_rate), \
                        patch("sys.argv", argv + ["--rate", "75000", "--rate", other_rate]), \
                        redirect_stderr(stderr), self.assertRaises(SystemExit) as exc:
                    capture.main()
                self.assertEqual(exc.exception.code, 2)
                self.assertIn("--rate may only be specified once", stderr.getvalue())
            runtime.assert_not_called()
            run.assert_not_called()

    def test_max_capture_watchdog_and_worker_rate_argument(self):
        metadata = {}
        with patch.object(capture.subprocess, "Popen") as popen, \
                patch.object(capture.time, "monotonic", side_effect=[100, 161, 999, 1014.9]), \
                patch.object(capture.time, "sleep"):
            worker = popen.return_value
            worker.poll.side_effect = [None, None, None, 0, 0]
            worker.returncode = 0
            capture.capture(self.binary, self.work, 123, 900, metadata, [0], rate=250000)
            worker.terminate.assert_not_called()
        args, kwargs = popen.call_args
        self.assertEqual(args[0], [self.binary, "123", "900", str(kwargs["pass_fds"][0]), "250000"])
        self.assertTrue(self.binary.is_absolute())
        self.assertEqual(kwargs["cwd"], self.work)
        self.assertEqual(metadata["rx_worker_exit"], 0)
        self.assertTrue((self.work / "rx.jsonl").is_file())
        self.assertTrue((self.work / "hal.log").is_file())

    def test_same_run_never_overwrites(self):
        self.assertEqual(self.invoke(), 0)
        self.assertEqual(self.invoke(), 0)
        self.assertEqual([m["state"] for m in self.results()], ["complete", "complete"])
        self.assertEqual([m["bitrate_bps"] for m in self.results()], [50000, 50000])

    def test_selected_rate_reaches_worker_and_manifest(self):
        observed = []

        def worker(*_args, rate):
            observed.append(rate)

        self.assertEqual(self.invoke(capture_side_effect=worker, rate=250000), 0)
        self.assertEqual(observed, [250000])
        self.assertEqual(self.results()[0]["bitrate_bps"], 250000)
        self.assertEqual(self.results()[0]["bandwidth_hz"], 125000)

    def test_reset_stop_after_failed_start(self):
        def fail_start(_script, action, _metadata):
            if action == "start":
                raise RuntimeError("mock GPIO failure")

        with self.assertRaisesRegex(RuntimeError, "mock GPIO failure"):
            self.invoke(reset_side_effect=fail_start)
        self.assertEqual(self.results()[0]["state"], "error")

    def test_reset_stop_after_worker_failure(self):
        def fail_worker(*_args, **_kwargs):
            raise RuntimeError("mock worker failure")

        with self.assertRaisesRegex(RuntimeError, "mock worker failure"):
            self.invoke(capture_side_effect=fail_worker)
        self.assertEqual(self.results()[0]["state"], "error")

    def test_signal_is_recorded_and_reset_stop_runs(self):
        def interrupt_worker(*_args, **_kwargs):
            signal.raise_signal(signal.SIGTERM)

        self.assertEqual(self.invoke(capture_side_effect=interrupt_worker), 143)
        self.assertEqual(self.results()[0]["state"], "interrupted")


class OfflineWorkerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cc = shutil.which("cc")
        if cc is None:
            raise unittest.SkipTest("no local C compiler")
        temporary = tempfile.TemporaryDirectory()
        cls.addClassCleanup(temporary.cleanup)
        work = Path(temporary.name)
        cls.binary = work / "fsk-rx"
        # Minimal HAL stand-in: no vendor archive or real device access.
        (work / "loragw_hal.h").write_text("""
#include <stdbool.h>
#include <stdint.h>

enum {
    LGW_HAL_SUCCESS = 0, LGW_COM_SPI = 0, LGW_RADIO_TYPE_SX1250 = 5,
    LGW_IF_CHAIN_NB = 10, BW_125KHZ = 4, MOD_FSK = 0x20, STAT_CRC_OK = 0x10,
};
struct lgw_conf_board_s { int com_type; char com_path[64]; uint8_t clksrc; };
struct lgw_conf_rxrf_s { bool enable, tx_enable; uint32_t freq_hz; int type; };
struct lgw_conf_rxif_s {
    bool enable;
    uint8_t rf_chain, bandwidth, sync_word_size;
    int32_t freq_hz;
    uint32_t datarate;
    uint64_t sync_word;
};
struct lgw_pkt_rx_s {
    uint8_t payload[256], status, rf_chain, if_chain, modulation;
    uint16_t size, crc;
    uint32_t freq_hz, count_us, datarate;
    float rssic;
};
const char *lgw_version_info(void);
int lgw_board_setconf(struct lgw_conf_board_s *board);
int lgw_rxrf_setconf(uint8_t chain, struct lgw_conf_rxrf_s *rf);
int lgw_rxif_setconf(uint8_t chain, struct lgw_conf_rxif_s *rxif);
int lgw_start(void);
int lgw_receive(uint8_t capacity, struct lgw_pkt_rx_s *packets);
int lgw_stop(void);
""")
        stub = work / "hal_stub.c"
        stub.write_text("""
#include <signal.h>
#include <stdlib.h>
#include "loragw_hal.h"

const char *lgw_version_info(void) { return "Version: 2.1.0;"; }
int lgw_board_setconf(struct lgw_conf_board_s *board) { (void)board; return 0; }
int lgw_rxrf_setconf(uint8_t chain, struct lgw_conf_rxrf_s *rf) {
    (void)chain;
    (void)rf;
    return 0;
}
int lgw_rxif_setconf(uint8_t chain, struct lgw_conf_rxif_s *rxif) {
    if (chain != 9) return rxif->enable ? -1 : 0;
    const char *expected = getenv("TEST_RATE");
    return expected && rxif->enable && rxif->bandwidth == BW_125KHZ &&
           rxif->datarate == strtoul(expected, NULL, 10) ? 0 : -1;
}
int lgw_start(void) { return 0; }
int lgw_stop(void) { return 0; }
int lgw_receive(uint8_t capacity, struct lgw_pkt_rx_s *packets) {
    const char *expected = getenv("TEST_RATE");
    if (capacity < 2 || !expected) return -1;
    uint32_t rate = (uint32_t)strtoul(expected, NULL, 10);
    const struct lgw_pkt_rx_s sample = {
        .modulation = MOD_FSK, .rf_chain = 0, .if_chain = 9,
        .freq_hz = 868900000, .status = STAT_CRC_OK, .size = 12,
        .payload = {0xf5, 1, 1, 0, 123},
    };
    packets[0] = sample;
    packets[0].datarate = rate == 25000 ? 50000 : 25000;
    packets[0].payload[8] = (uint8_t)(packets[0].datarate / 1000);
    packets[1] = sample;
    packets[1].datarate = rate;
    packets[1].payload[8] = (uint8_t)(rate / 1000);
    raise(SIGTERM); /* Process this batch, then exit without waiting out the window. */
    return 2;
}
""")
        subprocess.run([cc, "-O2", "-Wall", "-Wextra", "-Werror", "-std=c99",
                        "-I", work, capture.HERE / "fsk_rx.c", stub, "-o", cls.binary],
                       check=True, timeout=30)

    def invoke_worker(self, rate_arg, expected):
        with tempfile.TemporaryFile() as output:
            fd = output.fileno()
            args = [self.binary, "123", "1", str(fd)]
            if rate_arg is not None:
                args.append(str(rate_arg))
            proc = subprocess.run(args, pass_fds=(fd,), env={"TEST_RATE": str(expected)},
                                  capture_output=True, text=True, timeout=5)
            output.seek(0)
            return proc, [json.loads(line) for line in output]

    def test_worker_configures_reports_and_filters_by_rate(self):
        for rate_arg in (None, *range(25000, 250001, 25000)):
            with self.subTest(rate=rate_arg):
                expected = 50000 if rate_arg is None else rate_arg
                proc, records = self.invoke_worker(rate_arg, expected)
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertEqual([r["type"] for r in records], ["ready", "rx", "summary"])
                self.assertEqual(records[0]["bitrate_bps"], expected)
                self.assertEqual(records[1]["seq"], expected // 1000)
                self.assertEqual(records[2]["matched"], 1)
                self.assertEqual(records[2]["wrong_radio"], 1)

    def test_worker_rejects_rates_outside_rx_grid(self):
        for rate_arg in (0, 24999, 37500, 250001, 275000, 300000, "bad"):
            with self.subTest(rate=rate_arg):
                proc, records = self.invoke_worker(rate_arg, rate_arg)
                self.assertEqual(proc.returncode, 2, proc.stderr)
                self.assertEqual(records, [])


if __name__ == "__main__":
    unittest.main()
