#!/usr/bin/env python3
"""Explicit, hardware-opt-in FSK benchmark collection and archive merging."""

import argparse
from dataclasses import dataclass, field
import hashlib
import json
import math
import os
from pathlib import Path
import re
import secrets
import signal
import stat
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from gateway import analyze_oneway


ROOT = Path(__file__).resolve().parents[4] / ".local" / "verification" / "fsk"
RATES = (25000, 50000, 100000, 150000, 200000, 250000, 300000)
REFINEMENT_RATES = (37500, 75000, 125000, 175000, 225000, 275000)
FIRMWARE_RATES = frozenset(RATES + REFINEMENT_RATES)
BAND_HZ = 868900000
POWER_DBM = -9
GATEWAY_TOPOLOGY = "sx1262-to-e106-fsk"
GATEWAY_IF_HZ = 125000
# SX1262 deviation and receive BW from src/bench_hw.cpp, not the E106 IF.
# The HAL grid ends at 250 kbit/s; paired SX1262 settings are independent.
GATEWAY_TX_PROFILES = {
    25000: (6250, 58600), 50000: (25000, 117300), 75000: (18750, 156200),
    100000: (25000, 187200), 125000: (31250, 234300), 150000: (37500, 312000),
    175000: (43750, 312000), 200000: (50000, 373600), 225000: (56250, 373600),
    250000: (62500, 467000),
}
LOGGER_SECONDS = 12
PAYLOADS = (48, 96, 192)
DIRECTIONS = ("A-to-B", "B-to-A")
LOGS = {"TX": "tx.jsonl", "RX": "rx.jsonl"}
END_COUNTERS = (
    "tx_done", "rx_ok", "log_drops", "sleep_us", "gpio_wakes", "timer_wakes",
    "fifo_overruns", "max_service_us",
)
MATCH_FIELDS = (
    "run_id", "tx_node", "rx_node", "rate", "payload", "count", "mode", "sleep",
    "ack", "factor", "firmware_sha256", "topology", "direction", "band_hz",
    "profile", "antenna", "separation_cm",
)


class BenchError(Exception):
    """Collection, configuration, or archival failure."""


def gateway_rate_evidence(rate):
    profile = GATEWAY_TX_PROFILES.get(rate) if type(rate) is int else None
    if profile is None:
        raise BenchError("E106 HAL supports 25000..250000 bps in 25000 bps steps")
    occupied = rate + 2 * profile[0]
    return {
        "tx_occupied_bandwidth_estimate_hz": occupied,
        "outside_nominal_rx_bandwidth": occupied > GATEWAY_IF_HZ,
    }


def new_id():
    return secrets.randbelow(2**32 - 1) + 1


def sync_dir(path):
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def atomic_manifest(path, manifest):
    tmp = path / ".manifest.tmp"
    with tmp.open("w", encoding="utf-8") as output:
        json.dump(manifest, output, indent=2, sort_keys=True, allow_nan=False)
        output.write("\n")
        output.flush()
        os.fsync(output.fileno())
    os.replace(tmp, path / "manifest.json")
    sync_dir(path)


def ensure_directory(path):
    if path.is_dir():
        return
    ensure_directory(path.parent)
    path.mkdir(exist_ok=True)
    sync_dir(path.parent)


def reserve(root, manifest):
    ensure_directory(root)
    path = root / str(manifest["run_id"])
    path.mkdir(exist_ok=False)
    atomic_manifest(path, manifest)
    sync_dir(root)
    return path


def digest(path):
    result = hashlib.sha256()
    with path.open("rb") as stream:
        for data in iter(lambda: stream.read(65536), b""):
            result.update(data)
    return result.hexdigest()


def invalid_json_constant(value):
    raise ValueError(f"{value} is not valid JSON")


def budget(config):
    """Bound a cold-boot gate, every duty-paced attempt, ACK wait and logger drain."""
    boot_s = (max(PAYLOADS) + 64) * 8 / min(FIRMWARE_RATES) * (1000 + 1)
    data_s = (config["payload"] + 64) * 8 / config["rate"]
    ack_s = 64 * 8 / config["rate"] if config["ack"] else 0
    attempts = 3 if config["ack"] else 1
    per_attempt = (data_s + ack_s) * (config["factor"] + 1) + (0.12 if config["ack"] else 0.04)
    if config.get("lbt10_benchmark") is True:
        per_attempt += analyze_oneway.LBT_BUDGET_PER_PACKET_S
    return boot_s + attempts * config["count"] * per_attempt + LOGGER_SECONDS


def run_command(config, role):
    return (
        f"RUN {config['run_id']} {role} {config['rate']} {config['payload']} "
        f"{config['count']} {config['mode']} {config['sleep']} "
        f"{int(config['ack'])} {config['factor']}\n"
    )


