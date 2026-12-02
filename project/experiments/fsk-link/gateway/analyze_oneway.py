#!/usr/bin/env python3
"""Reconcile a sealed SX1262 TX capture with a Pi E106 RX-only archive.

Usage: python3 analyze_oneway.py TX_DIR HAL_DIR [--output-dir NEW_DIR [--samples]]
TX_DIR is from bench.py capture --role TX --gateway-rx; HAL_DIR is from
capture.py run with the same run ID. Output is JSON on stdout; optionally
create a new directory with summary JSON/CSV, packet CSV and XYZ samples CSV.
Exit 1 indicates an archive inconsistency, not RF loss. No hardware is used.
Allow enough listening time for duty pacing and coordination; an incomplete
XYZ archive does not yield a reconstructed RX hash.
"""

import argparse
from collections import defaultdict
import csv
import hashlib
import json
import math
from pathlib import Path
import re
import struct
import sys


# Also support executing this file directly from the gateway directory.
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
try:
    import tools.lbt_image as lbt_image
except ModuleNotFoundError as exc:
    if exc.name not in ("tools", "tools.lbt_image"):
        raise
    lbt_image = None  # Standalone copies can still analyze legacy runs.


TX_TOPOLOGY = "sx1262-to-e106-fsk"
RX_TOPOLOGY = "pi-sx1302-sx1250-fsk-rx-only"
HZ, POWER_DBM = 868900000, -9
LEGACY_RATE = 50000
DUTY10_SHA256 = "b706498c3d0bdafd5b6712b2182fc5c89406bb167900f2df3ce057edded12f6e"
DUTY10_IMPLEMENTATION = "fsk-link-duty10-1"
DUTY10_FACTOR = 9
DUTY10_RATES = (50000, 75000, 100000)
LBT_IMPLEMENTATION = "fsk-link-lbt10-2"
LBT_LEGACY_IMPLEMENTATION = "fsk-link-lbt10-1"
LBT_LEGACY_SHA256 = getattr(
    lbt_image, "LBT_V1_SHA256", "3920f9b84869d0f8cf00f7f0d8a9a50f0840f6ba5b1715c8c77dc99ae7f9ea48"
)
LBT_IMPLEMENTATIONS = (LBT_LEGACY_IMPLEMENTATION, LBT_IMPLEMENTATION)
LBT_FACTOR = 9
LBT_MAX_CHECKS = 4
LBT_MIN_LISTEN_US = 5000
LBT_MAX_CLEAR_AGE_US = 200
LBT_THRESHOLD_DBM_X2 = -180
LBT_BUDGET_PER_PACKET_S = 1
LBT_ROWS = (("baseline", 1, "syn", 110), ("screen", 30, "syn", LBT_FACTOR),
            ("xyz", 50, "xyz", LBT_FACTOR))
CCA_FILE = "cca.jsonl"
LBT_FAILURES = ("lbt_busy_exhausted", "lbt_cca_error", "data_tx_failed")
DUTY10_TIMING_BASIS = (
    "Successive ESP-local TxDone t_us differences include the next frame's airtime and driver overhead. "
    "The threshold adds the estimated next airtime to the guarded post-completion off-time; this is "
    "firmware timing consistency, not a direct RF off-time or compliance measurement."
)
RX_IF_HZ = 125000
# SX1262 deviation and receive BW from src/bench_hw.cpp. Separate from E106 IF.
TX_PROFILES = {
    25000: (6250, 58600), 50000: (25000, 117300), 75000: (18750, 156200),
    100000: (25000, 187200), 125000: (31250, 234300), 150000: (37500, 312000),
    175000: (43750, 312000), 200000: (50000, 373600), 225000: (56250, 373600),
    250000: (62500, 467000),
}
HAL_RATE_RANGE = "25000..250000 bps in 25000 bps steps"
MAX_CAPTURE_SECONDS = 900  # capture.py / fsk_rx.c contract.
CRC_OK = 0x10  # STAT_CRC_OK in sx1302_hal 2.1.0.
HEADER = struct.Struct("<BBBBIHBB")
XYZ_BYTES = 9600
XYZ = struct.Struct("<hhh")
HAL_PROFILE = {
    "hal_version": "Version: 2.1.0;", "topology": RX_TOPOLOGY,
    "spi": "/dev/spidev0.0", "rf_chain": 0, "if_chain": 9,
    "frequency_hz": HZ, "bandwidth_hz": RX_IF_HZ,
    "sync_hex": "c194c1", "crc": True, "whitening": True,
    "variable_length": True, "tx_enabled": False,
}
TX_COUNTERS = ("tx_done", "rx_ok", "log_drops", "fifo_overruns", "max_service_us",
               "sleep_us", "gpio_wakes", "timer_wakes")
TX_ZERO_IF_PRESENT = ("rx_unique", "rx_invalid", "rx_errors", "rx_crc", "acks_sent",
                      "acks_received", "ack_timeouts", "ack_duty_skips", "tx_failed",
                      "input_drops")
RX_COUNTERS = ("matched", "wrong_radio", "crc_rejected", "frame_rejected")


def uint(value, low=0, high=None):
    return type(value) is int and value >= low and (high is None or value <= high)


def same(value, expected):
    if type(value) is not type(expected):
        return False
    if isinstance(expected, dict):
        return value.keys() == expected.keys() and all(same(value[key], v) for key, v in expected.items())
    if isinstance(expected, list):
        return len(value) == len(expected) and all(same(a, b) for a, b in zip(value, expected))
    return value == expected


def text(value):
    return isinstance(value, str) and bool(value.strip())


