"""Authenticated raw-LoRa summaries, XYZ bursts, and durable acknowledgements.

This archive is separate from the full vibration/LoRaWAN ingestion paths.
Type 1 is a 60-byte RMS summary; type 3 is a 252-byte burst of 33 contiguous
raw XYZ samples. Both use a VL/v1 header and truncated HMAC-SHA256 keyed by the
UTF-8 device token. A type 2 ACK signs the same identity (38 bytes).

An ACK returned by LinkStore.accept means the authenticated data and this
reception have committed to SQLite with WAL/synchronous=FULL. It does not mean
that the ACK was transmitted or received, or that a vibration alarm was judged.
"""

import hashlib
import hmac
import json
import math
from pathlib import Path
import sqlite3
import struct
import threading
import time


MAGIC = b"VL"
VERSION = 1
DATA_TYPE = 1
ACK_TYPE = 2
SAMPLES_TYPE = 3
HEADER_BYTES = 22
DATA_BYTES = 60
SAMPLES_COUNT = 33
SAMPLES_BYTES = HEADER_BYTES + 16 + SAMPLES_COUNT * 6 + 16
ACK_BYTES = 38
TAG_BYTES = 16
_HEADER = struct.Struct(">2sBB6s8sI")
_MEASUREMENT = struct.Struct(">IIHBBHHHI")
_SAMPLE_METADATA = struct.Struct(">IIHBBI")
_XYZ = struct.Struct(">" + "hhh" * SAMPLES_COUNT)


def _frame_bytes(frame, expected=DATA_BYTES):
    if not isinstance(frame, (bytes, bytearray, memoryview)):
        raise ValueError("frame_must_be_bytes")
    size = frame.nbytes if isinstance(frame, memoryview) else len(frame)
    if size != expected:
        raise ValueError("invalid_data_length")
    return bytes(frame)


def _token_bytes(token):
    if not isinstance(token, str):
        raise ValueError("invalid_device_key")
    key = token.encode("utf-8")
    if not key or len(key) > 512:
        raise ValueError("invalid_device_key")
    return key


def _header(frame, expected=DATA_TYPE):
    magic, version, kind, device, session, seq = _HEADER.unpack_from(frame)
    if magic != MAGIC:
        raise ValueError("invalid_magic")
    if version != VERSION:
        raise ValueError("unsupported_version")
    if kind != expected:
        raise ValueError("not_a_data_frame")
    return "esp-" + device.hex(), session.hex(), seq


def decode_data(frame, token):
    """Authenticate and decode exactly one DATA frame; never return the key.

    All integer measurements have their fixed wire-width bounds. Only the two
    implemented sensor ODRs (100/800 Hz), the two defined flag bits, and a zero
    reserved byte are accepted. RMS is an unsigned milli-g value; invalid
    measurement windows remain explicitly flagged rather than made valid here.
    """
    frame = _frame_bytes(frame)
    device_id, session, seq = _header(frame)
    tag = hmac.new(_token_bytes(token), frame[:-TAG_BYTES], hashlib.sha256).digest()
    if not hmac.compare_digest(tag[:TAG_BYTES], frame[-TAG_BYTES:]):
        raise ValueError("authentication_failed")
    captured_ms, end_seq, odr, flags, reserved, x, y, z, overruns = (
        _MEASUREMENT.unpack_from(frame, HEADER_BYTES)
    )
    if odr not in (100, 800):
        raise ValueError("unsupported_odr")
    if flags & ~3:
        raise ValueError("invalid_flags")
    if reserved:
        raise ValueError("reserved_byte_nonzero")
    return {
        "device_id": device_id,
        "session": session,
        "seq": seq,
        "captured_ms": captured_ms,
        "end_seq": end_seq,
        "odr": odr,
        "sensor_ok": bool(flags & 1),
        "features_valid": bool(flags & 2),
        "rms_mg": [x, y, z],
        "rms_g": [x / 1000.0, y / 1000.0, z / 1000.0],
        "overrun_events": overruns,
    }


