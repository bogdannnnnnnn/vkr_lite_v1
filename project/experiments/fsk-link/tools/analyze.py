#!/usr/bin/env python3
"""Reconcile offline SX1262 link captures before making RF loss claims."""

import argparse
import csv
import hashlib
import json
import math
import re
import struct
from collections import Counter, defaultdict
from pathlib import Path
from statistics import mean


XYZ_BYTES = 9600
XYZ_SAMPLE = struct.Struct("<hhh")
ENERGY_FIELDS = ("sleep_us", "gpio_wakes", "timer_wakes")
SERVICE_FIELDS = ("fifo_overruns", "max_service_us", "acquire_us")
OPTIONAL_COUNTERS = (
    "rx_unique", "rx_errors", "rx_invalid", "rx_crc", "acks_sent", "acks_received",
    "ack_timeouts", "ack_duty_skips", "tx_failed", "deadline_misses", "input_drops",
)
SAMPLE_FIELDS = (
    "index", "seq", "source_x", "source_y", "source_z",
    "tx_x", "tx_y", "tx_z", "rx_x", "rx_y", "rx_z",
    "source_state", "tx_state", "rx_state",
)


def _integer(value, minimum=0):
    return type(value) is int and value >= minimum


def _number(value):
    try:
        return type(value) in (int, float) and math.isfinite(value)
    except OverflowError:
        return False


def _sha256(value):
    return isinstance(value, str) and re.fullmatch(r"[a-fA-F0-9]{64}", value) is not None


def _manifest(path, issue):
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        issue("manifest", f"cannot read {path.name}: {exc}")
        return {}
    if not isinstance(data, dict):
        issue("manifest", "manifest must be an object")
        return {}
    validators = {
        "run_id": _integer,
        "tx_node": lambda v: _integer(v) or isinstance(v, str) and bool(v),
        "rx_node": lambda v: _integer(v) or isinstance(v, str) and bool(v),
        "rate": lambda v: _integer(v, 1),
        "payload": lambda v: _integer(v, 1),
        "count": lambda v: _integer(v, 1),
        "mode": lambda v: v in ("syn", "xyz"),
        "sleep": lambda v: v in ("awake", "light"),
        "ack": lambda v: type(v) in (int, bool) and v in (0, 1),
        "factor": lambda v: isinstance(v, str) and bool(v) or _number(v),
        "firmware_sha256": _sha256,
        "topology": lambda v: v == "sx1262-pair",
        "status": lambda v: v in ("complete", "partial"),
    }
    clean = {}
    for field, validator in validators.items():
        value = data.get(field)
        if validator(value):
            clean[field] = (
                value.lower() if field == "firmware_sha256"
                else int(value) if field == "ack" else value
            )
        else:
            issue("manifest", f"missing or invalid {field}")
    if clean.get("tx_node") is not None and clean.get("tx_node") == clean.get("rx_node"):
        issue("manifest", "sender and receiver must be distinct nodes")
    if clean.get("mode") == "xyz" and (
        clean.get("payload") not in (48, 96, 192)
        or clean.get("count", 0) * clean["payload"] != XYZ_BYTES
    ):
        issue("manifest", "XYZ must cover all 9600 bytes in fixed-size blocks")
    if clean.get("status") == "partial":
        issue("partial", "manifest marks the run partial")
    optional_metadata = {
        "band_hz": lambda v: _integer(v, 1),
        "profile": lambda v: isinstance(v, str) and bool(v.strip()),
        "antenna": lambda v: isinstance(v, str) and bool(v.strip()),
        "separation_cm": lambda v: _number(v) and v > 0,
    }
    for field, validator in optional_metadata.items():
        if field in data:
            if validator(data[field]):
                clean[field] = data[field]
            else:
                issue("manifest", f"invalid {field}")
    if {"raw_sha256", "capture_role", "capture_sources", "endpoints", "devices"} & data.keys():
        hashes = data.get("raw_sha256")
        clean["raw_sha256"] = {}
        for name in ("tx.jsonl", "rx.jsonl"):
            digest = hashes.get(name) if isinstance(hashes, dict) else None
            if _sha256(digest):
                clean["raw_sha256"][name] = digest.lower()
            else:
                issue("archive", f"sealed manifest missing valid SHA-256 for {name}")
    return clean


