#!/usr/bin/env python3
"""Persistent serial control and independent endpoint accounting for ESP-NOW tests.

The daemon is intentionally local-only. Encryption keys are accepted on stdin and
forwarded to firmware, but never saved in reports or included in daemon logs.
"""
from __future__ import annotations

import argparse
from collections import deque
from datetime import datetime, timezone
import json
import math
import os
from pathlib import Path
import secrets
import shlex
import signal
import socket
import stat
import struct
import subprocess
import sys
import tempfile
import threading
import time
import zlib

MAX_REQUEST = 32768
MAX_LINE = 32768
SECRET_FIELDS = {"key_hex", "lmk", "pmk", "password", "token", "secret"}


def utc_now():
    return datetime.now(timezone.utc).isoformat()


def redact(value):
    if isinstance(value, dict):
        return {key: ("<redacted>" if key.lower() in SECRET_FIELDS else redact(item))
                for key, item in value.items()}
    if isinstance(value, list):
        return [redact(item) for item in value]
    return value


def read_json(data):
    value = json.loads(data)
    if not isinstance(value, dict):
        raise ValueError("A JSON object is required")
    return value


def local_request(path, request, timeout=10):
    data = json.dumps(request, separators=(",", ":")).encode() + b"\n"
    if len(data) > MAX_REQUEST:
        raise ValueError("Request too large")
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
        client.settimeout(timeout)
        client.connect(str(path))
        client.sendall(data)
        client.shutdown(socket.SHUT_WR)
        chunks = []
        size = 0
        while True:
            part = client.recv(65536)
            if not part:
                break
            size += len(part)
            if size > 8 * 1024 * 1024:
                raise ValueError("Response too large")
            chunks.append(part)
    return read_json(b"".join(chunks))


class Endpoint:
    """A local socket, optionally reached through the task's authenticated helper."""
    def __init__(self, path, ssh_helper=None, remote_script=None, remote_python="python3"):
        self.path = str(path)
        self.ssh_helper = ssh_helper
        self.remote_script = remote_script
        self.remote_python = remote_python

    def request(self, request, timeout=10):
        if not self.ssh_helper:
            return local_request(self.path, request, timeout)
        return self._remote_request(request, timeout)

    def _helper(self, envelope, timeout):
        completed = subprocess.run(
            [sys.executable, self.ssh_helper, "request"],
            input=json.dumps(envelope), text=True, capture_output=True, timeout=timeout + 8)
        if completed.returncode:
            raise RuntimeError("SSH helper failed")
        return read_json(completed.stdout)

    def _remote_request(self, request, timeout):
        # Transfer response bytes through SFTP, not a rendered shell-output
        # envelope: the operator's existing helper may redact matching numeric
        # strings and corrupt otherwise valid telemetry JSON. Files are private
        # and removed after each request; keys remain confined to request stdin.
        argv = [self.remote_python, self.remote_script, "request", "--socket", self.path]
        remote_directory = str(Path(self.remote_script).parent / "private-results")
        remote_file = remote_directory + "/" + secrets.token_hex(16) + ".json"
        fd, local_file = tempfile.mkstemp(prefix="espnow-result-", suffix=".json")
        os.close(fd)
        command = ("umask 077\nmkdir -p " + shlex.quote(remote_directory) +
                   "\nchmod 700 " + shlex.quote(remote_directory) + "\n" +
                   shlex.join(argv) + " > " + shlex.quote(remote_file))
        envelope = {"command": command, "timeout": timeout + 2,
                    "input": json.dumps(request, separators=(",", ":")) + "\n"}
        try:
            executed = self._helper(envelope, timeout)
            if executed.get("code") not in (0, 1):
                raise RuntimeError("Remote endpoint request failed")
            copied = self._helper({"op": "get", "remote": remote_file, "local": local_file}, timeout)
            if not copied.get("ok"):
                raise RuntimeError("Remote response transfer failed")
            if Path(local_file).stat().st_size > 8 * 1024 * 1024:
                raise ValueError("Remote response too large")
            return read_json(Path(local_file).read_text())
        finally:
            Path(local_file).unlink(missing_ok=True)
            try:
                self._helper({"command": "rm -f " + shlex.quote(remote_file), "timeout": 5}, 5)
            except Exception:
                pass

    def command(self, command, **kwargs):
        result = self.request({"command": command, **kwargs})
        if not result.get("ok"):
            raise RuntimeError("Firmware command rejected: " + command)
        status = result.get("status")
        if not isinstance(status, dict):
            raise RuntimeError("Firmware response lacks status")
        return status