def open_port(device):
    try:
        import serial
    except ImportError as exc:
        raise BenchError("pyserial is required only for hardware collection: pip install pyserial") from exc
    port = serial.Serial(
        port=None, baudrate=921600, timeout=0, write_timeout=2, exclusive=True,
    )
    port.dtr = False
    port.rts = False
    port.port = device
    port.open()
    return port


def check_distinct(devices):
    identities = []
    for device in devices:
        try:
            info = os.stat(device)
            identity = ("tty", info.st_rdev) if stat.S_ISCHR(info.st_mode) else (
                "path", info.st_dev, info.st_ino,
            )
        except FileNotFoundError:
            identity = ("name", os.path.realpath(device))
        identities.append(identity)
    if len(set(identities)) != len(identities):
        raise BenchError("A and B require distinct explicit serial devices")


@dataclass
class Endpoint:
    role: str
    node: str
    device: str
    raw: object
    port: object = None
    asked_info: bool = False
    identified: bool = False
    armed: bool = False
    ready: dict = None
    started: bool = False
    stop_sent: bool = False
    end: dict = None
    pending: bytearray = field(default_factory=bytearray)
    counts: dict = field(default_factory=lambda: {"source": 0, "tx": 0, "rx": 0, "ack": 0})
    cca_journal: object = None

    def send(self, command):
        data = command.encode("ascii")
        if self.port.write(data) != len(data):
            raise BenchError(f"{self.role}: incomplete serial command write")

    def require(self, condition, message):
        if not condition:
            raise BenchError(f"{self.role}/{self.node}: {message}")

    def receive(self, config):
        chunk = self.port.read(4096)
        if not chunk:
            return
        self.raw.write(chunk)
        self.pending.extend(chunk)
        lines = self.pending.split(b"\n")
        self.pending = lines.pop()
        self.require(len(self.pending) <= 65536, "unterminated serial record exceeds limit")
        for line in lines:
            if not line.strip():
                continue
            try:
                event = (analyze_oneway.read_json(line) if self.cca_journal is not None
                         else json.loads(line, parse_constant=invalid_json_constant))
                name = event["event"]
                if not isinstance(name, str):
                    raise ValueError("invalid event name")
            except (UnicodeError, ValueError, TypeError, KeyError):
                raise BenchError(f"{self.role}/{self.node}: invalid serial JSON")
            if name == "info":
                if self.asked_info or self.identified:
                    self.require(event.get("node") == self.node, "INFO identity mismatch")
                    self.require(not self.identified, "unexpected duplicate INFO (possible reset)")
                    self.require(event.get("state") == "stopped", "device not stopped")
                    self.require(type(event.get("hz")) is int and event["hz"] == config["band_hz"],
                                 "INFO frequency not approved")
                    self.require(type(event.get("power_dbm")) is int and event["power_dbm"] == POWER_DBM,
                                 "INFO power_dbm mismatch")
                    if config.get("duty10_benchmark") is True:
                        self.require(event.get("version") == "fsk-link-1"
                                     and event.get("implementation") == analyze_oneway.DUTY10_IMPLEMENTATION,
                                      "INFO implementation mismatch for pinned duty10 benchmark")
                    if self.cca_journal is not None:
                        self.require(event.get("version") == "fsk-link-1"
                                     and event.get("implementation") == analyze_oneway.LBT_IMPLEMENTATION,
                                     "INFO implementation mismatch for pinned LBT benchmark")
                    else:
                        self.require(event.get("implementation") not in analyze_oneway.LBT_IMPLEMENTATIONS,
                                     "LBT implementation requires guarded pinned LBT benchmark mode")
                    self.identified = True
                continue
            lbt_terminal_error = (self.cca_journal is not None and self.armed and self.started
                                  and name == "error" and event.get("reason") in analyze_oneway.LBT_FAILURES)
            if name == "error" and not lbt_terminal_error and (self.asked_info or self.armed):
                raise BenchError(f"{self.role}/{self.node}: firmware error: {event!r}")
            if not self.armed:
                self.require(self.cca_journal is None or not self.asked_info, "unexpected pre-arm serial record")
                continue
            self.require(name in ("ready", "start", "source", "tx", "rx", "ack", "crc", "end")
                         or (name == "cca" and self.cca_journal is not None) or lbt_terminal_error,
                         f"unexpected event {name!r}")
            if name == "crc" and "run_id" not in event:
                # RF CRC failures are measurement data, not serial log loss.
                continue
            event_id = event.get("run_id")
            self.require(type(event_id) is int and event_id == config["run_id"], "event run_id mismatch")
            if "node" in event or name == "ready":
                self.require(event.get("node") == self.node, "event identity mismatch")
            self.require(self.end is None, "event arrived after end")
            if name == "ready":
                self.require(self.ready is None, "duplicate ready")
                settings = {key: config[key] for key in ("rate", "payload", "mode", "sleep", "factor", "count")}
                settings.update(role=self.role, ack=int(config["ack"]), hz=config["band_hz"], power_dbm=POWER_DBM)
                for key, expected in settings.items():
                    self.require(type(event.get(key)) is type(expected) and event[key] == expected,
                                 f"ready {key} mismatch")
                if config.get("duty10_benchmark") is True and (
                    config["factor"] == analyze_oneway.DUTY10_FACTOR or "implementation" in event
                ):
                    self.require(event.get("implementation") == analyze_oneway.DUTY10_IMPLEMENTATION,
                                  "ready implementation mismatch for pinned duty10 benchmark")
                if self.cca_journal is not None:
                    self.require(event.get("implementation") == analyze_oneway.LBT_IMPLEMENTATION,
                                 "ready implementation mismatch for pinned LBT benchmark")
                for key in ("bw_hz", "dev_hz"):
                    self.require(type(event.get(key)) is int and event[key] > 0, f"invalid ready {key}")
                rate = config["rate"]
                if rate == 50000 or config.get("topology") == GATEWAY_TOPOLOGY:
                    dev, bw = GATEWAY_TX_PROFILES[rate]
                    self.require(event["dev_hz"] == dev and event["bw_hz"] == bw,
                                 f"ready RF mismatch for {rate} bps (expected deviation {dev} and BW {bw} Hz)")
                self.ready = event
            else:
                self.require(self.ready is not None, f"{name} before ready")
                if name == "start":
                    self.require(not self.started, "duplicate start")
                    self.started = True
                elif name == "crc":
                    continue
                elif name == "end":
                    self.require(self.role == "TX" or self.stop_sent, "RX ended without STOP")
                    self.end = event
                elif name == "cca":
                    self.require(self.started and self.role == "TX", "CCA before TX start")
                    record = analyze_oneway.cca_record(event, config["run_id"], config["count"])
                    encoded = analyze_oneway.cca_line(record)
                    self.require(self.cca_journal.write(encoded) == len(encoded), "incomplete CCA journal write")
                    self.counts["cca"] += 1
                elif lbt_terminal_error:
                    continue  # preserve original bytes and wait for the sender's terminal end
                else:
                    self.require(
                        name == "ack" or name in (("tx", "source") if self.role == "TX" else ("rx",)),
                        f"unexpected {name} event",
                    )
                    self.counts[name] += 1

    def verify_end(self, config):
        if self.cca_journal is not None and self.end.get("reason") in analyze_oneway.LBT_FAILURES:
            raise BenchError(f"TX/{self.node}: sender ended: {self.end['reason']}")
        for key in END_COUNTERS:
            count = self.end.get(key)
            self.require(type(count) is int and count >= 0, f"invalid end counter {key}")
        for key in ("log_drops", "fifo_overruns"):
            self.require(self.end[key] == 0, f"{key}={self.end[key]}")
        for key in ("input_drops", "tx_failed"):
            self.require(self.end.get(key, 0) == 0, f"{key}={self.end[key] if key in self.end else 0}")
        reason = "complete" if self.role == "TX" else "stop"
        self.require(self.end.get("reason", reason) == reason, f"unexpected end reason {self.end.get('reason')!r}")
        if self.role == "TX":
            self.require(self.started, "missing TX start")
            sent, count = self.end["tx_done"], config["count"]
            maximum = 3 * count if config["ack"] else count
            self.require(count <= sent <= maximum, "wrong number of completed transmissions")
            self.require(self.counts["tx"] == sent, "missing or extra TX records")
            self.require(self.counts["ack"] == self.end.get("acks_received", self.counts["ack"]),
                         "missing or extra ACK records vs device counter")
            sources = config["count"] if config["mode"] == "xyz" else 0
            self.require(self.counts["source"] == sources, "missing or extra source records")
        else:
            self.require(self.counts["rx"] == self.end["rx_ok"], "missing or extra RX records")
        self.require(not self.pending.strip(), "truncated serial record")

    def evidence(self):
        return {
            "device": self.device, "node": self.node, "identified": self.identified,
            "ready": self.ready, "start_seen": self.started, "end": self.end,
            "event_counts": self.counts,
        }


