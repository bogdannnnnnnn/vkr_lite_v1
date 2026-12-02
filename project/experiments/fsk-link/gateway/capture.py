#!/usr/bin/env python3
"""Build or run the bounded Pi E106 FSK RX-only compatibility diagnostic."""

import argparse
from datetime import datetime, timezone
import fcntl
import hashlib
import json
import os
from pathlib import Path
import signal
import stat
import subprocess
import sys
import tempfile
import time


HERE = Path(__file__).resolve().parent
RUNTIME = HERE / ".runtime"
LOCK = Path("/tmp/vkr-e106-diagnostic.lock")
SPI = Path("/dev/spidev0.0")
UNIT = "vibration-lora.service"
HAL_VERSION = "Version: 2.1.0;"
TOPOLOGY = "pi-sx1302-sx1250-fsk-rx-only"
DEFAULT_RATE = 50000
RX_RATES = range(25000, 250001, 25000)  # Experiment grid within the HAL RX range.
DEFAULT_CAPTURE_SECONDS = 30
MIN_CAPTURE_SECONDS = 1
MAX_CAPTURE_SECONDS = 900
RX_WORKER_GRACE_SECONDS = 15


def sha256(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def runtime():
    RUNTIME.mkdir(mode=0o700, exist_ok=True)
    if RUNTIME.resolve() != RUNTIME:
        raise RuntimeError(f"Refusing a redirected workspace: {RUNTIME}")
    return RUNTIME


def hal_inputs(root):
    lib = root / "libloragw"
    hal_c = lib / "src/loragw_hal.c"
    archive = (lib / "libloragw.a").read_bytes()
    if (root / "VERSION").read_text().strip() != "2.1.0":
        raise RuntimeError("Only Semtech sx1302_hal 2.1.0 is supported")
    if ("EBYTE_E106_NO_I2C_AUX" not in hal_c.read_text() or
            b"E106: no I2C temperature sensor/DAC" not in archive):
        raise RuntimeError("Use the existing built E106 no-I2C patched HAL")
    return {
        "hal_library_sha256": hashlib.sha256(archive).hexdigest(),
        "hal_source_sha256": sha256(hal_c),
        "modem_source_sha256": sha256(lib / "src/loragw_sx1302.c"),
        "tinymt_library_sha256": sha256(root / "libtools/libtinymt32.a"),
        "hal_config_sha256": sha256(lib / "inc/config.h"),
        "hal_header_sha256": sha256(lib / "inc/loragw_hal.h"),
        "rx_source_sha256": sha256(HERE / "fsk_rx.c"),
    }


def linked_version(binary):
    version = subprocess.check_output([binary, "--hal-version"], text=True, timeout=5).strip()
    if version != HAL_VERSION:
        raise RuntimeError(f"Unsupported linked HAL: {version!r}")
    return version


def binary_path(work, inputs):
    fingerprint = hashlib.sha256(json.dumps(inputs, sort_keys=True).encode()).hexdigest()
    return work / f"fsk-rx-{fingerprint}"


def build(root, work, inputs):
    lib, tiny = root / "libloragw", root / "libtools"
    binary = binary_path(work, inputs)
    with tempfile.TemporaryDirectory(prefix="build-", dir=work) as temporary:
        output = Path(temporary) / "fsk-rx"
        subprocess.run([
            "gcc", "-O2", "-Wall", "-Wextra", "-Werror", "-std=c99",
            "-I" + str(lib / "inc"), "-I" + str(tiny / "inc"),
            str(HERE / "fsk_rx.c"), "-o", output,
            lib / "libloragw.a", tiny / "libtinymt32.a", "-lrt", "-lm",
        ], cwd=temporary, env={**os.environ, "TMPDIR": temporary}, check=True)
        version = linked_version(output)
        output.replace(binary)
    print(json.dumps({"binary": str(binary), "binary_sha256": sha256(binary),
                      "hal_version": version, **inputs}))


def check_spi():
    state = subprocess.check_output(
        ["systemctl", "show", UNIT, "-p", "LoadState", "-p", "ActiveState"],
        text=True, timeout=5).splitlines()
    if set(state) != {"LoadState=loaded", "ActiveState=inactive"}:
        raise RuntimeError(f"{UNIT} must already be inactive: {state}")
    if not stat.S_ISCHR(SPI.stat().st_mode) or not os.access(SPI, os.R_OK | os.W_OK):
        raise RuntimeError(f"No read/write access to the SPI character device {SPI}")
    owner = subprocess.run(["fuser", str(SPI)], capture_output=True, text=True, timeout=5)
    if owner.returncode != 1 or owner.stdout.strip() or owner.stderr.strip():
        raise RuntimeError(f"SPI is busy or could not be checked: {owner.stdout} {owner.stderr}")


def reset(script, action, metadata):
    with subprocess.Popen([script, action], cwd=script.parent, start_new_session=True,
                          stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE, text=True, errors="replace") as proc:
        timed_out = False
        try:
            stdout, stderr = proc.communicate(timeout=8)
        except subprocess.TimeoutExpired:
            timed_out = True
            os.killpg(proc.pid, signal.SIGKILL)
            stdout, stderr = proc.communicate()
        metadata[f"reset_{action}"] = {"status": proc.returncode, "stdout": stdout,
                                       "stderr": stderr, "timed_out": timed_out}
        # Some reset scripts print failed GPIO writes but still return zero.
        if timed_out or proc.returncode != 0 or stderr.strip():
            raise RuntimeError(f"reset_lgw.sh {action} failed; see run.json")


def capture(binary, dataset, run_id, seconds, metadata, interruption, rate=DEFAULT_RATE):
    with (dataset / "hal.log").open("xb") as log, (dataset / "rx.jsonl").open("xb") as events:
        proc = subprocess.Popen(
            [binary, str(run_id), str(seconds), str(events.fileno()), str(rate)],
            cwd=dataset, stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
            pass_fds=(events.fileno(),), start_new_session=True)
        try:
            # The worker times the listen window after HAL startup; this watchdog
            # also allows for worker startup and shutdown.
            deadline = time.monotonic() + seconds + RX_WORKER_GRACE_SECONDS
            while proc.poll() is None and not interruption[0]:
                if time.monotonic() >= deadline:
                    raise RuntimeError("RX worker exceeded startup/capture deadline")
                time.sleep(0.1)
        finally:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait()
            metadata["rx_worker_exit"] = proc.returncode
    if proc.returncode != 0:
        raise RuntimeError(f"RX worker exited {proc.returncode}; see hal.log")


def run(root, work, inputs, run_id, seconds, rate=DEFAULT_RATE):
    binary = binary_path(work, inputs)
    if not binary.is_file() or binary.is_symlink():
        raise RuntimeError("Build the diagnostic with the same HAL installation first")
    script = root / "libloragw/reset_lgw.sh"
    if not script.is_file() or not os.access(script, os.X_OK):
        raise RuntimeError(f"Board-specific executable reset script is missing: {script}")
    metadata = {
        **inputs, "hal_version": linked_version(binary), "binary_sha256": sha256(binary),
        "topology": TOPOLOGY, "run_id": run_id, "duration_s": seconds,
        "spi": str(SPI), "rf_chain": 0, "if_chain": 9, "frequency_hz": 868900000,
        "bitrate_bps": rate, "bandwidth_hz": 125000, "sync_hex": "c194c1",
        "crc": True, "whitening": True, "variable_length": True, "tx_enabled": False,
    }
    interruption = [0]

    def interrupt(signum, _frame):
        interruption[0] = signum

    handlers = {sig: signal.signal(sig, interrupt)
                for sig in (signal.SIGHUP, signal.SIGINT, signal.SIGTERM)}
    try:
        # Use the maintainer's existing inode; never create, truncate or remove it.
        fd = os.open(LOCK, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as lock:
            if not stat.S_ISREG(os.fstat(lock.fileno()).st_mode):
                raise RuntimeError(f"Not a regular lock file: {LOCK}")
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            check_spi()
            if interruption[0]:
                return 128 + interruption[0]
            stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
            dataset = Path(tempfile.mkdtemp(prefix=f"{TOPOLOGY}-{stamp}-{run_id:08x}-", dir=work))
            print(dataset, flush=True)
            metadata["started_unix_ns"] = time.time_ns()
            errors = []
            try:
                reset(script, "start", metadata)
                if not interruption[0]:
                    capture(binary, dataset, run_id, seconds, metadata, interruption, rate=rate)
            except Exception as exc:
                errors.append(str(exc))
            finally:
                try:
                    reset(script, "stop", metadata)
                except Exception as exc:
                    errors.append(str(exc))
                metadata.update(ended_unix_ns=time.time_ns(), signal=interruption[0],
                                state="error" if errors else "interrupted" if interruption[0]
                                else "complete", errors=errors)
                with (dataset / "run.json").open("x") as stream:
                    json.dump(metadata, stream, indent=2)
                    stream.write("\n")
            if errors:
                raise RuntimeError("; ".join(errors))
            return 128 + interruption[0] if interruption[0] else 0
    finally:
        for sig, prior in handlers.items():
            signal.signal(sig, prior)


def uint32(arg):
    try:
        number = int(arg, 16 if arg.lower().startswith("0x") else 10)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("use a decimal or 0x-prefixed uint32") from exc
    if not 0 <= number <= 0xffffffff:
        raise argparse.ArgumentTypeError("run ID must fit uint32")
    return number


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--hal-root", type=Path, required=True)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("build", help="build locally without accessing hardware")
    capture_args = commands.add_parser("run", help="capture under existing SPI lock; see README")
    capture_args.add_argument("--run-id", type=uint32, required=True)
    capture_args.add_argument("--rate", type=int, choices=RX_RATES, action="append",
                              help=f"one FSK RX bitrate in bit/s (default: {DEFAULT_RATE})")
    duration_range = f"{MIN_CAPTURE_SECONDS}..{MAX_CAPTURE_SECONDS}"
    capture_args.add_argument("--seconds", type=int, default=DEFAULT_CAPTURE_SECONDS,
                              metavar=duration_range,
                              help=f"listen duration in seconds (default: {DEFAULT_CAPTURE_SECONDS})")
    args = parser.parse_args()
    if args.command == "run":
        if not MIN_CAPTURE_SECONDS <= args.seconds <= MAX_CAPTURE_SECONDS:
            parser.error(f"--seconds must be {duration_range}")
        if args.rate and len(args.rate) > 1:
            parser.error("--rate may only be specified once per run")
    try:
        root = args.hal_root.resolve()
        work, inputs = runtime(), hal_inputs(root)
        if args.command == "build":
            build(root, work, inputs)
            return 0
        rate = args.rate[0] if args.rate else DEFAULT_RATE
        return run(root, work, inputs, args.run_id, args.seconds, rate=rate)
    except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
        print(f"fsk gateway: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