class SerialEndpoint:
    def __init__(self, port, baud=921600):
        import serial
        # Native USB CDC needs DTR for the device to write back. Keep RTS low,
        # never pulse either line per command. UART bridges do not need DTR.
        native_usb = "usbmodem" in str(port) or Path(port).name.startswith("ttyACM")
        self.serial = serial.Serial(port=None, baudrate=baud, timeout=.05,
                                    write_timeout=2, exclusive=True)
        self.serial.dtr = native_usb
        self.serial.rts = False
        self.serial.port = port
        self.serial.open()
        self.condition = threading.Condition()
        self.command_lock = threading.Lock()
        self.responses = {}
        self.pending_ids = set()
        self.events = deque(maxlen=100)
        self.capture = deque(maxlen=1000)
        self.capture_dropped = 0
        self.capture_total = 0
        self.last_status = None
        self.invalid_lines = 0
        self.reader_error = None
        self.closed = False
        self.thread = threading.Thread(target=self._read, daemon=True)
        self.thread.start()

    def _read(self):
        pending = bytearray()
        try:
            while not self.closed:
                part = self.serial.read(4096)
                if not part:
                    continue
                pending.extend(part)
                while b"\n" in pending:
                    raw, _, rest = pending.partition(b"\n")
                    pending = bytearray(rest)
                    if len(raw) > MAX_LINE:
                        self.invalid_lines += 1
                        continue
                    try:
                        row = read_json(raw)
                    except (ValueError, UnicodeError):
                        self.invalid_lines += 1
                        continue
                    with self.condition:
                        if isinstance(row.get("status"), dict):
                            self.last_status = row["status"]
                        if row.get("type") == "response":
                            request_id = row.get("request_id", row.get("id"))
                            if request_id in self.pending_ids:
                                self.responses[request_id] = redact(row)
                        elif row.get("type") == "packet":
                            self.capture_total += 1
                            if len(self.capture) == self.capture.maxlen:
                                self.capture_dropped += 1
                            self.capture.append({"host_received_utc": utc_now(), **redact(row)})
                        else:
                            self.events.append(redact(row))
                        self.condition.notify_all()
                if len(pending) > MAX_LINE:
                    pending.clear()
                    self.invalid_lines += 1
        except Exception as error:
            with self.condition:
                self.reader_error = type(error).__name__
                self.condition.notify_all()

    def command(self, request):
        with self.command_lock:
            request_id = secrets.token_hex(8)
            payload = {**request, "request_id": request_id}
            with self.condition:
                self.pending_ids.add(request_id)
            try:
                encoded = (json.dumps(payload, separators=(",", ":")) + "\n").encode()
                if self.serial.write(encoded) != len(encoded):
                    raise TimeoutError("Incomplete serial command write")
                # pyserial.write is unbuffered and has write_timeout=2. Calling
                # tcdrain/flush here could block indefinitely after USB loss;
                # the correlated firmware response is the delivery boundary.
                deadline = time.monotonic() + 6
                with self.condition:
                    while request_id not in self.responses:
                        if self.reader_error:
                            raise RuntimeError("Serial reader failed")
                        remaining = deadline - time.monotonic()
                        if remaining <= 0:
                            raise TimeoutError("Firmware response timeout")
                        self.condition.wait(remaining)
                    return self.responses.pop(request_id)
            finally:
                with self.condition:
                    self.pending_ids.discard(request_id)
                    self.responses.pop(request_id, None)

    def handle(self, request):
        operation = request.get("op")
        if operation == "capture_clear":
            with self.condition:
                self.capture.clear()
                self.capture_dropped = self.capture_total = 0
            return {"ok": True}
        if operation == "capture":
            with self.condition:
                return {"ok": True, "packets": list(self.capture),
                        "total": self.capture_total, "dropped": self.capture_dropped}
        if operation == "daemon_status":
            with self.condition:
                return {"ok": not self.reader_error, "last_status": self.last_status,
                        "serial_invalid_lines": self.invalid_lines,
                        "reader_error": self.reader_error, "events": list(self.events)}
        if operation == "close":
            self.closed = True
            return {"ok": True}
        if operation is not None or request.get("command") not in {
            "status", "config", "start", "stop", "field_config", "field_start",
            "field_stop", "field_status", "field_disable",
        }:
            raise ValueError("Unknown operation")
        return self.command(request)

    def close(self):
        self.closed = True
        self.thread.join(timeout=1)
        self.serial.close()