def decode_samples(frame, token):
    """Authenticate and decode one contiguous, signed ADXL345 XYZ burst."""
    frame = _frame_bytes(frame, SAMPLES_BYTES)
    device_id, session, seq = _header(frame, SAMPLES_TYPE)
    tag = hmac.new(_token_bytes(token), frame[:-TAG_BYTES], hashlib.sha256).digest()
    if not hmac.compare_digest(tag[:TAG_BYTES], frame[-TAG_BYTES:]):
        raise ValueError("authentication_failed")
    start_seq, captured_ms, odr, count, flags, overruns = (
        _SAMPLE_METADATA.unpack_from(frame, HEADER_BYTES)
    )
    if odr not in (100, 800):
        raise ValueError("unsupported_odr")
    if count != SAMPLES_COUNT:
        raise ValueError("invalid_sample_count")
    if flags & ~1:
        raise ValueError("invalid_flags")
    axes = _XYZ.unpack_from(frame, HEADER_BYTES + _SAMPLE_METADATA.size)
    return {
        "device_id": device_id, "session": session, "seq": seq,
        "start_seq": start_seq, "end_seq": start_seq + count - 1,
        "captured_ms": captured_ms, "odr": odr, "sample_count": count,
        "sensor_ok": bool(flags & 1), "overrun_events": overruns,
        "xyz_raw": [list(axes[i:i + 3]) for i in range(0, len(axes), 3)],
    }


def make_ack(frame, token):
    """Build an authenticated ACK for valid data; this helper performs no I/O.

    Receivers must use LinkStore.accept, which calls this only after commit.
    """
    if not isinstance(frame, (bytes, bytearray, memoryview)) or len(frame) < 4:
        raise ValueError("invalid_data_length")
    if frame[3] == DATA_TYPE:
        frame = _frame_bytes(frame)
        decode_data(frame, token)
    elif frame[3] == SAMPLES_TYPE:
        frame = _frame_bytes(frame, SAMPLES_BYTES)
        decode_samples(frame, token)
    else:
        raise ValueError("not_a_data_frame")
    header = frame[:3] + bytes([ACK_TYPE]) + frame[4:HEADER_BYTES]
    tag = hmac.new(_token_bytes(token), header, hashlib.sha256).digest()[:TAG_BYTES]
    return header + tag


_RADIO_NUMBERS = {
    "frequency_hz": (100000000, 1000000000, True),
    "freq_hz": (100000000, 1000000000, True),
    "sf": (5, 12, True),
    "spreading_factor": (5, 12, True),
    "bandwidth_hz": (7000, 500000, True),
    "rssi": (-200, 50, False),
    "rssic": (-200, 50, False),
    "rssis": (-200, 50, False),
    # With the HAL RF offset left at zero these are raw detector readings,
    # not dBm: E106 bench packets have measured approximately +146 here.
    "rssic_uncalibrated": (-1000, 1000, False),
    "rssis_uncalibrated": (-1000, 1000, False),
    "rssi_chan": (-200, 50, False),
    "rssi_signal": (-200, 50, False),
    "snr": (-50, 50, False),
    "snr_db": (-50, 50, False),
    "snr_min": (-50, 50, False),
    "snr_max": (-50, 50, False),
    "frequency_offset_hz": (-2000000, 2000000, False),
    "freq_error_hz": (-2000000, 2000000, False),
    "freq_offset": (-2000000, 2000000, False),
    "freq_offset_hz": (-2000000, 2000000, False),
    "rf_chain": (0, 15, True),
    "if_chain": (0, 15, True),
    "count_us": (0, 4294967295, True),
    "received_monotonic_ms": (0, 18446744073709551615, True),
    "cr": (1, 4, True),
    "status": (0, 255, True),
    "modulation": (0, 255, True),
    "foff_hz": (-2000000, 2000000, False),
}


def _radio_metadata(radio):
    if radio is None:
        return {}
    if not isinstance(radio, dict):
        raise ValueError("radio_must_be_an_object")
    # An allowlist prevents arbitrary received JSON (including credentials or a
    # giant payload) from being retained or exposed by the status endpoint.
    clean = {}
    for key, (low, high, integer) in _RADIO_NUMBERS.items():
        value = radio.get(key)
        if value is None:
            continue
        if (isinstance(value, bool) or not isinstance(value, (int, float))
                or not low <= value <= high or not math.isfinite(value)
                or (integer and int(value) != value)):
            raise ValueError("invalid_radio_" + key)
        clean[key] = int(value) if integer else float(value)
    if "crc_ok" in radio:
        if not isinstance(radio["crc_ok"], bool):
            raise ValueError("invalid_radio_crc_ok")
        if not radio["crc_ok"]:
            raise ValueError("radio_crc_failed")
        clean["crc_ok"] = True
    if "coding_rate" in radio:
        if radio["coding_rate"] not in ("4/5", "4/6", "4/7", "4/8"):
            raise ValueError("invalid_radio_coding_rate")
        clean["coding_rate"] = radio["coding_rate"]
    return clean