def number(value):
    try:
        return type(value) in (int, float) and math.isfinite(value)
    except OverflowError:
        return False


def object_or_empty(value):
    return value if isinstance(value, dict) else {}


def hex_bytes(value, length):
    if isinstance(value, str) and len(value) == length * 2 and re.fullmatch(r"[0-9a-fA-F]+", value):
        return bytes.fromhex(value)
    return None


def read_json(raw):
    def reject_constant(value):
        raise ValueError(f"invalid JSON constant {value}")

    def finite_float(value):
        result = float(value)
        if not math.isfinite(result):
            raise ValueError("nonfinite JSON number")
        return result

    def unique(items):
        result = {}
        for key, value in items:
            if key in result:
                raise ValueError(f"duplicate JSON key {key}")
            result[key] = value
        return result

    value = json.loads(raw, parse_constant=reject_constant, parse_float=finite_float,
                       object_pairs_hook=unique)
    if not isinstance(value, dict):
        raise ValueError("expected a JSON object")
    return value


def manifest(path, issue):
    try:
        return read_json(path.read_bytes())
    except (OSError, ValueError) as exc:
        issue(f"{path.name}: {exc}")
        return {}


def read_events(path, key, allowed, issue):
    records = defaultdict(list)
    digest = hashlib.sha256()
    try:
        with path.open("rb") as stream:
            for line, raw in enumerate(stream, 1):
                digest.update(raw)
                if not raw.strip():
                    continue
                try:
                    if not raw.endswith(b"\n"):
                        raise ValueError("unterminated record")
                    event = read_json(raw)
                    kind = event.get(key)
                    if not isinstance(kind, str) or kind not in allowed:
                        raise ValueError(f"unexpected {key} {kind!r}")
                    records[kind].append((line, event))
                except ValueError as exc:
                    issue(f"{path.name}:{line}: {exc}")
    except OSError as exc:
        issue(f"{path.name}: {exc}")
        return records, None
    return records, digest.hexdigest()


def one(records, kind, issue):
    if len(records[kind]) != 1:
        issue(f"expected exactly one {kind}, found {len(records[kind])}")
        return None, {}
    return records[kind][0]


def fields(record, expected, label, issue):
    for key, value in expected.items():
        if not same(record.get(key), value):
            issue(f"{label}.{key} must be {value!r}")


def elapsed(start, end):
    return end - start if uint(start) and uint(end) and end >= start else None


def duty10_pinned(sha):
    return sha == DUTY10_SHA256


def lbt_pinned(sha):
    """Check the execution pin only; the historic image is never executable."""
    pin = getattr(lbt_image, "LBT_SHA256", None)
    return (isinstance(pin, str) and pin != LBT_LEGACY_SHA256
            and re.fullmatch(r"[a-f0-9]{64}", pin) is not None and sha == pin)


def lbt_archive_implementation(sha):
    if sha == LBT_LEGACY_SHA256:
        return LBT_LEGACY_IMPLEMENTATION
    return LBT_IMPLEMENTATION if lbt_pinned(sha) else None


def lbt_shape(rate, payload, count, mode, sleep, factor):
    return (same(rate, LEGACY_RATE) and same(payload, 192) and sleep == "awake"
            and any(same(count, n) and same(mode, m) and same(factor, f)
                    for _, n, m, f in LBT_ROWS))


def cca_record(event, run, count):
    """Validate a native TX CCA record and return its canonical live representation."""
    origin = event.get("event", event.get("type"))
    if origin != "cca" or ("type" in event and event["type"] != "cca"):
        raise ValueError("not a CCA record")
    keys = ("run_id", "seq", "check", "decision", "samples", "peak_dbm_x2",
            "threshold_dbm_x2", "listen_us", "t_us")
    if not all(key in event for key in keys):
        raise ValueError("CCA record missing required fields")
    seq, check, samples, peak, listen, at, decision = (
        event[k] for k in ("seq", "check", "samples", "peak_dbm_x2", "listen_us", "t_us", "decision")
    )
    if not (uint(run, 1, 0xffffffff) and same(event["run_id"], run)
            and uint(seq, 0, count - 1) and uint(check, 1, LBT_MAX_CHECKS)
            and uint(samples) and uint(at) and uint(listen, 0, at)
            and same(event["threshold_dbm_x2"], LBT_THRESHOLD_DBM_X2)
            and (peak is None if samples == 0 else number(peak))):
        raise ValueError("invalid CCA fields")
    if not ((decision == "clear" and samples >= 2 and listen >= LBT_MIN_LISTEN_US
             and peak < LBT_THRESHOLD_DBM_X2)
            or (decision == "busy" and samples >= 1 and peak >= LBT_THRESHOLD_DBM_X2)
            or decision == "error"):
        raise ValueError("CCA decision inconsistent with samples, peak or listen span")
    return {"type": "cca", **{key: event[key] for key in keys}}


def cca_line(record):
    return (json.dumps(record, sort_keys=True, separators=(",", ":"), allow_nan=False) + "\n").encode()


def lbt_unavailable():
    return dict(status="unavailable", checks=None, clear=None, busy=None, error=None,
                tx_with_clear=None, exhausted_seq=None, outcome=None,
                threshold_dbm_x2=LBT_THRESHOLD_DBM_X2)


def duty10_shape(rate, payload, count, mode, sleep, factor):
    return sleep == "awake" and payload == 192 and (
        (factor, rate, count, mode) == (110, LEGACY_RATE, 1, "syn")
        or (factor == DUTY10_FACTOR and (
            (rate in DUTY10_RATES and count == 30 and mode == "syn")
            or (rate, count, mode) == (LEGACY_RATE, 50, "xyz")
        ))
    )