def serve(port, path, baud):
    path = Path(path)
    parent = path.parent
    if parent.exists():
        info = parent.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid():
            raise RuntimeError("Socket directory must be owned by this user")
        if stat.S_IMODE(info.st_mode) & 0o077:
            raise RuntimeError("Socket directory must have mode 0700")
    else:
        parent.mkdir(mode=0o700)
    if path.exists():
        raise RuntimeError("Socket already exists; stop its daemon before starting another")
    endpoint = SerialEndpoint(port, baud)
    server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    server.settimeout(.5)
    def stopping(*_):
        endpoint.closed = True
    signal.signal(signal.SIGTERM, stopping)
    signal.signal(signal.SIGINT, stopping)
    try:
        server.bind(str(path))
        path.chmod(0o600)
        server.listen(4)
        print(json.dumps({"ready": True, "socket": str(path), "port": port}), flush=True)
        while not endpoint.closed:
            try:
                client, _ = server.accept()
            except socket.timeout:
                continue
            with client:
                client.settimeout(3)
                try:
                    data = bytearray()
                    while True:
                        part = client.recv(4096)
                        if not part:
                            break
                        data.extend(part)
                        if len(data) > MAX_REQUEST:
                            raise ValueError("Request too large")
                    result = endpoint.handle(read_json(data))
                except Exception as error:
                    result = {"ok": False, "error_type": type(error).__name__}
                try:
                    client.sendall((json.dumps(redact(result)) + "\n").encode())
                except (OSError, socket.timeout):
                    pass
    finally:
        endpoint.close()
        server.close()
        path.unlink(missing_ok=True)


def integer(mapping, key, default=0):
    value = mapping.get(key, default)
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError("Invalid nonnegative counter: " + key)
    return value


