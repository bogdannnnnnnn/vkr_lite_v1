#!/usr/bin/env python3
"""Plan or explicitly execute one bounded ESP -> Pi E106 screening series."""

import argparse
from datetime import datetime
import json
import math
import os
import re
import signal
import stat
import subprocess
import sys
import time
from pathlib import Path

import bench

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from gateway import analyze_oneway
from gateway import capture as gateway
from gateway.summarize_series import duty10_result
from tools import lbt_probe


BASE = 50000
OFFERED = tuple(gateway.RX_RATES)
SCREEN_ORDER = (BASE, 25000, *OFFERED[2:])
HAL_ROOT = "/home/pi4/lora-diagnostics/vkr-sx1302-hal"
DEPLOYMENT = r"/home/pi4/fsk-link-bench/gateway-[A-Za-z0-9]{8}"
RAW_FILES = ("run.json", "rx.jsonl", "hal.log")
FACTOR = 110
SSH_TIMEOUT = 4
READY_TIMEOUT = 40
GATE_WAIT = 12
ARM_CHECK = 4
READY_MARGIN = 30
XYZ_MARGIN = 10
WORKER_OVERHEAD = 45  # start/stop resets (8s each), worker grace (15s), setup/watchdog
RESTORE_RESERVE = 60
WARM_TIMEOUT = 100
RELEASE_TIMEOUT = 900
INFO_POLL = 1
INFO_CLOCK_SLACK_S = 5
TXDIAG_SHA256 = "5f450fbdf28eac9f479c8c712d32d4ee0b3b43c33fb78fcb85ff2cd28409d7f1"
TXDIAG_IMPLEMENTATION = "fsk-link-txdiag-1"


class SeriesError(RuntimeError):
    pass


class InfoTimeout(SeriesError):
    pass


def nonblank(value):
    if not value.strip():
        raise argparse.ArgumentTypeError("must not be empty")
    return value


def eirp(value):
    number = float(value)
    if not math.isfinite(number):
        raise argparse.ArgumentTypeError("EIRP must be finite")
    return number


def parser_for_cli():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--location", required=True, type=nonblank)
    parser.add_argument("--band-hz", required=True, type=int, choices=(bench.BAND_HZ,))
    parser.add_argument("--eirp-dbm", required=True, type=eirp, help="attested upper bound, not a radio setting")
    parser.add_argument("--rf-attestation", required=True, type=nonblank,
                        help="location-specific authorization reference covering EIRP, emissions and duty limits")
    parser.add_argument("--profile", required=True, type=nonblank)
    parser.add_argument("--firmware-sha256", required=True, type=bench.sha256)
    parser.add_argument("--node", required=True, help="exact ESP INFO node (fsk-<12 lowercase hex>)")
    parser.add_argument("--antenna", required=True, type=nonblank, help="approved ESP/Pi antenna pair")
    parser.add_argument("--separation-cm", required=True, type=bench.positive_number)
    parser.add_argument("--approve-rate", required=True, action="append", type=int, choices=OFFERED)
    matrix = parser.add_mutually_exclusive_group()
    matrix.add_argument("--full-matrix", action="store_true", help="repeat alternate cases at all eligible rates")
    matrix.add_argument("--baseline-only", action="store_true", help="only the one-packet 50 kbit/s baseline")
    matrix.add_argument("--speed-only", action="store_true", help="baseline and 30-packet speed screens only")
    matrix.add_argument("--duty10-benchmark", action="store_true",
                         help="pinned duty10 firmware only: baseline, approved 50/75/100 kbit/s screens, 50 kbit/s XYZ")
    matrix.add_argument("--lbt10-benchmark", action="store_true",
                        help="pinned LBT firmware only: 50 kbit/s baseline, synthetic and real XYZ")
    parser.add_argument("--execute", action="store_true")
    parser.add_argument("--allow-tx", action="store_true")
    parser.add_argument("--port", type=nonblank)
    parser.add_argument("--pi-host", help="host name or IPv4 of the existing pi4 SSH master")
    parser.add_argument("--control-path", help="absolute path of the trusted existing SSH control socket")
    parser.add_argument("--remote-dir", help="previously deployed /home/pi4/fsk-link-bench/gateway-XXXXXXXX")
    parser.add_argument("--out", type=Path, help="new directory for series evidence; parent must exist")
    release = parser.add_mutually_exclusive_group()
    release.add_argument("--released", action="store_true", help="operator has released the unit/SPI for this window")
    release.add_argument("--await-release", type=Path, help="warm ESP first, then await a fresh local release JSON")
    parser.add_argument("--restore-owner", type=nonblank, help="operator responsible for restoring service")
    parser.add_argument("--maintenance-seconds", type=bench.integer_between(1, 86400),
                        help="seconds remaining from execution start, including restoration")
    return parser


def budget_for(case):
    # Match bench.budget's no-ACK pacing/handling and logger drain, but omit
    # its worst-case cold hold: the same-port INFO guard must already be open.
    # Add allowance for TX ready, USB queue, and cleanup, then XYZ acquisition.
    per_packet = (case["payload"] + 64) * 8 / case["rate"] * (case["factor"] + 1) + 0.04
    if case.get("lbt10_benchmark") is True:
        per_packet += analyze_oneway.LBT_BUDGET_PER_PACKET_S
    tx_seconds = math.ceil(case["count"] * per_packet + bench.LOGGER_SECONDS) + 20
    if case["mode"] == "xyz":
        tx_seconds += XYZ_MARGIN
    return tx_seconds, READY_TIMEOUT + ARM_CHECK + tx_seconds + READY_MARGIN


