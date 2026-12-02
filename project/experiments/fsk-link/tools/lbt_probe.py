"""Strict, bounded host-side exchange for the ESP's non-emitting LBT probe."""

import secrets
import time

from gateway import analyze_oneway as one


PROBE_FILE = "lbt_probe.json"
TIMEOUT_S = 3
MAX_REPLY = 8192
MAX_SAMPLE_GAP_US = 250
CCA_BUDGET_US = 75000
XOSC_LIMIT_US = 25000


def receipt(node, sha):
    return dict(node=node, firmware_sha256=sha, nonce=None, status="not_attempted",
                reason=None, response=None, raw_reply_hex="")


def verdict(event, node, nonce, *, after_us=0):
    """Only 'clear' and 'busy' describe a verified measurement."""
    if not (event.get("event") == "lbt_probe" and event.get("node") == node
            and one.uint(event.get("nonce"), 0, 0xffffffff) and event["nonce"] == nonce
            and one.uint(event.get("t_us"), after_us + 1)
            and event.get("implementation") == one.LBT_IMPLEMENTATION
            and event.get("no_tx") is True
            and one.same(event.get("threshold_dbm_x2"), one.LBT_THRESHOLD_DBM_X2)):
        raise ValueError("invalid or uncorrelated LBT_PROBE reply")
    if event.get("ok") is not True:
        raise ValueError("ESP LBT probe did not complete successfully")
    xosc_status = event.get("xosc_status")
    if not (event.get("stage") == "probe_complete"
            and one.uint(event.get("xosc_us"), 0, XOSC_LIMIT_US - 1)
            and one.uint(xosc_status, 0, 255) and (xosc_status >> 4) & 7 == 3
            and not 3 <= ((xosc_status >> 1) & 7) <= 5
            and one.same(event.get("xosc_mode"), 3)
            and one.uint(event.get("xosc_busy"), 0, 1)
            and one.same(event.get("xosc_device_errors"), 0)):
        raise ValueError("invalid LBT probe XOSC or completion evidence")

    raw_status, raw_rssi = event.get("raw_status"), event.get("raw_rssi")
    samples, peak, listen = (event.get(key) for key in ("samples", "peak_dbm_x2", "listen_us"))
    if not (one.uint(raw_status, 0, 255) and (raw_status >> 4) & 7 == 5
            and ((raw_status >> 1) & 7) <= 2 and one.uint(raw_rssi, 1, 254)
            and one.uint(samples, 1, 65535) and one.uint(peak, -raw_rssi, -1)
            and one.uint(listen, 0, CCA_BUDGET_US - 1)
            and listen <= (samples - 1) * MAX_SAMPLE_GAP_US):
        raise ValueError("invalid LBT probe RSSI window evidence")
    decision = event.get("decision")
    if (decision == "clear" and one.LBT_MIN_LISTEN_US <= listen
            and peak < one.LBT_THRESHOLD_DBM_X2):
        return "clear"
    if decision == "busy" and peak >= one.LBT_THRESHOLD_DBM_X2:
        return "busy"
    raise ValueError("LBT probe decision disagrees with RSSI window")


def exchange(port, result, *, after_us):
    """Populate the receipt even on transport, parse or validation failure."""
    nonce = secrets.randbits(32)
    result.update(nonce=nonce, status="error")
    command = f"LBT_PROBE {nonce}\n".encode("ascii")
    raw = bytearray()
    try:
        if port.write(command) != len(command):
            raise ValueError("incomplete ESP LBT_PROBE write")
        deadline = time.monotonic() + TIMEOUT_S
        while time.monotonic() < deadline:
            raw.extend(port.read(MAX_REPLY + 1 - len(raw)))
            if len(raw) > MAX_REPLY:
                raise ValueError("oversized ESP LBT_PROBE reply")
            line, complete, remainder = raw.partition(b"\n")
            if complete:
                event = one.read_json(line)
                result["response"] = event
                if remainder.strip():
                    raise ValueError("unexpected trailing data in ESP LBT_PROBE reply")
                result["status"] = verdict(event, result["node"], nonce, after_us=after_us)
                if result["status"] == "busy":
                    result["reason"] = "LBT probe measured a busy channel; no TX"
                return
            time.sleep(0.02)
        raise ValueError("ESP LBT_PROBE timed out without a complete reply")
    except (OSError, ValueError, RuntimeError, KeyboardInterrupt) as exc:
        result["reason"] = str(exc) or type(exc).__name__
        raise
    finally:
        result["raw_reply_hex"] = raw[:MAX_REPLY + 1].hex()