def summarize(tx, rx):
    """Count delivery from the receiver, including losses after its last sequence."""
    if not tx.get("session") or tx.get("session") != rx.get("session"):
        raise ValueError("Endpoint sessions do not match")
    if tx.get("workload") != rx.get("workload"):
        raise ValueError("Endpoint workloads do not match")
    tc, rc = tx["counters"], rx["counters"]
    generated = integer(tc, "generated")
    enqueued = integer(tc, "send_enqueued")
    received = integer(rc, "rx_unique")
    if not received <= enqueued <= generated:
        raise ValueError("Inconsistent endpoint delivery counters")
    cb_ok = integer(tc, "send_callback_ok")
    cb_fail = integer(tc, "send_callback_fail")
    if cb_ok + cb_fail > enqueued:
        raise ValueError("More callbacks than accepted sends")
    duration_ms = tx.get("elapsed_ms")
    if isinstance(duration_ms, bool) or not isinstance(duration_ms, (int, float)) or not math.isfinite(duration_ms) or duration_ms <= 0:
        raise ValueError("Missing sender measurement duration")
    seconds = duration_ms / 1000
    drain_ms = integer(tx, "drain_elapsed_ms")
    completion_seconds = seconds + drain_ms / 1000
    samples = integer(rc, "rx_samples")
    frame_bytes = integer(rc, "rx_payload_bytes")
    first_rx = integer(rc, "first_rx_us")
    last_rx = integer(rc, "last_rx_us")
    span = (last_rx - first_rx) / 1e6 if last_rx >= first_rx else None
    result = {
        "session": tx["session"], "workload": tx["workload"],
        "sender_elapsed_s": seconds, "generated_packets": generated,
        "sender_drain_elapsed_ms": drain_ms,
        "sender_completion_elapsed_s": completion_seconds,
        "sender_last_data_send_elapsed_ms": integer(tx, "last_data_send_elapsed_ms"),
        "sdk_accepted_packets": enqueued, "receiver_unique_packets": received,
        "missing_generated_packets": generated - received,
        "missing_enqueued_packets": enqueued - received,
        "delivery_of_generated": received / generated if generated else None,
        "delivery_of_enqueued": received / enqueued if enqueued else None,
        "mac_callback_ok": cb_ok, "mac_callback_fail": cb_fail,
        "mac_callbacks_pending": enqueued - cb_ok - cb_fail,
        "receiver_packets_per_s": received / seconds,
        "receiver_frame_bytes": frame_bytes,
        "receiver_frame_kbit_per_s": frame_bytes * 8 / seconds / 1000,
        "receiver_xyz_samples": samples,
        "receiver_xyz_samples_per_s": samples / seconds,
        "receiver_xyz_samples_per_s_including_drain": samples / completion_seconds,
        "receiver_xyz_kbit_per_s": samples * 6 * 8 / seconds / 1000,
        "receiver_arrival_span_s": span,
        "receiver_interarrival_packets_per_s": (received - 1) / span if received > 1 and span and span > 0 else None,
        "receiver_internal_sequence_gaps": integer(rc, "rx_gaps"),
        "receiver_duplicates": integer(rc, "rx_duplicates"),
        "receiver_bad_crc": integer(rc, "rx_bad_crc"),
        "receiver_bad_format": integer(rc, "rx_bad_format"),
        "receiver_queue_drops": integer(rc, "rx_queue_drops"),
        "sender_schedule_skips": integer(tc, "schedule_skips"),
        "sender_fifo_overruns": integer(tc, "fifo_overruns"),
        "sender_sensor_invalid": integer(tc, "sensor_invalid"),
        "sender_sensor_local_drops": integer(tc, "sensor_local_drops"),
        "sender_samples_acquired": integer(tc, "samples_acquired"),
        "sender_samples_sent": integer(tc, "samples_sent"),
        "receiver_sample_gaps": integer(rc, "rx_sample_gaps"),
        "app_ack": redact(tx.get("ack", {})),
        "latency_semantics": "RTT from sender clock excludes sensor queue waiting; no synchronized one-way latency measurement",
        "throughput_semantics": "Primary rates divide receiver unique validated data by the sender acquisition window; including_drain also includes bounded completion/ACK draining. Frame bytes include application header; XYZ excludes header",
    }
    for name in ("sensor_queue_enqueued", "sensor_queue_capacity", "sensor_queue_high_water",
                 "sensor_queue_overflows", "sensor_queue_delay_max_us", "sensor_drain_sent_blocks",
                 "sensor_pending_blocks", "sensor_pending_samples", "sensor_pending_oldest_age_us",
                 "sensor_partial_samples", "sensor_poll_max_gap_us", "sensor_fifo_high_water",
                 "sensor_poll_late"):
        result["sender_" + name] = integer(tc, name)
    result["complete_generated_delivery"] = bool(generated and generated == received and not result["receiver_bad_crc"] and not result["receiver_bad_format"])
    # A scheduler can finish before visiting its final slot. Report the planned
    # workload separately, rather than treating 749/749 as a complete 750-frame
    # target. Sensor acquisition is clocked by the ADXL and must not be forced
    # to exactly 800 Hz for this accounting.
    target = None
    if tx["workload"] == "test":
        requested_pps = integer(tx, "pps")
        requested_seconds = integer(tx, "duration_s")
        if requested_pps and requested_seconds:
            target = requested_pps * requested_seconds
    result["requested_target_packets"] = target
    result["unvisited_schedule_slots"] = max(0, target - generated) if target is not None else None
    result["excess_generated_packets"] = max(0, generated - target) if target is not None else None
    result["delivery_of_requested_target"] = received / target if target else None
    result["complete_requested_delivery"] = bool(target and target == generated == received and result["complete_generated_delivery"]) if target is not None else None
    remainder = result["sender_samples_acquired"] - result["sender_samples_sent"]
    result["sender_acquired_but_not_sent_samples"] = remainder
    queue_fields = ("sensor_queue_enqueued", "sensor_queue_overflows", "sensor_pending_blocks",
                    "sensor_pending_samples", "sensor_partial_samples")
    result["sensor_queue_accounting_consistent"] = None
    if tx["workload"] == "sensor" and all(name in tc for name in queue_fields):
        result["sensor_queue_accounting_consistent"] = bool(
            result["sender_samples_acquired"] == 32 * generated + tc["sensor_partial_samples"] and
            generated == tc["sensor_queue_enqueued"] + tc["sensor_queue_overflows"] and
            tc["sensor_queue_enqueued"] == enqueued + tc["sensor_pending_blocks"] and
            tc["sensor_pending_samples"] == 32 * tc["sensor_pending_blocks"] and
            result["sender_samples_sent"] == 32 * enqueued and
            result["sender_sensor_local_drops"] == 32 * tc["sensor_queue_overflows"])
    result["sensor_acquisition_clean"] = bool(
        tx["workload"] == "sensor" and not result["sender_fifo_overruns"] and
        not result["sender_sensor_invalid"] and not result["sender_sensor_local_drops"] and
        not result["sender_sensor_queue_overflows"] and
        not result["sender_sensor_pending_blocks"] and not result["sender_sensor_pending_samples"] and
        result["sensor_queue_accounting_consistent"] is not False and
        not result["receiver_sample_gaps"] and 0 <= remainder < 32 and
        samples == result["sender_samples_sent"])
    result["received_sensor_rate_within_5_percent_of_800"] = bool(
        tx["workload"] == "sensor" and 760 <= samples / seconds <= 840)
    return result


