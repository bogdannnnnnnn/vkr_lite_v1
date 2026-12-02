#!/bin/bash
# Pi operator entry point. The detached transient service runs ONLY the fixed
# inline program below, not this file or any other deployment code as root.
set -euo pipefail
export LC_ALL=C

if [[ $# == 1 && $1 == --help ]]; then
    printf '%s\n' \
        'Usage (on the Pi, as pi4):' \
        '  bash /home/pi4/fsk-link-bench/gateway-XXXXXXXX/maintenance.sh SECONDS' \
        '  bash /home/pi4/fsk-link-bench/gateway-XXXXXXXX/maintenance.sh --status | --finish' \
        '  bash maintenance.sh --help' \
        '' \
        'Choose 30–7200 seconds. Confirm the trusted deployment, the existing capture' \
        'lock, and that vibration-lora.service is the service for this concentrator.' \
        'Start from a persistent/local terminal or ssh -t; approve one interactive sudo.' \
        'Do not pass this command through the batch SSH master. No unit files are edited,' \
        'no web service is stopped, and this command sends no radio traffic.' \
        '' \
        'Wait for MAINTENANCE_READY before launching capture. Save that line with the' \
        'run artifacts; it records original state and expiry in UTC. Query --status just' \
        'before starting and give the runner no more than the reported remaining_seconds.' \
        'Size SECONDS for setup, all capture windows/pacing, RX startup and cleanup, and' \
        'coordination margin (e.g. allow at least 660s for a single 600s capture).' \
        'This is not the RX-ready event; wait for its ready record before starting TX.' \
        '' \
        'Once capture and cleanup have exited, run --finish as pi4 to restore early.' \
        'Do not launch/relaunch capture after requesting finish or near expiry. The Pi' \
        'restores without this shell, SSH, or continued sudo authorization. On expiry' \
        'it allows up to 120s for safe lock/SPI handoff and a start attempt. Persistent' \
        'lock/owner conflicts fail closed: do not force the service onto a busy radio.' \
        'Archive: journalctl -u vkr-fsk-gateway-maintenance.service' \
        'Verify:  systemctl show vibration-lora.service -p LoadState -p ActiveState -p SubState' \
        'Compare with original_state and RESTORED/PRESERVED in the journal. If not' \
        'restored, consult the maintainer; never start an originally inactive unit.'
    exit 0
fi

die() { printf 'maintenance: %s\n' "$*" >&2; exit 1; }

[[ $# == 1 ]] || die 'expected SECONDS, --status, --finish, or --help'
[[ $0 =~ ^/home/pi4/fsk-link-bench/gateway-[a-zA-Z0-9]{8}/maintenance\.sh$ ]] &&
    [[ $(/usr/bin/realpath -e -- "$0") == "$0" ]] ||
    die 'invoke the script by its canonical absolute Pi deployment path; see --help'
[[ $EUID != 0 && $(/usr/bin/id -un) == pi4 ]] || die 'run as pi4, not root'

case $1 in
    --status|--finish) ;;
    *)
        [[ $1 =~ ^[1-9][0-9]{1,3}$ ]] && (( 10#$1 >= 30 && 10#$1 <= 7200 )) ||
            die 'SECONDS must be a decimal integer from 30 to 7200'
        [[ -t 0 && -t 2 ]] || die 'approval requires a terminal (local/persistent or ssh -t)'
        ;;
esac

program=$(/usr/bin/tee <<'PY'
import datetime
import fcntl
import os
import pwd
import signal
import socket
import stat
import struct
import subprocess
import sys
import time

UNIT = "vibration-lora.service"
SYSTEMCTL = "/usr/bin/systemctl"
FUSER = "/usr/bin/fuser"
LOCK = "/tmp/vkr-e106-diagnostic.lock"
SPI = "/dev/spidev0.0"
ENDPOINT = b"\0vkr-fsk-gateway-maintenance.v1"
RESTORE_SECONDS = 120


def now():
    return time.clock_gettime(time.CLOCK_BOOTTIME)


def log(message):
    print(message, flush=True)


def fields():
    result = subprocess.run(
        [SYSTEMCTL, "show", UNIT, "-p", "Id", "-p", "LoadState",
         "-p", "ActiveState", "-p", "SubState", "-p", "UnitFileState"],
        capture_output=True, text=True, timeout=5, check=True)
    values = dict(line.split("=", 1) for line in result.stdout.splitlines())
    if values.get("Id") != UNIT or values.get("LoadState") != "loaded":
        raise RuntimeError(f"{UNIT} is not the canonical loaded unit")
    return values


def stable(values, active):
    return ((values.get("ActiveState"), values.get("SubState")) ==
            (("active", "running") if active else ("inactive", "dead")))


def change(verb, timeout):
    # Do not propagate this maintenance transaction to dependent units.
    subprocess.run([SYSTEMCTL, "--job-mode=ignore-dependencies", verb, UNIT],
                   stdin=subprocess.DEVNULL, timeout=timeout, check=True)


def device_present():
    if not stat.S_ISCHR(os.stat(SPI, follow_symlinks=False).st_mode):
        raise RuntimeError(f"{SPI} is not the expected SPI character device")


def open_lock():
    # Do not read, write, create, or unlink the maintainer's lock inode.
    previous = os.stat(LOCK, follow_symlinks=False)
    if not stat.S_ISREG(previous.st_mode):
        raise RuntimeError(f"{LOCK} is not a regular file")
    fd = os.open(LOCK, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    actual = os.fstat(fd)
    if (not stat.S_ISREG(actual.st_mode) or
            (actual.st_dev, actual.st_ino) != (previous.st_dev, previous.st_ino)):
        os.close(fd)
        raise RuntimeError(f"{LOCK} changed while opening")
    return fd


def radio_busy():
    owner = subprocess.run([FUSER, "-v", SPI], capture_output=True, timeout=5)
    if owner.returncode == 0 and owner.stdout.split() and all(
            pid.isdigit() for pid in owner.stdout.split()):
        return True
    if owner.returncode == 1 and not owner.stdout.strip() and not owner.stderr.strip():
        return False
    raise RuntimeError(f"SPI ownership check failed (fuser rc={owner.returncode})")


def idle_radio():
    fd = open_lock()
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise RuntimeError("capture lock is held") from exc
        device_present()
        if radio_busy():
            raise RuntimeError("SPI is busy")
    finally:
        # The production receiver must acquire this same lock for itself.
        os.close(fd)


def restore():
    until = now() + RESTORE_SECONDS
    reason = "unknown"
    while now() + 10 < until:
        try:
            values = fields()
            if stable(values, True):
                time.sleep(0.5)
                if stable(fields(), True):
                    log("RESTORED active")
                    return
                continue
            if not stable(values, False) and values.get("ActiveState") != "failed":
                raise RuntimeError(f"unit not ready to start: {values}")
            idle_radio()
        except (RuntimeError, OSError, subprocess.SubprocessError) as exc:
            reason = str(exc)
            time.sleep(0.5)
            continue
        # If time allows, synchronously verify success. A timed-out client does
        # not cancel PID 1's job; still verify state before claiming restoration.
        try:
            change("start", min(30, max(1, until - now() - 6)))
        except (OSError, subprocess.SubprocessError) as exc:
            reason = f"start did not complete successfully: {exc}"
        consecutive_active = 0
        while now() + 5 < until:
            try:
                values = fields()
                if stable(values, True):
                    consecutive_active += 1
                    if consecutive_active == 2:
                        log("RESTORED active")
                        return
                else:
                    consecutive_active = 0
                    reason = f"unit not restored: {values}"
            except (RuntimeError, OSError, subprocess.SubprocessError) as exc:
                consecutive_active = 0
                reason = str(exc)
            time.sleep(0.5)
        break
    raise RuntimeError(f"RESTORE_FAILED: {reason}; verify {UNIT} and SPI on the Pi")


def peer_uid(connection):
    size = struct.calcsize("3i")
    return struct.unpack("3i", connection.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, size))[1]


def receive_line(connection, limit, seconds):
    until = now() + seconds
    data = b""
    while len(data) < limit and now() < until:
        connection.settimeout(max(0.001, until - now()))
        chunk = connection.recv(limit - len(data))
        if not chunk:
            break
        data += chunk
        if data.endswith(b"\n"):
            return data[:-1]
    return b""


def supervise(seconds):
    if os.geteuid() != 0 or not 30 <= seconds <= 7200:
        raise RuntimeError("invalid supervisor invocation")
    pi_uid = pwd.getpwnam("pi4").pw_uid
    interrupted = False
    restore_needed = False

    def interrupt(_signum, _frame):
        nonlocal interrupted
        interrupted = True

    for sig in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT):
        signal.signal(sig, interrupt)

    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as server:
        # Fixed abstract address, no writable readiness/finish files as root.
        server.bind(ENDPOINT)
        try:
            device_present()
            os.close(open_lock())
            original = fields()
            was_active = stable(original, True)
            if not was_active and not stable(original, False):
                raise RuntimeError(f"unit is not stably running or inactive: {original}")
            if was_active and original.get("UnitFileState") not in {"enabled", "enabled-runtime"}:
                raise RuntimeError("active unit is not enabled; refusing a release that requires restarting it")
            if was_active:
                # Catch a missing/broken privileged owner probe before stopping.
                radio_busy()
            if interrupted:
                return
            if fields() != original:
                raise RuntimeError("unit state changed during preflight")
            if was_active:
                # Arm before dispatch: even a failed/timed-out stop might stop it.
                restore_needed = True
                change("stop", 45)
            if not stable(fields(), False):
                raise RuntimeError("unit did not settle to inactive/dead")
            idle_radio()
            if interrupted:
                return
            deadline = now() + seconds
            expiry = datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(seconds=seconds)

            def ready():
                return ("MAINTENANCE_READY "
                        f"original_state={'active' if was_active else 'inactive'} "
                        f"remaining_seconds={max(0, int(deadline - now()))} "
                        f"deadline_utc={expiry.isoformat(timespec='seconds')}")

            server.settimeout(0.5)
            server.listen(4)
            log(ready())
            while not interrupted and now() < deadline:
                try:
                    connection, _ = server.accept()
                except TimeoutError:
                    continue
                with connection:
                    if peer_uid(connection) != pi_uid:
                        continue
                    try:
                        command = receive_line(connection, 64, 0.5)
                        if interrupted or now() >= deadline:
                            reply = "MAINTENANCE_ENDING"
                        elif command == b"status":
                            reply = ready()
                        elif command == b"finish":
                            try:
                                idle_radio()
                            except (RuntimeError, OSError, subprocess.SubprocessError) as exc:
                                reply = f"FINISH_REFUSED {exc}"
                            else:
                                interrupted = True
                                reply = "FINISH_ACCEPTED; verify final service state and journal"
                        else:
                            reply = "UNKNOWN_COMMAND"
                        connection.settimeout(0.5)
                        connection.sendall((reply + "\n").encode("ascii", errors="backslashreplace"))
                    except (TimeoutError, BrokenPipeError, ConnectionResetError):
                        # The client disappearing never cancels the supervisor.
                        continue
            if not was_active:
                if not stable(fields(), False):
                    raise RuntimeError("originally inactive unit changed externally; leaving it alone")
                log("PRESERVED inactive")
        finally:
            if restore_needed:
                restore()


def client(request, wait):
    until = now() + (65 if wait else 0)
    while True:
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
                connection.settimeout(7)
                connection.connect(ENDPOINT)
                if peer_uid(connection) != 0:
                    raise RuntimeError("maintenance endpoint is not owned by root")
                connection.sendall((request + "\n").encode("ascii"))
                reply = receive_line(connection, 1024, 7).decode("ascii")
            log(reply)
            return 0 if reply.startswith(("MAINTENANCE_READY ", "FINISH_ACCEPTED;")) else 1
        except ConnectionRefusedError:
            if now() >= until:
                raise RuntimeError("no ready supervisor; check journalctl -u vkr-fsk-gateway-maintenance.service")
            time.sleep(0.25)


if __name__ == "__main__":
    try:
        if sys.argv[1] == "supervise":
            supervise(int(sys.argv[2]))
        else:
            sys.exit(client(sys.argv[1], sys.argv[2] == "wait"))
    except Exception as exc:
        log(f"maintenance: {exc}")
        sys.exit(1)
PY
)

case $1 in
    --status|--finish)
        exec /usr/bin/python3 -I -S -c "$program" "${1#--}" once
        ;;
    *)
        /usr/bin/sudo -- /usr/bin/systemd-run --unit=vkr-fsk-gateway-maintenance.service \
            --description='Bounded Pi FSK gateway maintenance' --collect \
            --property=Type=exec --property=WorkingDirectory=/ --property=StandardInput=null \
            --property=StandardOutput=journal --property=StandardError=journal --property=PrivateTmp=no \
            --property=KillMode=mixed --property=TimeoutStopSec=150s --property=RuntimeMaxSec=7600s \
            /usr/bin/python3 -I -S -c "$program" supervise "$1"
        exec /usr/bin/python3 -I -S -c "$program" status wait
        ;;
esac
