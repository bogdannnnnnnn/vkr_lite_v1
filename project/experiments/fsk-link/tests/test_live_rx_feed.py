"""Offline live RX checks: fake SSH/master, real nonblocking anonymous pipes."""

import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
import live_rx_feed as live


DEPLOY = "/home/pi4/fsk-link-bench/gateway-SlOX9Pwx"
DATASET = DEPLOY + "/.runtime/pi-sx1302-sx1250-fsk-rx-only-20261122T012345Z-00000011-0123_a9z"
HOST, SOCKET = "pi.example", "/fixtures/ssh-master"
READY = dict(type="ready", bitrate_bps=50000)
RX = dict(type="rx", run_id=17, seq=4, frame_hex="00", rssic_uncalibrated=None)
SUMMARY = dict(type="summary", matched=2, signal=0, hal_stopped=True)


def line(event):
    return json.dumps(event).encode("utf-8") + b"\n"


class PipeProcess:
    def __init__(self):
        reader, self.writer = os.pipe()
        self.stdout = os.fdopen(reader, "rb", buffering=0)
        self.killed = False

    def send(self, data):
        assert os.write(self.writer, data) == len(data)

    def disconnect(self):
        if self.writer is not None:
            os.close(self.writer)
            self.writer = None

    def poll(self):
        return -9 if self.killed else (255 if self.writer is None else None)

    def kill(self):
        self.killed = True
        self.disconnect()

    def close(self):
        self.disconnect()
        self.stdout.close()


