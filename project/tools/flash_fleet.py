#!/usr/bin/env python3
"""Ask v3 firmware to enter ROM download mode, then upload; manual BOOT also works."""
import argparse, subprocess, sys, time, serial
from pathlib import Path
from esp_usb import select_port

p = argparse.ArgumentParser()
p.add_argument("--port")
a = p.parse_args()
a.port = select_port(p, a.port)
root = Path(__file__).resolve().parents[1]
try:
    with serial.Serial(a.port, 115200, timeout=0.5) as port:
        port.write(b'{"command":"bootloader"}\n')
        port.flush()
        time.sleep(0.5)
except serial.SerialException:
    pass
result = subprocess.call(
    [str(root.parent / ".local/venv/bin/pio"), "run", "--target", "upload", "--upload-port", a.port],
    cwd=root,
)
if result:
    raise SystemExit(result)
# Native USB can retain the software download flag after RTS reset. Clear only
# RTC_CNTL_FORCE_DOWNLOAD_BOOT (bit 0), then let the ROM start the flashed image.
time.sleep(1)
raise SystemExit(
    subprocess.call(
        [
            sys.executable,
            str(root.parent / ".local/platformio/packages/tool-esptoolpy/esptool.py"),
            "--chip",
            "esp32s3",
            "--port",
            a.port,
            "--before",
            "no_reset",
            "--after",
            "soft_reset",
            "--no-stub",
            "write_mem",
            "0x6000812c",
            "0",
            "1",
        ],
        cwd=root,
    )
)