def _archive(path, side, manifest, issue):
    records = defaultdict(list)
    node = manifest.get(f"{side}_node")
    expected_run = manifest.get("run_id")
    allowed = {"info", "ready", "end", side, "error", "crc"}
    if side == "tx":
        allowed.update(("start", "source", "ack"))
    digest = hashlib.sha256()
    declared_hash = manifest.get("raw_sha256", {}).get(path.name)
    verified = None if "raw_sha256" not in manifest else False
    try:
        with path.open("rb") as stream:
            for line, raw in enumerate(stream, 1):
                digest.update(raw)
                if not raw.strip():
                    continue
                where = f"{path.name}:{line}"
                try:
                    event = json.loads(raw)
                except ValueError:
                    issue("archive", f"{where}: malformed JSON")
                    continue
                if not isinstance(event, dict) or not isinstance(event.get("event"), str):
                    issue("archive", f"{where}: expected an event object")
                    continue
                kind = event["event"]
                if kind not in allowed:
                    issue("archive", f"{where}: unexpected {kind!r} event on {side}")
                    continue
                if (kind in ("info", "ready") or "node" in event) and (
                    type(event.get("node")) is not type(node) or event.get("node") != node
                ):
                    issue("archive", f"{where}: unexpected node on {side}")
                    continue
                if kind != "info" and (kind not in ("error", "crc") or "run_id" in event):
                    if not _integer(event.get("run_id")) or event["run_id"] != expected_run:
                        issue("archive", f"{where}: missing or foreign run ID")
                        continue
                if kind == "ready":
                    for field in ("rate", "payload", "count", "mode", "sleep", "ack", "factor"):
                        if field in event and event[field] != manifest.get(field):
                            issue("archive", f"{where}: ready.{field} differs from manifest")
                    if "role" in event and event["role"] != side.upper():
                        issue("archive", f"{where}: ready.role differs from capture side")
                records[kind].append((line, event))
        if declared_hash is not None:
            verified = digest.hexdigest() == declared_hash
            if not verified:
                issue("archive", f"{path.name}: archive SHA-256 differs from sealed manifest")
    except OSError as exc:
        issue("archive", f"cannot read {path.name}: {exc}")
    for kind in ("info", "ready", "end", *(("start",) if side == "tx" else ())):
        if len(records[kind]) != 1:
            issue("archive", f"{side}: expected exactly one {kind}, found {len(records[kind])}")
    for _, event in records["error"]:
        issue("device_error", f"{side}: {event!r}")
    return records, verified


def _frame_records(records, kind, manifest, issue):
    frames = {}
    duplicates = 0
    for line, event in records[kind]:
        seq, attempt = event.get("seq"), event.get("attempt")
        length, data = event.get("n"), event.get("hex")
        valid = (
            _integer(seq) and seq < manifest.get("count", 0)
            and (kind == "source" or _integer(attempt, 1))
            and _integer(event.get("t_us"))
            and _integer(length, 1) and length == manifest.get("payload")
            and isinstance(data, str) and len(data) == length * 2
            and re.fullmatch(r"[a-fA-F0-9]+", data) is not None
            and (kind == "source" or _integer(event.get("air_us"), int(kind == "tx")))
            and (kind != "rx" or _number(event.get("rssi")))
        )
        if not valid:
            issue("archive", f"{kind} line {line}: malformed frame")
            continue
        key = seq if kind == "source" else (seq, attempt)
        if key in frames:
            duplicates += 1
            issue("archive", f"{kind} line {line}: duplicate record {key}")
            continue
        frames[key] = (line, event, bytes.fromhex(data))
    return frames, duplicates


def _one(records, kind):
    return records[kind][0] if len(records[kind]) == 1 else (None, {})