def wait_for(endpoints, config, predicate, seconds, label, clock, sleep):
    deadline = clock() + seconds
    while True:
        for endpoint in endpoints.values():
            endpoint.receive(config)
        if predicate():
            return
        if clock() >= deadline:
            raise BenchError(f"timeout waiting for {label}")
        sleep(0.005)


def compare_rf(tx_ready, rx_ready):
    for key in ("hz", "bw_hz", "dev_hz", "power_dbm"):
        if tx_ready[key] != rx_ready[key]:
            raise BenchError(f"TX/RX ready {key} mismatch")


def collect(config, devices, *, root=ROOT, opener=open_port, clock=time.monotonic,
            sleep=time.sleep, notify=None, hold=None):
    """Collect a run, sealing even interrupted or invalid attempts as partial."""
    if config["band_hz"] != BAND_HZ:
        raise BenchError(f"experiment firmware is fixed to {BAND_HZ} Hz")
    factor = config["factor"]
    lbt = config.get("lbt10_benchmark") is True
    sha = config.get("firmware_sha256")
    lbt_pin = analyze_oneway.lbt_pinned(sha)
    if (("lbt10_benchmark" in config and not lbt) or (lbt and "duty10_benchmark" in config)
            or lbt != lbt_pin or sha == analyze_oneway.LBT_LEGACY_SHA256):
        raise BenchError("mixed or unpinned LBT benchmark capture mode")
    if lbt:
        if not (config.get("topology") == GATEWAY_TOPOLOGY and config.get("capture_role") == "TX"
                and set(devices) == {"TX"} and config.get("direction") == "A-to-B"
                and config.get("rx_node") == "pi4-e106" and config.get("ack") is False
                and config.get("tx_authorized") is True
                and any(analyze_oneway.same(r, config["rate"]) for r in config.get("approved_rates", ()))
                and analyze_oneway.lbt_shape(config["rate"], config["payload"], config["count"],
                                             config["mode"], config["sleep"], factor)
                and analyze_oneway.uint(config.get("run_id"), 1, 0xffffffff)):
            raise BenchError("invalid pinned LBT benchmark capture profile")
    elif config.get("duty10_benchmark") is True:
        if not (analyze_oneway.duty10_pinned(config.get("firmware_sha256"))
                and config.get("topology") == GATEWAY_TOPOLOGY and config.get("capture_role") == "TX"
                and set(devices) == {"TX"} and config.get("direction") == "A-to-B"
                and config.get("rx_node") == "pi4-e106" and config.get("ack") is False
                and config.get("tx_authorized") is True
                and config["rate"] in config.get("approved_rates", ())
                and type(factor) is int
                and analyze_oneway.duty10_shape(config["rate"], config["payload"], config["count"],
                                               config["mode"], config["sleep"], factor)):
            raise BenchError("invalid pinned duty10 benchmark capture profile")
    elif type(factor) is not int or not 110 <= factor <= 1000:
        raise BenchError("factor outside 110..1000 requires the pinned duty10 benchmark")
    if config.get("topology") == GATEWAY_TOPOLOGY:
        config = dict(config, **gateway_rate_evidence(config["rate"]))
    if config["rate"] not in FIRMWARE_RATES:
        raise BenchError("rate has no compiled firmware profile")
    if config["mode"] == "xyz" and config["count"] * config["payload"] != 9600:
        raise BenchError("XYZ requires exactly 9600 bytes: use --window-9600")
    check_distinct(devices.values())
    manifest = dict(config, status="partial", reasons=["collection not durably closed"], devices=devices)
    path = reserve(root, manifest)
    endpoints = {}
    reasons = []
    cca_journal = None
    try:
        if lbt:
            fd = os.open(path / analyze_oneway.CCA_FILE, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_APPEND, 0o600)
            cca_journal = os.fdopen(fd, "wb", buffering=0)
            sync_dir(path)
        # Both raw files exist before either device can receive RUN.
        for role, device in devices.items():
            raw = (path / LOGS[role]).open("xb", buffering=0)
            endpoints[role] = Endpoint(role, config[f"{role.lower()}_node"], device, raw)
            if lbt:
                endpoints[role].cca_journal = cca_journal
                endpoints[role].counts["cca"] = 0
        for ep in endpoints.values():
            ep.port = opener(ep.device)
        for ep in endpoints.values():
            ep.asked_info = True
            ep.send("INFO\n")
        wait_for(endpoints, config, lambda: all(ep.identified for ep in endpoints.values()),
                 6, "A/B INFO identities", clock, sleep)

        def arm(ep):
            if lbt:
                guard = getattr(ep.port, "require_lbt_arm", None)
                if guard is None:
                    raise BenchError("pinned LBT capture requires a probed, operator-released ESP lease")
                guard()
            ep.armed = True
            ep.send(run_command(config, ep.role))
            wait_for(endpoints, config, lambda: ep.ready is not None, 10, f"{ep.role} ready", clock, sleep)
            if notify:
                notify(ep.ready)

        rx, tx = endpoints.get("RX"), endpoints.get("TX")
        if rx:
            arm(rx)
        if tx:
            arm(tx)
            if rx:
                compare_rf(tx.ready, rx.ready)
            wait_for(endpoints, config, lambda: tx.end is not None, budget(config), "TX end", clock, sleep)
        elif rx:
            deadline = clock() + hold
            wait_for(endpoints, config, lambda: clock() >= deadline, hold, "RX hold", clock, sleep)
        if rx:
            rx.stop_sent = True
            rx.send("STOP\n")
            wait_for(endpoints, config, lambda: rx.end is not None, LOGGER_SECONDS, "RX end", clock, sleep)
        for ep in endpoints.values():
            ep.verify_end(config)
    except (Exception, KeyboardInterrupt) as exc:
        reasons.append("interrupted" if isinstance(exc, KeyboardInterrupt) else (str(exc) or type(exc).__name__))
        for ep in endpoints.values():
            if ep.armed and ep.end is None and not ep.stop_sent:
                try:
                    ep.stop_sent = True
                    ep.send("STOP\n")
                except (Exception, KeyboardInterrupt) as stop_exc:
                    reasons.append(f"{ep.role} STOP cleanup: {stop_exc}")
        # Best effort: keep the original bytes, including late end or error records.
        for ep in endpoints.values():
            if ep.armed and ep.end is None:
                try:
                    wait_for({ep.role: ep}, config, lambda: ep.end is not None,
                             2, f"{ep.role} cleanup end", clock, sleep)
                except (Exception, KeyboardInterrupt) as drain_exc:
                    reasons.append(f"{ep.role} drain cleanup: {drain_exc}")
    finally:
        manifest["endpoints"] = {role: ep.evidence() for role, ep in endpoints.items()}
        manifest["raw_sha256"] = {}
        if cca_journal is not None:
            try:
                with cca_journal:
                    os.fsync(cca_journal.fileno())
                manifest["raw_sha256"][analyze_oneway.CCA_FILE] = digest(path / analyze_oneway.CCA_FILE)
            except (Exception, KeyboardInterrupt) as exc:
                reasons.append(f"TX CCA archive: {exc}")
        for ep in endpoints.values():
            try:
                if ep.port is not None:
                    ep.port.close()
            except (Exception, KeyboardInterrupt) as exc:
                reasons.append(f"{ep.role} close: {exc}")
            try:
                with ep.raw:
                    os.fsync(ep.raw.fileno())
                manifest["raw_sha256"][LOGS[ep.role]] = digest(path / LOGS[ep.role])
            except (Exception, KeyboardInterrupt) as exc:
                reasons.append(f"{ep.role} archive: {exc}")
        manifest.update(status="partial" if reasons else "complete", reasons=reasons)
        atomic_manifest(path, manifest)
    return path, manifest


