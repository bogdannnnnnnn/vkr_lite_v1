"""Bounded, read-only view of a running gateway RX JSONL stream (POSIX).

Use the next run's trusted Pi host/socket/deployment, not values obtained from
the evidence being viewed. This is provisional telemetry, not archive validation.
"""

from dataclasses import dataclass
import hashlib
import json
import math
import os
from pathlib import Path
import re
import stat
import subprocess
import threading
import time
from typing import Optional, Tuple


# Match gateway_series.PiCapture.discover and its deployment/SSH constraints.
_DEPLOYMENT = r"/home/pi4/fsk-link-bench/gateway-[A-Za-z0-9]{8}"
_TOPOLOGY = "pi-sx1302-sx1250-fsk-rx-only"
_HOST = r"[A-Za-z0-9][A-Za-z0-9.-]{0,252}"
_SOCKET = r"/[A-Za-z0-9_./-]+"
_PATH_LIMIT = 256
_LINE_LIMIT = 4096
_READ_SIZE = 8192
_STREAM_LIMIT = 16 * 1024 * 1024
_TAIL_SECONDS = 40
_FEED_SECONDS = 1000
_MAX_OPENS = 40
_RETRY_SECONDS = 1.0
_FINISHED = frozenset(("summary", "terminal", "unavailable", "invalid", "closed"))


@dataclass(frozen=True)
class RxBatch:
    events: Tuple[dict, ...]
    state: str
    error: Optional[str]
    records_seen: Optional[int]


def _read_announcement(root, run_id):
    """Open only the expected local regular file, without following symlinks."""
    directory_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    directory = os.open(root, directory_flags)
    try:
        for component in ("capture", str(run_id)):
            child = os.open(component, directory_flags, dir_fd=directory)
            os.close(directory)
            directory = child
        fd = os.open("pi-stdout.log", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                     dir_fd=directory)
        try:
            meta = os.fstat(fd)
            if not stat.S_ISREG(meta.st_mode) or meta.st_size > _PATH_LIMIT:
                raise ValueError("invalid Pi dataset announcement file")
            return os.read(fd, _PATH_LIMIT + 1)
        finally:
            os.close(fd)
    finally:
        os.close(directory)


def _json_object(pairs):
    obj = {}
    for key, value in pairs:
        if key in obj:
            raise ValueError("duplicate JSON key")
        obj[key] = value
    return obj


def _invalid_constant(_):
    raise ValueError("nonfinite JSON value")


def _finite_float(value):
    number = float(value)
    if not math.isfinite(number):
        raise ValueError("nonfinite JSON value")
    return number