def _bounds(records, side, issue):
    ready_line, ready = _one(records, "ready")
    info_line, _ = _one(records, "info")
    end_line, end = _one(records, "end")
    start_line, start = _one(records, "start")
    if (info_line and ready_line and info_line >= ready_line) or (
        ready_line and end_line and ready_line >= end_line
    ):
        issue("archive", f"{side}: invalid info/ready/end order")
    end_us, start_us, ready_us = end.get("t_us"), start.get("t_us"), ready.get("t_us")
    if end_line and not _integer(end_us):
        issue("archive", f"{side}: missing or invalid end timestamp")
    if start_line and (
        not _integer(start_us) or ready_line and start_line <= ready_line
        or end_line and start_line >= end_line
        or _integer(end_us) and start_us >= end_us
    ):
        issue("archive", f"{side}: start outside ready/end window")
    if "t_us" in ready and (
        not _integer(ready_us) or _integer(end_us) and ready_us >= end_us
        or _integer(start_us) and ready_us > start_us
    ):
        issue("archive", f"{side}: invalid ready timestamp")
    for kind in (side, "source", "ack", "crc"):
        for line, event in records[kind]:
            t_us = event.get("t_us")
            if (
                ready_line and line <= ready_line or end_line and line >= end_line
                or kind != "source" and start_line and line <= start_line
                or _integer(end_us) and _integer(t_us) and t_us > end_us
                or _integer(ready_us) and _integer(t_us) and t_us < ready_us
                or kind != "source" and _integer(start_us) and _integer(t_us) and t_us < start_us
            ):
                issue("archive", f"{side}: {kind} line {line} outside run window")
    if "reason" in end and end["reason"] not in (("complete",) if side == "tx" else ("stop", "complete")):
        issue("device_error", f"{side}: unexpected end reason {end['reason']!r}")
    return start_us, ready, end


def _check_counters(records, side, end, issue):
    for field, counted_side in (("tx_done", "tx"), ("rx_ok", "rx")):
        expected = len(records[counted_side]) if counted_side == side else 0
        value = end.get(field)
        if not _integer(value):
            issue("archive", f"{side}: missing or invalid end.{field}")
        elif value != expected:
            issue("archive", f"{side}: end.{field}={value}, archived={expected}")
    for field in ("log_drops", *ENERGY_FIELDS, *SERVICE_FIELDS, *OPTIONAL_COUNTERS):
        value = end.get(field)
        if not _integer(value) and (field == "log_drops" or field in end):
            issue("archive", f"{side}: missing or invalid end.{field}")
        elif value and field == "log_drops":
            issue("archive", f"{side}: device reports {value} dropped log records")
        elif value and field == "fifo_overruns":
            issue("device_error", f"{side}: device reports {value} FIFO overruns")
        elif value and field in ("tx_failed", "input_drops"):
            issue("device_error", f"{side}: device reports {field}={value}")
        elif value and field == "rx_errors":
            issue("device_error", f"{side}: non-CRC or unclassified receiver error(s): {value}")
    if _integer(end.get("rx_crc")) and end["rx_crc"] != len(records["crc"]):
        issue("archive", f"{side}: CRC counter disagrees with archive")
    if _integer(end.get("acks_received")) and end["acks_received"] != len(records["ack"]):
        issue("archive", f"{side}: ACK receipt counter disagrees with archive")
    return {
        field: end[field] if _integer(end.get(field)) else None
        for field in ("tx_done", "rx_ok", "log_drops", *ENERGY_FIELDS, *SERVICE_FIELDS, *OPTIONAL_COUNTERS)
    }


def _wilson(successes, trials):
    p = successes / trials
    z = 1.959963984540054  # two-sided 95% Wilson score interval
    normalizer = 1 + z * z / trials
    center = (p + z * z / (2 * trials)) / normalizer
    radius = z * math.sqrt((p * (1 - p) + z * z / (4 * trials)) / trials) / normalizer
    return [100 * max(0, center - radius), 100 * min(1, center + radius)]


