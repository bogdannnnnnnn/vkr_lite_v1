import json
from pathlib import Path
import struct
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch


sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
import operator_live as live


RUN = 41
CFG = dict(pi_host="192.0.2.7", remote_dir="/home/pi4/fsk-link-bench/gateway-Abc12345",
           control_path="/unused/socket")


def cca(**changes):
    event = dict(type="cca", run_id=RUN, seq=0, check=1, decision="clear", samples=2,
                 peak_dbm_x2=-191, threshold_dbm_x2=-180, listen_us=5000, t_us=12345)
    event.update(changes)
    return event


def received():
    frame = struct.pack("<BBBBIHBB", 0xf5, 1, 1, 0, RUN, 0, 2, 0) + b"ab"
    return dict(type="rx", run_id=RUN, seq=0, attempt=0, kind="data", payload_bytes=2,
                frame_hex=frame.hex(), crc_ok=True, crc_status=16, rssi_uncalibrated=-42.0)


def jsonl(*events):
    return b"".join(json.dumps(event).encode() + b"\n" for event in events)


class OperatorCcaTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.messages = []
        self.capture = self.root / "capture"
        self.path = self.capture / str(RUN) / "tx" / str(RUN) / "cca.jsonl"
        self.path.parent.mkdir(parents=True, mode=0o700)
        self.series()

    def series(self, *, done=False):
        (self.capture / "series.json").write_text(json.dumps(dict(
            state="complete" if done else "partial", executed=True, metadata=CFG,
            attempts=[dict(run_id=RUN, state="complete" if done else "partial", count=3)]
        )), encoding="utf-8")

    def viewer(self, *, replay=False, cfg=None):
        return live.Viewer(self.root, replay=replay, cfg=cfg,
                           emit=lambda text, **_: self.messages.append(text))

    def shown(self):
        return [line for line in self.messages if "] CCA ESP |" in line]

    def append(self, raw):
        with self.path.open("ab") as file:
            file.write(raw)

    def test_live_partial_line_duplicate_and_rx_on_same_display(self):
        viewer = self.viewer(cfg=CFG)
        clear = jsonl(cca())
        busy = cca(seq=1, check=4, decision="busy", samples=1, peak_dbm_x2=-180, listen_us=1)
        self.append(clear[:-1])
        with patch.object(live, "trusted_socket", return_value=True), \
                patch.object(live, "LiveRxFeed") as factory:
            feed = factory.return_value
            # The Pi stream is not a trusted source of ESP CCA, even if its JSON looks right.
            feed.pump.return_value = SimpleNamespace(
                state="streaming", error=None, events=(received(), busy))
            self.assertFalse(viewer.poll())
            self.assertEqual(self.shown(), [])
            self.assertTrue(any("[LIVE] RX |" in line for line in self.messages))
            self.append(b"\n" + clear + jsonl(busy))
            feed.pump.return_value = SimpleNamespace(state="unavailable", error=True, events=())
            self.assertFalse(viewer.poll())
            self.assertFalse(viewer.poll())
            self.series(done=True)
            self.assertTrue(viewer.poll())
            feed.close.assert_called_once_with()
        first, second = self.shown()
        self.assertIn("[LIVE] CCA ESP", first)
        self.assertIn("канал свободен", first)
        self.assertIn("TxDone и приём не подтверждены", first)
        self.assertIn("пик -95.5 дБм, порог −90 дБм", first)
        self.assertIn("канал занят | передачи не было: исчерпаны проверки CCA", second)

    def test_replay_validates_records_and_resyncs_after_bad_lines(self):
        error = cca(seq=1, decision="error", samples=0, peak_dbm_x2=None, listen_us=0)
        error["event"] = error.pop("type")  # Raw ESP discriminator.
        busy = cca(seq=2, decision="busy", samples=1, peak_dbm_x2=-177, listen_us=1)
        self.append(jsonl(
            cca(run_id=RUN + 1), cca(seq=3), cca(check=0), cca(check=5), cca(samples=True),
            cca(samples=1), cca(listen_us=4999), cca(peak_dbm_x2=-180),
            cca(peak_dbm_x2=-190.1), cca(peak_dbm_x2=float("nan")), cca(threshold_dbm_x2=-178),
            cca(decision="busy"), cca(decision="error", samples=0), cca(event="tx"),
        ) + b"x" * (live.CCA_LINE_LIMIT + live.CCA_POLL_BYTES)
            + b"\n" + jsonl(error, busy, error) + jsonl(cca())[:-1])
        rx = self.capture / str(RUN) / "pi" / "rx.jsonl"
        rx.parent.mkdir()
        rx.write_bytes(jsonl(received(), cca()))
        self.series(done=True)
        viewer = self.viewer(replay=True, cfg=CFG)
        with patch.object(live, "LiveRxFeed") as factory:
            self.assertTrue(viewer.poll())
            self.assertTrue(viewer.poll())
            factory.assert_not_called()
        first, second = self.shown()
        self.assertIn("[REPLAY] CCA ESP", first)
        self.assertIn("состояние канала неизвестно | передачи не было: ошибка CCA", first)
        self.assertIn("на этой проверке передачи не было", second)
        self.assertEqual(sum("[REPLAY] RX |" in line for line in self.messages), 1)
        self.assertTrue(any("неполон или содержит недопустимые" in line for line in self.messages))

    def test_absence_wrong_path_symlink_and_writable_file_are_unavailable(self):
        misplaced = self.path.parent.parent / "cca.jsonl"
        misplaced.write_bytes(jsonl(cca()))
        viewer = self.viewer()
        self.assertFalse(viewer.poll())
        self.path.symlink_to(misplaced)
        self.assertFalse(viewer.poll())
        self.path.unlink()
        self.append(jsonl(cca()))
        self.path.chmod(0o622)
        self.assertFalse(viewer.poll())
        self.assertEqual(self.shown(), [])
        self.assertEqual(sum("недоступен; состояние канала неизвестно" in line
                             for line in self.messages), 1)
        self.path.chmod(0o600)
        self.assertFalse(viewer.poll())
        self.assertEqual(len(self.shown()), 1)

    def test_cursor_does_not_read_replaced_or_truncated_file(self):
        self.append(jsonl(cca()))
        viewer = self.viewer()
        self.assertFalse(viewer.poll())
        self.path.write_bytes(b"")
        self.assertFalse(viewer.poll())
        replacement = self.path.with_name("replacement")
        replacement.write_bytes(jsonl(cca(seq=1), cca(seq=2)))
        replacement.replace(self.path)
        self.assertFalse(viewer.poll())
        self.assertEqual(len(self.shown()), 1)
        self.assertTrue(any("недоступен" in line for line in self.messages))


if __name__ == "__main__":
    unittest.main()