def airtime(payload, rate, *, guarded=False):
    # Firmware's estimate uses the rounded-up SX1262 bitrate
    # divider and rounds up the resulting airtime in microseconds.
    clock = 32 * 32_000_000
    divider = (clock + rate - 1) // rate
    bits = 40 + 24 + 8 * (1 + HEADER.size + payload + 2)
    scale = 1_000_100 if guarded else 1_000_000
    return (bits * divider * scale + clock - 1) // clock + (400 if guarded else 0)


def check_cca(meta, path, records, tx, count, off_us, raw_sealed, issue):
    """Reconcile the archived sequence of checks and TxDone, not an RF trace."""
    result = lbt_unavailable()
    if not raw_sealed or not records["cca"]:
        issue("sealed sender CCA records unavailable")
        return result
    result["status"] = "invalid"
    try:
        start_line, start = records["start"][0]
        end_line, end = records["end"][0]
        reason = end.get("reason")
        run = meta.get("run_id")
        canonical = []
        decisions = dict(clear=0, busy=0, error=0)
        seq, check, last = 0, 0, start.get("t_us")
        previous_done = None
        decision = None
        if not uint(last) or off_us is None:
            raise ValueError("invalid CCA lifecycle or pacing profile")
        events = sorted([(line, "cca", event) for line, event in records["cca"]]
                        + [(line, "tx", event) for line, event in records["tx"]])
        for line, kind, event in events:
            at = event.get("t_us")
            if not (same(event.get("seq"), seq) and start_line < line < end_line
                    and uint(at, last) and elapsed(at, end.get("t_us")) is not None):
                raise ValueError(f"line {line}: out-of-order CCA or TxDone")
            if kind == "tx":
                set_tx = event.get("set_tx_us")
                if (decision != "clear" or seq not in tx or tx[seq][0] != at
                        or not same(event.get("cca_check"), check)
                        or not uint(set_tx, last, min(at, last + LBT_MAX_CLEAR_AGE_US))
                        or last >= at):
                    raise ValueError(f"line {line}: TxDone without matching fresh clear and SetTx")
                if previous_done is not None and set_tx < previous_done + off_us:
                    raise ValueError(f"line {line}: SetTx before guarded post-TxDone off-time")
                seq, check, previous_done, decision = seq + 1, 0, at, None
            else:
                record = cca_record(event, run, count)
                if decision not in (None, "busy") or record["check"] != check + 1:
                    raise ValueError(f"line {line}: CCA after clear or terminal decision, or skipped/repeated check")
                if at - record["listen_us"] < last:
                    raise ValueError(f"line {line}: CCA listen window overlaps preceding event")
                decision, check = record["decision"], record["check"]
                decisions[decision] += 1
                canonical.append(cca_line(record))
            last = at
        expected = b"".join(canonical)
        with path.with_name(CCA_FILE).open("rb") as stream:
            actual = stream.read(len(expected) + 1)
        if (actual != expected or hashlib.sha256(actual).hexdigest()
                != object_or_empty(meta.get("raw_sha256")).get(CCA_FILE)):
            raise ValueError("canonical CCA journal differs from sealed sender records")
        terminal = ("lbt_busy_exhausted" if decision == "busy" and check == LBT_MAX_CHECKS else
                    "lbt_cca_error" if decision == "error" else
                    "data_tx_failed" if decision == "clear" else None)
        if (not same(end.get("tx_done"), seq)
                or not (reason == "complete" and seq == count and decision is None
                        or reason in LBT_FAILURES and reason == terminal and seq < count)):
            raise ValueError("CCA sequence does not reconcile with sender end reason/count")
        for _, error in records["error"]:
            if reason not in LBT_FAILURES or error.get("reason") != reason or not same(error.get("seq"), seq):
                raise ValueError("firmware error disagrees with terminal CCA/TX outcome")
    except (OSError, ValueError, IndexError) as exc:
        issue(f"CCA reconciliation failed: {exc}")
        return result
    return dict(result, status="reconciled", checks=len(canonical), **decisions, tx_with_clear=seq,
                exhausted_seq=seq if reason == "lbt_busy_exhausted" else None, outcome=reason)


