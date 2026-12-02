"""Read-only operator view. Approval is delegated only to the prepared owner launcher.

    bash tools/allow_and_watch.sh FRESH_SERIES_DIR
    /usr/bin/python3 -I -B tools/operator_live.py --series-dir ARCHIVE --replay
"""

import argparse
from contextlib import contextmanager
import json
import os
from pathlib import Path
import pwd
import re
import stat
import subprocess
import sys
import time


SCRIPT = Path(__file__).resolve()
VERIFICATION_ROOT = SCRIPT.parents[4] / ".local/verification/fsk"
# Isolated Python deliberately does not put the script directory on sys.path.
sys.path.insert(0, str(SCRIPT.parent))
from live_rx_display import CaseDisplay
from live_rx_feed import LiveRxFeed


DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
READ_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
POLL_S = 0.25
CATCHUP_S = 1.0
MAX_WATCH_S = 7200
DOCUMENT_LIMIT = 4 * 1024 * 1024
RX_ARCHIVE_LIMIT = 16 * 1024 * 1024
RX_LINE_LIMIT = 4096
CCA_ARCHIVE_LIMIT = 64 * 1024 * 1024
CCA_POLL_BYTES = 64 * 1024
CCA_LINE_LIMIT = 4096


def protected_dirs(path):
    """Reject symlinks and writable bystanders anywhere in an approval/socket path."""
    for directory in (*reversed(path.parents), path):
        info = directory.lstat()
        if (not stat.S_ISDIR(info.st_mode) or info.st_uid not in (0, os.getuid())
                or info.st_mode & 0o022):
            raise ValueError(f"unprotected directory: {directory}")
    return info


def trusted_run(path):
    path = path.absolute()
    if path.parent != VERIFICATION_ROOT or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]*", path.name):
        raise ValueError("use a direct run directory under this checkout's .local/verification/fsk")
    if os.getuid() == 0 or os.getuid() != os.geteuid() or os.getgid() != os.getegid():
        raise ValueError("run as the unprivileged bench owner")
    info = protected_dirs(path)
    if info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o700:
        raise ValueError("the run directory must belong to the bench owner and have mode 0700")
    return path


def trusted_file(path, *, optional=False):
    try:
        info = path.lstat()
    except FileNotFoundError:
        if optional:
            return
        raise
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
            or info.st_mode & 0o022 or info.st_nlink != 1):
        raise ValueError(f"untrusted owner file: {path.name}")


@contextmanager
def evidence_file(root, parts):
    """Fixed descendant names only, without symlink traversal or FIFO waits."""
    directory = os.open(root, DIR_FLAGS)
    try:
        for component in parts[:-1]:
            next_dir = os.open(component, DIR_FLAGS, dir_fd=directory)
            os.close(directory)
            directory = next_dir
        with os.fdopen(os.open(parts[-1], READ_FLAGS, dir_fd=directory), "rb") as stream:
            if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                raise ValueError("not a regular evidence file")
            yield stream
    finally:
        os.close(directory)


@contextmanager
def cca_file(root, run_id):
    """Open only the collector's fixed, owner-controlled path for this row."""
    if uint(run_id, 0xffffffff) is None:
        raise ValueError("invalid CCA run ID")
    directory = os.open(root, DIR_FLAGS)
    try:
        for component in ("capture", str(run_id), "tx", str(run_id), None):
            info = os.fstat(directory)
            if info.st_uid != os.getuid() or info.st_mode & 0o022:
                raise ValueError("unprotected CCA directory")
            if component is not None:
                next_dir = os.open(component, DIR_FLAGS, dir_fd=directory)
                os.close(directory)
                directory = next_dir

        def trusted(info):
            return (stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid()
                    and not info.st_mode & 0o022 and info.st_nlink == 1)

        name = "cca.jsonl"
        before = os.stat(name, dir_fd=directory, follow_symlinks=False)
        if not trusted(before):
            raise ValueError("untrusted CCA file")
        fd = os.open(name, READ_FLAGS, dir_fd=directory)
        try:
            info = os.fstat(fd)
            if not trusted(info) or (before.st_dev, before.st_ino) != (info.st_dev, info.st_ino):
                raise ValueError("CCA file changed during open")
            yield fd, info
        finally:
            os.close(fd)
    finally:
        os.close(directory)


