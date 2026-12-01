#!/usr/bin/env python3
"""Isolated 10-node simulation and endurance harness. Never uses the production DB."""
import argparse, json, math, sys, time, threading, os, resource, secrets, signal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from vibration.store import Store, dump
from vibration.protocol import Packet
from vibration.auth import password_hash
from vibration.dsp import analyze, make_baseline
from vibration.server import create_app
import uvicorn


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--data", type=Path, default=Path("/tmp/vibration-simulation"))
    p.add_argument("--seconds", type=int, default=86400)
    p.add_argument("--port", type=int, default=8767)
    p.add_argument("--speed", type=float, default=1)
    p.add_argument("--no-web", action="store_true")
    p.add_argument("--skip-complete", action="store_true")
    a = p.parse_args()
    if a.data.resolve() == Path.home() / ".local/share/vibration-lab":
        p.error("Production data directory forbidden")
    if a.seconds <= 0 or a.speed <= 0:
        p.error("Duration and speed must be positive")
    a.data.mkdir(parents=True, exist_ok=True)
    report_path = a.data / "endurance.json"
    if report_path.exists():
        previous = json.loads(report_path.read_text())
        if (
            a.skip_complete
            and previous.get("complete")
            and previous.get("elapsed_seconds", 0) >= a.seconds
        ):
            print("A complete continuous run is already recorded; no restart needed.")
            return
        history = a.data / "runs"
        history.mkdir(exist_ok=True)
        (history / (secrets.token_hex(8) + ".json")).write_text(
            json.dumps(previous, indent=2)
        )
    run_id = secrets.token_hex(8)
    started_at = time.time()

    def save_report(report):
        report.update(
            run_id=run_id,
            started_at=started_at,
            speed=a.speed,
            rss_unit="bytes" if sys.platform == "darwin" else "KiB",
        )
        temporary = report_path.with_suffix(".tmp")
        temporary.write_text(json.dumps(report, indent=2))
        os.replace(temporary, report_path)

    app = create_app(a.data)
    s = app.state.store
    with s.lock, s.db:
        s.set_setting("owner_hash", password_hash("demo-vibration"))
        for i in range(10):
            id = f"esp-{i:012x}"
            s.register(id, "simulation-key-" + str(i), True)
            asset = f"motor-{i}"
            point = f"point-{i}"
            s.db.execute(
                "INSERT OR IGNORE INTO assets VALUES(?,?,?,?,?,?)",
                (
                    asset,
                    f"Демо: двигатель {i+1}",
                    "Двигатель",
                    "Виртуальный стенд",
                    "Синтетические данные",
                    "default",
                ),
            )
            s.db.execute(
                "INSERT OR IGNORE INTO points VALUES(?,?,?,?)",
                (point, asset, "Опора", 1),
            )
            s.db.execute("UPDATE devices SET point_id=? WHERE id=?", (point, id))
            raw = [
                [int(10 * math.sin(2 * math.pi * 12.5 * j / 800)), 0, 256]
                for j in range(2048)
            ]
            f = analyze(raw, 800)
            model = make_baseline([f["vector"]] * 600)
            s.db.execute(
                "INSERT OR REPLACE INTO baselines VALUES(?,?,?,?,?,?,?,?,?,?)",
                (
                    f"demo-base-{i}",
                    id,
                    point,
                    "default",
                    "800-4g-v1",
                    1,
                    time.time(),
                    "approved",
                    dump(model),
                    600,
                ),
            )
    stop = threading.Event()
    if a.no_web:
        signal.signal(signal.SIGTERM, lambda *_: stop.set())
        signal.signal(signal.SIGINT, lambda *_: stop.set())

    def run():
        start = time.monotonic()
        tick = 0
        errors = []
        packets = 0
        while time.monotonic() - start < a.seconds and not stop.is_set():
            begin = time.monotonic()
            for i in range(10):
                seq = tick * 800
                amplitude = 80 if i == 2 and tick % 120 >= 60 else 10
                raw = [
                    [
                        int(
                            amplitude
                            * math.sin(
                                2 * math.pi * (12.5 if i != 3 else 25) * (seq + j) / 800
                            )
                        ),
                        0,
                        256,
                    ]
                    for j in range(800)
                ]
                try:
                    for offset in range(0, 800, 160):
                        captured = tick * 1000 + offset * 1000 // 800
                        pkt = Packet(
                            device_id=f"esp-{i:012x}",
                            boot_id="sim-" + run_id,
                            message_id=tick * 5 + offset // 160,
                            uptime_ms=captured,
                            captured_ms=captured,
                            first_seq=seq + offset,
                            samples=raw[offset : offset + 160],
                            status={
                                "rssi": -40 - i,
                                "firmware": "simulator",
                                "ok": True,
                                "devid": 229,
                            },
                        )
                        s.ingest(pkt)
                        packets += 1
                        if tick % 31 == 0:
                            s.ingest(pkt)  # retry is idempotent
                except Exception as exc:
                    errors.append(str(exc))
                    errors = errors[-100:]
            if tick % 10 == 0:
                s.maintenance()
            report = {
                "elapsed_seconds": time.monotonic() - start,
                "target_seconds": a.seconds,
                "packets": packets,
                "devices": 10,
                "errors": errors,
                "rss_max": resource.getrusage(resource.RUSAGE_SELF).ru_maxrss,
                "complete": False,
                "simulated": True,
            }
            if tick % 10 == 0:
                save_report(report)
            tick += 1
            stop.wait(max(0, 1 / a.speed - (time.monotonic() - begin)))
        report["complete"] = time.monotonic() - start >= a.seconds
        report["elapsed_seconds"] = time.monotonic() - start
        save_report(report)

    t = threading.Thread(target=run, daemon=not a.no_web)
    t.start()
    if a.no_web:
        t.join()
        s.close()
    else:
        print(f"DEMO http://127.0.0.1:{a.port} password: demo-vibration", flush=True)
        try:
            uvicorn.run(app, host="127.0.0.1", port=a.port, access_log=False)
        finally:
            stop.set()
            t.join(5)


if __name__ == "__main__":
    main()