def plan(args):
    duty10 = args.duty10_benchmark
    lbt = getattr(args, "lbt10_benchmark", False)
    if lbt and any((duty10, args.full_matrix, args.baseline_only, args.speed_only)):
        raise SeriesError("--lbt10-benchmark cannot be combined with another series mode")
    if args.firmware_sha256 == analyze_oneway.LBT_LEGACY_SHA256:
        raise SeriesError("historic LBT image is for archive analysis only")
    if lbt and not analyze_oneway.lbt_pinned(args.firmware_sha256):
        raise SeriesError("--lbt10-benchmark requires the pinned LBT_SHA256")
    if not lbt and analyze_oneway.lbt_pinned(args.firmware_sha256):
        raise SeriesError("LBT_SHA256 requires --lbt10-benchmark")
    if duty10 and not analyze_oneway.duty10_pinned(args.firmware_sha256):
        raise SeriesError("--duty10-benchmark requires the pinned DUTY10_SHA256")

    def row(phase, rate, count, payload=192, mode="syn", sleep="awake", factor=FACTOR):
        case = dict(phase=phase, rate=rate, count=count, payload=payload, mode=mode,
                    sleep=sleep, factor=factor, ack=False, skip_reason=None)
        if duty10:
            case["duty10_benchmark"] = True
        if lbt:
            case["lbt10_benchmark"] = True
        case.update(bench.gateway_rate_evidence(rate))
        tx_seconds, listen = budget_for(case)
        if args.await_release:
            listen += SSH_TIMEOUT  # final maintenance --status before RUN
        case.update(tx_budget_s=tx_seconds, listen_s=listen)
        if rate not in args.approve_rate:
            disposition, reason = "not_approved", "rate not approved for this location and antenna setup"
        elif listen > gateway.MAX_CAPTURE_SECONDS:
            disposition, reason = "over_worker_limit", "listen budget exceeds 900 seconds"
        else:
            disposition, reason = "planned", None
        # Collection and cleanup beyond the listen interval, three file copies,
        # gate probing, and a small allowance for local bookkeeping.
        overhead = WORKER_OVERHEAD + 3 * SSH_TIMEOUT + 10
        if phase != "baseline":
            overhead += GATE_WAIT
        return dict(case, disposition=disposition, skip_reason=reason,
                    maintenance_s=listen + overhead if not reason else 0)

    if lbt:
        return [row(phase, BASE, count, mode=mode, factor=factor)
                for phase, count, mode, factor in analyze_oneway.LBT_ROWS]
    cases = [row("baseline", BASE, 1)]
    if duty10:
        factor = analyze_oneway.DUTY10_FACTOR
        cases.extend(row("screen", rate, 30, factor=factor) for rate in analyze_oneway.DUTY10_RATES)
        cases.append(row("xyz", BASE, 50, mode="xyz", factor=factor))
        return cases
    if args.baseline_only:
        return cases
    cases.extend(row("screen", rate, 30) for rate in SCREEN_ORDER)
    if args.speed_only:
        return cases
    for rate in (SCREEN_ORDER if args.full_matrix else (BASE,)):
        cases.append(row("sleep-comparison", rate, 30, sleep="light"))
        cases.append(row("xyz", rate, 50, mode="xyz"))
        if rate == BASE:
            cases.append(row("xyz", rate, 50, mode="xyz", sleep="light"))
        cases.extend(row("xyz", rate, 9600 // payload, payload, mode="xyz")
                     for payload in (96, 48))
    return cases


def tx_cli(args, case, run_id):
    flags = [
        "capture", "--gateway-rx", "--role", "TX", "--direction", "A-to-B",
        "--band-hz", str(args.band_hz), "--profile", args.profile,
        "--firmware-sha256", args.firmware_sha256, "--node-a", args.node, "--node-b", "pi4-e106",
        "--antenna", args.antenna, "--separation-cm", str(args.separation_cm),
        "--port", args.port, "--rate", str(case["rate"]), "--payload", str(case["payload"]),
        "--mode", case["mode"], "--sleep", case["sleep"], "--ack", "0", "--factor", str(case["factor"]),
        "--run-id", str(run_id), "--rx-ready", "--allow-tx",
    ]
    if case.get("duty10_benchmark") is True:
        flags.append("--duty10-benchmark")
    if case.get("lbt10_benchmark") is True:
        flags.append("--lbt10-benchmark")
    flags.extend(["--window-9600"] if case["mode"] == "xyz" else ["--count", str(case["count"])])
    for rate in sorted(set(args.approve_rate)):
        flags.extend(["--approve-rate", str(rate)])
    return flags


def capture_command(remote_dir, case, run_id):
    # Remote SSH executes a command string. All nonconstant words are constrained here.
    if (re.fullmatch(DEPLOYMENT, remote_dir) is None or type(run_id) is not int
            or not 1 <= run_id <= 0xffffffff or type(case["rate"]) is not int
            or case["rate"] not in gateway.RX_RATES or type(case["listen_s"]) is not int
            or not 1 <= case["listen_s"] <= gateway.MAX_CAPTURE_SECONDS):
        raise SeriesError("invalid remote capture parameters")
    return [
        "/usr/bin/python3", "-B", f"{remote_dir}/capture.py", "--hal-root", HAL_ROOT, "run",
        "--run-id", str(run_id), "--seconds", str(case["listen_s"]), "--rate", str(case["rate"]),
    ]


def require_execution(args, cases):
    if args.firmware_sha256 == analyze_oneway.LBT_LEGACY_SHA256:
        raise SeriesError("historic LBT image cannot execute")
    if (getattr(args, "lbt10_benchmark", False) or analyze_oneway.lbt_pinned(args.firmware_sha256)
            or any("lbt10_benchmark" in case for case in cases)):
        if not getattr(args, "lbt10_benchmark", False) or not analyze_oneway.same(cases, plan(args)):
            raise SeriesError("LBT execution cases must match the pinned benchmark plan")
        if not args.await_release:
            raise SeriesError("LBT execution requires --await-release and a successful non-emitting probe")
    if args.duty10_benchmark and not analyze_oneway.same(cases, plan(args)):
        raise SeriesError("duty10 execution cases must match the pinned benchmark plan")
    if not all((args.allow_tx, args.port, args.out, args.pi_host, args.control_path, args.remote_dir)):
        raise SeriesError("execution needs --allow-tx, --port, --out, --pi-host, --control-path and --remote-dir")
    if args.await_release:
        if args.released or args.restore_owner or args.maintenance_seconds is not None:
            raise SeriesError("--await-release gets operator and seconds from the release JSON only")
        if not args.await_release.is_absolute() or not args.await_release.parent.is_dir():
            raise SeriesError("--await-release requires an absolute path in an existing directory")
        require_absent(args.await_release)
    elif not all((args.released, args.restore_owner, args.maintenance_seconds)):
        raise SeriesError("execution needs --released, --restore-owner and --maintenance-seconds or --await-release")
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9.-]{0,252}", args.pi_host):
        raise SeriesError("invalid Pi host")
    if not re.fullmatch(r"/[A-Za-z0-9_./-]+", args.control_path):
        raise SeriesError("SSH control path must be literal and absolute")
    if not re.fullmatch(DEPLOYMENT, args.remote_dir):
        raise SeriesError("remote directory is not an allowed deployment")
    if cases[0]["disposition"] != "planned":
        raise SeriesError("50 kbit/s baseline must be approved and eligible; no other rate will run")
    if not args.await_release and args.maintenance_seconds < maintenance_needed(cases):
        raise SeriesError(f"release window requires at least {maintenance_needed(cases)} s including restoration")


