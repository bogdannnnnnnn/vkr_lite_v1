"""Read-only UI projection of the authenticated compact-radio archive.

This is deliberately separate from full DSP ingestion: a radio RMS snapshot
does not contain samples, spectra, or a classifier result.
"""

import json
import math
from pathlib import Path
import re
import sqlite3
import time


FRESHNESS_SECONDS = 180
HISTORY_POINT_LIMIT = 2000
_RADIO_FIELDS = {
    "frequency_hz", "sf", "bandwidth_hz", "cr", "snr_db",
    "freq_offset_hz", "rssic_uncalibrated", "rssis_uncalibrated",
}


def _integer(row, name, low=0, high=4294967295):
    value = row[name]
    if type(value) is not int or not low <= value <= high:
        raise ValueError("invalid archive integer")
    return value


def _timestamp(value):
    if not isinstance(value, (int, float)) or not math.isfinite(value) or value <= 0:
        raise ValueError("invalid archive timestamp")
    return float(value)


def _project(row, radio_text, now):
    session = row["session"]
    if not isinstance(session, str) or not re.fullmatch(r"[0-9a-f]{16}", session):
        raise ValueError("invalid archive session")
    received_at = _timestamp(row["first_received_at"])
    last_received_at = _timestamp(row["last_received_at"])
    odr = _integer(row, "odr")
    if odr not in (100, 800):
        raise ValueError("invalid archive ODR")
    rms_mg = [_integer(row, "rms_" + axis + "_mg", high=65535) for axis in "xyz"]
    radio = {}
    try:
        raw_radio = json.loads(radio_text) if radio_text else {}
        if isinstance(raw_radio, dict):
            for key in _RADIO_FIELDS:
                value = raw_radio.get(key)
                if type(value) in (int, float) and math.isfinite(value):
                    radio[key] = value
            if raw_radio.get("crc_ok") is True:
                radio["crc_ok"] = True
    except (ValueError, TypeError):
        pass
    age = now - received_at
    return {
        "session": session,
        "seq": _integer(row, "seq"),
        # Retransmissions can update RF diagnostics but cannot make old data fresh.
        "received_at": received_at,
        "last_received_at": last_received_at,
        "age": age,
        "online": 0 <= age < FRESHNESS_SECONDS,
        "receptions": _integer(row, "reception_count", low=1, high=2**63 - 1),
        "summary": {
            "captured_ms": _integer(row, "captured_ms"),
            "end_seq": _integer(row, "end_seq"),
            "odr": odr,
            "sensor_ok": bool(_integer(row, "sensor_ok", high=1)),
            "features_valid": bool(_integer(row, "features_valid", high=1)),
            "rms_mg": rms_mg,
            "rms_g": [value / 1000.0 for value in rms_mg],
            "overrun_events": _integer(row, "overrun_events"),
        },
        "radio": radio,
    }


def read_lora_summaries(path, device_ids, now=None):
    """Return only requested registered devices; never create or modify a DB.

    A missing/busy/broken optional radio archive must not take the fleet offline.
    The writer already authenticated these summaries before committing them.
    """
    ids = tuple(device_ids)
    if not ids:
        return {}
    now = time.time() if now is None else now
    result = {}
    db = None
    try:
        uri = Path(path).expanduser().resolve().as_uri() + "?mode=ro"
        db = sqlite3.connect(uri, uri=True, timeout=0.1)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA query_only=ON")
        db.execute("BEGIN")
        for device_id in ids:
            # Insertion order follows accepted messages, even after a reboot
            # starts a new session and resets the packet sequence to zero.
            row = db.execute(
                "SELECT session,seq,captured_ms,end_seq,odr,sensor_ok,features_valid,"
                "rms_x_mg,rms_y_mg,rms_z_mg,overrun_events,first_received_at,"
                "last_received_at,reception_count FROM summaries "
                "WHERE device_id=? ORDER BY rowid DESC LIMIT 1", (device_id,),
            ).fetchone()
            if row is None:
                continue
            reception = db.execute(
                "SELECT radio FROM receptions WHERE device_id=? AND session=? "
                "AND seq=? ORDER BY id DESC LIMIT 1",
                (device_id, row["session"], row["seq"]),
            ).fetchone()
            try:
                result[device_id] = _project(row, reception[0] if reception else None, now)
            except (ValueError, TypeError, OverflowError):
                continue
    except (OSError, sqlite3.Error, ValueError):
        return {}
    finally:
        if db is not None:
            db.close()
    return result


