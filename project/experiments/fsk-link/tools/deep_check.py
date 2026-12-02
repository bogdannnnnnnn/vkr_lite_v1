#!/usr/bin/env python3
"""Verify timer wake and the fresh TX gate on one stopped direct-pair node; never start RF."""

import argparse
import errno
import hashlib
import json
import os
from pathlib import Path
import re
import signal
import sys
import tempfile
import time

from bench import (BAND_HZ, LOGS, BenchError, Endpoint, atomic_manifest,
                   integer_between, open_port, sync_dir)


NODE = re.compile(r"fsk-[0-9a-f]{12}")
# ESP-IDF v4.4 components/esp_hw_support/include/esp_sleep.h (esp_sleep_source_t).
TIMER_WAKE = 4
# bench_hw.cpp::airtime at 25 kbps for wire::MAX_FRAME=204, then
# main.cpp::setup multiplies by MAX_FACTOR + 1 (1001).
BOOT_HOLD_US = (68_800 + 7 + 400) * 1001
INFO_SECONDS = 6
RECONNECT_SECONDS = 15


def require(condition, message):
    if not condition:
        raise BenchError(message)


def uint(value, minimum=0, maximum=None):
    return type(value) is int and value >= minimum and (maximum is None or value <= maximum)


def verify_run(run_dir, expected_node):
    require(isinstance(expected_node, str) and NODE.fullmatch(expected_node),
            "expected --node fsk-<12 lowercase MAC hex digits>")
    source = run_dir / "manifest.json"
    require(source.is_file() and not source.is_symlink(), "expected a committed manifest.json")
    raw = source.read_bytes()
    run = json.loads(raw)
    require(isinstance(run, dict) and run.get("status") == "complete" and
            run.get("topology") == "sx1262-pair" and run.get("capture_role") is None and
            run.get("reasons") == [], "expected a complete, committed direct-pair dataset")
    run_id = run.get("run_id")
    require(uint(run_id, 1, 0xffffffff), "invalid dataset run ID")
    nodes = {role: run.get(f"{role.lower()}_node") for role in LOGS}
    require(all(isinstance(node, str) and NODE.fullmatch(node) for node in nodes.values())
            and nodes["TX"] != nodes["RX"] and expected_node in nodes.values(),
            "expected node must uniquely match a direct-pair endpoint")
    require(uint(run.get("count"), 1, 300) and run.get("mode") in ("syn", "xyz") and
            type(run.get("ack")) is bool and type(run.get("band_hz")) is int and
            run["band_hz"] == BAND_HZ, "invalid acquisition configuration")
    stored = run.get("endpoints")
    hashes = run.get("raw_sha256")
    require(isinstance(stored, dict) and isinstance(hashes, dict),
            "missing sealed endpoint and log evidence")
    selected_end = None
    for role, name in LOGS.items():
        path, node = run_dir / name, nodes[role]
        endpoint = stored.get(role)
        require(isinstance(endpoint, dict) and endpoint.get("node") == node and
                endpoint.get("identified") is True and isinstance(endpoint.get("end"), dict),
                f"{role}: missing committed endpoint")
        require(path.is_file() and not path.is_symlink(), f"{role}: missing raw log")
        ep = Endpoint(role, node, "", None)
        raw_hash = hashlib.sha256()
        with path.open("rb") as stream:
            for line in stream:
                raw_hash.update(line)
                require(line.endswith(b"\n"), f"{role}: truncated raw log")
                if not line.strip():
                    continue
                try:
                    event = json.loads(line)
                except ValueError:
                    require(ep.ready is None, f"{role}: invalid JSON in run")
                    continue
                name = event.get("event") if isinstance(event, dict) else None
                if ep.ready is None and name != "ready":
                    continue
                require(isinstance(event, dict) and ep.end is None and uint(event.get("run_id"), run_id, run_id)
                        and event.get("node", node) == node, f"{role}: foreign/late run event")
                if name == "ready":
                    require(ep.ready is None and event.get("node") == node and event.get("role") == role,
                            f"{role}: invalid ready")
                    ep.ready = event
                elif name == "start" and role == "TX" and not ep.started:
                    ep.started = True
                elif name == "end":
                    ep.end = event
                elif name in (("tx", "source", "ack") if role == "TX" else ("rx", "ack")):
                    ep.counts[name] += 1
                else:
                    require(name == "crc", f"{role}: unexpected run event {name!r}")
        require(raw_hash.hexdigest() == hashes.get(LOGS[role]), f"{role}: raw log SHA-256 mismatch")
        require(ep.ready is not None and ep.ready == endpoint.get("ready") and
                ep.end is not None and ep.end == endpoint["end"] and
                ep.end.get("reason") == ("complete" if role == "TX" else "stop") and
                uint(ep.end.get("t_us")), f"{role}: raw ready/end differs from committed evidence")
        ep.verify_end(run)
        if node == expected_node:
            selected_end = ep.end["t_us"]
    return run_id, selected_end, hashlib.sha256(raw).hexdigest()


def exchange(port, command, wanted, journal, stage, clock, sleep):
    journal(stage + "_command", command.strip())
    encoded = command.encode("ascii")
    require(port.write(encoded) == len(encoded), f"{stage}: incomplete command write")
    pending = bytearray()
    deadline = clock() + INFO_SECONDS
    while clock() < deadline:
        pending.extend(port.read(4096))
        lines = pending.split(b"\n")
        pending = lines.pop()
        require(len(pending) <= 65536, f"{stage}: oversized serial line")
        for line in lines:
            try:
                event = json.loads(line)
            except ValueError:
                continue  # Native USB may attach amid boot output.
            if not isinstance(event, dict):
                continue
            journal(stage + "_event", event)
            require(event.get("event") != "error", f"{stage}: firmware error: {event!r}")
            if event.get("event") == wanted:
                return event
        sleep(0.01)
    raise BenchError(f"{stage}: timeout waiting for {wanted}")