def validate_capture(capture, session):
    """Check independently exported real sample arrays and sample continuity."""
    packets = capture.get("packets", [])
    sequences = set()
    unique_samples = 0
    malformed = 0
    verified_frames = set()
    integrity_errors = 0
    intervals = []
    extrema = [[None, None] for _ in range(3)]
    for packet in packets:
        if packet.get("session") != session:
            malformed += 1
            continue
        sequence = packet.get("seq")
        rows = packet.get("samples")
        first = packet.get("first_sample")
        if not isinstance(sequence, int) or sequence < 0 or not isinstance(first, int) or first < 0 or not isinstance(rows, list) or len(rows) != 32:
            malformed += 1
            continue
        if any(not isinstance(row, list) or len(row) != 3 or any(isinstance(v, bool) or not isinstance(v, int) or not -32768 <= v <= 32767 for v in row) for row in rows):
            malformed += 1
            continue
        if "frame_hex" in packet:
            try:
                decoded = decode_sensor_frame(packet["frame_hex"])
                compared = ("session", "seq", "first_sample", "samples") + tuple(
                    key for key in ("flags", "fifo_overruns", "sent_us") if key in packet)
                if any(decoded[key] != packet[key] for key in compared):
                    raise ValueError("Decoded frame differs from exported samples")
                verified_frames.add(sequence)
            except (ValueError, TypeError, KeyError, struct.error):
                integrity_errors += 1
                malformed += 1
                continue
        if sequence in sequences:
            continue
        sequences.add(sequence)
        unique_samples += len(rows)
        intervals.append((first, first + len(rows)))
        for row in rows:
            for axis, value in enumerate(row):
                low, high = extrema[axis]
                extrema[axis] = [value if low is None else min(low, value), value if high is None else max(high, value)]
    intervals.sort()
    sample_gaps = 0
    overlap_samples = 0
    previous_end = None
    for first, end in intervals:
        if previous_end is not None:
            sample_gaps += max(0, first - previous_end)
            overlap_samples += max(0, previous_end - first)
        previous_end = max(previous_end or 0, end)
    return {"packets_exported": len(packets), "unique_valid_packets": len(sequences),
            "xyz_samples_exported": unique_samples, "malformed_packets": malformed,
            "internal_sample_gaps": sample_gaps, "overlap_samples": overlap_samples,
            "capture_ring_dropped": capture.get("dropped", 0), "axis_raw_min_max": extrema,
            "independent_crc_verified_packets": len(verified_frames),
            "independent_integrity_errors": integrity_errors,
            "independent_frame_integrity_passed": bool(sequences and len(verified_frames) == len(sequences) and not integrity_errors),
            "retained_packets_valid_contiguous": bool(packets and not malformed and not capture.get("dropped") and not sample_gaps and not overlap_samples),
            "calibrated_accuracy": False}