def merge(tx_dir, rx_dir, *, root=ROOT):
    """Merge separately sealed captures without changing the source archives."""
    sources = {}
    for role, path in (("TX", tx_dir), ("RX", rx_dir)):
        with (path / "manifest.json").open(encoding="utf-8") as stream:
            item = json.load(stream)
        if item.get("capture_role") != role or item.get("status") not in ("complete", "partial"):
            raise BenchError(f"{path} is not a {role} capture archive")
        sources[role] = (path, item)
    tx, rx = (sources[role][1] for role in ("TX", "RX"))
    for key in MATCH_FIELDS:
        if key not in tx or key not in rx or tx[key] != rx[key]:
            raise BenchError(f"capture manifests disagree on {key}")
    run_id = tx["run_id"]
    if type(run_id) is not int or not 1 <= run_id < 2**32:
        raise BenchError("invalid run_id in capture manifests")
    config = {key: tx[key] for key in MATCH_FIELDS}
    config["capture_role"] = None
    config["capture_sources"] = {role: str(path.resolve()) for role, (path, _) in sources.items()}
    config["endpoints"] = {role: item.get("endpoints", {}).get(role, {}) for role, (_, item) in sources.items()}
    config["devices"] = {role: item.get("devices", {}).get(role) for role, (_, item) in sources.items()}
    manifest = dict(config, status="partial", reasons=["merge not durably closed"])
    path = reserve(root, manifest)
    reasons = []
    raw_hashes = {}
    try:
        for role, (source, item) in sources.items():
            name = LOGS[role]
            if item["status"] != "complete":
                reasons.append(f"{role} capture partial: {item.get('reasons', [])!r}")
            calculated = hashlib.sha256()
            try:
                with (source / name).open("rb") as inp, (path / name).open("xb") as out:
                    for data in iter(lambda: inp.read(65536), b""):
                        out.write(data)
                        calculated.update(data)
                    out.flush()
                    os.fsync(out.fileno())
            except OSError as exc:
                reasons.append(f"{role} archive unavailable: {exc}")
                continue
            raw_hashes[name] = calculated.hexdigest()
            if raw_hashes[name] != item.get("raw_sha256", {}).get(name):
                reasons.append(f"{role} archived bytes lack a matching sealed SHA-256")
        if not reasons:
            compare_rf(config["endpoints"]["TX"]["ready"], config["endpoints"]["RX"]["ready"])
    except (Exception, KeyboardInterrupt) as exc:
        reasons.append("interrupted" if isinstance(exc, KeyboardInterrupt) else (str(exc) or type(exc).__name__))
    finally:
        manifest.update(status="partial" if reasons else "complete", reasons=reasons, raw_sha256=raw_hashes)
        atomic_manifest(path, manifest)
    return path, manifest


