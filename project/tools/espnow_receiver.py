#!/usr/bin/env python3
"""Portable USB archive, not a server transport or proof of complete ADC capture.

Radio ACKs precede host persistence. Each accepted frame commits with SQLite FULL
synchronous durability before it is counted in the host summary.
"""
import argparse
from datetime import datetime, timezone
import json
from pathlib import Path
import re
import secrets
import signal
import sqlite3
import sys
import time

try:
    from .espnow_bench import decode_sensor_frame, fork_state_directory
except ImportError:
    from espnow_bench import decode_sensor_frame, fork_state_directory

MAX_LINE = 16384


class Archive:
    def __init__(self, path):
        self.db = sqlite3.connect(path)
        self.db.execute("PRAGMA synchronous=FULL")
        self.db.execute("""CREATE TABLE IF NOT EXISTS frames (
            id INTEGER PRIMARY KEY, sender TEXT NOT NULL, session TEXT NOT NULL,
            sequence INTEGER NOT NULL, host_utc TEXT NOT NULL, host_monotonic_ns INTEGER NOT NULL,
            first_sample INTEGER NOT NULL, sent_us INTEGER NOT NULL, flags INTEGER NOT NULL,
            fifo_overruns INTEGER NOT NULL, raw BLOB NOT NULL,
            UNIQUE(sender, session, sequence))""")
        self.db.commit()
        self.counts = dict(committed_frames=0, committed_samples=0, duplicates=0,
                           sequence_gap_events=0, missing_sequence_slots=0,
                           sample_gap_events=0, missing_sample_slots=0,
                           out_of_order=0, session_changes=0, invalid_packets=0)
        self.last_session = None

    def accept(self, row, expected_sender):
        try:
            sender = row["sender"].lower()
            if not re.fullmatch(r"(?:[0-9a-f]{2}:){5}[0-9a-f]{2}", sender):
                raise ValueError("Invalid sender")
            if sender != expected_sender.lower():
                raise ValueError("Unexpected sender")
            frame = decode_sensor_frame(row["frame_hex"])
            if not int(frame["session"], 16) or frame["flags"] & ~3:
                raise ValueError("Invalid session or flags")
            for key in ("session", "seq", "first_sample", "sent_us", "flags", "fifo_overruns"):
                if row.get(key) != frame[key]:
                    raise ValueError("Envelope mismatch")
            if row.get("sample_count") != 32 or row.get("samples") != frame["samples"]:
                raise ValueError("Sample envelope mismatch")
            raw = bytes.fromhex(row["frame_hex"])
        except (KeyError, TypeError, ValueError, AttributeError):
            self.counts["invalid_packets"] += 1
            raise ValueError("Invalid packet")
        session, seq = frame["session"], frame["seq"]
        previous = self.db.execute(
            "SELECT sequence, first_sample FROM frames WHERE sender=? AND session=? ORDER BY sequence DESC LIMIT 1",
            (sender, session)).fetchone()
        with self.db:
            cursor = self.db.execute("""INSERT OR IGNORE INTO frames
                (sender,session,sequence,host_utc,host_monotonic_ns,first_sample,sent_us,flags,fifo_overruns,raw)
                VALUES (?,?,?,?,?,?,?,?,?,?)""",
                (sender, session, seq, datetime.now(timezone.utc).isoformat(), time.monotonic_ns(),
                 frame["first_sample"], frame["sent_us"], frame["flags"], frame["fifo_overruns"], raw))
        if not cursor.rowcount:
            stored = self.db.execute("SELECT raw FROM frames WHERE sender=? AND session=? AND sequence=?",
                                     (sender, session, seq)).fetchone()[0]
            if stored != raw:
                self.counts["invalid_packets"] += 1
                raise ValueError("Conflicting replay")
            self.counts["duplicates"] += 1
            return False
        self.counts["committed_frames"] += 1
        self.counts["committed_samples"] += 32
        if self.last_session is not None and self.last_session != (sender, session):
            self.counts["session_changes"] += 1
        self.last_session = sender, session
        if previous:
            if seq <= previous[0]:
                self.counts["out_of_order"] += 1
            else:
                for prefix, gap in (("sequence", seq - previous[0] - 1),
                                    ("sample", frame["first_sample"] - previous[1] - 32)):
                    if gap > 0:
                        self.counts[prefix + "_gap_events"] += 1
                        self.counts["missing_" + prefix + "_slots"] += gap
        return True

    def export(self, output):
        # Insertion order preserves capture order; never fill or sort away gaps.
        for row in self.db.execute("SELECT sender,host_utc,host_monotonic_ns,raw FROM frames ORDER BY id"):
            decoded = decode_sensor_frame(bytes(row[3]).hex())
            output.write(json.dumps(dict(sender=row[0], host_utc=row[1], host_monotonic_ns=row[2],
                                        frame_hex=bytes(row[3]).hex(), nominal_rate_hz=800,
                                        **decoded), separators=(",", ":")) + "\n")

    def close(self):
        self.db.close()