def check_info(info, node, stage):
    require(info.get("node") == node and info.get("version") == "fsk-link-1" and
            info.get("state") == "stopped" and uint(info.get("hz"), BAND_HZ, BAND_HZ),
            f"{stage}: expected stopped experiment node {node}")


def reopen(device, opener, clock, sleep):
    deadline = clock() + RECONNECT_SECONDS
    while clock() < deadline:
        try:
            return opener(device)
        except OSError as exc:
            if exc.errno not in (errno.ENOENT, errno.ENODEV, errno.ENXIO):
                raise
        sleep(0.2)
    raise BenchError(f"wake: timed out reconnecting to explicit port {device}")


def attempt(run_dir, run_id, end_us, manifest_sha, node, device, wake_device, seconds,
            *, opener=open_port, clock=time.monotonic, sleep=time.sleep):
    sidecar = Path(tempfile.mkdtemp(prefix=f"deep-{run_id}-", dir=run_dir))
    result = dict(status="partial", run_id=run_id, node=node, port=device,
                  wake_port=wake_device, seconds=seconds, input_manifest_sha256=manifest_sha,
                  reasons=["deep check not durably closed"])
    atomic_manifest(sidecar, result)
    sync_dir(run_dir)
    code = 1
    try:
        with (sidecar / "journal.jsonl").open("x", encoding="utf-8") as output:
            def journal(stage, event):
                output.write(json.dumps({"stage": stage, "host_unix_ns": time.time_ns(),
                                         "value": event}) + "\n")
                output.flush()
                os.fsync(output.fileno())

            initial = opener(device)
            try:
                before = exchange(initial, "INFO\n", "info", journal, "before", clock, sleep)
                check_info(before, node, "before")
                require(uint(before.get("run_id"), run_id, run_id) and uint(before.get("t_us"), end_us)
                        and uint(before.get("deep_run_id"), 0, 0xffffffff)
                        and before["deep_run_id"] != run_id, "before: no fresh stopped dataset run")
                ack = exchange(initial, f"DEEP {seconds}\n", "deep", journal, "deep", clock, sleep)
                require(uint(ack.get("run_id"), run_id, run_id) and
                        uint(ack.get("seconds"), seconds, seconds) and
                        uint(ack.get("t_us"), before["t_us"]), "deep: mismatched acknowledgement")
            finally:
                initial.close()

            # Native USB can disappear and re-enumerate; never scan for another board.
            sleep(seconds)
            wake = reopen(wake_device, opener, clock, sleep)
            try:
                after = exchange(wake, "INFO\n", "info", journal, "wake", clock, sleep)
                check_info(after, node, "wake")
                require(uint(after.get("run_id"), 0, 0) and
                        uint(after.get("deep_run_id"), run_id, run_id) and
                        uint(after.get("wake_cause"), TIMER_WAKE, TIMER_WAKE),
                        "wake: missing same-run timer-wake evidence")
                hold, now, gate = (after.get(key) for key in ("boot_hold_us", "t_us", "next_tx_us"))
                require(uint(hold, BOOT_HOLD_US, BOOT_HOLD_US) and uint(now) and
                        uint(gate, hold) and gate - hold <= now < gate,
                        "wake: no fresh conservative boot TX gate")
            finally:
                wake.close()
        result.update(status="complete", reasons=[])
        code = 0
    except KeyboardInterrupt:
        result["reasons"] = ["interrupted"]
        code = 130
    except Exception as exc:
        result["reasons"] = [str(exc) or type(exc).__name__]
    atomic_manifest(sidecar, result)
    return sidecar, result, code


def main(argv=None):
    parser = argparse.ArgumentParser(
        description=__doc__,
        epilog="Without --execute only validates the dataset. Serial uses the collector's "
        "exclusive native USB settings (DTR/RTS deasserted before open, not pulsed); "
        "some drivers or bridges can still reset the board. A reset is not wake evidence.")
    parser.add_argument("--run-dir", type=Path, required=True, help="existing complete direct-pair dataset")
    parser.add_argument("--node", required=True, help="expected stable fsk-<12 lowercase MAC hex digits>")
    parser.add_argument("--port", help="explicit serial device before sleep (required with --execute)")
    parser.add_argument("--wake-port", help="explicit wake serial device if the USB path changes")
    parser.add_argument("--seconds", type=integer_between(1, 60), required=True, help="timer duration, 1..60")
    parser.add_argument("--execute", action="store_true", help="open serial and request sleep; never sends RUN")
    args = parser.parse_args(argv)
    if args.execute and not args.port:
        parser.error("--execute requires --port")
    try:
        run_dir = args.run_dir.resolve(strict=True)
        run_id, end_us, manifest_sha = verify_run(run_dir, args.node)
        if not args.execute:
            print(json.dumps({"executed": False, "run_id": run_id, "node": args.node}))
            return 0
        sidecar, result, code = attempt(run_dir, run_id, end_us, manifest_sha, args.node,
                                       args.port, args.wake_port or args.port, args.seconds)
        print(json.dumps({"sidecar": str(sidecar), **result}))
        return code
    except (BenchError, OSError, ValueError) as exc:
        print(f"deep check: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    def interrupt(_signum, _frame):
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, interrupt)
    raise SystemExit(main())