def integer_between(low, high):
    def parse(value):
        try:
            number = int(value)
        except ValueError as exc:
            raise argparse.ArgumentTypeError("must be an integer") from exc
        if not low <= number <= high:
            raise argparse.ArgumentTypeError(f"must be in {low}..{high}")
        return number
    return parse


def positive_number(value):
    number = float(value)
    if not math.isfinite(number) or number <= 0:
        raise argparse.ArgumentTypeError("must be positive and finite")
    return number


def sha256(value):
    if not re.fullmatch(r"[a-fA-F0-9]{64}", value):
        raise argparse.ArgumentTypeError("expected a 64-digit SHA-256 hex string")
    return value.lower()


def capture_factor(value):
    if value == str(analyze_oneway.DUTY10_FACTOR):
        return analyze_oneway.DUTY10_FACTOR
    return integer_between(110, 1000)(value)


def add_profile(parser, *, series_capture=False):
    parser.add_argument("--band-hz", type=int, choices=(BAND_HZ,), required=True,
                        help="approve the fixed 868900000 Hz center frequency (verified via ready)")
    parser.add_argument("--profile", required=True, help="operator-approved firmware/RF profile label")
    parser.add_argument("--approve-rate", type=integer_between(1, 2**32 - 1), action="append", required=True,
                        metavar="BPS", help="explicitly approve a rate for this band/profile; repeat as needed")
    parser.add_argument("--firmware-sha256", type=sha256, required=True, help="flashed binary SHA-256")
    parser.add_argument("--node-a", required=True, help="exact INFO node ID for logical node A (fsk-<12 hex>)")
    parser.add_argument("--node-b", required=True, help="exact INFO node ID for logical node B (fsk-<12 hex>)")
    parser.add_argument("--antenna", required=True, help="antenna descriptions for A and B")
    parser.add_argument("--separation-cm", type=positive_number, required=True, metavar="CM",
                        help="actual antenna separation in cm; 10 for the primary experiment")
    parser.add_argument("--sleep", choices=("awake", "light"), default="awake")
    parser.add_argument("--ack", type=int, choices=(0, 1), default=0, help="1 allows RX to transmit ACKs")
    parser.add_argument("--factor", type=capture_factor if series_capture else integer_between(110, 1000), default=110,
                        help="integer throttle factor, 110..1000 (default: 110)")
    parser.add_argument("--allow-tx", action="store_true", help="explicitly consent to RF emission")