def check_tx(meta, path, rate, issue):
    lbt = meta.get("lbt10_benchmark") is True
    lbt_implementation = lbt_archive_implementation(meta.get("firmware_sha256"))
    if ("lbt10_benchmark" in meta and not lbt) or (lbt and "duty10_benchmark" in meta) or lbt != bool(lbt_implementation):
        issue("mixed or unpinned LBT benchmark mode")
    fields(meta, {"topology": TX_TOPOLOGY, "capture_role": "TX", "direction": "A-to-B",
                   "rx_node": "pi4-e106", "band_hz": HZ,
                  "tx_authorized": True},
           "manifest", issue)
    if type(meta.get("ack")) not in (int, bool) or meta["ack"] != 0:
        issue("manifest.ack must be zero")
    run, payload, count, mode = (meta.get(k) for k in ("run_id", "payload", "count", "mode"))
    node, factor = meta.get("tx_node"), meta.get("factor")
    if not uint(run, 1, 0xffffffff):
        issue("invalid TX run_id")
    if not text(node) or node == "pi4-e106":
        issue("invalid sender node")
    valid_shape = uint(payload) and payload in (48, 96, 192) and uint(count, 1, 300)
    if not valid_shape or mode not in ("syn", "xyz") or (
        mode == "xyz" and payload * count != XYZ_BYTES
    ):
        issue("invalid payload/count/mode (XYZ requires exactly 9600 bytes)")
    duty10 = meta.get("duty10_benchmark") is True
    pinned = duty10_pinned(meta.get("firmware_sha256"))
    if duty10 and (not pinned or not uint(factor) or not valid_shape
                   or not duty10_shape(rate, payload, count, mode, meta.get("sleep"), factor)):
        issue("invalid pinned duty10 benchmark firmware or case profile")
    if lbt and not lbt_shape(rate, payload, count, mode, meta.get("sleep"), factor):
        issue("invalid pinned LBT benchmark case profile")
    if (not uint(factor, 110, 1000)
            and not ((duty10 or lbt) and same(factor, DUTY10_FACTOR))) or (
        meta.get("sleep") not in ("awake", "light")
    ):
        issue("invalid throttle factor or sleep mode")
    if not text(meta.get("profile")) or not hex_bytes(meta.get("firmware_sha256"), 32):
        issue("missing TX profile or firmware hash")
    approved = meta.get("approved_rates")
    if rate is not None and (not isinstance(approved, list) or not any(same(r, rate) for r in approved)):
        issue(f"TX manifest lacks approved {rate} bps rate")

    allowed = ("info", "ready", "source", "start", "tx", "end", "rx", "ack", "crc", "error")
    records, digest = read_events(path, "event", (*allowed, "cca") if lbt else allowed, issue)
    hashes = object_or_empty(meta.get("raw_sha256"))
    declared = hex_bytes(hashes.get(path.name), 32)
    verified = (set(hashes) == ({path.name, CCA_FILE} if lbt else {path.name})
                and declared is not None and digest == declared.hex())
    if not verified:
        issue("TX raw SHA-256 missing, unexpected, or does not seal tx.jsonl")
    if not valid_shape:
        payload, count = 0, 0

    info_line, info = one(records, "info", issue)
    ready_line, ready = one(records, "ready", issue)
    start_line, start = one(records, "start", issue)
    end_line, end = one(records, "end", issue)
    if None not in (info_line, ready_line, start_line, end_line) and not (
        info_line < ready_line < start_line < end_line
    ):
        issue("invalid TX info/ready/start/end order")
    fields(info, {"node": node, "version": "fsk-link-1", "state": "stopped",
                  "hz": HZ, "power_dbm": POWER_DBM}, "info", issue)
    fields(ready, {"node": node, "role": "TX", "payload": payload, "count": count,
                   "mode": mode, "sleep": meta.get("sleep"), "ack": 0, "factor": factor, "hz": HZ,
                   "power_dbm": POWER_DBM}, "ready", issue)
    if duty10 or pinned or DUTY10_IMPLEMENTATION in (info.get("implementation"), ready.get("implementation")):
        if not pinned:
            issue("duty10 implementation requires its pinned firmware SHA-256")
        fields(info, {"implementation": DUTY10_IMPLEMENTATION}, "info", issue)
        if same(factor, DUTY10_FACTOR) or "implementation" in ready:
            fields(ready, {"implementation": DUTY10_IMPLEMENTATION}, "ready", issue)
    if lbt:
        fields(info, {"implementation": lbt_implementation}, "info", issue)
        fields(ready, {"implementation": lbt_implementation}, "ready", issue)
    elif any(record.get("implementation") in LBT_IMPLEMENTATIONS for record in (info, ready)):
        issue("LBT implementation requires explicit pinned LBT benchmark mode")
    air_us = None
    if rate is not None:
        dev, bw = TX_PROFILES[rate]
        air_us = airtime(payload, rate)
        fields(ready, {"rate": rate, "bw_hz": bw, "dev_hz": dev,
                       "air_us": air_us, "ack_air_us": airtime(0, rate)}, "ready", issue)
    failure = lbt and end.get("reason") in LBT_FAILURES
    fields(meta, {"status": "partial", "reasons": [f"TX/{node}: sender ended: {end['reason']}"]}
           if failure else {"status": "complete", "reasons": []}, "manifest", issue)
    if lbt and not same(meta.get("ack"), False):
        issue("LBT manifest.ack must be false")
    fields(end, {"state": "stopped", "reason": end["reason"] if failure else "complete",
                 "tx_done": len(records["tx"]) if failure else count, "rx_ok": 0,
                 "log_drops": 0, "fifo_overruns": 0}, "end", issue)
    for key in (*TX_COUNTERS, "acquire_us", *TX_ZERO_IF_PRESENT):
        value = end.get(key)
        if (key in TX_COUNTERS or key in end) and not uint(value):
            issue(f"invalid end.{key}")
        elif key in TX_ZERO_IF_PRESENT and value and not (
            failure and key == "tx_failed" and value == 1
        ):
            issue(f"unexpected nonzero end.{key} in no-ACK TX")
    for kind in ("ack", "rx", "crc", "error"):
        if records[kind] and not (failure and kind == "error"):
            issue(f"unexpected {kind} record(s) in no-ACK TX")
    for kind, entries in records.items():
        for line, event in entries:
            if kind != "info" and (not uint(event.get("run_id")) or event["run_id"] != run):
                issue(f"tx.jsonl:{line}: missing or foreign run ID")
            if "node" in event and not same(event["node"], node):
                issue(f"tx.jsonl:{line}: unexpected node")
    timestamps = [event.get("t_us") for event in (info, ready, start, end)]
    if not all(map(uint, timestamps)) or timestamps != sorted(timestamps) or timestamps[2] == timestamps[3]:
        issue("invalid TX lifecycle timestamps")
    _, ready_us, start_us, end_us = timestamps
    ready_window = elapsed(ready_us, end_us)
    if uint(end.get("sleep_us")) and ready_window is not None and end["sleep_us"] > ready_window:
        issue("TX sleep exceeds ready-to-end window")
    if meta.get("sleep") == "awake" and any(end.get(k) for k in ("sleep_us", "gpio_wakes", "timer_wakes")):
        issue("awake TX reports sleep or wake activity")

    devices, endpoints = (object_or_empty(meta.get(k)) for k in ("devices", "endpoints"))
    evidence = object_or_empty(endpoints.get("TX"))
    if set(devices) != {"TX"} or set(endpoints) != {"TX"} or not text(devices.get("TX")):
        issue("manifest must describe exactly one captured TX endpoint")
    fields(evidence, {"identified": True, "start_seen": True, "node": node,
                      "device": devices.get("TX"), "ready": ready, "end": end}, "TX endpoint", issue)
    counts = object_or_empty(evidence.get("event_counts"))
    fields(counts, {kind: len(records[kind]) for kind in ("source", "tx", "rx", "ack")},
           "TX endpoint.event_counts", issue)
    if lbt:
        fields(counts, {"cca": len(records["cca"])}, "TX endpoint.event_counts", issue)
    if len(records["tx"]) != count and not failure:
        issue("end.tx_done / intended count does not reconcile with TX archive")

    blocks, tx = {}, {}
    for line, event in records["source"]:
        seq, at = event.get("seq"), event.get("t_us")
        data = hex_bytes(event.get("hex"), payload)
        if not (mode == "xyz" and uint(seq, 0, count - 1) and data is not None
                and same(event.get("n"), payload) and same(event.get("count"), count)
                and same(event.get("source_bytes"), XYZ_BYTES) and seq not in blocks
                and ready_line is not None and start_line is not None and ready_line < line < start_line
                and elapsed(ready_us, at) is not None and elapsed(at, start_us) is not None):
            issue(f"tx.jsonl:{line}: invalid XYZ source record")
        else:
            blocks[seq] = data
    if mode == "xyz" and len(blocks) != count:
        issue("XYZ source coverage is incomplete")

    def expected(seq):
        if mode == "syn" and uint(run, 1, 0xffffffff):
            return bytes((run + seq * 31 + i * 17) & 255 for i in range(payload))
        return blocks.get(seq)

    off_us = airtime(payload, rate, guarded=True) * factor if (
        (duty10 or lbt) and rate is not None and uint(factor, 1, 1000) and valid_shape
    ) else None
    min_gap = None
    previous = start_us
    for index, (line, event) in enumerate(records["tx"]):
        seq, at = event.get("seq"), event.get("t_us")
        data = hex_bytes(event.get("hex"), payload)
        gap = elapsed(previous, at)
        if not (same(seq, index) and seq < count and same(event.get("attempt"), 1)
                and same(event.get("n"), payload) and same(event.get("air_us"), air_us)
                and data is not None and gap is not None and air_us is not None and gap >= air_us
                and elapsed(at, end_us) is not None and start_line is not None
                and end_line is not None and start_line < line < end_line):
            issue(f"tx.jsonl:{line}: invalid or out-of-order no-ACK TxDone")
            continue
        previous = at
        if off_us is not None and index:
            min_gap = gap if min_gap is None else min(min_gap, gap)
            if gap < off_us + air_us:
                issue(f"tx.jsonl:{line}: TxDone gap {gap} us is below {off_us + air_us} us "
                      "(guarded off-time plus estimated next airtime)")
        tx[seq] = (at, data)
        if data != expected(seq):
            issue(f"TX payload differs from source at seq={seq}")
    return records, tx, blocks, expected, ready, start, end, verified, off_us, min_gap