def _summary(row):
    return {
        "captured_ms": row["captured_ms"],
        "end_seq": row["end_seq"],
        "odr": row["odr"],
        "sensor_ok": bool(row["sensor_ok"]),
        "features_valid": bool(row["features_valid"]),
        "rms_mg": [row["rms_x_mg"], row["rms_y_mg"], row["rms_z_mg"]],
        "rms_g": [row["rms_x_mg"] / 1000.0, row["rms_y_mg"] / 1000.0,
                  row["rms_z_mg"] / 1000.0],
        "overrun_events": row["overrun_events"],
    }


class LinkStore:
    """Archive authenticated compact measurements without modifying fleet.db.

    Replay decisions are persistent across restarts. Exact known duplicates
    receive another ACK and a reception record. An unseen older sequence in an
    existing session, or different bytes under an existing identity, is rejected.
    No retention runs here: removing old identities would weaken replay checks.
    """

    def __init__(self, path, fleet_db):
        self.path = Path(path).expanduser().resolve()
        self.fleet_db = Path(fleet_db).expanduser().resolve()
        if self.path == self.fleet_db:
            raise ValueError("link_archive_must_be_separate_from_fleet")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.lock = threading.RLock()
        self.db = sqlite3.connect(self.path, timeout=5, isolation_level=None,
                                  check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        try:
            mode = self.db.execute("PRAGMA journal_mode=WAL").fetchone()[0]
            if mode.lower() != "wal":
                raise RuntimeError("link_archive_requires_wal")
            self.db.execute("PRAGMA synchronous=FULL")
            self.db.execute("PRAGMA busy_timeout=5000")
            self.db.execute("PRAGMA foreign_keys=ON")
            self.db.executescript("""
                CREATE TABLE IF NOT EXISTS summaries(
                    device_id TEXT NOT NULL, session TEXT NOT NULL,
                    seq INTEGER NOT NULL CHECK(seq BETWEEN 0 AND 4294967295),
                    digest TEXT NOT NULL, captured_ms INTEGER NOT NULL,
                    end_seq INTEGER NOT NULL, odr INTEGER NOT NULL,
                    sensor_ok INTEGER NOT NULL, features_valid INTEGER NOT NULL,
                    rms_x_mg INTEGER NOT NULL, rms_y_mg INTEGER NOT NULL,
                    rms_z_mg INTEGER NOT NULL, overrun_events INTEGER NOT NULL,
                    first_received_at REAL NOT NULL, last_received_at REAL NOT NULL,
                    reception_count INTEGER NOT NULL DEFAULT 1,
                    PRIMARY KEY(device_id,session,seq)
                );
                CREATE TABLE IF NOT EXISTS receptions(
                    id INTEGER PRIMARY KEY,
                    device_id TEXT NOT NULL, session TEXT NOT NULL,
                    seq INTEGER NOT NULL, received_at REAL NOT NULL,
                    duplicate INTEGER NOT NULL, radio TEXT NOT NULL,
                    FOREIGN KEY(device_id,session,seq)
                        REFERENCES summaries(device_id,session,seq)
                );
                CREATE INDEX IF NOT EXISTS reception_identity
                    ON receptions(device_id,session,seq,id);
                CREATE TABLE IF NOT EXISTS sample_bursts(
                    device_id TEXT NOT NULL, session TEXT NOT NULL,
                    seq INTEGER NOT NULL CHECK(seq BETWEEN 0 AND 4294967295),
                    digest TEXT NOT NULL, start_seq INTEGER NOT NULL,
                    captured_ms INTEGER NOT NULL, odr INTEGER NOT NULL,
                    sample_count INTEGER NOT NULL, sensor_ok INTEGER NOT NULL,
                    overrun_events INTEGER NOT NULL, xyz_raw BLOB NOT NULL,
                    first_received_at REAL NOT NULL, last_received_at REAL NOT NULL,
                    reception_count INTEGER NOT NULL DEFAULT 1,
                    PRIMARY KEY(device_id,session,seq)
                );
                CREATE TABLE IF NOT EXISTS sample_receptions(
                    id INTEGER PRIMARY KEY,
                    device_id TEXT NOT NULL, session TEXT NOT NULL,
                    seq INTEGER NOT NULL, received_at REAL NOT NULL,
                    duplicate INTEGER NOT NULL, radio TEXT NOT NULL,
                    FOREIGN KEY(device_id,session,seq)
                        REFERENCES sample_bursts(device_id,session,seq)
                );
                CREATE INDEX IF NOT EXISTS sample_reception_identity
                    ON sample_receptions(device_id,session,seq,id);
            """)
        except Exception:
            self.db.close()
            raise

    def _registered_key(self, device_id):
        # Open a fresh read-only snapshot for every frame: disabled devices and
        # rotated keys take effect without restarting the radio receiver.
        uri = self.fleet_db.as_uri() + "?mode=ro"
        fleet = sqlite3.connect(uri, uri=True, timeout=5)
        try:
            row = fleet.execute(
                "SELECT token,enabled FROM devices WHERE id=?", (device_id,)
            ).fetchone()
        finally:
            fleet.close()
        if row is None or row[1] != 1:
            raise ValueError("device_not_registered_or_disabled")
        _token_bytes(row[0])
        return row[0]

    def accept(self, frame, radio, received_at=None):
        if not isinstance(frame, (bytes, bytearray, memoryview)) or len(frame) < 4:
            raise ValueError("invalid_data_length")
        samples = frame[3] == SAMPLES_TYPE
        frame = _frame_bytes(frame, SAMPLES_BYTES if samples else DATA_BYTES)
        device_id, session, seq = _header(frame, SAMPLES_TYPE if samples else DATA_TYPE)
        token = self._registered_key(device_id)
        decoded = decode_samples(frame, token) if samples else decode_data(frame, token)
        metadata = _radio_metadata(radio)
        at = time.time() if received_at is None else received_at
        if (isinstance(at, bool) or not isinstance(at, (int, float))
                or not 0 <= at <= 253402300799 or not math.isfinite(at)):
            raise ValueError("invalid_received_at")
        at = float(at)
        hashed = hashlib.sha256(frame).hexdigest()
        identity = (device_id, session, seq)
        table = "sample_bursts" if samples else "summaries"
        other = "summaries" if samples else "sample_bursts"
        receptions = "sample_receptions" if samples else "receptions"
        with self.lock:
            self.db.execute("BEGIN IMMEDIATE")
            try:
                old = self.db.execute(
                    f"SELECT * FROM {table} WHERE device_id=? AND session=? AND seq=?",
                    identity,
                ).fetchone()
                if self.db.execute(
                    f"SELECT 1 FROM {other} WHERE device_id=? AND session=? AND seq=?",
                    identity,
                ).fetchone():
                    raise ValueError("message_identity_conflict")
                duplicate = old is not None
                if duplicate:
                    if old["digest"] != hashed:
                        raise ValueError("message_identity_conflict")
                    self.db.execute(
                        f"UPDATE {table} SET reception_count=reception_count+1, "
                        "last_received_at=? WHERE device_id=? AND session=? AND seq=?",
                        (at,) + identity,
                    )
                else:
                    # Each scalar MAX can seek to the end of its
                    # (device_id, session, seq) primary-key index. Combining
                    # every prior sequence via UNION ALL would scan an entire
                    # session before each ACK as the raw archive grows.
                    last = self.db.execute(
                        "SELECT MAX("
                        "COALESCE((SELECT MAX(seq) FROM summaries "
                        "WHERE device_id=? AND session=?),-1),"
                        "COALESCE((SELECT MAX(seq) FROM sample_bursts "
                        "WHERE device_id=? AND session=?),-1))",
                        (device_id, session, device_id, session),
                    ).fetchone()[0]
                    if seq <= last:
                        raise ValueError("unseen_backward_sequence")
                    if samples:
                        self.db.execute(
                            "INSERT INTO sample_bursts(device_id,session,seq,digest,start_seq,"
                            "captured_ms,odr,sample_count,sensor_ok,overrun_events,xyz_raw,"
                            "first_received_at,last_received_at) "
                            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                            identity + (hashed, decoded["start_seq"], decoded["captured_ms"],
                                        decoded["odr"], decoded["sample_count"],
                                        int(decoded["sensor_ok"]), decoded["overrun_events"],
                                        frame[38:-TAG_BYTES], at, at),
                        )
                    else:
                        self.db.execute(
                            "INSERT INTO summaries(device_id,session,seq,digest,captured_ms,"
                            "end_seq,odr,sensor_ok,features_valid,rms_x_mg,rms_y_mg,rms_z_mg,"
                            "overrun_events,first_received_at,last_received_at) "
                            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                            identity + (hashed, decoded["captured_ms"], decoded["end_seq"],
                                        decoded["odr"], int(decoded["sensor_ok"]),
                                        int(decoded["features_valid"]), *decoded["rms_mg"],
                                        decoded["overrun_events"], at, at),
                        )
                self.db.execute(
                    f"INSERT INTO {receptions}(device_id,session,seq,received_at,duplicate,radio) "
                    "VALUES(?,?,?,?,?,?)",
                    identity + (at, int(duplicate), json.dumps(
                        metadata, separators=(",", ":"), allow_nan=False)),
                )
                self.db.commit()
            except Exception:
                self.db.rollback()
                raise
            # This boundary matters: callers must never receive an ACK if any
            # insert/update or the durable commit above failed.
            ack = make_ack(frame, token)
        visible = {k: v for k, v in decoded.items()
                   if k not in ("device_id", "session", "seq", "xyz_raw")}
        result = {"device_id": device_id, "session": session, "seq": seq,
                  "duplicate": duplicate, "ack_hex": ack.hex()}
        result["sample_burst" if samples else "summary"] = visible
        return result

    def status(self):
        """Return durable counts and latest summaries/radio diagnostics, no keys."""
        with self.lock:
            counts = self.db.execute(
                "SELECT COUNT(*) AS receptions, COALESCE(SUM(duplicate),0) AS duplicates, "
                "MAX(received_at) AS last_received_at FROM receptions"
            ).fetchone()
            unique = self.db.execute("SELECT COUNT(*) FROM summaries").fetchone()[0]
            devices = []
            for totals in self.db.execute(
                "SELECT device_id,COUNT(*) AS unique_messages,"
                "SUM(reception_count) AS receptions FROM summaries GROUP BY device_id "
                "ORDER BY device_id"
            ).fetchall():
                device_id = totals["device_id"]
                latest = self.db.execute(
                    "SELECT * FROM summaries WHERE device_id=? ORDER BY rowid DESC LIMIT 1",
                    (device_id,),
                ).fetchone()
                reception = self.db.execute(
                    "SELECT received_at,radio FROM receptions WHERE device_id=? "
                    "AND session=? AND seq=? ORDER BY id DESC LIMIT 1",
                    (device_id, latest["session"], latest["seq"]),
                ).fetchone()
                devices.append({
                    "device_id": device_id,
                    "unique_messages": totals["unique_messages"],
                    "receptions": totals["receptions"],
                    "duplicates": totals["receptions"] - totals["unique_messages"],
                    "latest": {"session": latest["session"], "seq": latest["seq"],
                               "received_at": reception["received_at"],
                               "summary": _summary(latest),
                               "radio": json.loads(reception["radio"])},
                })
            sample_counts = self.db.execute(
                "SELECT COUNT(*) AS bursts,COALESCE(SUM(sample_count),0) AS readings "
                "FROM sample_bursts"
            ).fetchone()
            sample_receptions = self.db.execute(
                "SELECT COUNT(*) AS receptions,COALESCE(SUM(duplicate),0) AS duplicates "
                "FROM sample_receptions"
            ).fetchone()
            sample_devices = []
            for latest in self.db.execute(
                "SELECT b.* FROM sample_bursts b INNER JOIN "
                "(SELECT device_id,MAX(rowid) AS latest_id FROM sample_bursts "
                "GROUP BY device_id) t ON b.rowid=t.latest_id"
            ).fetchall():
                reception = self.db.execute(
                    "SELECT radio FROM sample_receptions WHERE device_id=? "
                    "AND session=? AND seq=? ORDER BY id DESC LIMIT 1",
                    (latest["device_id"], latest["session"], latest["seq"]),
                ).fetchone()
                sample_devices.append({
                    "device_id": latest["device_id"], "session": latest["session"],
                    "seq": latest["seq"], "start_seq": latest["start_seq"],
                    "end_seq": latest["start_seq"] + latest["sample_count"] - 1,
                    "sample_count": latest["sample_count"], "odr": latest["odr"],
                    "first_received_at": latest["first_received_at"],
                    "radio": json.loads(reception["radio"]),
                })
            return {"protocol": "vkr-lora-link-v1", "unique_messages": unique,
                     "receptions": counts["receptions"],
                    "duplicates": counts["duplicates"],
                    "last_received_at": counts["last_received_at"],
                     "devices": devices, "sample_bursts": sample_counts["bursts"],
                     "sample_readings": sample_counts["readings"],
                     "sample_receptions": sample_receptions["receptions"],
                     "sample_duplicates": sample_receptions["duplicates"],
                     "sample_devices": sample_devices}

    def close(self):
        with self.lock:
            self.db.close()

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()