def add_single(parser, *, independent=False):
    add_profile(parser, series_capture=independent)
    parser.add_argument("--direction", choices=DIRECTIONS, required=True)
    parser.add_argument("--run-id", type=integer_between(1, 2**32 - 1), required=independent,
                        help="nonzero uint32 (shared on both hosts for capture; generated for run if omitted)")
    parser.add_argument("--rate", type=integer_between(1, 2**32 - 1), required=True, metavar="BPS")
    parser.add_argument("--payload", type=int, choices=PAYLOADS, required=True)
    counts = parser.add_mutually_exclusive_group(required=True)
    counts.add_argument("--count", type=integer_between(1, 300))
    counts.add_argument("--window-9600", action="store_true", help="set count to 9600 / payload")
    parser.add_argument("--mode", choices=("syn", "xyz"), required=True)


def parser_for_cli():
    parser = argparse.ArgumentParser(
        description="Collect SX1262 FSK benchmarks. Never flashes; opens only explicitly supplied ports.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=f"""Durable archives: {ROOT}/<run_id>/ (never overwritten).

Example (plan only, no serial access; substitute your actual binary hash):
  python3 project/experiments/fsk-link/tools/bench.py sweep --band-hz 868900000 \\
    --profile sx1262-fsk --approve-rate 25000 --separation-cm 10 --antenna 'A/B stock' \\
    --node-a fsk-001122334455 --node-b fsk-001122334466 \\
    --firmware-sha256 "$(shasum -a 256 firmware.bin | cut -d ' ' -f 1)"
Add --execute --allow-tx --port-a /dev/cu.A --port-b /dev/cu.B to execute
using your explicit devices. Run a subcommand with --help for its options.
""",
    )
    cmds = parser.add_subparsers(dest="command", required=True)
    run = cmds.add_parser("run", help="collect one run using two explicit local devices")
    add_single(run)
    run.add_argument("--port-a", required=True)
    run.add_argument("--port-b", required=True)
    sweep = cmds.add_parser("sweep", help="emit a JSON matrix without opening hardware unless --execute")
    add_profile(sweep)
    sweep.add_argument("--phase", choices=("initial", "confirm", "window", "all"), default="initial",
                       help="initial: 30; confirm: 3 x 300; window: 9600 bytes; all: these phases in order")
    sweep.add_argument("--direction", choices=DIRECTIONS, action="append", help="repeatable; defaults to both")
    sweep.add_argument("--candidate-rate", type=int, choices=sorted(FIRMWARE_RATES), action="append",
                       help="repeatable; defaults to coarse 25/50/100/150/200/250/300 kbps")
    sweep.add_argument("--payload", type=int, choices=PAYLOADS, action="append",
                       help="repeatable; defaults to 192 bytes in initial and all sizes otherwise")
    sweep.add_argument("--mode", choices=("syn", "xyz"), action="append",
                       help="screen/confirm use syn; window defaults to both; repeat to filter")
    sweep.add_argument("--execute", action="store_true", help="run approved cases; stop after first failure")
    sweep.add_argument("--port-a")
    sweep.add_argument("--port-b")
    capture = cmds.add_parser(
        "capture", help="archive one local endpoint for a separate-host run",
        description="Use identical run ID/settings on both hosts. Start RX first, observe its ready "
                    "JSON on stderr, then promptly start TX with --rx-ready. Budget extra RX hold "
                    "time for coordination. Transfer both sealed directories to a clean merge destination.",
    )
    add_single(capture, independent=True)
    benchmark = capture.add_mutually_exclusive_group()
    benchmark.add_argument("--duty10-benchmark", action="store_true", help=argparse.SUPPRESS)
    benchmark.add_argument("--lbt10-benchmark", action="store_true", help=argparse.SUPPRESS)
    capture.add_argument("--gateway-rx", action="store_true",
                         help="one-way SX1262 -> Pi E106; use --node-b pi4-e106, "
                              "--direction A-to-B, --role TX, --ack 0 and "
                              "--rate 25000..250000 in 25000 bps steps")
    capture.add_argument("--role", choices=("TX", "RX"), required=True)
    capture.add_argument("--port", required=True, help="explicit local serial device for this role")
    capture.add_argument("--hold-seconds", type=positive_number,
                         help="RX only: wait this long after ready before sending STOP")
    capture.add_argument("--rx-ready", action="store_true",
                         help="TX only: confirm matching remote RX ready was observed")
    combine = cmds.add_parser("merge", help="copy separate-host archives to a new run directory and analyze")
    combine.add_argument("--tx-capture", type=Path, required=True, help="directory of original TX capture")
    combine.add_argument("--rx-capture", type=Path, required=True, help="directory of original RX capture")
    return parser


def config_for(args, direction, rate, payload, count, mode, run_id):
    nodes = {"A": args.node_a, "B": args.node_b}
    config = {
        "run_id": run_id, "tx_node": nodes[direction[0]], "rx_node": nodes[direction[-1]],
        "rate": rate, "payload": payload, "count": count, "mode": mode,
        "sleep": args.sleep, "ack": bool(args.ack), "factor": args.factor,
        "firmware_sha256": args.firmware_sha256, "topology": "sx1262-pair",
        "direction": direction, "band_hz": args.band_hz, "profile": args.profile,
        "antenna": args.antenna, "separation_cm": args.separation_cm,
        "approved_rates": sorted(set(args.approve_rate)),
        "tx_authorized": args.allow_tx,
    }
    if getattr(args, "duty10_benchmark", False):
        config["duty10_benchmark"] = True
    if getattr(args, "lbt10_benchmark", False):
        config["lbt10_benchmark"] = True
    return config


def plan_sweep(args):
    phases = ("initial", "confirm", "window") if args.phase == "all" else (args.phase,)
    for phase in phases:
        modes = ("syn", "xyz") if phase == "window" else ("syn",)
        payloads = args.payload or ((192,) if phase == "initial" else PAYLOADS)
        if args.mode:
            modes = tuple(mode for mode in modes if mode in args.mode)
        for direction in dict.fromkeys(args.direction or DIRECTIONS):
            for rate in dict.fromkeys(args.candidate_rate or RATES):
                for payload in dict.fromkeys(payloads):
                    for mode in modes:
                        count = {"initial": 30, "confirm": 300, "window": 9600 // payload}[phase]
                        for trial in range(1, 4 if phase == "confirm" else 2):
                            case = config_for(args, direction, rate, payload, count, mode, None)
                            reasons = []
                            if rate not in FIRMWARE_RATES:
                                reasons.append("no compiled firmware profile for rate")
                            if rate not in args.approve_rate:
                                reasons.append("rate not approved for this band/profile")
                            yield dict(case, phase=phase, trial=trial,
                                       disposition="skipped" if reasons else "planned",
                                       skip_reason="; ".join(reasons) or None)


def device_pair(args, config):
    devices = {"A": args.port_a, "B": args.port_b}
    return {"TX": devices[config["direction"][0]], "RX": devices[config["direction"][-1]]}


def json_output(value, stream=None):
    print(json.dumps(value, default=str, sort_keys=True, allow_nan=False),
          file=stream or sys.stdout, flush=True)


def finish(path, manifest, *, analyze_run):
    output = {"run_dir": str(path), "manifest": manifest}
    if analyze_run and all((path / name).is_file() for name in LOGS.values()):
        try:
            from analyze import analyze
            output["analysis"] = analyze(path)
        except Exception as exc:
            output["analysis_error"] = str(exc)
    analysis = output.get("analysis")
    analysis_invalid = analysis is not None and (
        analysis.get("integrity_ok") is not True or analysis.get("status") in ("partial", "invalid")
    )
    code = int(manifest["status"] != "complete" or "analysis_error" in output or analysis_invalid)
    if "interrupted" in manifest["reasons"]:
        code = 130
    return output, code


def execute(args):
    if args.command == "merge":
        return finish(*merge(args.tx_capture, args.rx_capture), analyze_run=True)
    if (getattr(args, "lbt10_benchmark", False)
            or analyze_oneway.lbt_archive_implementation(args.firmware_sha256)):
        raise BenchError("LBT benchmark requires the guarded gateway_series.py runner")
    if getattr(args, "duty10_benchmark", False) or args.factor == analyze_oneway.DUTY10_FACTOR:
        raise BenchError("duty10 benchmark requires the guarded gateway_series.py runner")
    if not args.profile.strip() or not args.antenna.strip():
        raise BenchError("profile and antenna metadata cannot be empty")
    if not args.node_a.strip() or not args.node_b.strip() or args.node_a == args.node_b:
        raise BenchError("A and B require distinct explicit INFO node IDs")
    if args.command == "sweep":
        cases = list(plan_sweep(args))
        if not cases:
            raise BenchError("no valid cases: initial and confirm are synthetic only; use --phase window for XYZ")
        if not args.execute:
            return {"cases": cases, "executed": False}, 0
        if not (args.port_a and args.port_b and args.allow_tx):
            raise BenchError("sweep --execute requires --port-a, --port-b and --allow-tx")
        if not any(case["disposition"] == "planned" for case in cases):
            raise BenchError("no approved rates in the sweep matrix")
        completed = []
        code = 0
        for case in cases:
            if case["disposition"] == "skipped":
                continue
            config = {key: value for key, value in case.items() if key not in ("disposition", "skip_reason")}
            config["run_id"] = new_id()
            result, code = finish(*collect(config, device_pair(args, config)), analyze_run=True)
            completed.append(result)
            if code:
                break
        return {"cases": cases, "runs": completed, "executed": True}, code
    if args.rate not in args.approve_rate:
        raise BenchError("requested rate is not approved for this band/profile")
    config = config_for(args, args.direction, args.rate, args.payload,
                         args.count or (9600 // args.payload), args.mode, args.run_id or new_id())
    if getattr(args, "gateway_rx", False):
        if (args.role, args.direction, args.node_b, args.ack) != ("TX", "A-to-B", "pi4-e106", 0):
            raise BenchError("E106 profile requires A-to-B TX, node-b pi4-e106 and no ACK")
        config.update(gateway_rate_evidence(args.rate))
        config["topology"] = GATEWAY_TOPOLOGY
    if args.command == "run":
        if not args.allow_tx:
            raise BenchError("run requires --allow-tx")
        return finish(*collect(config, device_pair(args, config)), analyze_run=True)
    if not args.allow_tx and (args.role == "TX" or args.ack):
        raise BenchError("TX capture or ACK-enabled RX capture requires --allow-tx")
    if args.role == "TX" and (not args.rx_ready or args.hold_seconds is not None):
        raise BenchError("TX capture requires --rx-ready and does not accept --hold-seconds")
    if args.role == "RX" and (args.rx_ready or args.hold_seconds is None or args.hold_seconds < budget(config)):
        raise BenchError(f"RX capture requires --hold-seconds >= {math.ceil(budget(config))} "
                         "(plus time for the TX operator to react) and does not accept --rx-ready")
    config["capture_role"] = args.role
    if args.role == "RX":
        config["hold_seconds"] = args.hold_seconds
    return finish(*collect(config, {args.role: args.port}, hold=args.hold_seconds,
                           notify=lambda event: json_output(event, sys.stderr)), analyze_run=False)


def main(argv=None):
    args = parser_for_cli().parse_args(argv)
    try:
        result, code = execute(args)
        json_output(result)
        return code
    except KeyboardInterrupt:
        json_output({"error": "interrupted"}, sys.stderr)
        return 130
    except (BenchError, OSError, ValueError) as exc:
        json_output({"error": str(exc)}, sys.stderr)
        return 1


if __name__ == "__main__":
    def interrupt(_signum, _frame):
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, interrupt)
    sys.exit(main())