class LiveRxFeedTest(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name)
        self.row = self.root / "capture" / "17"
        self.row.mkdir(parents=True)
        self.announce = self.row / "pi-stdout.log"
        self.now = 12.0
        self.processes = []
        self.clock = self.start_patch(live.time, "monotonic", side_effect=lambda: self.now)
        self.socket = self.start_patch(live.os, "lstat", return_value=SimpleNamespace(
            st_mode=stat.S_IFSOCK, st_uid=os.geteuid()))
        self.spawn = self.start_patch(live.subprocess, "Popen", side_effect=self.open_pipe)
        self.feed = self.new_feed()

    def start_patch(self, obj, key, **kwargs):
        mock = patch.object(obj, key, **kwargs)
        self.addCleanup(mock.stop)
        return mock.start()

    def new_feed(self, run_id=17, **changes):
        params = dict(remote_dir=DEPLOY, pi_host=HOST, control_path=SOCKET)
        params.update(changes)
        feed = live.LiveRxFeed(self.root, run_id, **params)
        self.addCleanup(feed.close)
        return feed

    def open_pipe(self, *_args, **_kwargs):
        proc = PipeProcess()
        self.processes.append(proc)
        self.addCleanup(proc.close)
        return proc

    def start(self):
        self.announce.write_text(DATASET + "\n", encoding="ascii")
        self.assertEqual(self.feed.pump().state, "streaming")
        return self.processes[-1]

    def retry(self):
        self.now += live._RETRY_SECONDS
        self.assertEqual(self.feed.pump().state, "streaming")
        return self.processes[-1]

    def test_waits_for_exact_decimal_row_and_complete_announcement(self):
        self.assertEqual(self.feed.pump(), live.RxBatch((), "waiting", None, None))
        wrong = self.row.parent / "00000011"
        wrong.mkdir()
        (wrong / self.announce.name).write_text(DATASET + "\n", encoding="ascii")
        self.announce.write_text(DATASET, encoding="ascii")
        self.assertEqual(self.feed.pump().state, "waiting")
        self.spawn.assert_not_called()
        with self.announce.open("ab") as out:
            out.write(b"\n")
        self.assertEqual(self.feed.pump(), live.RxBatch((), "streaming", None, None))
        cmd = self.spawn.call_args.args[0]
        self.assertEqual(cmd, (
            "/usr/bin/ssh", "-F", "/dev/null", "-S", SOCKET, "-o", "BatchMode=yes",
            "-o", "StrictHostKeyChecking=yes", "-o", "ControlMaster=no",
            "-o", "ProxyCommand=/usr/bin/false", "-o", "ClearAllForwardings=yes",
            "-nT", "--", "pi4@" + HOST, "/usr/bin/timeout", "--kill-after=1s",
            f"{live._TAIL_SECONDS}s", "/usr/bin/tail", "-n", "+1", "-f", "--",
            DATASET + "/rx.jsonl"))
        self.assertEqual(self.spawn.call_args.kwargs, dict(
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, bufsize=0))

    def test_invalid_announcements_never_open_ssh(self):
        for bad in (DATASET.replace("-00000011-", "-00000012-"),
                    DATASET.replace(DEPLOY, DEPLOY[:-1] + "z"),
                    DATASET + "/..", DATASET + ";id", DATASET + "\n" + DATASET,
                    DATASET.replace("0123_a9z", "0123_A9z"), "x" * 1000):
            with self.subTest(bad=bad):
                self.announce.write_text(bad + "\n", encoding="ascii")
                self.assertEqual(self.new_feed().pump().state, "invalid")
        self.spawn.assert_not_called()

    def test_rejects_untrusted_inputs_and_symlink(self):
        for params in ({"run_id": True}, {"run_id": 0}, {"run_id": 2**32},
                       {"run_id": "17"}, {"remote_dir": DEPLOY + "/.."},
                       {"pi_host": "-F"}, {"pi_host": "pi;bad"},
                       {"control_path": "/x/%h"}, {"control_path": "relative"}):
            with self.subTest(params=params), self.assertRaises(ValueError):
                self.new_feed(**params)
        target = self.root / "target"
        target.write_text(DATASET + "\n", encoding="ascii")
        self.announce.symlink_to(target)
        self.assertEqual(self.feed.pump().state, "invalid")
        self.spawn.assert_not_called()

    def test_requires_existing_owner_socket_before_spawning(self):
        self.announce.write_text(DATASET + "\n", encoding="ascii")
        self.socket.return_value.st_mode = stat.S_IFREG
        self.assertEqual(self.feed.pump().state, "retrying")
        self.assertIsNone(self.feed.pump().records_seen)
        self.spawn.assert_not_called()

    def test_raw_dicts_partial_lines_and_confirmed_zero(self):
        proc = self.start()
        ready = line(READY)
        proc.send(ready[:-1])
        self.assertIsNone(self.feed.pump().records_seen)
        proc.send(ready[-1:])
        batch = self.feed.pump()
        self.assertEqual(batch, live.RxBatch((READY,), "streaming", None, 1))
        zero = dict(SUMMARY, matched=0)
        proc.send(line(zero))
        self.assertEqual(self.feed.pump(), live.RxBatch((zero,), "summary", None, 2))
        self.assertTrue(proc.killed)
        self.assertTrue(proc.stdout.closed)
        self.assertEqual(self.feed.pump(), live.RxBatch((), "summary", None, 2))

    def test_replays_exact_bytes_ignoring_uncommitted_suffix(self):
        proc = self.start()
        prefix = line(READY) + line(RX)
        proc.send(prefix + line(RX)[:20])
        self.assertEqual(self.feed.pump().events, (READY, RX))
        proc.disconnect()
        batch = self.feed.pump()
        self.assertEqual((batch.state, batch.records_seen), ("retrying", 2))
        self.assertEqual(self.feed.pump().events, ())
        self.assertEqual(self.spawn.call_count, 1)
        again = self.retry()
        again.send(prefix[:11])
        self.assertEqual(self.feed.pump().events, ())
        again.send(prefix[11:] + line(RX) + line(SUMMARY))
        batch = self.feed.pump()
        # Identical on-wire packets in different actual lines must both count.
        self.assertEqual(batch, live.RxBatch((RX, SUMMARY), "summary", None, 4))
        self.assertEqual(self.spawn.call_count, 2)

    def test_changed_history_is_not_counted(self):
        proc = self.start()
        proc.send(line(READY) + line(RX))
        self.feed.pump()
        proc.disconnect()
        self.assertEqual(self.feed.pump().state, "retrying")
        again = self.retry()
        again.send(line(READY) + line(dict(RX, seq=5)) + line(RX))
        batch = self.feed.pump()
        self.assertEqual((batch.events, batch.state, batch.records_seen), ((), "invalid", 2))
        self.assertIn("history changed", batch.error)

    def test_malformed_wrong_id_oversize_or_inconsistent_summary(self):
        bad_lines = (line(dict(RX, run_id=18)), line(dict(RX, run_id=17.0)),
                     b'{"type":"rx"}\n', b'{"type":"rx","run_id":true}\n',
                     b'{"type":"rx","run_id":17,"run_id":17}\n', b'[]\n', b'\xff\n',
                     b'{"type":"rx","run_id":17,"x":1e9999}\n',
                     b'{"type":"rx","run_id":17,"x":NaN}\n',
                     line(SUMMARY), line(dict(SUMMARY, matched=0)) + line(RX),
                     b'x' * (live._LINE_LIMIT + 1))
        for bad in bad_lines:
            with self.subTest(bad=bad[:100]):
                self.feed = self.new_feed()
                proc = self.start()
                proc.send(line(READY) + bad)
                batch = self.feed.pump()
                self.assertEqual((batch.events, batch.state, batch.records_seen),
                                 ((READY,), "invalid", 1))
                self.assertTrue(batch.error)
                self.assertTrue(proc.killed)

    def test_terminal_prevents_open_or_retry_and_close_is_idempotent(self):
        proc = self.start()
        self.assertEqual(self.feed.pump(terminal=True).state, "terminal")
        self.assertTrue(proc.killed)
        self.now += live._RETRY_SECONDS
        self.assertEqual(self.feed.pump().state, "terminal")
        self.assertEqual(self.new_feed().pump(terminal=True).state, "terminal")
        self.spawn.assert_called_once()
        closed = self.new_feed()
        closed.close()
        closed.close()
        self.assertEqual(closed.pump().state, "closed")

    def test_limits_apply_without_completing_a_stream(self):
        with patch.object(live, "_MAX_OPENS", 1):
            proc = self.start()
            self.now += live._TAIL_SECONDS + 4
            batch = self.feed.pump()
            self.assertEqual(batch.state, "unavailable")
            self.assertIn("retry limit", batch.error)
            self.assertTrue(proc.killed)
        waiting = self.new_feed()
        self.now += live._FEED_SECONDS
        self.assertEqual(waiting.pump().state, "unavailable")

    def test_stream_limit_does_not_emit_over_budget_record(self):
        proc = self.start()
        with patch.object(live, "_STREAM_LIMIT", len(line(READY)) + len(line(RX)) - 1):
            proc.send(line(READY) + line(RX))
            batch = self.feed.pump()
            self.assertEqual((batch.events, batch.state, batch.records_seen),
                             ((READY,), "invalid", 1))
            self.assertTrue(proc.killed)


if __name__ == "__main__":
    unittest.main()