class LiveRxFeed:
    """Per-row feed. Pump from one caller thread; close when that row is retired.

    The run root contains capture/<decimalID>/pi-stdout.log. EOF is not an
    end-of-capture marker: the next tail starts at byte zero, checks the exact
    committed prefix, and only emits new complete lines. At most one local SSH
    channel is open. An orphaned remote tail may survive until its remote timeout.
    """

    def __init__(self, series_dir, run_id, *, remote_dir, pi_host, control_path):
        if type(run_id) is not int or not 1 <= run_id <= 0xffffffff:
            raise ValueError("expected a nonzero uint32 run_id")
        control_path = os.fspath(control_path)
        for value, grammar in ((remote_dir, _DEPLOYMENT), (pi_host, _HOST),
                               (control_path, _SOCKET)):
            if not isinstance(value, str) or re.fullmatch(grammar, value) is None:
                raise ValueError("invalid trusted Pi deployment, host or control socket")
        self._root = Path(series_dir)
        self._run_id = run_id
        self._path_pattern = re.compile(
            rf"{re.escape(remote_dir)}/\.runtime/{_TOPOLOGY}"
            rf"-[0-9]{{8}}T[0-9]{{6}}Z-{run_id:08x}-[a-z0-9_]{{8}}")
        self._control_path = control_path
        self._ssh = ("/usr/bin/ssh", "-F", "/dev/null", "-S", control_path,
                     "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes",
                     "-o", "ControlMaster=no", "-o", "ProxyCommand=/usr/bin/false",
                     "-o", "ClearAllForwardings=yes", "-nT", "--", f"pi4@{pi_host}")
        self._path = None
        self._proc = None
        self._state, self._error = "waiting", None
        self._records = self._rx_records = 0
        self._committed, self._digest = 0, hashlib.sha256()
        self._partial = b""
        self._replay_left, self._replay_digest = 0, None
        self._opens = 0
        self._deadline = time.monotonic() + _FEED_SECONDS
        self._retry_at = self._channel_deadline = 0.0

    def _discover(self):
        try:
            raw = _read_announcement(self._root, self._run_id)
        except FileNotFoundError:
            return
        if len(raw) > _PATH_LIMIT:
            raise ValueError("Pi dataset announcement too long")
        if b"\n" not in raw:
            return
        line = raw[:-1].decode("ascii").removesuffix("\r")
        if self._path_pattern.fullmatch(line) is None:
            raise ValueError("unexpected Pi dataset path; refusing remote file access")
        self._path = line

    def _open(self, now):
        self._opens += 1
        socket = os.lstat(self._control_path)
        if not stat.S_ISSOCK(socket.st_mode) or socket.st_uid != os.geteuid():
            raise OSError("SSH control path is not a trusted owner socket")
        # SSH joins these words as a remote shell string. The only dynamic remote
        # word is the already full-matched dataset path plus the fixed basename.
        command = (*self._ssh, "/usr/bin/timeout", "--kill-after=1s", f"{_TAIL_SECONDS}s",
                   "/usr/bin/tail", "-n", "+1", "-f", "--", self._path + "/rx.jsonl")
        self._proc = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                      stderr=subprocess.DEVNULL, bufsize=0)
        os.set_blocking(self._proc.stdout.fileno(), False)
        self._replay_left, self._replay_digest = self._committed, hashlib.sha256()
        self._channel_deadline = now + _TAIL_SECONDS + 4
        self._state, self._error = "streaming", None

    def _stop(self):
        proc, self._proc = self._proc, None
        self._partial = b""
        if proc is not None:
            proc.stdout.close()
            if proc.poll() is None:
                proc.kill()  # only this local SSH client, never the existing master
            if proc.poll() is None:
                # Do not make a TTY pump wait for child reaping after a kill.
                threading.Thread(target=proc.wait, daemon=True).start()

    def _finish(self, state, error=None):
        self._stop()
        self._state, self._error = state, error

    def _retry(self, now, reason):
        if self._replay_left:
            reason += "; replay has not reached the last validated offset"
        self._stop()
        if self._opens >= _MAX_OPENS:
            self._finish("unavailable", reason + "; retry limit reached")
        else:
            self._retry_at = now + _RETRY_SECONDS
            self._state, self._error = "retrying", reason

    def _record(self, line, trailing):
        event = json.loads(line.decode("utf-8"), object_pairs_hook=_json_object,
                           parse_constant=_invalid_constant, parse_float=_finite_float)
        if not isinstance(event, dict):
            raise ValueError("Pi RX JSONL record is not an object")
        kind = event.get("type")
        if ("run_id" in event or kind == "rx") and (
                type(event.get("run_id")) is not int or event["run_id"] != self._run_id):
            raise ValueError("wrong or missing Pi RX run_id")
        if not self._records:
            if kind != "ready" or type(event.get("bitrate_bps")) is not int:
                raise ValueError("Pi RX stream did not begin with a ready record")
        elif kind == "rx":
            self._rx_records += 1
        elif kind == "summary":
            if type(event.get("matched")) is not int or event["matched"] != self._rx_records:
                raise ValueError("Pi RX summary count disagrees with the live stream")
            if trailing:
                raise ValueError("unexpected Pi RX bytes after summary")
        else:
            raise ValueError("unexpected Pi RX record type or order")
        self._records += 1
        return event

    def _consume(self, data, events):
        if self._replay_left:
            take = min(len(data), self._replay_left)
            self._replay_digest.update(data[:take])
            self._replay_left -= take
            if not self._replay_left and self._replay_digest.digest() != self._digest.digest():
                raise ValueError("Pi RX history changed during reconnect; refusing new records")
            data = data[take:]
        *lines, self._partial = (self._partial + data).split(b"\n")
        for index, line in enumerate(lines):
            if len(line) > _LINE_LIMIT or self._committed + len(line) + 1 > _STREAM_LIMIT:
                raise ValueError("Pi RX line or stream size limit exceeded")
            event = self._record(line, index != len(lines) - 1 or bool(self._partial))
            self._digest.update(line + b"\n")
            self._committed += len(line) + 1
            events.append(event)
            if event["type"] == "summary":
                self._finish("summary")
                return
        if len(self._partial) > _LINE_LIMIT or self._committed + len(self._partial) > _STREAM_LIMIT:
            raise ValueError("Pi RX line or stream size limit exceeded")

    def pump(self, terminal=False):
        """Return at most one nonblocking pipe read of new raw JSON objects.

        ``terminal=True`` is authoritative (no further remote access, no final
        drain). Prefer completed local artifacts for official totals. A ready
        record resolves a viewer's provisional packet count from None to zero;
        records_seen includes the ready/summary records, not just RX packets.
        """
        events = []
        if self._state not in _FINISHED:
            now = time.monotonic()
            if terminal:
                self._finish("terminal")
            elif now >= self._deadline:
                self._finish("unavailable", "Pi RX live feed time limit reached")
            else:
                try:
                    if self._path is None:
                        self._discover()
                except (OSError, ValueError) as exc:
                    self._finish("invalid", str(exc))
                if self._path is not None and self._state not in _FINISHED:
                    try:
                        if self._proc is None and now >= self._retry_at:
                            self._open(now)
                        if self._proc is not None:
                            if now >= self._channel_deadline:
                                self._retry(now, "Pi RX SSH channel deadline reached")
                            else:
                                data = os.read(self._proc.stdout.fileno(), _READ_SIZE)
                                if data:
                                    self._consume(data, events)
                                else:
                                    self._retry(now, "Pi RX SSH stream ended before summary")
                    except BlockingIOError:
                        pass
                    except OSError:
                        self._retry(now, "Pi RX SSH stream or trusted control socket unavailable")
                    except (ValueError, RecursionError) as exc:
                        self._finish("invalid", str(exc))
        return RxBatch(tuple(events), self._state, self._error, self._records or None)

    def close(self):
        """Stop the local SSH client; preserve any existing terminal status."""
        if self._state not in _FINISHED:
            self._finish("closed")
