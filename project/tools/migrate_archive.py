#!/usr/bin/env python3
"""Idempotent import of old RMS history; raw source remains untouched for export."""
import json, sqlite3, sys, time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from vibration.store import Store, dump


def migrate(folder):
    old = Path(folder) / "history.sqlite3"
    if not old.exists():
        return 0
    source = sqlite3.connect(f"file:{old}?mode=ro", uri=True)
    store = Store(folder)
    count = 0
    if store.setting("legacy_imported"):
        store.close()
        source.close()
        return 0
    with store.lock, store.db:
        rows = source.execute(
            "SELECT CAST(received/60 AS INTEGER),device,AVG(rms_x),AVG(rms_y),AVG(rms_z),MAX(peak) FROM summaries GROUP BY device,CAST(received/60 AS INTEGER)"
        )
        for minute, device, x, y, z, peak in rows:
            store.db.execute(
                "INSERT OR IGNORE INTO minutes VALUES(?,?,?)",
                (
                    device,
                    minute,
                    dump(
                        {
                            "axes": [{"rms": v, "peak": peak} for v in (x, y, z)],
                            "legacy": True,
                        }
                    ),
                ),
            )
            count += 1
        store.set_setting("legacy_imported", True)
        store.audit("legacy_archive_imported", {"minutes": count})
    store.close()
    source.close()
    return count


if __name__ == "__main__":
    print("Imported minutes:", migrate(sys.argv[1]))
