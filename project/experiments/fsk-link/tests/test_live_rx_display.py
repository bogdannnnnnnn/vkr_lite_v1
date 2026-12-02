import importlib.util
import json
from pathlib import Path
import struct
import unittest


ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("live_rx_display", ROOT / "tools/live_rx_display.py")
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)
CaseDisplay = module.CaseDisplay


def packet(seq=0, **changes):
    frame = struct.pack("<BBBBIHBB", 0xf5, 1, 1, 1, 42, seq, 3, 0) + b"abc"
    event = {"type": "rx", "kind": "data", "run_id": 42, "seq": seq, "attempt": 1,
             "payload_bytes": 3, "frame_hex": frame.hex(), "crc_ok": True,
             "crc_status": 16, "rssic_uncalibrated": -91.25}
    event.update(changes)
    return event


def report(**changes):
    value = {"run_id": 42, "archive_integrity_ok": True, "tx_integrity_ok": True,
             "hal_integrity_ok": True, "tx_raw_hash_verified": True,
             "intended_count": 2, "payload_bytes": 3, "rx_unique_payload_matched": 1}
    value.update(changes)
    return value


class DisplayTests(unittest.TestCase):
    def test_packets_and_duplicates(self):
        display = CaseDisplay(42, 50000, 2)
        line = display.feed(packet())
        for text in ("RX", "запуск 42", "FSK 50000 бит/с", "seq 0", "данные 3 байт",
                     "CRC Pi: OK", "RSSI -91.25", "уникальных 1/2", "новый"):
            self.assertIn(text, line)
        self.assertIn("дубликатов 1", display.feed(packet()))
        line = display.feed(packet(seq=3))
        self.assertIn("неизвестных 1", line)
        self.assertIn("уникальных 1/2", line)
        self.assertIn("уникальных 2/2", display.feed(packet(seq=1)))

    def test_no_remote_strings_or_false_evidence(self):
        display = CaseDisplay(42)
        event = packet(seq=0, frame_hex="\x1b[31m", crc_ok=True, crc_status=17,
                       rssic_uncalibrated=float("nan"), lbt="BUSY\nFAKE")
        line = display.feed(event)
        self.assertIn("данные ? байт", line)
        self.assertIn("CRC Pi: неизвестно", line)
        self.assertIn("RSSI ?", line)
        self.assertNotIn("\x1b", line)
        self.assertNotIn("BUSY", line)
        self.assertNotIn("\n", line)
        self.assertNotIn("совпавших", line)
        self.assertIsNone(display.feed(packet(run_id=43)))
        self.assertIsNone(display.feed(packet(kind="ack")))
        self.assertIsNone(display.feed({"type": "summary"}))

    def test_ready_and_summary(self):
        display = CaseDisplay(42, expected=2)
        self.assertIsNone(display.feed({"type": "ready", "bitrate_bps": 75000}))
        self.assertIn("FSK 75000", display.feed(packet()))
        self.assertIn("3/6 байт", display.summary(report()))
        self.assertIn("пакетов 1/2", display.summary(report()))
        self.assertIn("не подтверждена", display.summary(report(archive_integrity_ok=False)))
        self.assertIn("не подтверждена", display.summary(report(tx_raw_hash_verified=False)))
        self.assertIn("не подтверждена", display.summary(report(rx_unique_payload_matched=3)))
        self.assertIn("не подтверждена", display.summary(report(intended_count=3)))
        self.assertIsNone(display.summary(report(run_id=43)))

    def test_hal_window_summary(self):
        display = CaseDisplay(42)
        event = {"type": "summary", "matched": 3, "crc_rejected": 2,
                 "frame_rejected": 1, "hal_stopped": True, "extra": "\x1b[31m"}
        line = display.feed(event)
        for text in ("окно Pi закрыто", "принято 3", "по CRC 2", "по кадру 1",
                     "не все относятся", "не сверка байтов"):
            self.assertIn(text, line)
        self.assertNotIn("\x1b", line)
        for key, invalid in (("matched", True), ("crc_rejected", -1),
                             ("frame_rejected", 2**32), ("hal_stopped", False)):
            self.assertIsNone(display.feed({**event, key: invalid}))
        self.assertIsNone(display.feed({k: v for k, v in event.items() if k != "matched"}))

    def test_real_archives_offline_if_available(self):
        root = ROOT.parents[2]
        archives = root / ".local/verification/fsk"
        paths = list(archives.glob("*/capture/*/pi/rx.jsonl"))
        if not paths:
            self.skipTest("local offline archives not available")
        exercised = 0
        for path in paths:
            events = [json.loads(line) for line in path.read_text().splitlines()]
            packets = [event for event in events if event.get("type") == "rx" and event.get("kind") == "data"]
            if not packets:
                continue
            run = packets[0]["run_id"]
            display = CaseDisplay(run)
            for event in events:
                line = display.feed(event)
                if event in packets:
                    self.assertIn(f"данные {event['payload_bytes']} байт", line)
                    self.assertIn("CRC Pi: OK", line)
                    exercised += 1
            summary_path = path.parents[3] / "measurements" / str(run) / "summary.json"
            if summary_path.exists():
                summary = json.loads(summary_path.read_text())
                if summary.get("archive_integrity_ok"):
                    self.assertIn("байт", display.summary(summary))
        self.assertGreater(exercised, 0)


if __name__ == "__main__":
    unittest.main()