def decode_sensor_frame(frame_hex):
    frame = bytes.fromhex(frame_hex)
    if len(frame) != 232:
        raise ValueError("Expected 232-byte sensor frame")
    if zlib.crc32(frame[:-4]) & 0xffffffff != struct.unpack_from("<I", frame, len(frame) - 4)[0]:
        raise ValueError("Frame CRC mismatch")
    magic, version, kind, size, session, sequence, sent_us, first, count, flags, overruns = struct.unpack_from("<IBBHIIQIHHI", frame)
    if magic != 0x31424e45 or version != 1 or kind != 2 or size != len(frame) or count != 32:
        raise ValueError("Invalid sensor frame header")
    samples = [list(struct.unpack_from("<hhh", frame, 36 + index * 6)) for index in range(count)]
    return {"session": f"{session:08x}", "seq": sequence, "sent_us": sent_us,
            "first_sample": first, "flags": flags, "fifo_overruns": overruns,
            "samples": samples}


def fork_state_directory():
    project = Path(__file__).resolve().parents[1]
    if project.name == "project" and (project / "platformio.ini").is_file():
        return project.parent / ".local"
    return None


def run_benchmark(args):
    tx_endpoint = Endpoint(args.tx_socket)
    rx_endpoint = Endpoint(args.rx_socket, args.ssh_helper, args.remote_script, args.remote_python)
    output_root = fork_state_directory() or Path(__file__).resolve().parents[1]
    output = Path(args.output) if args.output else output_root / "verification" / ("espnow-" + datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ") + ".json")
    output.parent.mkdir(parents=True, exist_ok=True)
    session = secrets.token_hex(4)
    report = {
        "started_utc": utc_now(), "session": session,
        "context": {"environment": args.environment,
                    "operator_reported_distance_m": args.distance_m,
                    "distance_measured_by_tool": False},
        "scenario": {"rate": args.rate, "channel": args.channel,
                     "encrypted": args.encrypted, "workload": args.workload,
                     "requested_packets_per_s": args.pps,
                     "requested_frame_bytes": 232 if args.workload == "sensor" else args.payload_bytes,
                     "duration_s": args.duration, "ack_every": args.ack_every,
                     "raw_export": args.capture, "status_poll_s": 1},
        "test_completed": False,
    }
    rx_started = tx_started = False
    try:
        report["stage"] = "initial_status"
        tx_initial = tx_endpoint.command("status")
        rx_initial = rx_endpoint.command("status")
        for initial in (tx_initial, rx_initial):
            if initial.get("running"):
                raise RuntimeError("Endpoint already running; stop the existing experiment first")
            if not initial.get("mac") or not initial.get("version"):
                raise RuntimeError("Expected ESP-NOW benchmark firmware")
        if tx_initial["mac"].upper() == rx_initial["mac"].upper():
            raise RuntimeError("Sender and receiver must be different devices")
        report["endpoints"] = {"tx": {"mac": tx_initial["mac"], "version": tx_initial["version"]},
                               "rx": {"mac": rx_initial["mac"], "version": rx_initial["version"]}}
        configuration = {"channel": args.channel, "rate": args.rate,
                         "encrypted": args.encrypted, "ack_every": args.ack_every}
        if args.encrypted:
            configuration["key_hex"] = secrets.token_hex(16)
        report["stage"] = "configure_sender"
        tx_endpoint.command("config", role="tx", peer=rx_initial["mac"], stream=False, **configuration)
        report["stage"] = "configure_receiver"
        rx_endpoint.command("config", role="rx", peer=tx_initial["mac"], stream=args.capture, **configuration)
        configuration.clear()
        rx_endpoint.request({"op": "capture_clear"})
        workload = {"session": session, "workload": args.workload, "pps": args.pps,
                    "payload_bytes": args.payload_bytes, "ack_every": args.ack_every}
        report["stage"] = "start_receiver"
        rx_endpoint.command("start", duration_s=args.duration + 5, **workload)
        rx_started = True
        report["stage"] = "start_sender"
        tx_endpoint.command("start", duration_s=args.duration, **workload)
        tx_started = True
        report["stage"] = "measure"
        deadline = time.monotonic() + args.duration + 12
        last_progress = 0
        while True:
            time.sleep(1)
            tx_status = tx_endpoint.command("status")
            if tx_status.get("session") != session:
                raise RuntimeError("Sender session changed during experiment")
            if not tx_status.get("running"):
                break
            if time.monotonic() > deadline:
                raise TimeoutError("Sender did not complete within its bounded duration")
            if time.monotonic() - last_progress >= 5:
                last_progress = time.monotonic()
                print(json.dumps({"progress": True, "session": session,
                                  "elapsed_ms": tx_status.get("elapsed_ms"),
                                  "sender": tx_status.get("counters", {})}), flush=True)
        # Give receiver queues and application ACKs time to drain; this is a
        # separate stage and is not added to the measured transmission window.
        time.sleep(.5)
        report["stage"] = "collect_receiver"
        rx_status = rx_endpoint.command("stop")
        rx_started = False
        time.sleep(.2)
        tx_status = tx_endpoint.command("status")
        tx_started = False
        report["tx"] = tx_status
        report["rx"] = rx_status
        report["metrics"] = summarize(tx_status, rx_status)
        if args.capture:
            report["stage"] = "capture"
            capture = rx_endpoint.request({"op": "capture"})
            check = validate_capture(capture, session)
            check["complete_receiver_export"] = bool(
                check["retained_packets_valid_contiguous"] and
                check["independent_frame_integrity_passed"] and
                check["unique_valid_packets"] == report["metrics"]["receiver_unique_packets"] and
                check["xyz_samples_exported"] == report["metrics"]["receiver_xyz_samples"])
            check["complete_generated_export"] = bool(
                check["complete_receiver_export"] and report["metrics"]["complete_generated_delivery"])
            report["raw_capture_validation"] = check
            report["raw_capture"] = capture
        report["test_completed"] = True
        report["stage"] = "completed"
    except Exception as error:
        report["error_type"] = type(error).__name__
        # Exception text from commands/transports is intentionally not persisted.
    finally:
        if tx_started:
            try:
                report["tx_after_error"] = tx_endpoint.command("stop")
            except Exception:
                pass
        if rx_started:
            try:
                report["rx_after_error"] = rx_endpoint.command("stop")
            except Exception:
                pass
        report["finished_utc"] = utc_now()
        output.write_text(json.dumps(redact(report), ensure_ascii=False, indent=2) + "\n")
        print(json.dumps({"report": str(output), "test_completed": report["test_completed"],
                          "metrics": report.get("metrics"),
                          "error_type": report.get("error_type")}, ensure_ascii=False), flush=True)
    return 0 if report["test_completed"] else 1


def collect_completed(args):
    """Recover final counters after the host network was unavailable in a field run."""
    tx = Endpoint(args.tx_socket).command("status")
    receiver = Endpoint(args.rx_socket, args.ssh_helper, args.remote_script, args.remote_python)
    rx = receiver.command("status")
    if tx.get("running") or rx.get("running"):
        raise RuntimeError("Wait for both bounded experiments to complete before collecting")
    report = {"collected_utc": utc_now(), "test_completed": True,
              "context": {"environment": args.environment,
                          "operator_reported_distance_m": args.distance_m,
                          "distance_measured_by_tool": False},
              "collection_mode": "final counters after completed run; no configuration or restart",
              "tx": tx, "rx": rx, "metrics": summarize(tx, rx)}
    if args.capture:
        capture = receiver.request({"op": "capture"})
        check = validate_capture(capture, tx["session"])
        check["complete_receiver_export"] = bool(
            check["retained_packets_valid_contiguous"] and check["independent_frame_integrity_passed"] and
            check["unique_valid_packets"] == report["metrics"]["receiver_unique_packets"] and
            check["xyz_samples_exported"] == report["metrics"]["receiver_xyz_samples"])
        check["complete_generated_export"] = bool(check["complete_receiver_export"] and report["metrics"]["complete_generated_delivery"])
        report["raw_capture"] = capture
        report["raw_capture_validation"] = check
    output = Path(args.output)
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(redact(report), ensure_ascii=False, indent=2) + "\n")
    print(json.dumps({"report": str(output), "metrics": report["metrics"]}))