def check_rx(meta, path, run, tx_rate, payload, count, issue):
    fields(meta, HAL_PROFILE, "run", issue)
    rate = meta.get("bitrate_bps")
    if not uint(rate) or rate not in TX_PROFILES:
        issue(f"run.bitrate_bps must be {HAL_RATE_RANGE}")
        rate = None
    elif tx_rate is not None and rate != tx_rate:
        issue(f"run.bitrate_bps must match TX manifest.rate ({tx_rate})")
    fields(meta, {"state": "complete", "signal": 0, "errors": [], "rx_worker_exit": 0},
           "run", issue)
    if not uint(run, 1, 0xffffffff) or not same(meta.get("run_id"), run):
        issue("HAL run_id does not match TX run_id")
    if not uint(meta.get("duration_s"), 1, MAX_CAPTURE_SECONDS):
        issue(f"run.duration_s must be in 1..{MAX_CAPTURE_SECONDS}")
    if elapsed(meta.get("started_unix_ns"), meta.get("ended_unix_ns")) is None:
        issue("invalid HAL wrapper timestamps")
    if not hex_bytes(meta.get("binary_sha256"), 32):
        issue("missing HAL worker binary SHA-256")
    for action in ("reset_start", "reset_stop"):
        reset = object_or_empty(meta.get(action))
        fields(reset, {"status": 0, "timed_out": False}, action, issue)
        if not isinstance(reset.get("stdout"), str) or not isinstance(reset.get("stderr"), str) or reset["stderr"].strip():
            issue(f"{action} missing output or reported stderr")

    records, digest = read_events(path, "type", ("ready", "rx", "summary"), issue)
    ready_line, ready = one(records, "ready", issue)
    summary_line, summary = one(records, "summary", issue)
    # The original fixed-50k worker only logged {"type":"ready"}.
    if rate is not None and (rate != LEGACY_RATE or "bitrate_bps" in ready):
        fields(ready, {"bitrate_bps": rate}, "HAL ready", issue)
    if rate is not None and "bitrate_bps" in summary:
        fields(summary, {"bitrate_bps": rate}, "HAL summary", issue)
    if ready_line is not None and summary_line is not None and ready_line >= summary_line:
        issue("invalid HAL ready/summary order")
    fields(summary, {"hal_stopped": True, "signal": 0, "matched": len(records["rx"])},
           "HAL summary", issue)
    for key in RX_COUNTERS:
        if not uint(summary.get(key), 0, 0xffffffff):
            issue(f"invalid HAL summary.{key}")

    rx = {}
    previous = 0
    for line, event in records["rx"]:
        if rate is not None and "bitrate_bps" in event:
            fields(event, {"bitrate_bps": rate}, f"rx.jsonl:{line}", issue)
        seq = event.get("seq")
        frame = hex_bytes(event.get("frame_hex"), HEADER.size + payload)
        at = event.get("host_monotonic_ns")
        if not (ready_line is not None and summary_line is not None and ready_line < line < summary_line
                and event.get("kind") == "data" and uint(seq, 0, count - 1)
                and uint(run, 1, 0xffffffff) and same(event.get("run_id"), run)
                and same(event.get("attempt"), 1) and same(event.get("payload_bytes"), payload)
                and frame is not None and event.get("crc_ok") is True
                and same(event.get("crc_status"), CRC_OK) and uint(event.get("hal_crc"), 0, 0xffff)
                and same(event.get("rf_chain"), 0) and same(event.get("if_chain"), 9)
                and same(event.get("freq_hz"), HZ) and uint(event.get("count_us"), 0, 0xffffffff)
                and uint(at, previous) and uint(event.get("host_realtime_unix_ns"), 1)
                and "rssic_uncalibrated" in event
                and (event["rssic_uncalibrated"] is None or number(event["rssic_uncalibrated"]))):
            issue(f"rx.jsonl:{line}: invalid HAL data frame metadata, CRC, length or timestamp")
            continue
        previous = at
        if HEADER.unpack_from(frame) != (0xf5, 1, 1, 1, run, seq, payload, 0):
            issue(f"rx.jsonl:{line}: parent header does not match expected data frame")
            continue
        if seq in rx:
            issue(f"rx.jsonl:{line}: duplicate no-ACK RX seq={seq}")
            continue
        rx[seq] = (event, frame)
    return records, rx, summary, digest