def maintenance_needed(cases, await_release=False):
    return SSH_TIMEOUT * (2 if await_release else 1) + RESTORE_RESERVE + sum(
        case["maintenance_s"] for case in cases)


def require_absent(path):
    try:
        path.lstat()
    except FileNotFoundError:
        return
    raise SeriesError("--await-release file must not exist before WARM_READY")


def read_release(path, warm_ns):
    """Open the actual local file without following links or blocking on special files."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return None
    with os.fdopen(fd, "rb") as stream:
        meta = os.fstat(stream.fileno())
        if (not stat.S_ISREG(meta.st_mode) or meta.st_uid != os.geteuid() or meta.st_mode & 0o077
                or meta.st_nlink != 1 or min(meta.st_mtime_ns, meta.st_ctime_ns) < warm_ns):
            raise SeriesError("release JSON must be a fresh owner-only regular file created after WARM_READY")
        raw = stream.read(4097)
    if len(raw) > 4096:
        raise SeriesError("release JSON too large")
    item = json.loads(raw, parse_constant=bench.invalid_json_constant)
    if (not isinstance(item, dict) or item.keys() != {"operator", "remaining_seconds"}
            or not isinstance(item["operator"], str) or not item["operator"].strip()
            or type(item["remaining_seconds"]) is not int or not 1 <= item["remaining_seconds"] <= 7200):
        raise SeriesError("release JSON needs operator and remaining_seconds (1..7200)")
    return item, max(0, (time.time_ns() - meta.st_mtime_ns) / 1e9)


def maintenance_status(args):
    # Same already validated, fixed deployment as capture.py; no user-supplied shell syntax.
    if not re.fullmatch(DEPLOYMENT, args.remote_dir):
        raise SeriesError("remote directory is not an allowed deployment")
    started = time.monotonic()
    result = subprocess.run([*ssh_prefix(args), "--", f"pi4@{args.pi_host}",
                             "/bin/bash", f"{args.remote_dir}/maintenance.sh", "--status"],
                            stdin=subprocess.DEVNULL, check=True, timeout=SSH_TIMEOUT, capture_output=True)
    match = re.fullmatch(rb"MAINTENANCE_READY original_state=(active|inactive) remaining_seconds=([0-9]{1,4}) "
                         rb"deadline_utc=([0-9T:+-]{25})\r?\n?", result.stdout)
    if not match:
        raise SeriesError("Pi maintenance supervisor did not report a valid active window")
    original, seconds, expiry = (part.decode("ascii") for part in match.groups())
    deadline = datetime.fromisoformat(expiry)
    if not 1 <= int(seconds) <= 7200 or deadline.utcoffset() is None or deadline.utcoffset().total_seconds() != 0:
        raise SeriesError("invalid Pi maintenance deadline or remaining time")
    return dict(original_state=original, remaining_seconds=int(seconds), deadline_utc=expiry), started + int(seconds)


def ssh_prefix(args):
    # A missing/dropped master cannot silently establish a new network connection.
    return ["/usr/bin/ssh", "-F", "/dev/null", "-S", args.control_path,
            "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes", "-o", "ControlMaster=no",
            "-o", "ProxyCommand=/usr/bin/false", "-T"]


def save(path, data):
    temp = path.with_suffix(".tmp")
    with temp.open("w", encoding="utf-8") as stream:
        json.dump(data, stream, indent=2, allow_nan=False)
        stream.write("\n")
        stream.flush()
        os.fsync(stream.fileno())
    temp.replace(path)
    bench.sync_dir(path.parent)


class PiCapture:
    def __init__(self, args, case, run_id, directory, evidence):
        self.args, self.case, self.run_id = args, case, run_id
        self.directory, self.evidence = directory, evidence
        self.command = capture_command(args.remote_dir, case, run_id)
        self.ssh = [*ssh_prefix(args), "--", f"pi4@{args.pi_host}"]
        self.path = self.proc = None

    def discover(self):
        raw = (self.directory / "pi-stdout.log").read_bytes()
        if not raw:
            return
        # A partial line can be visible while the SSH process is still writing it.
        if b"\n" not in raw and self.proc.poll() is None:
            return
        expected = (rf"{re.escape(self.args.remote_dir)}/\.runtime/{gateway.TOPOLOGY}"
                    rf"-[0-9]{{8}}T[0-9]{{6}}Z-{self.run_id:08x}-[a-z0-9_]{{8}}")
        path = raw.decode("ascii").strip()
        if re.fullmatch(expected, path) is None:
            raise SeriesError("unexpected Pi dataset path; refusing remote file access")
        self.path = self.evidence["pi_dataset"] = path

    def ready(self):
        self.started = time.monotonic()
        self.deadline = self.started + self.case["listen_s"] + WORKER_OVERHEAD
        with (self.directory / "pi-stdout.log").open("xb") as out, \
                (self.directory / "pi-stderr.log").open("xb") as err:
            self.proc = subprocess.Popen([*self.ssh, *self.command], stdin=subprocess.DEVNULL,
                                         stdout=out, stderr=err, start_new_session=True)
        while time.monotonic() - self.started < READY_TIMEOUT:
            if self.proc.poll() is not None:
                raise SeriesError(f"Pi capture exited before ready ({self.proc.returncode})")
            if self.path is None:
                self.discover()
            if self.path:
                with (self.directory / "pi-probe.stderr").open("ab") as err:
                    check = subprocess.run([*self.ssh, "/usr/bin/head", "-n", "1", "--",
                                            f"{self.path}/rx.jsonl"], stdin=subprocess.DEVNULL,
                                           stdout=subprocess.PIPE, stderr=err, timeout=SSH_TIMEOUT)
                if check.returncode == 255:
                    raise SeriesError("SSH failed during Pi ready check")
                if check.returncode == 0 and check.stdout:
                    event = json.loads(check.stdout)
                    if (not isinstance(event, dict) or event.get("type") != "ready"
                            or type(event.get("bitrate_bps")) is not int
                            or event["bitrate_bps"] != self.case["rate"]):
                        raise SeriesError("Pi did not report matching receiver ready")
                    with (self.directory / "pi-ready.jsonl").open("xb") as stream:
                        stream.write(check.stdout)
                        stream.flush()
                        os.fsync(stream.fileno())
                    self.evidence["pi_ready"] = event
                    return
            time.sleep(0.2)
        raise SeriesError("timed out waiting for Pi receiver ready")

    def can_arm(self):
        return (self.proc.poll() is None
                and time.monotonic() + self.case["tx_budget_s"] + READY_MARGIN
                < self.started + self.case["listen_s"])

    def archive(self):
        """Wait for normal reset/lock release and fetch original bytes, even on failure."""
        issues = []
        if self.proc is None:
            return issues

        def wait():
            return self.proc.wait(timeout=max(0, self.deadline - time.monotonic()))

        try:
            try:
                code = wait()
            except KeyboardInterrupt:
                issues.append("interrupted while waiting for Pi closure")
                code = wait()
        except subprocess.TimeoutExpired:
            self.proc.kill()  # local SSH client only; remote state is now uncertain
            code = self.proc.wait(timeout=SSH_TIMEOUT)
            issues.append("Pi capture exceeded deadline; remote cleanup not verified")
        self.evidence["pi_exit"] = code
        if code != 0:
            issues.append(f"Pi capture status {code}")
        if self.path is None:
            self.discover()
        if self.path is None:
            return [*issues, "Pi did not announce a dataset"]
        dest = self.directory / "pi"
        dest.mkdir()
        closed = False
        for name in RAW_FILES:
            partial = dest / (name + ".partial")
            try:
                with partial.open("xb") as out, (self.directory / "pi-copy.stderr").open("ab") as err:
                    result = subprocess.run([*self.ssh, "/bin/cat", "--", f"{self.path}/{name}"],
                                            stdin=subprocess.DEVNULL, stdout=out, stderr=err, timeout=SSH_TIMEOUT)
                    out.flush()
                    os.fsync(out.fileno())
                if result.returncode == 0:
                    if name == "run.json":
                        meta = json.loads(partial.read_bytes())
                        closed = (isinstance(meta, dict) and meta.get("run_id") == self.run_id
                                  and meta.get("bitrate_bps") == self.case["rate"]
                                  and meta.get("state") in ("complete", "error", "interrupted")
                                  and type(meta.get("ended_unix_ns")) is int)
                        self.evidence["pi_closed_metadata"] = closed
                        if not closed:
                            issues.append("Pi closing metadata could not be verified")
                    if closed:
                        partial.replace(dest / name)
                    bench.sync_dir(dest)
                else:
                    issues.append(f"copy {name}: SSH/cat status {result.returncode}")
            except (OSError, ValueError, subprocess.SubprocessError, KeyboardInterrupt) as exc:
                issues.append(f"copy {name}: {exc or type(exc).__name__}")
        if closed and (self.directory / "pi-ready.jsonl").is_file() and (dest / "rx.jsonl").is_file():
            with (dest / "rx.jsonl").open("rb") as stream:
                if stream.readline() != (self.directory / "pi-ready.jsonl").read_bytes():
                    issues.append("copied Pi ready record differs from pre-arm evidence")
        return issues


def firmware_implementation(firmware_sha256):
    if analyze_oneway.lbt_pinned(firmware_sha256):
        return analyze_oneway.LBT_IMPLEMENTATION
    if analyze_oneway.duty10_pinned(firmware_sha256):
        return analyze_oneway.DUTY10_IMPLEMENTATION
    return TXDIAG_IMPLEMENTATION if firmware_sha256 == TXDIAG_SHA256 else None


def check_info(info, node, expected_implementation):
    if (not isinstance(info, dict) or info.get("event") != "info" or info.get("node") != node
            or info.get("state") != "stopped" or info.get("version") != "fsk-link-1"
            or info.get("hz") != bench.BAND_HZ or info.get("power_dbm") != bench.POWER_DBM
            or any(type(info.get(k)) is not int or info[k] < 0 for k in ("t_us", "next_tx_us", "boot_hold_us"))
            or info["boot_hold_us"] == 0):
        raise SeriesError("invalid idle ESP INFO for boot/duty guard")
    if expected_implementation is None:
        if "implementation" in info:
            raise SeriesError("ESP INFO implementation is unexpected for the supplied firmware SHA-256")
    elif info.get("implementation") != expected_implementation:
        raise SeriesError(f"ESP INFO implementation does not match pinned firmware: expected {expected_implementation}")
    return info["t_us"] >= max(info["next_tx_us"], info["boot_hold_us"])


class EspLease:
    """Own one native serial handle and track INFO continuity across bench wrappers."""

    def __init__(self, port, node, firmware_sha256=None):
        self.port, self.node = port, node
        self.implementation = firmware_implementation(firmware_sha256)
        self.info = self.sampled = None
        self.lbt_probe_clear = self.lbt_released = False

    def require_lbt_arm(self, port):
        if (port is not self.port or self.implementation != analyze_oneway.LBT_IMPLEMENTATION
                or not self.lbt_probe_clear or not self.lbt_released):
            raise SeriesError("LBT arm requires a clear probe and operator release on the same ESP lease")

    def gate_open(self, event):
        return check_info(event, self.node, self.implementation)

    def accept(self, event):
        try:
            return self.accept_info(event)
        except SeriesError:
            self.lbt_probe_clear = self.lbt_released = False
            raise

    def accept_info(self, event):
        opened = self.gate_open(event)
        sampled = time.monotonic()
        if self.info is not None:
            device_elapsed = (event["t_us"] - self.info["t_us"]) / 1e6
            # A reset during a long Pi archive can leave a new uptime greater
            # than the preceding sample. Check progress against host elapsed
            # time too; allow serial scheduling latency and clock drift.
            elapsed_floor = (sampled - self.sampled) * 0.99 - INFO_CLOCK_SLACK_S
            if (device_elapsed <= 0 or device_elapsed < elapsed_floor
                    or event["boot_hold_us"] != self.info["boot_hold_us"]):
                raise SeriesError("ESP clock continuity or boot guard changed; possible reset")
        self.info, self.sampled = event, sampled
        return opened

    def query(self, timeout, *, initial=False):
        deadline = time.monotonic() + timeout
        if self.port.write(b"INFO\n") != 5:
            raise SeriesError("incomplete ESP guard INFO write")
        pending = b""
        received = 0
        while time.monotonic() < deadline:
            chunk = self.port.read(4096)
            received += len(chunk)
            if received > 65536:
                raise SeriesError("oversized ESP guard reply")
            pending += chunk
            while b"\n" in pending:
                line, pending = pending.split(b"\n", 1)
                if not line.strip():
                    continue
                try:
                    event = (analyze_oneway.read_json(line) if self.implementation == analyze_oneway.LBT_IMPLEMENTATION
                             else json.loads(line, parse_constant=bench.invalid_json_constant))
                except (ValueError, UnicodeError):
                    if initial and self.info is None and not line.lstrip().startswith((b"{", b"[")):
                        continue  # initial ROM noise, never logged or decoded into diagnostics
                    raise SeriesError("unexpected data during ESP guard query") from None
                if pending.strip():
                    raise SeriesError("unexpected trailing data during ESP guard query")
                self.accept(event)
                return event
            time.sleep(0.02)
        raise InfoTimeout("ESP guard INFO timed out")

    def warm(self):
        deadline = time.monotonic() + WARM_TIMEOUT
        # Native USB firmware may not yet be reading commands during the ROM banner.
        for attempt in range(3):
            try:
                first = self.query(3, initial=True)
                break
            except InfoTimeout:
                if attempt == 2:
                    raise
        while time.monotonic() + INFO_POLL < deadline:
            time.sleep(INFO_POLL)
            latest = self.query(min(3, deadline - time.monotonic()))
            if self.gate_open(latest):
                return first, latest
        raise SeriesError("ESP boot/duty guard did not open within 100 seconds")


class GuardedPort:
    """Intercept bench.collect's RUN write, not its protocol or archival logic."""

    def __init__(self, port, node, receiver, evidence, persist, *, lease=None, firmware_sha256=None, before_arm=None):
        self.port, self.node, self.receiver = port, node, receiver
        self.evidence, self.persist = evidence, persist
        self.owns_port = lease is None
        self.lease = lease if lease is not None else EspLease(port, node, firmware_sha256)
        self.before_arm = before_arm
        self.pending = b""
        self.info = None
        self.arm_attempted = False
        self.tx_deadline = None

    def close(self):
        if self.owns_port:
            self.port.close()

    def require_lbt_arm(self):
        self.lease.require_lbt_arm(self.port)

    def read(self, size):
        if self.tx_deadline is not None and time.monotonic() >= self.tx_deadline:
            raise SeriesError("ESP TX exceeded warm-run budget; collection stopped")
        data = self.port.read(size)
        if self.info is None:
            self.pending += data
            while b"\n" in self.pending:
                line, self.pending = self.pending.split(b"\n", 1)
                if line.strip():
                    try:
                        event = (analyze_oneway.read_json(line)
                                 if self.lease.implementation == analyze_oneway.LBT_IMPLEMENTATION
                                 else json.loads(line))
                    except (UnicodeError, ValueError):
                        continue  # pass it to bench unchanged so it archives and rejects it
                    if isinstance(event, dict) and event.get("event") == "info":
                        self.info = event
        return data

    def write(self, data):
        if data == b"STOP\n":
            self.tx_deadline = None  # allow bench to drain the stopped sender
            if not self.arm_attempted:
                return len(data)  # a blocked RUN must not touch the idle sender
        if data.startswith(b"RUN "):
            lbt = (self.receiver.case.get("lbt10_benchmark") is True
                   or self.lease.implementation == analyze_oneway.LBT_IMPLEMENTATION)
            if lbt:
                self.require_lbt_arm()
            self.evidence["esp_initial_info"] = self.info
            if not self.lease.accept(self.info):
                # On a cold boot, fail without taking the receiver lock. Between rows
                # a small residual pacing gate is normal and can be rechecked promptly.
                wait = min(GATE_WAIT, max(self.info["boot_hold_us"], self.info["next_tx_us"]) / 1e6
                           - self.info["t_us"] / 1e6)
                if (self.receiver.case["phase"] == "baseline"
                        or self.info["t_us"] < self.info["boot_hold_us"] or wait >= GATE_WAIT):
                    raise SeriesError("ESP guard still active; wait idle before releasing the LoRa unit")
                time.sleep(wait)
                if not self.lease.gate_open(self.lease.query(2)):
                    raise SeriesError("ESP pacing guard still active after bounded wait")
            self.receiver.ready()
            if self.before_arm is not None:
                self.evidence["pi_prearm_status"] = self.before_arm()
            fresh = self.lease.query(ARM_CHECK - 1)
            self.evidence["esp_prearm_info"] = fresh
            self.persist()
            if not self.lease.gate_open(fresh) or not self.receiver.can_arm():
                raise SeriesError("ESP guard or remaining Pi listening budget does not permit arm")
            self.arm_attempted = self.evidence["tx_arm_attempted"] = True
            self.persist()
            if lbt and time.monotonic() - self.lease.sampled >= ARM_CHECK - 1:
                # Fsync can stall after the last INFO. Do not send a RUN
                # against a stale pre-arm continuity sample.
                self.arm_attempted = self.evidence["tx_arm_attempted"] = False
                raise SeriesError("ESP pre-arm INFO became stale before LBT RUN")
            self.tx_deadline = time.monotonic() + self.receiver.case["tx_budget_s"]
        return self.port.write(data)


