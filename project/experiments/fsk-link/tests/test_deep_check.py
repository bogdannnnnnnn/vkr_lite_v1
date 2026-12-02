"""Hardware-free tests for the stopped-node deep sleep evidence check."""

import errno
import hashlib
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
import bench
import deep_check


NODE = "fsk-001122334455"
PEER = "fsk-001122334466"
RUN = 47


class Clock:
    now = 0.0

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.now += max(0.25, seconds)


class Port:
    def __init__(self, replies, commands):
        self.replies, self.commands = replies, commands
        self.pending = b""

    def write(self, data):
        self.commands.append(data)
        reply = self.replies.get(data)
        self.pending = (json.dumps(reply) + "\n").encode() if reply else b""
        return len(data)

    def read(self, _size):
        raw, self.pending = self.pending, b""
        return raw

    def close(self):
        pass


def event(kind, **fields):
    return dict(event=kind, run_id=RUN, **fields)


class DeepCheckTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.run = Path(temporary.name)
        config = dict(run_id=RUN, status="complete", reasons=[], topology="sx1262-pair",
                      tx_node=NODE, rx_node=PEER, count=1, mode="syn", ack=False,
                      band_hz=bench.BAND_HZ, endpoints={}, raw_sha256={})
        for role, name in bench.LOGS.items():
            node = config[f"{role.lower()}_node"]
            ready = event("ready", role=role, node=node)
            end = event("end", reason="complete" if role == "TX" else "stop", t_us=123)
            end.update(dict.fromkeys(bench.END_COUNTERS, 0), tx_done=int(role == "TX"))
            events = [ready, event("start"), event("tx"), end] if role == "TX" else [ready, end]
            raw = "".join(json.dumps(item) + "\n" for item in events).encode()
            (self.run / name).write_bytes(raw)
            config["endpoints"][role] = dict(node=node, identified=True, ready=ready, end=end)
            config["raw_sha256"][name] = hashlib.sha256(raw).hexdigest()
        (self.run / "manifest.json").write_text(json.dumps(config))

    def test_requires_opt_in_and_verified_committed_logs(self):
        with patch.object(deep_check, "attempt") as attempt:
            args = ["--run-dir", str(self.run), "--node", NODE, "--seconds", "3"]
            self.assertEqual(deep_check.main(args + ["--port", "/explicit"]), 0)
            (self.run / "tx.jsonl").write_bytes((self.run / "tx.jsonl").read_bytes() + b"\n")
            self.assertEqual(deep_check.main(args + ["--port", "/explicit", "--execute"]), 1)
            attempt.assert_not_called()

    def test_wake_requires_same_node_timer_evidence_and_fresh_gate(self):
        run_id, end, sha = deep_check.verify_run(self.run, NODE)
        before = event("info", node=NODE, version="fsk-link-1", state="stopped",
                       hz=bench.BAND_HZ, t_us=456, deep_run_id=0)
        after = dict(before, run_id=0, deep_run_id=RUN, wake_cause=4,
                     boot_hold_us=deep_check.BOOT_HOLD_US, next_tx_us=deep_check.BOOT_HOLD_US + 1)
        deep = event("deep", t_us=457, seconds=3)
        cases = {
            "success": (before, deep, after, False),
            "wrong initial node": (dict(before, node=PEER), deep, after, False),
            "no acknowledgement": (before, None, after, False),
            "wrong wake node": (before, deep, dict(after, node=PEER), False),
            "only reboot": (before, deep, dict(after, wake_cause=0, deep_run_id=0), False),
            "stale gate": (before, deep, dict(after, next_tx_us=0), False),
            "no reconnection": (before, deep, after, True),
        }
        paths = set()
        for label, (first, ack, last, missing) in cases.items():
            with self.subTest(label=label):
                clock, commands, opened = Clock(), [], []

                def opener(port):
                    opened.append(port)
                    if port == "initial":
                        return Port({b"INFO\n": first, b"DEEP 3\n": ack}, commands)
                    if missing:
                        raise OSError(errno.ENODEV, "mock disconnected")
                    return Port({b"INFO\n": last}, commands)

                path, result, rc = deep_check.attempt(
                    self.run, run_id, end, sha, NODE, "initial", "wake", 3, opener=opener,
                    clock=clock, sleep=clock.sleep)
                self.assertNotIn(path, paths)
                paths.add(path)
                self.assertEqual(result["status"], "complete" if label == "success" else "partial")
                self.assertEqual(rc, int(label != "success"))
                self.assertTrue((path / "journal.jsonl").is_file())
                if label == "success":
                    self.assertEqual(opened, ["initial", "wake"])
                    self.assertEqual(commands, [b"INFO\n", b"DEEP 3\n", b"INFO\n"])
                if label == "wrong initial node":
                    self.assertEqual(commands, [b"INFO\n"])