def xyz_hash(blocks, count):
    if len(blocks) == count and all(seq in blocks for seq in range(count)):
        data = b"".join(blocks[seq] for seq in range(count))
        if len(data) == XYZ_BYTES:
            return hashlib.sha256(data).hexdigest()
    return None


def analyze(tx_dir, hal_dir, *, output_dir=None, samples=False):
    """Return a JSON-serializable reconciliation without modifying either input."""
    tx_dir, hal_dir = Path(tx_dir), Path(hal_dir)
    if samples and output_dir is None:
        raise ValueError("samples require an output directory")
    if output_dir is not None:
        output_dir = Path(output_dir)
        resolved = output_dir.resolve()
        if any(source.resolve() in (resolved, *resolved.parents) for source in (tx_dir, hal_dir)):
            raise ValueError("output must be outside both input archives")
    issues = []

    def issue(side):
        return lambda detail: issues.append({"side": side, "detail": detail})

    tx_meta = manifest(tx_dir / "manifest.json", issue("tx"))
    hal_meta = manifest(hal_dir / "run.json", issue("hal"))
    rate = tx_meta.get("rate")
    if not uint(rate) or rate not in TX_PROFILES:
        issue("tx")(f"manifest.rate must be {HAL_RATE_RANGE}")
        rate = None
    tx_records, tx, originals, expected, ready, start, end, sealed, off_us, min_gap = check_tx(
        tx_meta, tx_dir / "tx.jsonl", rate, issue("tx"))
    lbt = tx_meta.get("lbt10_benchmark") is True
    lbt_result = None
    if lbt:
        if issues:
            lbt_result = lbt_unavailable()
            if sealed and tx_records["cca"]:
                lbt_result["status"] = "invalid"
        else:
            lbt_result = check_cca(tx_meta, tx_dir / "tx.jsonl", tx_records, tx,
                                   tx_meta["count"], off_us, sealed, issue("tx"))
    tx_ok = not any(entry["side"] == "tx" for entry in issues)
    run, mode = tx_meta.get("run_id"), tx_meta.get("mode")
    payload, count = tx_meta.get("payload"), tx_meta.get("count")
    payload = payload if uint(payload) and payload in (48, 96, 192) else 0
    count = count if uint(count, 1, 300) else 0
    rx_records, rx, summary, rx_digest = check_rx(
        hal_meta, hal_dir / "rx.jsonl", run, rate, payload, count, issue("hal"))
    hal_ok = not any(entry["side"] == "hal" for entry in issues)
    received, matched = {}, set()
    for seq, (_, frame) in rx.items():
        received[seq] = frame[HEADER.size:]
        reference = expected(seq)
        if seq not in tx:
            issue("pair")(f"RX seq={seq} has no corresponding TxDone")
        if reference is None or received[seq] != reference or (seq in tx and received[seq] != tx[seq][1]):
            issue("pair")(f"RX frame data differs from source or TX at seq={seq}, or source unavailable")
        elif seq in tx:
            matched.add(seq)

    clean = not issues
    missing = sorted(tx.keys() - matched)
    wall = elapsed(start.get("t_us"), end.get("t_us")) if tx_ok else None
    ready_wall = elapsed(ready.get("t_us"), end.get("t_us")) if tx_ok else None
    done_times = [at for at, _ in tx.values()]
    rx_times = [event["host_monotonic_ns"] for event, _ in rx.values()]
    tx_done_span = max(done_times) - min(done_times) if tx_ok and done_times else None
    duration_s = hal_meta.get("duration_s")
    nominal_us = duration_s * 1_000_000 if uint(duration_s, 1, MAX_CAPTURE_SECONDS) else None
    nominal_short = tx_done_span > nominal_us if tx_done_span is not None and nominal_us else None
    interrupted = any(uint(value, 1) for value in (hal_meta.get("signal"), summary.get("signal"))) or (
        hal_meta.get("state") == "interrupted")
    if interrupted:
        window = "interrupted"
    elif clean and not missing and len(tx) == count:
        window = "all_tx_sequences_observed"
    elif nominal_short:
        window = "nominal_window_shorter_than_tx_done_span"
    else:
        window = "coverage_unknown"
    sent = {seq: data for seq, (_, data) in tx.items()}
    source_sha, tx_sha, rx_sha = (
        tuple(xyz_hash(blocks, count) for blocks in (originals, sent, received))
        if mode == "xyz" else (None, None, None)
    )
    air_total = len(tx) * airtime(payload, rate) if tx_ok else None
    occupied = rate + 2 * TX_PROFILES[rate][0] if tx_ok else None
    delivered_bits = len(matched) * payload * 8
    sleep = end.get("sleep_us") if tx_ok else None
    report = {
        "topology": TX_TOPOLOGY,
        "receiver_topology": RX_TOPOLOGY,
        "run_id": run if uint(run, 1, 0xffffffff) else None,
        "tx_node": tx_meta.get("tx_node"),
        "rx_node": tx_meta.get("rx_node"),
        "mode": mode, "payload_bytes": payload or None, "intended_count": count or None,
        "sleep": tx_meta.get("sleep"), "factor": tx_meta.get("factor"),
        "tx_profile_label": tx_meta.get("profile"),
        "tx_firmware_sha256": tx_meta.get("firmware_sha256"),
        "tx_radio_profile": {k: ready.get(k) for k in ("hz", "rate", "bw_hz", "dev_hz", "power_dbm", "air_us")},
        "hal_radio_profile": {k: hal_meta.get(k) for k in (*HAL_PROFILE, "bitrate_bps")},
        "tx_occupied_bandwidth_estimate_hz": occupied,
        "outside_nominal_rx_bandwidth": occupied > RX_IF_HZ if occupied is not None else None,
        "tx_raw_hash_verified": sealed,
        "hal_rx_jsonl_sha256": rx_digest,
        "hal_rx_hash_sealed_by_producer": False,
        "tx_archive_status": tx_meta.get("status"),
        "hal_worker_evidence": {k: hal_meta.get(k) for k in (
            "state", "signal", "rx_worker_exit", "binary_sha256", "errors", "reset_start", "reset_stop")},
        "archive_integrity_ok": clean, "tx_integrity_ok": tx_ok, "hal_integrity_ok": hal_ok,
        "issues": issues,
        "tx_source_records": len(tx_records["source"]), "tx_records": len(tx_records["tx"]),
        "rx_records": len(rx_records["rx"]), "tx_end_counters": {
            key: end.get(key) for key in (*TX_COUNTERS, "acquire_us", *TX_ZERO_IF_PRESENT)
        },
        "hal_summary": {key: summary.get(key) for key in RX_COUNTERS},
        "tx_attempts_observed": len(tx_records["tx"]), "tx_done_records_validated": len(tx),
        "tx_retry_records": sum(uint(event.get("attempt"), 2) for _, event in tx_records["tx"]),
        "tx_sequences_without_valid_tx_done": sorted(set(range(count)) - tx.keys()),
        "rx_unique_header_valid": len(rx),
        "rx_unique_payload_matched": len(matched), "tx_sequences_without_valid_rx": missing,
        "observed_delivery_fraction": len(matched) / len(tx) if clean and tx else None,
        "observation": ("archive_inconsistent" if not clean else
                         "sender_terminated_before_intended_count" if lbt and len(tx) != count else
                        "partial_delivery_observed" if missing and matched else
                        "no_delivery_observed" if missing else "all_deliveries_observed"),
        "rf_lost": None, "rf_loss_measured": False, "ack_enabled": False,
        "window_evidence": window,
        "time_window_truncation_possible": window != "all_tx_sequences_observed",
        "nominal_window_shorter_than_tx_done_span": nominal_short,
        "hal_nominal_listen_us": nominal_us,
        "tx_start_local_us": start.get("t_us") if tx_ok else None,
        "tx_first_done_local_us": min(done_times) if done_times else None,
        "tx_last_done_local_us": max(done_times) if done_times else None,
        "tx_done_span_us": tx_done_span,
        "rx_first_observed_host_monotonic_ns": min(rx_times) if rx_times else None,
        "rx_last_observed_host_monotonic_ns": max(rx_times) if rx_times else None,
        "rx_observation_span_ns": max(rx_times) - min(rx_times) if rx_times else None,
        "sender_wall_us": wall, "sender_wall_basis": "TX start to end (excludes pre-start acquisition/gate)",
        "sender_ready_to_end_us": ready_wall,
        "sender_sleep_us": sleep,
        "sender_sleep_fraction_ready_to_end": sleep / ready_wall if sleep is not None and ready_wall else None,
        "sender_gpio_wakes": end.get("gpio_wakes") if tx_ok else None,
        "sender_timer_wakes": end.get("timer_wakes") if tx_ok else None,
        "tx_data_airtime_estimate_us": air_total,
        "tx_payload_wall_bps": len(tx) * payload * 8_000_000 / wall if wall else None,
        "tx_payload_airtime_bps": len(tx) * payload * 8_000_000 / air_total if air_total else None,
        "observed_goodput_sender_wall_bps": delivered_bits * 1_000_000 / wall if clean and wall else None,
        "observed_goodput_tx_airtime_bps": delivered_bits * 1_000_000 / air_total if clean and air_total else None,
        "xyz_source_sha256": source_sha, "xyz_tx_sha256": tx_sha, "xyz_rx_sha256": rx_sha,
        "xyz_source_equals_rx": source_sha == rx_sha if source_sha and rx_sha else None,
        "xyz_reconstruction_verified": clean and source_sha is not None and source_sha == rx_sha,
        "one_way_latency_us": None, "energy_j": None, "current_ma": None,
        "limits": [
            "R + 2*dev is a nominal bandwidth estimate compared with the E106's 125 kHz IF; "
            "being outside it is not an archive error or evidence of RF loss.",
            "Missing deliveries are unobserved, not measured RF loss. HAL ready/summary have no "
            "timestamps; the bounded listening window may miss either end of the sender run.",
            "HAL CRC status is receiver evidence. The archive has decoded parent frames, not raw RF "
            "symbols, PHY length/CRC bytes or RF waveform; rejection counters cannot identify this run.",
            "TxDone, concentrator count_us (wrapping), and HAL host timestamps use different clocks. "
            "Host timestamps are poll-batch observations, not airtime or one-way latency.",
            "Goodput is validated observed payload bits divided by sender-local wall or estimated data "
            "airtime; it is not ACK-confirmed. Sleep/wakes and configured TX dBm do not measure "
            "current or energy; HAL RSSI is uncalibrated.",
        ],
    }
    if tx_meta.get("duty10_benchmark") is True:
        report.update(
            duty10_benchmark=True, tx_implementation=tx_records["info"][0][1].get("implementation")
            if len(tx_records["info"]) == 1 else None,
            guarded_min_off_us=off_us, min_tx_done_gap_us=min_gap,
            tx_done_gap_consistent=(tx_ok if count > 1 else None),
            tx_done_gap_basis=DUTY10_TIMING_BASIS,
        )
    if lbt:
        report.update(
            lbt10_benchmark=True, lbt_result=lbt_result,
            tx_implementation=ready.get("implementation"),
            guarded_min_off_us=off_us, min_tx_done_gap_us=min_gap,
            tx_done_gap_consistent=(tx_ok if len(tx) > 1 else None),
            tx_done_gap_basis=DUTY10_TIMING_BASIS,
        )
        report["limits"].append(
            "CCA counts are discrete transmitter checks on the configured FSK receive path, "
            "not continuous occupancy, calibrated RF measurements, or evidence of regulatory compliance. "
            "Busy exhaustion or CCA error must have no matching TX record; these logs do not independently "
            "measure absence of RF. A logged clear with data_tx_failed remains an ambiguous RF outcome.")
    if output_dir is not None:
        export(output_dir, report, count, payload, originals, sent, tx, received, rx, matched, samples)
    return report


