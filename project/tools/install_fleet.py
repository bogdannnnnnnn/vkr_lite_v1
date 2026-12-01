#!/usr/bin/env python3
"""Run as pi4. Unpack ARM wheels, migrate read-only legacy history, prepare service."""
import json, os, secrets, shutil, sqlite3, sys, tempfile, time, zipfile, zlib
from pathlib import Path

root = Path("/home/pi4/vibration-lab")
vendor = root / "vendor"
vendor.mkdir(exist_ok=True)
for wheel in (root / "wheels").glob("*.whl"):
    with zipfile.ZipFile(wheel) as z:
        for item in z.infolist():
            target = vendor / item.filename
            if not target.resolve().is_relative_to(vendor.resolve()):
                raise ValueError("Unsafe wheel path")
            if item.is_dir():
                target.mkdir(parents=True, exist_ok=True)
                continue
            if (
                target.is_file()
                and target.stat().st_size == item.file_size
                and zlib.crc32(target.read_bytes()) == item.CRC
            ):
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            # Atomic replacement leaves libraries mapped by other services intact.
            with tempfile.NamedTemporaryFile(dir=target.parent, delete=False) as tmp:
                with z.open(item) as src:
                    shutil.copyfileobj(src, tmp)
            os.chmod(tmp.name, 0o644)
            os.replace(tmp.name, target)
sys.path[:0] = [str(vendor), str(root)]
private = Path.home() / ".config/vibration-lab/private.json"
config = json.loads(private.read_text())
config.setdefault("setup_code", secrets.token_hex(8))
config.setdefault("legacy_device", "esp-6884419fc114")
fd = os.open(private, os.O_WRONLY | os.O_TRUNC, 0o600)
with os.fdopen(fd, "w") as f:
    json.dump(config, f)
from migrate_archive import migrate

print("Imported legacy minutes:", migrate(Path.home() / ".local/share/vibration-lab"))
from vibration.server import create_app

app = create_app(Path.home() / ".local/share/vibration-lab", config)
app.state.store.close()
unit = """[Unit]
Description=Vibration Lab fleet receiver and dashboard
After=network-online.target bluetooth.service
Wants=network-online.target bluetooth.service
[Service]
Type=simple
User=pi4
WorkingDirectory=/home/pi4/vibration-lab
Environment=PYTHONPATH=/home/pi4/vibration-lab/vendor:/home/pi4/vibration-lab
Environment=PYTHONUNBUFFERED=1
ExecStart=/usr/bin/python3 -B -m vibration.server --ble
Restart=on-failure
RestartSec=2
UMask=0077
[Install]
WantedBy=multi-user.target
"""
(root / "vibration-lab.service").write_text(unit)
print("Setup code:", config["setup_code"])
print("Fleet service prepared.")