def connection_arguments(parser):
    parser.add_argument("--tx-socket", required=True)
    parser.add_argument("--rx-socket", required=True)
    parser.add_argument("--ssh-helper", help="Task helper implementing command/input/timeout JSON requests")
    parser.add_argument("--remote-script", default="/home/pi4/espnow-bench/espnow_bench.py")
    parser.add_argument("--remote-python", default="python3")
    parser.add_argument("--environment", choices=("bench", "open_air", "walls", "unknown"), default="bench")
    parser.add_argument("--distance-m", type=float)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="action", required=True)
    daemon = sub.add_parser("serve", help="Keep one USB serial connection open")
    daemon.add_argument("--port", required=True)
    daemon.add_argument("--socket", required=True)
    daemon.add_argument("--baud", type=int, default=921600)
    request = sub.add_parser("request", help="Read one JSON request from stdin")
    request.add_argument("--socket", required=True)
    request.add_argument("--json", help="For non-secret convenience commands only; prefer stdin")
    request.add_argument("--timeout", type=float, default=10)
    run = sub.add_parser("run", help="Configure and measure two independent radio endpoints")
    connection_arguments(run)
    run.add_argument("--rate", choices=("1M", "6M", "LR250K", "LR500K"), default="1M")
    run.add_argument("--channel", type=int, choices=range(1, 12), default=1)
    run.add_argument("--pps", type=int, choices=(25, 50, 100, 200, 400), default=25)
    run.add_argument("--payload-bytes", type=int, default=220)
    run.add_argument("--duration", type=int, default=15)
    run.add_argument("--workload", choices=("test", "sensor"), default="test")
    run.add_argument("--ack-every", type=int, default=10)
    run.add_argument("--encrypted", action="store_true")
    run.add_argument("--capture", action="store_true", help="Export real sensor frames; keep off for maximum-throughput tests")
    run.add_argument("--output")
    collect = sub.add_parser("collect", help="Read final results after returning from a range test")
    connection_arguments(collect)
    collect.add_argument("--capture", action="store_true")
    collect.add_argument("--output", required=True)
    summary = sub.add_parser("summarize", help="Recompute metrics from an existing test report")
    summary.add_argument("report")
    args = parser.parse_args(argv)
    try:
        if args.action == "serve":
            serve(args.port, args.socket, args.baud)
        elif args.action == "request":
            data = args.json if args.json is not None else sys.stdin.read(MAX_REQUEST + 1)
            if len(data.encode()) > MAX_REQUEST:
                raise ValueError("Request too large")
            parsed = read_json(data)
            if args.json is not None and any(key.lower() in SECRET_FIELDS for key in parsed):
                raise ValueError("Secret values must be supplied through stdin")
            result = local_request(args.socket, parsed, args.timeout)
            print(json.dumps(redact(result), ensure_ascii=False))
            return 0 if result.get("ok") else 1
        elif args.action == "run":
            if not 1 <= args.duration <= 115 or not 64 <= args.payload_bytes <= 250 or not 1 <= args.ack_every <= 100:
                parser.error("duration 1..115 s, payload 64..250 bytes, ACK interval 1..100 required")
            if args.capture and args.workload != "sensor":
                parser.error("Raw export is only available for the real sensor workload")
            if args.workload == "sensor" and args.pps != 25:
                parser.error("800 Hz sensor uses 32 samples per packet: choose 25 packets/s")
            if args.distance_m is not None and (not math.isfinite(args.distance_m) or args.distance_m < 0):
                parser.error("Distance must be finite and nonnegative")
            return run_benchmark(args)
        elif args.action == "collect":
            if args.distance_m is not None and (not math.isfinite(args.distance_m) or args.distance_m < 0):
                parser.error("Distance must be finite and nonnegative")
            collect_completed(args)
        else:
            report = read_json(Path(args.report).read_text())
            print(json.dumps(summarize(report["tx"], report["rx"]), indent=2))
        return 0
    except Exception as error:
        print(json.dumps({"ok": False, "error_type": type(error).__name__}), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