class Lines:
    """Discard entire oversized lines, including suffixes after read boundaries."""
    def __init__(self):
        self.pending = bytearray()
        self.discard = False
        self.invalid = 0

    def feed(self, part):
        for byte in part:
            if byte == 10:
                if not self.discard:
                    yield bytes(self.pending)
                self.pending.clear()
                self.discard = False
            elif not self.discard:
                self.pending.append(byte)
                if len(self.pending) > MAX_LINE:
                    self.pending.clear()
                    self.discard = True
                    self.invalid += 1


def capture(args, archive):
    import serial
    stop = False

    def stopping(*_):
        nonlocal stop
        stop = True

    old = {sig: signal.signal(sig, stopping) for sig in (signal.SIGINT, signal.SIGTERM)}
    native = "usbmodem" in args.port or Path(args.port).name.startswith("ttyACM")
    device = serial.Serial(port=None, baudrate=921600, timeout=.05, write_timeout=2, exclusive=True)
    device.dtr, device.rts = native, False
    device.port = args.port
    lines = Lines()
    sender = None
    # Setup/handshake time is not part of a finite streaming measurement.
    started = None
    pending = None
    deadline = 0
    enabled = False

    def command(name, **fields):
        nonlocal pending, deadline
        pending = secrets.token_hex(8)
        deadline = time.monotonic() + 6
        data = (json.dumps(dict(command=name, request_id=pending, **fields)) + "\n").encode()
        if device.write(data) != len(data):
            raise TimeoutError("Incomplete USB write")

    try:
        device.open()  # No per-command DTR/RTS pulses or reset.
        command("status")
        while not stop and (started is None or args.seconds is None or
                            time.monotonic() - started < args.seconds):
            if pending and time.monotonic() > deadline:
                raise TimeoutError("Firmware response timeout")
            for raw in lines.feed(device.read(4096)):
                try:
                    row = json.loads(raw)
                    if not isinstance(row, dict):
                        raise ValueError()
                except (ValueError, UnicodeError):
                    lines.invalid += 1
                    continue
                if row.get("type") == "response" and row.get("request_id") == pending:
                    pending = None
                    status = row.get("status", {})
                    if not row.get("ok") or status.get("role") != "rx" or not status.get("running") or not status.get("field_mode"):
                        raise RuntimeError("Running field receiver required")
                    sender = status["peer"]
                    if not enabled:
                        enabled = True
                        command("field_stream", enabled=True)
                    elif not status.get("stream"):
                        raise RuntimeError("USB stream not enabled")
                    else:
                        started = time.monotonic()
                elif row.get("type") == "packet" and sender:
                    try:
                        archive.accept(row, sender)
                    except ValueError:
                        pass
    finally:
        if device.is_open:
            if enabled:
                try:
                    command("field_stream", enabled=False)
                except Exception:
                    pass
            device.close()
        for sig, handler in old.items():
            signal.signal(sig, handler)
        archive.counts["invalid_lines"] = lines.invalid
        archive.counts["stream_duration_s"] = (
            max(0, time.monotonic() - started) if started is not None else 0)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", help="Explicit USB port; absent means no hardware access")
    parser.add_argument("--database", help="SQLite archive path (default: local data directory inside the lite project)")
    parser.add_argument("--seconds", type=float)
    parser.add_argument("--export-jsonl", metavar="PATH", help="Export raw canonical frames in capture order")
    args = parser.parse_args(argv)
    if args.seconds is not None and args.seconds <= 0:
        parser.error("--seconds must be positive")
    if not args.port and not args.export_jsonl:
        parser.print_help()
        return 0
    if args.database is None:
        state = fork_state_directory()
        folder = state / "data" if state else Path.cwd()
        folder.mkdir(parents=True, exist_ok=True)
        args.database = folder / "espnow-receiver.sqlite3"
    archive = Archive(args.database)
    code = 0
    try:
        if args.port:
            capture(args, archive)
        if args.export_jsonl:
            with open(args.export_jsonl, "w") as output:
                archive.export(output)
    except Exception as error:
        # Exception text can originate from serial input: log only its class.
        print(json.dumps({"error": type(error).__name__}), file=sys.stderr)
        code = 1
    finally:
        print(json.dumps(dict(type="host_archive_summary", **archive.counts,
                              complete_adc_capture_claimed=False, radio_ack_is_host_commit=False)))
        archive.close()
    return code


if __name__ == "__main__":
    sys.exit(main())