def json_object(raw):
    def keys(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError("duplicate JSON key")
            result[key] = value
        return result

    obj = json.loads(raw, object_pairs_hook=keys)
    if not isinstance(obj, dict):
        raise ValueError("not a JSON object")
    return obj


def document(root, *parts):
    try:
        with evidence_file(root, parts) as stream:
            raw = stream.read(DOCUMENT_LIMIT + 1)
        if len(raw) > DOCUMENT_LIMIT:
            return {}
        return json_object(raw)
    except (OSError, ValueError, RecursionError):
        # A writer may not have published the file yet; the next poll can retry.
        return {}


def uint(value, maximum):
    return value if type(value) is int and 0 < value <= maximum else None


def deployment(root):
    cfg = document(root, "inputs.json")
    host, remote, control = (cfg.get(key) for key in ("pi_host", "remote_dir", "control_path"))
    if not all(isinstance(value, str) and re.fullmatch(grammar, value)
               for value, grammar in (
                   (host, r"[a-zA-Z0-9][a-zA-Z0-9.-]{0,252}"),
                   (remote, r"/home/pi4/fsk-link-bench/gateway-[A-Za-z0-9]{8}"),
                   (control, r"/[A-Za-z0-9_./-]+"),
               )):
        raise ValueError("invalid Pi deployment in inputs.json")
    socket = Path(control)
    home = Path(pwd.getpwuid(os.getuid()).pw_dir)
    if (socket.parent != home / ".ssh" or str(socket) != control
            or not re.fullmatch(r"vkr-fsk-[a-f0-9]{40}", socket.name)):
        raise ValueError("unexpected Pi control socket in inputs.json")
    return dict(pi_host=host, remote_dir=remote, control_path=control)


def trusted_socket(path):
    try:
        socket = Path(path)
        parent = protected_dirs(socket.parent)
        info = socket.lstat()
        return (parent.st_uid == os.getuid() and not parent.st_mode & 0o077
                and stat.S_ISSOCK(info.st_mode) and info.st_uid == os.getuid()
                and not info.st_mode & 0o022)
    except (OSError, ValueError):
        return False


def released(root):
    release = document(root, "operator-release.json")
    operator = release.get("operator")
    return (isinstance(operator, str) and bool(operator.strip())
            and uint(release.get("remaining_seconds"), 7200) is not None)


def approve(root):
    if not all(os.isatty(fd) for fd in (0, 1, 2)):
        raise ValueError("approval must run in the owner's terminal, without redirection")
    for name in ("operator-release.json", "series-exited.json"):
        if os.path.lexists(root / name):
            raise ValueError("not a fresh series; approval was not launched")
    for name in ("allow-radio.py", "inputs.json"):
        trusted_file(root / name)
    trusted_file(root / "operator-terminal.lock", optional=True)
    if os.path.lexists(root / "capture"):
        protected_dirs(root / "capture")
        trusted_file(root / "capture/warm.json", optional=True)
    if series_finished(document(root, "capture", "series.json")):
        raise ValueError("series is already closed; approval was not launched")
    deployment(root)
    # No redirection, capture, input proxy or password handling. The real owner
    # launcher alone performs its original TTY approval and publication.
    code = subprocess.run([sys.executable, "-I", "-B", str(root / "allow-radio.py")]).returncode
    if code != 0:
        return code if code > 0 else 128 - code
    if not released(root):
        raise ValueError("owner launcher did not publish approval; display was not started")
    with open(os.devnull, "rb") as unused_input:
        os.dup2(unused_input.fileno(), 0)
    os.execv(sys.executable, [sys.executable, "-I", "-B", str(SCRIPT),
                              "--after-approval", "--series-dir", str(root)])


def objects(value):
    return [obj for obj in value if isinstance(obj, dict)] if isinstance(value, list) else []


def series_finished(series):
    # "partial" is written before the first attempt and also on an error.
    # A partial series can end only via the separate series-exited marker.
    return series.get("executed") is True and series.get("state") == "complete"


def exit_code(root):
    value = document(root, "series-exited.json").get("returncode")
    return value if type(value) is int and -255 <= value <= 255 else None


def row_settings(root, attempt, plan, run_id):
    capture = document(root, "capture", str(run_id), "capture.json")
    row = capture.get("row") if uint(capture.get("run_id"), 0xffffffff) == run_id else None
    sources = (attempt, row if isinstance(row, dict) else {}, plan)
    rate = next((value for item in sources if (value := uint(item.get("rate"), 10000000))), None)
    count = next((value for item in sources if (value := uint(item.get("count"), 65536))), None)
    return rate, count


class CcaTail:
    """Bounded, read-only cursor; incomplete records wait for their newline."""
    def __init__(self):
        self.identity = None
        self.offset = 0
        self.partial = b""
        self.discard = False
        self.incomplete = False
        self.valid = False
        self.broken = False

    def consume(self, chunk, display, emit):
        segments = chunk.split(b"\n")
        for index, segment in enumerate(segments):
            complete = index != len(segments) - 1
            if not self.discard:
                if len(self.partial) + len(segment) <= CCA_LINE_LIMIT:
                    self.partial += segment
                else:
                    self.partial = b""
                    self.discard = self.incomplete = True
            if complete:
                if not self.discard:
                    try:
                        valid, text = display.cca(json_object(self.partial))
                    except (ValueError, RecursionError):
                        valid, text = False, None
                    self.valid |= valid
                    self.incomplete |= not valid
                    emit(text)
                self.partial = b""
                self.discard = False

    def pump(self, root, display, emit, *, replay, terminal):
        unavailable = "недоступен; состояние канала неизвестно"
        if self.broken:
            return unavailable
        try:
            with cca_file(root, display.run_id) as (fd, info):
                identity = info.st_dev, info.st_ino
                if self.identity not in (None, identity) or info.st_size < self.offset:
                    self.broken = True
                    return unavailable
                self.identity = identity
                end = min(info.st_size, CCA_ARCHIVE_LIMIT)
                if not replay:
                    end = min(end, self.offset + CCA_POLL_BYTES)
                while self.offset < end:
                    chunk = os.pread(fd, min(end - self.offset, CCA_POLL_BYTES), self.offset)
                    if not chunk:
                        self.broken = True
                        return unavailable
                    self.offset += len(chunk)
                    self.consume(chunk, display, emit)
        except (OSError, ValueError):
            return unavailable
        if (self.incomplete or info.st_size > CCA_ARCHIVE_LIMIT
                or (terminal and self.offset == info.st_size and self.partial)):
            return "неполон или содержит недопустимые записи; пропуски не означают «канал занят»"
        if terminal and self.offset < info.st_size:
            return "ещё не весь прочитан; состояние канала в непрочитанных записях неизвестно"
        if not self.valid:
            return "нет подтверждённых записей; состояние канала неизвестно"
        return "подтверждённые записи CCA доступны"


class Viewer:
    def __init__(self, root, *, replay=False, cfg=None, emit=print):
        self.root, self.replay, self.cfg, self.emit = root, replay, cfg, emit
        self.feed = self.active = None
        self.displays, self.reports, self.labels = {}, set(), {}
        self.cca_tails = {}
        self.final = False

    def say(self, text):
        if text:
            self.emit(f"[{'REPLAY' if self.replay else 'LIVE'}] {text}", flush=True)

    def changed(self, key, text):
        if text != self.labels.get(key):
            self.labels[key] = text
            self.say(text)

    def close(self):
        if self.feed is not None:
            self.feed.close()
            self.feed = None
        self.active = None

    def stream(self, run_id, *, terminal):
        if self.active != run_id:
            self.close()
        if terminal:
            if self.feed is not None:
                self.feed.pump(terminal=True)
                self.close()
            return
        if self.feed is None:
            if self.cfg is None or not trusted_socket(self.cfg["control_path"]):
                self.changed(("feed", run_id), f"run {run_id}: Pi stream unavailable (no trusted socket)")
                return
            self.feed = LiveRxFeed(self.root, run_id, **self.cfg)
            self.active = run_id
        batch = self.feed.pump()
        detail = " (local archive monitoring continues)" if batch.error else ""
        self.changed(("feed", run_id), f"run {run_id}: Pi stream {batch.state}{detail}")
        for event in batch.events:
            self.say(self.displays[run_id].feed(event))

    def archive_events(self, run_id):
        try:
            with evidence_file(self.root, ("capture", str(run_id), "pi", "rx.jsonl")) as stream:
                remaining = RX_ARCHIVE_LIMIT
                while True:
                    line = stream.readline(RX_LINE_LIMIT + 1)
                    if not line:
                        break
                    remaining -= len(line)
                    if len(line) > RX_LINE_LIMIT or remaining < 0 or not line.endswith(b"\n"):
                        raise ValueError("incomplete or oversized RX evidence")
                    self.say(self.displays[run_id].feed(json_object(line)))
        except (OSError, ValueError, RecursionError):
            self.say(f"run {run_id}: archived RX records missing or incomplete")

    def poll(self):
        # Read the exit marker first. Once visible, read the final series
        # snapshot and analyses before deciding to stop polling.
        rc = exit_code(self.root)
        series = document(self.root, "capture", "series.json")
        self.final = self.final or rc is not None or series_finished(series)
        metadata = series.get("metadata")
        matches_deployment = (self.cfg is not None and isinstance(metadata, dict)
                              and all(metadata.get(key) == self.cfg[key]
                                      for key in ("pi_host", "remote_dir")))
        if rc is not None:
            self.changed("exit", f"local series-exited: returncode={rc}")
        state = series.get("state")
        if isinstance(state, str) and re.fullmatch(r"[a-z_]{1,32}", state):
            self.changed("series", f"local series state: {state}")
        restored = document(self.root, "esp-slot-restored.json").get("match")
        if type(restored) is bool:
            self.changed("restored", f"local ESP slot verification: {'matched' if restored else 'mismatch'}")
        planned = [case for case in objects(series.get("cases")) if case.get("disposition") == "planned"]
        attempts = objects(series.get("attempts"))
        eligible = None
        seen = set()
        for index, attempt in enumerate(attempts):
            run_id = uint(attempt.get("run_id"), 0xffffffff)
            if run_id is None or run_id in seen:
                continue
            seen.add(run_id)
            plan = planned[index] if index < len(planned) else {}
            if (not {"phase", "rate"} <= attempt.keys()
                    or not all(plan.get(k) == attempt[k] for k in ("rate", "phase", "mode", "factor")
                               if k in attempt)):
                plan = {}
            rate, count = row_settings(self.root, attempt, plan, run_id)
            if run_id not in self.displays:
                self.displays[run_id] = CaseDisplay(run_id, rate=rate, expected=count)
                if self.replay:
                    self.archive_events(run_id)
            else:
                display = self.displays[run_id]
                if rate is not None:
                    display.rate = rate
                if display.expected is None:
                    display.expected = count
            row_state = attempt.get("state")
            label = (row_state if isinstance(row_state, str)
                     and re.fullmatch(r"[a-z_]{1,32}", row_state) else "unknown")
            self.changed(("row", run_id), f"run {run_id}: local state={label} "
                         f"rate={rate or '?'} bit/s planned packets={count or '?'}")
            if run_id not in self.cca_tails:
                self.cca_tails[run_id] = CcaTail()
            status = self.cca_tails[run_id].pump(self.root, self.displays[run_id], self.say,
                                                replay=self.replay, terminal=self.replay or self.final)
            self.changed(("cca", run_id), f"Журнал оценки канала ESP | запуск {run_id} | {status}")
            if run_id not in self.reports:
                report = document(self.root, "capture", str(run_id), "analysis.json")
                summary = self.displays[run_id].summary(report)
                if summary:
                    self.reports.add(run_id)
                    self.say(summary)
            if index == len(attempts) - 1 and label == "partial" and run_id not in self.reports:
                eligible = run_id
        if not self.replay:
            if self.final or not matches_deployment or eligible is None:
                if self.active is not None:
                    self.stream(self.active, terminal=True)
                if eligible is not None and not self.final and not matches_deployment:
                    self.changed(("feed", eligible),
                                 f"run {eligible}: Pi stream unavailable (deployment not confirmed)")
            else:
                self.stream(eligible, terminal=False)
        return self.final

    def watch(self):
        self.say("Provisional Pi RX and local series status; Ctrl+C closes only this display.")
        deadline = time.monotonic() + MAX_WATCH_S
        catchup = None
        try:
            while True:
                if self.poll() and catchup is None:
                    catchup = time.monotonic() + CATCHUP_S
                now = time.monotonic()
                if catchup is not None and now >= catchup:
                    return 0
                if now >= deadline:
                    self.say("Display time limit reached; series left alone.")
                    return 0
                time.sleep(min(POLL_S, (catchup or deadline) - now, deadline - now))
        finally:
            self.close()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--series-dir", required=True, type=Path)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--replay", action="store_true", help="read local archive only; never SSH")
    mode.add_argument("--after-approval", action="store_true", help="observe a prepared, released run")
    mode.add_argument("--approve-and-watch", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    try:
        if args.replay:
            root = args.series_dir.resolve(strict=True)
            if not root.is_dir():
                raise ValueError("replay needs an existing archive directory")
            viewer = Viewer(root, replay=True)
            viewer.say("Offline archive records only; not live telemetry.")
            if not document(root, "capture", "series.json"):
                viewer.say("No local series document; no packet evidence displayed.")
                return 1
            viewer.poll()
            return 0
        root = trusted_run(args.series_dir)
        if args.approve_and_watch:
            return approve(root)
        if not released(root):
            raise ValueError("no locally published operator approval")
        try:
            trusted_file(root / "inputs.json")
            cfg = deployment(root)
        except (OSError, ValueError):
            cfg = None  # local evidence remains useful even with an invalid/missing SSH setup
        return Viewer(root, cfg=cfg).watch()
    except KeyboardInterrupt:
        return 130
    except (OSError, ValueError) as exc:
        print(f"operator view: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