def _time_elapsed(first, last):
    return last - first if _integer(first) and _integer(last) and last > first else None


def _radio_profile(tx_ready, rx_ready, issue):
    result = {}
    for field in ("hz", "bw_hz", "dev_hz", "air_us", "ack_air_us", "power_dbm"):
        tx_value, rx_value = tx_ready.get(field), rx_ready.get(field)
        if field in tx_ready or field in rx_ready:
            valid = type(tx_value) is int if field == "power_dbm" else _integer(tx_value, 1)
            if not valid or type(rx_value) is not int or tx_value != rx_value:
                issue("archive", f"ready.{field} missing, invalid, or differs between endpoints")
                continue
        result[field] = tx_value
    return result


def _write_samples(path, manifest, source, sent, received):
    with path.open("w", newline="", encoding="utf-8") as stream:
        writer = csv.writer(stream)
        writer.writerow(SAMPLE_FIELDS)
        if manifest.get("mode") != "xyz":
            return
        payload = manifest.get("payload")
        for index in range(XYZ_BYTES // XYZ_SAMPLE.size):
            seq, offset = (
                divmod(index * XYZ_SAMPLE.size, payload) if payload in (48, 96, 192)
                else (None, 0)
            )
            samples = [
                XYZ_SAMPLE.unpack_from(blocks[seq], offset) if seq in blocks else None
                for blocks in (source, sent, received)
            ]
            original = samples[0]
            states = [
                "missing" if sample is None else "present" if slot == 0
                else "unverified" if original is None
                else "match" if sample == original else "mismatch"
                for slot, sample in enumerate(samples)
            ]
            writer.writerow((index, seq, *(v for s in samples for v in (s or (None,) * 3)), *states))


def _first_payloads(frames):
    blocks = {}
    for (seq, _), (_, _, payload) in sorted(frames.items()):
        blocks.setdefault(seq, payload)
    return blocks


def _xyz_hash(blocks, payload):
    if payload not in (48, 96, 192) or len(blocks) != XYZ_BYTES // payload:
        return None
    data = b"".join(blocks[seq] for seq in range(XYZ_BYTES // payload)
                    if seq in blocks and len(blocks[seq]) == payload)
    return hashlib.sha256(data).hexdigest() if len(data) == XYZ_BYTES else None


def _write_summary(path, result):
    with path.open("w", newline="", encoding="utf-8") as stream:
        writer = csv.DictWriter(stream, fieldnames=list(result))
        writer.writeheader()
        writer.writerow({
            k: json.dumps(v, ensure_ascii=False) if isinstance(v, (list, dict)) else v
            for k, v in result.items()
        })


def analyze(run_dir: Path) -> dict:
    """Write derived CSVs and return a JSON-serializable run report."""
    run_dir = Path(run_dir)
    issues = []

    def issue(kind, detail):
        issues.append({"kind": kind, "detail": detail})

    manifest = _manifest(run_dir / "manifest.json", issue)
    tx_events, tx_verified = _archive(run_dir / "tx.jsonl", "tx", manifest, issue)
    rx_events, rx_verified = _archive(run_dir / "rx.jsonl", "rx", manifest, issue)
    start_us, tx_ready, tx_end = _bounds(tx_events, "tx", issue)
    _, rx_ready, rx_end = _bounds(rx_events, "rx", issue)
    profile = _radio_profile(tx_ready, rx_ready, issue)
    if profile.get("hz") is not None and "band_hz" in manifest and profile["hz"] != manifest["band_hz"]:
        issue("archive", "ready.hz differs from manifest band_hz")
    tx_counters = _check_counters(tx_events, "tx", tx_end, issue)
    rx_counters = _check_counters(rx_events, "rx", rx_end, issue)
    tx, tx_record_duplicates = _frame_records(tx_events, "tx", manifest, issue)
    rx, rx_record_duplicates = _frame_records(rx_events, "rx", manifest, issue)
    source, _ = _frame_records(tx_events, "source", manifest, issue)
    originals = {seq: data for seq, (_, _, data) in source.items()}
    tx_payloads, rx_payloads = _first_payloads(tx), _first_payloads(rx)
    mode, count, payload = (manifest.get(key) for key in ("mode", "count", "payload"))
    if mode == "syn" and tx_events["source"]:
        issue("archive", "synthetic run contains XYZ source records")
    if mode == "xyz" and len(source) != count:
        issue("archive", "XYZ source records do not cover every intended block")
    if count is not None and len(tx_payloads) != count:
        issue("archive", "TxDone records do not cover every intended sequence")

    def expected(seq):
        if mode == "syn":
            return bytes((manifest["run_id"] + seq * 31 + i * 17) & 255 for i in range(payload))
        return originals.get(seq)

    attempts = defaultdict(list)
    mismatches = Counter()
    for (seq, attempt), (line, event, data) in sorted(tx.items()):
        attempts[seq].append((attempt, event["t_us"]))
        if profile.get("air_us") is not None and event["air_us"] != profile["air_us"]:
            issue("archive", f"TX airtime differs from ready at seq={seq}, attempt={attempt}")
        reference = expected(seq)
        if reference is not None and data != reference:
            mismatches["tx"] += 1
            issue("payload", f"TX payload differs from original at seq={seq}, attempt={attempt}")
        if mode == "xyz" and seq in source and (
            source[seq][0] >= line or source[seq][1]["t_us"] > event["t_us"]
        ):
            issue("archive", f"source for seq={seq} was not recorded before transmission")
    for seq, values in attempts.items():
        if any(attempt != index for index, (attempt, _) in enumerate(values, 1)) or any(
            before[1] >= after[1] for before, after in zip(values, values[1:])
        ):
            issue("archive", f"seq={seq}: attempts are missing or out of order")
        if manifest.get("ack") == 0 and len(values) > 1:
            issue("archive", f"seq={seq}: retry in a no-ACK run")

    matched = defaultdict(list)
    orphan_rx = 0
    for (seq, attempt), (_, event, data) in rx.items():
        key = (seq, attempt)
        reference = expected(seq)
        wrong = reference is not None and data != reference
        if key not in tx:
            orphan_rx += 1
            issue("orphan_rx", f"RX has no corresponding TxDone at seq={seq}, attempt={attempt}")
        elif data != tx[key][2]:
            wrong = True
        if wrong:
            mismatches["rx"] += 1
            issue("payload", f"RX payload differs from original or TX at seq={seq}, attempt={attempt}")
        elif key in tx and reference is not None:
            matched[seq].append((attempt, event))

    good_acks = []
    ignored_acks = 0
    for line, event in tx_events["ack"]:
        seq, t_us = event.get("seq"), event.get("t_us")
        active_attempt = max(
            (attempt for attempt, sent_us in attempts.get(seq, [])
             if tx[seq, attempt][0] < line and sent_us <= t_us),
            default=None,
        ) if _integer(seq) and _integer(t_us) else None
        ack_attempt = event.get("attempt", active_attempt)
        if (manifest.get("ack") == 1 and _integer(ack_attempt, 1)
                and ack_attempt == active_attempt
                and any(attempt == ack_attempt for attempt, _ in matched.get(seq, []))):
            good_acks.append((seq, t_us))
        else:
            ignored_acks += 1

    airtime = sum(event["air_us"] for _, event, _ in tx.values())
    last_tx = max((event["t_us"] for _, event, _ in tx.values()), default=None)
    if _integer(start_us) and last_tx is not None and airtime > last_tx - start_us:
        issue("archive", "sum of TX airtime exceeds sender TxDone window")
    for side, counters, blocks in (("tx", tx_counters, {}), ("rx", rx_counters, rx_payloads)):
        if counters["rx_unique"] is not None and counters["rx_unique"] != len(blocks):
            issue("archive", f"{side}: unique RX counter disagrees with archive")
    acks_sent = rx_counters["acks_sent"]
    if acks_sent is not None and (
        not len(tx_events["ack"]) <= acks_sent <= len(rx_events["rx"])
        or (manifest.get("ack") == 0 and acks_sent)
    ):
        issue("archive", "receiver ACK transmit counter contradicts the captured run")
    ack_airtime = (
        0 if manifest.get("ack") == 0 or acks_sent == 0
        else acks_sent * profile["ack_air_us"]
        if acks_sent is not None and profile.get("ack_air_us") is not None else None
    )
    total_airtime = airtime + ack_airtime if ack_airtime is not None else None
    ready_windows = {}
    for side, ready, end, counters in (
        ("tx", tx_ready, tx_end, tx_counters), ("rx", rx_ready, rx_end, rx_counters)
    ):
        duration = _time_elapsed(ready.get("t_us"), end.get("t_us"))
        ready_windows[side] = duration
        if duration and counters["sleep_us"] is not None and counters["sleep_us"] > duration:
            issue("archive", f"{side}: sleep time exceeds ready-to-end window")
    complete = not issues
    acked = set()
    confirmed_end = None
    for seq, t_us in sorted(good_acks, key=lambda pair: pair[1]):
        acked.add(seq)
        if len(acked) == count and confirmed_end is None:
            confirmed_end = t_us
    wall_us = _time_elapsed(start_us, tx_end.get("t_us")) if complete else None
    confirmed_us = _time_elapsed(start_us, confirmed_end) if complete else None
    tx_count, rx_count, rx_unique = len(tx), len(rx), len(matched)
    tx_unique = len(tx_payloads)
    unique_bits = rx_unique * (payload or 0) * 8
    attempted_bits = tx_count * (payload or 0) * 8
    rssi = [event["rssi"] for _, event, _ in rx.values()]
    first_tx = min((event["t_us"] for _, event, _ in tx.values()), default=None)
    first_rx = min((event["t_us"] for _, event, _ in rx.values()), default=None)
    source_hash = _xyz_hash(originals, payload) if mode == "xyz" else None
    tx_hash = _xyz_hash(tx_payloads, payload) if mode == "xyz" else None
    rx_hash = _xyz_hash(rx_payloads, payload) if mode == "xyz" else None
    result = {
        **manifest,
        "raw_hashes_verified": (
            tx_verified and rx_verified if "raw_sha256" in manifest else None
        ),
        "integrity_ok": complete,
        "loss_classification": (
            ("rf_loss" if rx_unique < tx_unique else "no_rf_loss") if complete
            else "untrusted_capture"
        ),
        "issue_counts": dict(Counter(entry["kind"] for entry in issues)),
        "issues": issues,
        "tx_records": len(tx_events["tx"]),
        "rx_records": len(rx_events["rx"]),
        "tx_attempts": tx_count,
        "tx_unique": tx_unique,
        "rx_unique_observed": len(rx_payloads),
        "rx_unique_matched": rx_unique,
        "rf_lost": tx_unique - rx_unique if complete else None,
        "pdr_percent": 100 * rx_unique / tx_unique if complete else None,
        "pdr_wilson_95_percent": _wilson(rx_unique, tx_unique) if complete else None,
        "tx_retries": sum(attempt > 1 for _, attempt in tx),
        "rx_duplicates": rx_count - len(rx_payloads),
        "tx_duplicate_records": tx_record_duplicates,
        "rx_duplicate_records": rx_record_duplicates,
        "rx_orphans": orphan_rx,
        "tx_payload_mismatches": mismatches["tx"],
        "rx_payload_mismatches": mismatches["rx"],
        "tx_crc_events": len(tx_events["crc"]),
        "rx_crc_events": len(rx_events["crc"]),
        "rssi_dbm": {"min": min(rssi), "mean": mean(rssi), "max": max(rssi)} if rssi else None,
        "ack_events": len(tx_events["ack"]),
        "ack_unique_matched": len(acked),
        "ack_events_ignored": ignored_acks,
        "observed_tx_airtime_us": airtime,
        "data_tx_airtime_us": airtime if complete else None,
        "ack_tx_airtime_us": ack_airtime if complete else None,
        "total_airtime_us": total_airtime if complete else None,
        "sender_wall_us": wall_us,
        "sender_wall_basis": "start_to_end" if wall_us is not None else None,
        "confirmed_window_us": confirmed_us,
        "phy_bps": manifest.get("rate"),
        "radio_profile": profile,
        "tx_payload_data_airtime_bps": attempted_bits * 1_000_000 / airtime if complete else None,
        "delivered_payload_data_airtime_bps": unique_bits * 1_000_000 / airtime if complete else None,
        "delivered_payload_total_airtime_bps": (
            unique_bits * 1_000_000 / total_airtime if complete and total_airtime else None
        ),
        "delivered_payload_wall_bps": unique_bits * 1_000_000 / wall_us if wall_us else None,
        "confirmed_payload_wall_bps": unique_bits * 1_000_000 / confirmed_us if confirmed_us else None,
        "tx_first_packet_delay_us": _time_elapsed(start_us, first_tx) if complete else None,
        "rx_first_packet_delay_us": _time_elapsed(rx_ready.get("t_us"), first_rx) if complete else None,
        **{
            f"{side}_ready_to_end_us": ready_windows[side] if complete else None
            for side in ready_windows
        },
        **{
            f"{side}_sleep_fraction": counters["sleep_us"] / ready_windows[side]
            if complete and counters["sleep_us"] is not None and ready_windows[side] else None
            for side, counters in (("tx", tx_counters), ("rx", rx_counters))
        },
        "tx_current_ma": None,
        "rx_current_ma": None,
        "tx_energy_j": None,
        "rx_energy_j": None,
        "source_sha256": source_hash,
        "tx_sha256": tx_hash,
        "rx_sha256": rx_hash,
        "xyz_source_equals_tx": source_hash == tx_hash if source_hash and tx_hash else None,
        "xyz_source_equals_rx": source_hash == rx_hash if source_hash and rx_hash else None,
        **{f"tx_{k}": v for k, v in tx_counters.items()},
        **{f"rx_{k}": v for k, v in rx_counters.items()},
    }
    _write_samples(run_dir / "samples.csv", manifest, originals, tx_payloads, rx_payloads)
    _write_summary(run_dir / "summary.csv", result)
    return result


def compare(results):
    """Compare replicated confirmations and matched sleep/awake runs."""
    results = list(results)
    id_counts = Counter(row["run_id"] for row in results if "run_id" in row)
    duplicate_ids = sorted(run_id for run_id, count in id_counts.items() if count > 1)
    config = (
        "tx_node", "rx_node", "firmware_sha256", "factor", "payload", "rate",
        "band_hz", "profile", "antenna", "separation_cm", "radio_profile",
    )
    confirms = defaultdict(list)
    sleep_runs = defaultdict(lambda: defaultdict(list))
    xyz_runs = defaultdict(list)

    def condition(fields, key):
        labels = dict(zip(fields, key))
        labels["radio_profile"] = dict(labels["radio_profile"])
        return labels

    for row in results:
        if "run_id" not in row or id_counts[row["run_id"]] != 1:
            continue
        key = tuple(row.get(field) for field in config[:-1]) + (
            tuple(sorted(row["radio_profile"].items())),
        )
        if row.get("mode") == "xyz":
            xyz_runs[key + tuple(row.get(field) for field in ("sleep", "ack", "count"))].append(row)
        if not row["integrity_ok"]:
            continue
        if row["mode"] == "syn" and row["ack"] == 0 and row["count"] == 300:
            confirms[key + (row["sleep"],)].append(row)
        sleep_runs[key + (row["mode"], row["ack"], row["count"])][row["sleep"]].append(row)

    candidates = []
    highest = {}
    for key, rows in confirms.items():
        eligible = len(rows) >= 3 and all(row["pdr_percent"] >= 99 for row in rows)
        candidate = {
            **condition((*config, "sleep"), key),
            "eligible": eligible,
            "run_ids": sorted(row["run_id"] for row in rows),
            "minimum_pdr_percent": min(row["pdr_percent"] for row in rows),
            "minimum_wilson_lower_percent": min(row["pdr_wilson_95_percent"][0] for row in rows),
        }
        candidates.append(candidate)
        if eligible:
            direction = key[:2]
            previous = highest.get(direction)
            if previous is None or candidate["rate"] > previous["max_confirmed_rate_bps"]:
                highest[direction] = {
                    "tx_node": direction[0], "rx_node": direction[1],
                    "max_confirmed_rate_bps": candidate["rate"], "conditions": [candidate],
                }
            elif candidate["rate"] == previous["max_confirmed_rate_bps"]:
                previous["conditions"].append(candidate)

    penalties = []
    metrics = (
        "pdr_percent", "delivered_payload_data_airtime_bps", "delivered_payload_total_airtime_bps",
        "delivered_payload_wall_bps", "sender_wall_us", "confirmed_window_us",
        *(f"{side}_{field}" for side in ("tx", "rx") for field in (
            *ENERGY_FIELDS, *SERVICE_FIELDS, "sleep_fraction", "first_packet_delay_us"
        )),
    )
    for key, profiles in sleep_runs.items():
        if not {"awake", "light"} <= profiles.keys():
            continue
        averages = {}
        for profile in ("awake", "light"):
            averages[profile] = {}
            for metric in metrics:
                values = [row[metric] for row in profiles[profile]]
                averages[profile][metric] = (
                    mean(values) if all(value is not None for value in values) else None
                )
        deltas = {
            metric: averages["light"][metric] - averages["awake"][metric]
            if None not in (averages["light"][metric], averages["awake"][metric]) else None
            for metric in metrics
        }
        penalties.append({
            **condition((*config, "mode", "ack", "count"), key),
            "run_ids": {profile: sorted(row["run_id"] for row in rows)
                        for profile, rows in profiles.items()},
            **averages, "light_minus_awake": deltas,
        })
    xyz_windows = []
    for key, rows in xyz_runs.items():
        valid = [row for row in rows if row["integrity_ok"]]
        matched = [row for row in valid if row["xyz_source_equals_rx"] is True]
        xyz_windows.append({
            **condition((*config, "sleep", "ack", "count"), key),
            "complete_valid_windows": len(valid),
            "hash_matched_windows": len(matched),
            "hash_match_fraction": len(matched) / len(valid) if valid else None,
            "complete_valid_run_ids": sorted(row["run_id"] for row in valid),
            "hash_matched_run_ids": sorted(row["run_id"] for row in matched),
            "partial_run_ids": sorted(row["run_id"] for row in rows if row.get("status") == "partial"),
            "invalid_run_ids": sorted(row["run_id"] for row in rows
                                      if not row["integrity_ok"] and row.get("status") != "partial"),
        })
    return {
        "confirmation_rule": "At least 3 independent clean 300-packet no-ACK synthetic runs, "
        "each with point PDR >= 99%; Wilson 95% bounds are reported, not thresholded.",
        "duplicate_run_ids_excluded": duplicate_ids,
        "confirmation_candidates": candidates,
        "max_confirmed_rate_by_direction": list(highest.values()),
        "sleep_penalties": penalties,
        "xyz_window_hash_matches": xyz_windows,
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("run_dir", type=Path, nargs="+", help="directory with manifest.json and raw JSONLs")
    parser.add_argument("--compare", action="store_true", help="include the comparative report for one or more runs")
    args = parser.parse_args(argv)
    for path in args.run_dir:
        if not path.is_dir():
            parser.error(f"not a directory: {path}")
    runs = [analyze(path) for path in args.run_dir]
    output = (
        {"runs": runs, "comparison": compare(runs)}
        if args.compare or len(runs) > 1 else runs[0]
    )
    print(json.dumps(output, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
