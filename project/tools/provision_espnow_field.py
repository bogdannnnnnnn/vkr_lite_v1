#!/usr/bin/env python3
"""Provision an autonomous ESP-NOW pair member from confidential JSON on stdin."""
import argparse
import json
import sys
import time

from espnow_bench import SerialEndpoint


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", required=True)
    args = parser.parse_args()
    configuration = json.load(sys.stdin)
    if not isinstance(configuration, dict) or not configuration.get("encrypted"):
        raise ValueError("Encrypted field configuration required")
    endpoint = SerialEndpoint(args.port)
    try:
        # The first HWCDC connection probe can discard its first USB response.
        # Warm up with read-only status before writing the persistent pairing.
        ready = False
        for attempt in range(2):
            try:
                response = endpoint.command({"command": "field_status"})
                if response.get("ok"):
                    ready = True
                    break
            except TimeoutError:
                if attempt:
                    raise
        if not ready:
            raise RuntimeError("Field firmware unavailable")
        response = endpoint.command({"command": "field_stop"})
        if not response.get("ok"):
            raise RuntimeError("Field stop rejected")
        deadline = time.monotonic() + 3
        while response.get("status", {}).get("send_busy"):
            if time.monotonic() >= deadline:
                raise TimeoutError("Radio callback did not finish")
            time.sleep(.05)
            response = endpoint.command({"command": "field_status"})
        for request in ({**configuration, "command": "field_config"},
                        {"command": "field_start"}):
            response = endpoint.command(request)
            if not response.get("ok"):
                raise RuntimeError("Field provisioning rejected")
        time.sleep(2)
        response = endpoint.command({"command": "field_status"})
        status = response.get("status", {})
        selected = {key: status.get(key) for key in (
            "version", "mac", "role", "field_enabled", "field_mode", "running",
            "rate", "encrypted", "session", "sensor_ready")}
        print(json.dumps({"ok": response.get("ok", False), "status": selected}))
    finally:
        endpoint.close()


if __name__ == "__main__":
    try:
        main()
    except Exception as error:
        print(json.dumps({"ok": False, "error_type": type(error).__name__}))
        raise SystemExit(1)