def read_lora_history(path, device_id, start, end):
    """Exact unique RMS snapshots, timed by first receipt rather than capture UTC.

    Limit output explicitly instead of averaging away peaks. Invalid sensor
    windows remain null points, and sequence/session/time gaps break the line.
    """
    if (not math.isfinite(start) or not math.isfinite(end)
            or start < 0 or not 0 < end - start <= 90 * 86400):
        raise ValueError("Период LoRa должен быть больше нуля и не более 90 дней")
    result = {
        "available": False, "timestamp_semantics": "received_at",
        "start": start, "end": end, "points": [], "total_points": 0,
        "returned_points": 0, "limit": HISTORY_POINT_LIMIT,
        "truncated": False, "skipped_invalid": 0,
    }
    db = None
    try:
        uri = Path(path).expanduser().resolve().as_uri() + "?mode=ro"
        db = sqlite3.connect(uri, uri=True, timeout=0.1)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA query_only=ON")
        db.execute("BEGIN")
        params = (device_id, start, end)
        where = "WHERE device_id=? AND first_received_at>=? AND first_received_at<=?"
        total = db.execute("SELECT COUNT(*) FROM summaries " + where, params).fetchone()[0]
        rows = db.execute(
            "SELECT session,seq,captured_ms,end_seq,odr,sensor_ok,features_valid,"
            "rms_x_mg,rms_y_mg,rms_z_mg,overrun_events,first_received_at,"
            "last_received_at,reception_count FROM summaries " + where +
            " ORDER BY first_received_at DESC,session DESC,seq DESC LIMIT ?",
            params + (HISTORY_POINT_LIMIT,),
        ).fetchall()
        result.update(available=True, total_points=total,
                      truncated=total > HISTORY_POINT_LIMIT)
        previous = None
        invalid_gap = False
        for row in reversed(rows):
            try:
                item = _project(row, None, end)
            except (ValueError, TypeError, OverflowError):
                result["skipped_invalid"] += 1
                invalid_gap = True
                continue
            summary = item["summary"]
            valid = summary["sensor_ok"] and summary["features_valid"]
            reason = None
            if invalid_gap:
                reason = "invalid_record"
            elif previous is None:
                reason = "truncated" if result["truncated"] else "range_start"
            elif item["session"] != previous["session"]:
                reason = "session_change"
            elif item["seq"] != previous["seq"] + 1:
                reason = "sequence_gap"
            elif item["received_at"] - previous["received_at"] > FRESHNESS_SECONDS:
                reason = "time_gap"
            elif previous["rms_g"] is None:
                reason = "invalid_summary"
            if not valid:
                reason = "invalid_summary"
            point = {
                "received_at": item["received_at"], "session": item["session"],
                "seq": item["seq"], "rms_g": summary["rms_g"] if valid else None,
                "sensor_ok": summary["sensor_ok"],
                "features_valid": summary["features_valid"], "odr": summary["odr"],
                "break_before": reason is not None, "gap_reason": reason,
            }
            result["points"].append(point)
            previous = point
            invalid_gap = False
        result["returned_points"] = len(result["points"])
    except (OSError, sqlite3.Error, ValueError):
        # Do not expose DB paths, SQL, arbitrary archive contents, or credentials.
        result.update(available=False, error="archive_unavailable", points=[],
                      total_points=0, returned_points=0, truncated=False,
                      skipped_invalid=0)
    finally:
        if db is not None:
            db.close()
    return result