def export(path, report, count, payload, originals, sent, tx, received, rx, matched, samples):
    path.mkdir(exist_ok=False)
    with (path / "summary.json").open("x", encoding="utf-8") as stream:
        json.dump(report, stream, indent=2, allow_nan=False)
        stream.write("\n")
    with (path / "summary.csv").open("x", encoding="utf-8", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=list(report))
        writer.writeheader()
        writer.writerow({k: json.dumps(v) if isinstance(v, (list, dict)) else v for k, v in report.items()})
    with (path / "packets.csv").open("x", encoding="utf-8", newline="") as stream:
        writer = csv.writer(stream)
        writer.writerow(("seq", "tx_done_local_us", "rx_host_monotonic_ns", "rx_host_realtime_unix_ns",
                         "rx_concentrator_count_us", "rx_rssic_uncalibrated", "payload_matched"))
        for seq in range(count):
            event = rx[seq][0] if seq in rx else {}
            writer.writerow((seq, tx[seq][0] if seq in tx else None, *(
                event.get(k) for k in ("host_monotonic_ns", "host_realtime_unix_ns", "count_us",
                                       "rssic_uncalibrated")), seq in matched))
    if samples and report["mode"] == "xyz" and payload:
        with (path / "samples.csv").open("x", encoding="utf-8", newline="") as stream:
            writer = csv.writer(stream)
            writer.writerow(("index", "seq", *(f"{group}_{axis}" for group in ("source", "tx", "rx")
                                               for axis in ("x", "y", "z")), "rx_matches_source"))
            for index in range(XYZ_BYTES // XYZ.size):
                seq, offset = divmod(index * XYZ.size, payload)
                values = [XYZ.unpack_from(blocks[seq], offset) if seq in blocks else None
                          for blocks in (originals, sent, received)]
                writer.writerow((index, seq, *(v for row in values for v in (row or (None,) * 3)),
                                 values[0] == values[2] if values[0] and values[2] else None))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("tx_dir", type=Path)
    parser.add_argument("hal_dir", type=Path)
    parser.add_argument("--output-dir", type=Path, help="new directory for derived artifacts")
    parser.add_argument("--samples", action="store_true", help="include samples.csv for XYZ")
    args = parser.parse_args(argv)
    if args.samples and args.output_dir is None:
        parser.error("--samples requires --output-dir")
    try:
        report = analyze(args.tx_dir, args.hal_dir, output_dir=args.output_dir, samples=args.samples)
    except (OSError, ValueError) as exc:
        print(f"analyze_oneway: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(report, indent=2, allow_nan=False))
    return 0 if report["archive_integrity_ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