def run_row(args, case, run_id, directory, *, lease=None, before_arm=None):
    directory.mkdir()
    flags = tx_cli(args, case, run_id)
    evidence = dict(row=case, run_id=run_id, bench_argv=flags, state="partial",
                    reason="attempt has not closed", tx_arm_attempted=False)
    lbt = case.get("lbt10_benchmark") is True
    if lbt:
        evidence["lbt_result"] = analyze_oneway.lbt_unavailable()

    def persist():
        save(directory / "capture.json", evidence)

    persist()
    receiver = PiCapture(args, case, run_id, directory, evidence)
    issues = []
    tx_dir = directory / "tx" / str(run_id)
    try:
        # Parse the actual bench.py capture CLI flags, but run its collector in
        # process to interlock the serial write on the same exclusive ESP port.
        opts = bench.parser_for_cli().parse_args(flags)
        config = bench.config_for(opts, opts.direction, opts.rate, opts.payload,
                                  opts.count or 9600 // opts.payload, opts.mode, opts.run_id)
        config.update(topology=bench.GATEWAY_TOPOLOGY, capture_role=opts.role)
        def opener(device):
            if lease is not None:
                return GuardedPort(lease.port, args.node, receiver, evidence, persist,
                                   lease=lease, before_arm=before_arm)
            return GuardedPort(bench.open_port(device), args.node, receiver, evidence, persist,
                               firmware_sha256=args.firmware_sha256, before_arm=before_arm)

        _, manifest = bench.collect(
            config, {"TX": opts.port}, root=tx_dir.parent,
            opener=opener,
        )
        if manifest["status"] != "complete":
            issues.extend(manifest["reasons"] or ["TX archive did not close cleanly"])
        elif time.monotonic() >= receiver.started + case["listen_s"]:
            issues.append("TX close not confirmed inside conservative Pi listening window")
    except (OSError, ValueError, RuntimeError, bench.BenchError, subprocess.SubprocessError, KeyboardInterrupt) as exc:
        issues.append(str(exc) or type(exc).__name__)
    finally:
        if (tx_dir / "manifest.json").is_file():
            evidence["tx_manifest"] = str(tx_dir / "manifest.json")
        try:
            issues.extend(receiver.archive())
        except (ValueError, RuntimeError, OSError, subprocess.SubprocessError, KeyboardInterrupt) as exc:
            issues.append(str(exc) or type(exc).__name__)
        evidence.update(reason="; ".join(issues) or "archives closed; analysis not yet verified")
        persist()

    if not issues or (lbt and (tx_dir / "manifest.json").is_file()):
        try:
            report = analyze_oneway.analyze(tx_dir, directory / "pi")
            save(directory / "analysis.json", report)
            if lbt:
                evidence["lbt_result"] = report["lbt_result"]
            if not issues:
                evidence.update(classify(case, report))
        except (OSError, ValueError, RuntimeError, KeyboardInterrupt) as exc:
            if not issues:
                evidence.update(reason=f"analysis not verified: {exc or type(exc).__name__}")
    persist()
    return evidence


def classify(case, report):
    count = case["count"]
    sent = report.get("tx_done_records_validated")
    matched = report.get("rx_unique_payload_matched")
    if (report.get("archive_integrity_ok") is not True or type(sent) is not int or sent != count
             or type(matched) is not int or not 0 <= matched <= sent
             or (case.get("duty10_benchmark") is True and (
                 report.get("duty10_benchmark") is not True
                 or not analyze_oneway.same(report.get("factor"), case["factor"])
                 or report.get("tx_implementation") != analyze_oneway.DUTY10_IMPLEMENTATION
                  or (count > 1 and report.get("tx_done_gap_consistent") is not True)))
             or (case.get("lbt10_benchmark") is True and (
                 report.get("lbt10_benchmark") is not True
                 or not analyze_oneway.same(report.get("factor"), case["factor"])
                 or report.get("tx_implementation") != analyze_oneway.LBT_IMPLEMENTATION
                 or analyze_oneway.object_or_empty(report.get("lbt_result")).get("status") != "reconciled"
                 or analyze_oneway.object_or_empty(report.get("lbt_result")).get("outcome") != "complete"
                 or (count > 1 and report.get("tx_done_gap_consistent") is not True)))
            or report.get("nominal_window_shorter_than_tx_done_span") is True
            or (case["mode"] == "xyz" and matched == sent and report.get("xyz_reconstruction_verified") is not True)):
        return dict(state="partial", reason="archive validation or coverage uncertain; see analysis.json")
    stats = dict(unique_tx_done=sent, unique_payload_matches=matched, unobserved=sent - matched,
                  observed_fraction=matched / sent, rf_loss_measured=False)
    if case.get("duty10_benchmark") is True or case.get("lbt10_benchmark") is True:
        stats_extra = dict(verified_useful_bps=report["observed_goodput_sender_wall_bps"])
    else:
        stats_extra = {}
    if not matched:
        return dict(state="closed_no_matches", stats=stats, **stats_extra,
                    reason="closed archives with no validated matches; RF compatibility inconclusive")
    if matched != sent:
        return dict(state="closed_some_matches", stats=stats, **stats_extra,
                    reason="some validated matches; missing deliveries are unobserved")
    return dict(state="closed_all_matched", stats=stats, reason=None, **stats_extra)


def summarize_speed(cases, attempts):
    screens = {attempt["rate"]: attempt for attempt in attempts if attempt["phase"] == "screen"}
    rates = {}
    for case in cases:
        if case["phase"] != "screen":
            continue
        rate = case["rate"]
        attempt = screens.get(rate, {})
        rates[rate] = attempt.get("state", "not_run" if case["disposition"] == "planned" else case["disposition"])
    clean = {"closed_all_matched", "closed_some_matches", "closed_no_matches"}
    return {
        "highest_all_30_matched_rate_bps": max((rate for rate in rates if rates[rate] == "closed_all_matched"), default=None),
        "highest_any_matched_rate_bps": max(
            (rate for rate in rates if rates[rate] in ("closed_all_matched", "closed_some_matches")), default=None),
        "rate_outcomes": rates,
        "all_planned_screen_rows_closed": all(
            rates[case["rate"]] in clean for case in cases if case["phase"] == "screen" and case["disposition"] == "planned"),
    }


def await_release(args, lease, document, path):
    first, ready = lease.warm()
    require_absent(args.await_release)
    needed = maintenance_needed(document["cases"], True)
    if lease.implementation == analyze_oneway.LBT_IMPLEMENTATION:
        probe = document["lbt_probe"]
        try:
            lbt_probe.exchange(lease.port, probe, after_us=ready["t_us"])
        finally:
            save(args.out / lbt_probe.PROBE_FILE, probe)
            save(path, document)
        if probe["status"] == "busy":
            document.update(state="blocked", reason=probe["reason"])
            return None
        lease.lbt_probe_clear = probe["status"] == "clear"
        if not lease.lbt_probe_clear:
            raise SeriesError("LBT probe did not validate a clear window")
        # Confirm advancing same-boot INFO after the exchange and before
        # advertising WARM_READY. A probe is never permission to skip RUN CCA.
        ready = lease.query(3)
        if not lease.gate_open(ready) or ready["t_us"] <= probe["response"]["t_us"]:
            raise SeriesError("ESP guard or clock continuity invalid after LBT probe")
        require_absent(args.await_release)
    save(args.out / "warm.json", dict(node=args.node, firmware_sha256=args.firmware_sha256,
                                      expected_implementation=lease.implementation, initial_info=first, warm_info=ready,
                                      **({"lbt_probe": lbt_probe.PROBE_FILE} if lease.lbt_probe_clear else {}),
                                      release_path=str(args.await_release), minimum_release_s=needed))
    warm_ns = time.time_ns()
    print(f"WARM_READY minimum_release_s={needed}", file=sys.stderr, flush=True)
    end = time.monotonic() + RELEASE_TIMEOUT
    while time.monotonic() < end:
        release = read_release(args.await_release, warm_ns)
        if release is not None:
            item, age = release
            deadline = time.monotonic() + item["remaining_seconds"] - age
            if lease.lbt_probe_clear and not lease.gate_open(lease.query(3)):
                raise SeriesError("ESP guard closed before accepting LBT release")
            if deadline - time.monotonic() < needed:
                raise SeriesError(f"manual release does not provide {needed} s remaining")
            document["operator_release"] = item
            save(path, document)
            lease.lbt_released = lease.lbt_probe_clear
            return deadline
        time.sleep(min(INFO_POLL, max(0, end - time.monotonic())))
        left = end - time.monotonic()
        if left <= 0:
            break
        if not lease.gate_open(lease.query(min(3, left))):
            raise SeriesError("ESP guard closed while awaiting manual release")
    raise SeriesError("manual release timed out; no TX")


def execute_series(args, document):
    cases = document["cases"]
    require_execution(args, cases)
    planned = [case for case in cases if case["disposition"] == "planned"]
    legacy_started = time.monotonic()
    args.out.mkdir(mode=0o700)
    path = args.out / "series.json"
    document.update(executed=True, state="partial", reason="execution not durably closed", attempts=[])
    lbt = getattr(args, "lbt10_benchmark", False)
    if lbt:
        document["lbt_probe"] = lbt_probe.receipt(args.node, args.firmware_sha256)
    save(path, document)
    used = set()
    port = None
    try:
        if args.await_release:
            port = bench.open_port(args.port)
            lease = EspLease(port, args.node, args.firmware_sha256)
            operator_deadline = await_release(args, lease, document, path)
            if operator_deadline is None and document["state"] == "blocked":
                return 0
        else:
            operator_deadline = legacy_started + args.maintenance_seconds
        subprocess.run([*ssh_prefix(args), "-O", "check", "--", f"pi4@{args.pi_host}"],
                       stdin=subprocess.DEVNULL, check=True, timeout=SSH_TIMEOUT,
                       capture_output=True)
        if not args.await_release:
            port = bench.open_port(args.port)
            lease = EspLease(port, args.node, args.firmware_sha256)
        initial_status = None
        required_tail = sum(case["maintenance_s"] for case in planned) + RESTORE_RESERVE
        if args.await_release:
            initial_status, pi_deadline = maintenance_status(args)
            document["pi_maintenance"] = initial_status
            save(path, document)
            operator_deadline = min(operator_deadline, pi_deadline)
            if time.monotonic() + required_tail > operator_deadline:
                raise SeriesError("Pi or operator release has insufficient time for the plan; no TX")
        for case in planned:
            needed_until = time.monotonic() + required_tail
            if needed_until > operator_deadline:
                raise SeriesError("remaining release window cannot fit next row; restore service")

            def before_arm():
                status, pi_end = maintenance_status(args)
                if (status["original_state"], status["deadline_utc"]) != (
                        initial_status["original_state"], initial_status["deadline_utc"]):
                    raise SeriesError("Pi maintenance supervisor window changed; refusing arm")
                if needed_until > min(operator_deadline, pi_end):
                    raise SeriesError("Pi maintenance window no longer fits remaining plan; refusing arm")
                return status

            run_id = bench.new_id()
            while run_id in used:
                run_id = bench.new_id()
            used.add(run_id)
            attempt = dict(run_id=run_id, phase=case["phase"], rate=case["rate"],
                           state="partial", reason="row in progress")
            if args.duty10_benchmark or getattr(args, "lbt10_benchmark", False):
                attempt.update(factor=case["factor"], count=case["count"], mode=case["mode"])
            if case.get("lbt10_benchmark") is True:
                attempt["lbt_result"] = analyze_oneway.lbt_unavailable()
            document["attempts"].append(attempt)
            save(path, document)
            result = run_row(args, case, run_id, args.out / str(run_id), lease=lease,
                             before_arm=before_arm if initial_status is not None else None)
            attempt.update({key: result[key] for key in ("state", "reason", "stats", "verified_useful_bps", "lbt_result")
                            if key in result})
            if lbt and "tx_arm_attempted" in result:
                attempt["tx_arm_attempted"] = result["tx_arm_attempted"]
            save(path, document)
            if case["phase"] == "baseline" and result["state"] != "closed_all_matched":
                raise SeriesError(f"baseline unverified; no further arm: {result['reason']}")
            if result["state"] == "partial":
                raise SeriesError(f"stopping after uncertain row {run_id}: {result['reason']}")
            required_tail -= case["maintenance_s"]
        document.update(state="complete", reason=None)
        return 0
    except (OSError, ValueError, RuntimeError, bench.BenchError, subprocess.SubprocessError, KeyboardInterrupt) as exc:
        document["reason"] = str(exc) or type(exc).__name__
        return 130 if isinstance(exc, KeyboardInterrupt) else 1
    finally:
        if args.speed_only:
            document["speed_result"] = summarize_speed(cases, document["attempts"])
        if args.duty10_benchmark:
            document["duty10_result"] = duty10_result(document["attempts"])
        if port is not None:
            try:
                port.close()
            except OSError as exc:
                document["esp_close_error"] = str(exc)
        if lbt:
            probe = document["lbt_probe"]
            if probe["status"] == "not_attempted":
                probe["reason"] = document["reason"]
                save(args.out / lbt_probe.PROBE_FILE, probe)
            # Only claim zero transmissions if every entered row proves it
            # never attempted RUN (also true if no row was entered).
            no_arm = all(row.get("tx_arm_attempted") is False for row in document["attempts"])
            document["terminal"] = dict(event="series_end", state=document["state"],
                                        reason=document["reason"], zero_transmissions=True if no_arm else None)
        save(path, document)
        if lbt:
            print("SERIES_END " + json.dumps(document["terminal"], ensure_ascii=True),
                  file=sys.stderr, flush=True)


def main(argv=None):
    parser = parser_for_cli()
    args = parser.parse_args(argv)
    if re.fullmatch(r"fsk-[a-f0-9]{12}", args.node) is None:
        parser.error("--node must match fsk-<12 lowercase hex>")
    try:
        cases = plan(args)
    except SeriesError as exc:
        parser.error(str(exc))
    metadata = {k: getattr(args, k) for k in (
        "location", "band_hz", "eirp_dbm", "rf_attestation", "profile", "firmware_sha256",
        "node", "antenna", "separation_cm", "restore_owner", "maintenance_seconds", "remote_dir",
    )}
    metadata.update(approved_rates=sorted(set(args.approve_rate)), port=args.port, pi_host=args.pi_host,
                    allow_tx=args.allow_tx, released=args.released,
                    speed_only=args.speed_only, duty10_benchmark=args.duty10_benchmark,
                    expected_implementation=firmware_implementation(args.firmware_sha256),
                    await_release=str(args.await_release) if args.await_release else None)
    if args.lbt10_benchmark:
        metadata["lbt10_benchmark"] = True
    document = dict(executed=False, metadata=metadata, offered_rates=OFFERED, cases=cases,
                    minimum_release_s=maintenance_needed(cases, bool(args.await_release)),
                    execution_blocked=None if cases[0]["disposition"] == "planned" else "baseline is not eligible")
    try:
        code = execute_series(args, document) if args.execute else 0
    except (SeriesError, OSError) as exc:
        parser.error(str(exc))
    print(json.dumps(document, indent=2, allow_nan=False))
    return code


if __name__ == "__main__":
    def interrupt(_signum, _frame):
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, interrupt)
    raise SystemExit(main())
