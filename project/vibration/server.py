import argparse, asyncio, csv, hmac, io, json, math, os, re, secrets, sqlite3, tempfile, time
from contextlib import asynccontextmanager, suppress
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from fastapi import (
    FastAPI,
    Request,
    Response,
    HTTPException,
    WebSocket,
    WebSocketDisconnect,
)
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from starlette.background import BackgroundTask
from .store import Store, dump, unpack, ident
from .protocol import Packet
from .auth import Sessions, password_hash, verify

ROOT = Path(__file__).resolve().parent.parent
LITE_LAYOUT = ROOT.name == "project" and (ROOT.parent / "runtime").is_dir()
DIST = ROOT.parent / "runtime/web-dist" if LITE_LAYOUT else ROOT / "frontend/dist"
DEFAULT_DATA = ROOT.parent / ".local/data" if LITE_LAYOUT else Path.home() / ".local/share/vibration-lab"
DEFAULT_CONFIG = ROOT.parent / ".local/config/private.json" if LITE_LAYOUT else Path.home() / ".config/vibration-lab/private.json"


def create_app(folder, config=None, ble=False):
    config = config or {}
    store = Store(
        folder, config.get("token", ""), config.get("legacy_device", "esp-6884419fc114")
    )
    if store.legacy_token and store.legacy_device:
        store.register(store.legacy_device, store.legacy_token)
    sessions = Sessions()
    queue = None
    executor = None
    tasks = []
    runtime = {"error": "", "ble": "disabled"}

    async def worker():
        while True:
            packet, channel, future = await queue.get()
            try:
                result = await asyncio.get_running_loop().run_in_executor(
                    executor, store.ingest, packet, channel
                )
            except Exception as exc:
                runtime["error"] = str(exc)
                runtime["last_rejection"] = str(exc)
                if not future.done():
                    future.set_exception(exc)
            else:
                runtime["error"] = ""
                if not future.done():
                    future.set_result(result)
            finally:
                queue.task_done()

    async def submit(packet, channel):
        future = asyncio.get_running_loop().create_future()
        try:
            queue.put_nowait((packet, channel, future))
        except asyncio.QueueFull:
            raise HTTPException(503, "Приёмник занят, повторите пакет")
        return await future

    async def maintain():
        while True:
            try:
                await asyncio.get_running_loop().run_in_executor(
                    executor, store.maintenance
                )
            except Exception as exc:
                runtime["error"] = str(exc)
            await asyncio.sleep(5)

    @asynccontextmanager
    async def lifespan(app):
        nonlocal queue, executor
        queue = asyncio.Queue(maxsize=128)
        executor = ThreadPoolExecutor(
            max_workers=2, thread_name_prefix="vibration-store"
        )
        tasks.extend([asyncio.create_task(worker()), asyncio.create_task(maintain())])
        if ble:
            from .transports.ble import receiver

            tasks.append(asyncio.create_task(receiver(store, submit, runtime)))
        yield
        for task in tasks:
            task.cancel()
        for task in tasks:
            with suppress(asyncio.CancelledError):
                await task
        await asyncio.to_thread(executor.shutdown, wait=True, cancel_futures=True)
        store.close()

    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None)
    app.state.store = store
    app.state.sessions = sessions

    def owner(request):
        if not sessions.valid(request.cookies.get("vibration_session", "")):
            raise HTTPException(401, "Требуется вход")

    def token_auth(request, device):
        d = store.device(device)
        token = request.headers.get("authorization", "").removeprefix("Bearer ")
        if not d or not d["enabled"] or not hmac.compare_digest(token, d["token"]):
            raise HTTPException(401, "Неверный ключ датчика")

    @app.middleware("http")
    async def guard(request, call_next):
        host = request.headers.get("host", "")
        origin = request.headers.get("origin")
        allowed = config.get(
            "hosts",
            [
                "localhost",
                "127.0.0.1",
                "testserver",
                "192.168.1.20",
                "10.42.0.1",
                "pi4",
                "pi4.local",
            ],
        )
        if host.split(":")[0] not in allowed:
            return Response("Unknown host", 403)
        if origin and origin not in ("http://" + host, "https://" + host):
            return Response("Cross-origin request rejected", 403)
        if int(request.headers.get("content-length", "0")) > 131072:
            return Response("Request too large", 413)
        response = await call_next(request)
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Cache-Control"] = "no-store"
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; connect-src 'self' ws:; frame-ancestors 'none'"
        )
        return response

    @app.exception_handler(ValueError)
    async def bad(request, exc):
        runtime["last_rejection"] = str(exc)
        return Response(dump({"detail": str(exc)}), 400, media_type="application/json")

    @app.exception_handler(RequestValidationError)
    async def invalid_request(request, exc):
        errors = [{"loc": e["loc"], "message": e["msg"]} for e in exc.errors()]
        runtime["last_rejection"] = dump(errors)
        return Response(dump({"detail": errors}), 422, media_type="application/json")

    @app.exception_handler(RuntimeError)
    async def unavailable(request, exc):
        return Response(dump({"detail": str(exc)}), 503, media_type="application/json")

    @app.exception_handler(sqlite3.Error)
    async def db_error(request, exc):
        return Response(
            dump({"detail": "Ошибка записи архива: " + str(exc)}),
            503,
            media_type="application/json",
        )

    @app.get("/api/health")
    def health(request: Request, details: bool = False):
        result = {
            "ok": not runtime["error"],
            "service": "vibration-lab",
            "protocol": 3,
            "error": runtime["error"],
        }
        if details:
            if request.client.host not in ("127.0.0.1", "::1"):
                owner(request)
            with store.lock:
                result["receivers"] = runtime.copy()
                result["devices"] = {
                    id: {
                        "raw_samples": len(r.raw),
                        "last_seq": r.last_seq,
                        "sample_age": (
                            time.monotonic() - r.sample_seen if r.sample_seen else None
                        ),
                        "fft_available": bool(r.features and "frequency" in r.features),
                        "gaps": r.gaps,
                        "channel": r.transport,
                        "quality": r.quality,
                    }
                    for id, r in store.runtime.items()
                }
        return result

    @app.get("/api/auth")
    def auth(request: Request):
        return {
            "authenticated": sessions.valid(
                request.cookies.get("vibration_session", "")
            ),
            "setup_required": not store.setting("owner_hash"),
        }

    @app.post("/api/auth/setup")
    async def setup(request: Request):
        body = await request.json()
        password = body.get("password", "")
        if len(password) < 10 or len(password) > 128:
            raise ValueError("Пароль: от 10 до 128 символов")
        if not config.get("setup_code") or not hmac.compare_digest(
            str(body.get("setup_code", "")), config["setup_code"]
        ):
            raise HTTPException(403, "Неверный код первоначальной настройки")
        with store.lock, store.db:
            if store.setting("owner_hash"):
                raise HTTPException(409, "Владелец уже настроен")
            store.set_setting("owner_hash", password_hash(password))
            store.audit("owner_created", {})
        response = Response(dump({"ok": True}), media_type="application/json")
        response.set_cookie(
            "vibration_session",
            sessions.create(),
            httponly=True,
            samesite="strict",
            max_age=86400,
        )
        return response

    @app.post("/api/auth/login")
    async def login(request: Request):
        if not sessions.throttle(request.client.host):
            raise HTTPException(429, "Повторите через пять минут")
        body = await request.json()
        hashed = store.setting("owner_hash")
        if not hashed or not verify(str(body.get("password", "")), hashed):
            raise HTTPException(401, "Неверный пароль")
        response = Response(dump({"ok": True}), media_type="application/json")
        response.set_cookie(
            "vibration_session",
            sessions.create(),
            httponly=True,
            samesite="strict",
            max_age=86400,
        )
        return response

    @app.post("/api/auth/logout")
    def logout(request: Request):
        sessions.tokens.pop(request.cookies.get("vibration_session", ""), None)
        r = Response("{}", media_type="application/json")
        r.delete_cookie("vibration_session")
        return r

    @app.post("/api/auth/password")
    async def change_password(request: Request):
        owner(request)
        b = await request.json()
        if (
            not verify(str(b.get("old", "")), store.setting("owner_hash"))
            or not 10 <= len(b.get("password", "")) <= 128
        ):
            raise ValueError("Проверьте старый пароль и длину нового")
        with store.lock, store.db:
            store.set_setting("owner_hash", password_hash(b["password"]))
            store.audit("password_changed", {})
        sessions.tokens.clear()
        return {"ok": True}

    @app.post("/api/v3/ingest")
    async def ingest(p: Packet, request: Request):
        token_auth(request, p.device_id)
        return await submit(p, "wifi")

    @app.get("/api/v3/device/{id}/config")
    def device_config(id: str, request: Request):
        token_auth(request, id)
        with store.lock:
            return store.config(id)

    @app.post("/api/v1/ingest")
    async def legacy(request: Request):
        from hub import Hub

        obj = Hub.validate(await request.json())
        device = obj["device_id"]
        token = request.headers.get("authorization", "").removeprefix("Bearer ")
        if (
            device != store.legacy_device
            or not store.legacy_token
            or not hmac.compare_digest(token, store.legacy_token)
        ):
            raise HTTPException(401, "Legacy key rejected")
        store.register(device, store.legacy_token)
        s = obj["samples"]
        status = obj["status"]
        up = status["uptime_ms"]
        if s and any(s[i][0] != s[i - 1][0] + 1 for i in range(1, len(s))):
            raise ValueError("Legacy packet contains gaps")
        p = Packet(
            device_id=device,
            boot_id=obj["boot_id"],
            message_id=obj["batch_id"],
            type="samples" if s else "status",
            odr=100,
            profile="100-4g-v1",
            uptime_ms=up,
            captured_ms=up,
            first_seq=s[0][0] if s else 0,
            samples=[r[2:] for r in s],
            status=status,
            quality=[] if status["ok"] else ["sensor_invalid"],
        )
        result = await submit(p, "wifi")
        result["batch_id"] = obj["batch_id"]
        return result

    @app.post("/api/enrollment")
    def enrollment(request: Request):
        owner(request)
        code = secrets.token_hex(8)
        with store.lock, store.db:
            store.db.execute(
                "INSERT INTO enroll VALUES(?,?,NULL,NULL)", (code, time.time() + 900)
            )
            store.audit("enrollment_created", {})
        return {"code": code, "expires_in": 900}

    @app.post("/api/v3/enroll")
    async def enroll(request: Request):
        b = await request.json()
        device = b.get("device_id", "")
        code = str(b.get("code", ""))
        if not re.fullmatch(r"esp-[0-9a-f]{12}", device):
            raise ValueError("Invalid device ID")
        with store.lock, store.db:
            row = store.db.execute(
                "SELECT * FROM enroll WHERE code=? AND expires>?", (code, time.time())
            ).fetchone()
            if not row or (row["device"] and row["device"] != device):
                raise HTTPException(403, "Код истёк или уже использован")
            if row["device"]:
                return {"token": row["token"]}
            if store.device(device):
                raise HTTPException(
                    409,
                    "Датчик уже зарегистрирован; удалите регистрацию перед повторным сопряжением",
                )
            d = store.register(device)
            store.db.execute(
                "UPDATE enroll SET device=?,token=? WHERE code=?",
                (device, d["token"], code),
            )
            store.audit("device_enrolled", {"device": device})
        return {"token": d["token"]}

    @app.post("/api/devices/{id}/reconnect")
    def reconnect_device(id: str, request: Request):
        owner(request)
        code = secrets.token_hex(8)
        key = secrets.token_hex(32)
        with store.lock, store.db:
            if not store.device(id):
                raise HTTPException(404, "Нет такого датчика")
            store.db.execute("UPDATE devices SET token=? WHERE id=?", (key, id))
            store.db.execute(
                "INSERT INTO enroll VALUES(?,?,?,?)", (code, time.time() + 900, id, key)
            )
            store.audit("device_reconnection_started", {"device": id})
        return {"code": code, "expires_in": 900}

    @app.get("/api/fleet")
    def fleet(request: Request):
        owner(request)
        return store.snapshot()

    @app.websocket("/api/live")
    async def live(ws: WebSocket):
        origin = ws.headers.get("origin")
        host = ws.headers.get("host")
        if not sessions.valid(
            ws.cookies.get("vibration_session", "")
        ) or origin not in ("http://" + host, "https://" + host):
            await ws.close(code=1008)
            return
        await ws.accept()
        try:
            while sessions.valid(ws.cookies.get("vibration_session", "")):
                await ws.send_json(await asyncio.to_thread(store.snapshot))
                await asyncio.sleep(1)
        except (WebSocketDisconnect, RuntimeError):
            pass

    @app.get("/api/devices/{id}/signal")
    def signal(id: str, request: Request):
        owner(request)
        with store.lock:
            r = store.runtime.get(id)
            lora = store.lora_summary(id)
            if not r:
                return {"raw": [], "features": None, "live": False, "lora": lora,
                        "odr": lora["summary"]["odr"] if lora else None,
                        "baseline": None}
            live = time.monotonic() - r.sample_seen < 3 and r.transport == "wifi"
            raw = list(r.raw)[-r.odr * 10 :] if live else []
            return {
                "raw": raw[:: max(1, len(raw) // 1600)],
                "odr": r.odr,
                "features": r.features if live else None,
                "live": live,
                "lora": lora,
                "baseline": (
                    unpack(b["data"])
                    if (b := store.baseline(id, store.device(id)["profile"]))
                    else None
                ),
            }

    @app.get("/api/devices/{id}/lora-history")
    def lora_history(id: str, request: Request, start: float = None, end: float = None):
        owner(request)
        result = store.lora_history(id, start, end)
        if result is None:
            raise HTTPException(404, "Датчик не зарегистрирован или отключён")
        return result

    @app.post("/api/assets")
    async def assets(request: Request):
        owner(request)
        b = await request.json()
        name = str(b.get("name", "")).strip()[:100]
        if not name:
            raise ValueError("Укажите название")
        id = b.get("id") or ident()
        with store.lock, store.db:
            store.db.execute(
                "INSERT OR REPLACE INTO assets VALUES(?,?,?,?,?,?)",
                (
                    id,
                    name,
                    str(b.get("type", "motor"))[:60],
                    str(b.get("location", ""))[:100],
                    str(b.get("description", ""))[:1000],
                    str(b.get("mode", "default"))[:64],
                ),
            )
            store.audit("asset_saved", {"id": id})
        return {"id": id}

    @app.post("/api/points")
    async def points(request: Request):
        owner(request)
        b = await request.json()
        id = b.get("id") or ident()
        with store.lock, store.db:
            if not store.db.execute(
                "SELECT id FROM assets WHERE id=?", (b["asset_id"],)
            ).fetchone():
                raise ValueError("Нет такого оборудования")
            if b.get("remounted"):
                store.db.execute(
                    "UPDATE points SET mount_revision=mount_revision+1 WHERE id=?",
                    (id,),
                )
            else:
                store.db.execute(
                    "INSERT INTO points(id,asset_id,name) VALUES(?,?,?)",
                    (id, b["asset_id"], str(b["name"])[:100]),
                )
            store.audit(
                "point_saved", {"id": id, "remounted": b.get("remounted", False)}
            )
        return {"id": id}

    @app.patch("/api/devices/{id}")
    async def edit_device(id: str, request: Request):
        owner(request)
        b = await request.json()
        with store.lock, store.db:
            if not store.device(id):
                raise HTTPException(404)
            if (
                b.get("point_id")
                and not store.db.execute(
                    "SELECT id FROM points WHERE id=?", (b["point_id"],)
                ).fetchone()
            ):
                raise ValueError("Неизвестная точка")
            for field in ("name", "point_id", "enabled"):
                if field in b:
                    store.db.execute(
                        f"UPDATE devices SET {field}=? WHERE id=?", (b[field], id)
                    )
            store.audit("device_updated", {"id": id})
        return {"ok": True}

    @app.post("/api/devices/{id}/capture")
    def capture(id: str, request: Request):
        owner(request)
        with store.lock, store.db:
            r = store.runtime.get(id)
            if not r or r.last_seq < 0 or time.monotonic() - r.sample_seen > 3:
                raise ValueError("Для ручной записи нужен живой Wi-Fi-поток")
            return {"id": store.start_clip(id, r.boot, r.last_seq, r.odr, "manual")}

    @app.get("/api/baselines")
    def baselines(request: Request):
        owner(request)
        with store.lock:
            bs = store.rows("SELECT * FROM baselines ORDER BY created DESC")
            for b in bs:
                b["data"] = unpack(b["data"])
            tr = store.rows(
                "SELECT t.*,COUNT(w.seq) AS windows FROM training t LEFT JOIN training_windows w ON t.id=w.training GROUP BY t.id ORDER BY started DESC LIMIT 30"
            )
            return {"baselines": bs, "training": tr}

    @app.post("/api/devices/{id}/train")
    def train(id: str, request: Request):
        owner(request)
        return {"id": store.train(id)}

    @app.post("/api/baselines/{id}/approve")
    async def approve(id: str, request: Request):
        owner(request)
        b = await request.json()
        warning = float(b.get("warning", 6))
        alarm = float(b.get("alarm", 10))
        if not 1 <= warning < alarm <= 100:
            raise ValueError("Пороги: 1 ≤ предупреждение < тревога ≤ 100")
        with store.lock, store.db:
            row = store.db.execute(
                "SELECT * FROM baselines WHERE id=?", (id,)
            ).fetchone()
            if not row:
                raise HTTPException(404)
            data = unpack(row["data"])
            data.update(warning=warning, alarm=alarm)
            store.db.execute(
                "UPDATE baselines SET data=?,state='approved' WHERE id=?",
                (dump(data), id),
            )
            store.audit("baseline_approved", {"id": id})
        return {"ok": True}

    @app.get("/api/events")
    def events(request: Request):
        owner(request)
        return store.events()

    @app.patch("/api/events/{id}")
    async def event(id: str, request: Request):
        owner(request)
        b = await request.json()
        state = b.get("state", "acknowledged")
        if state not in ("new", "acknowledged", "false_positive", "serviced"):
            raise ValueError("Неизвестный статус")
        with store.lock, store.db:
            store.db.execute(
                "UPDATE events SET state=?,comment=? WHERE id=?",
                (state, str(b.get("comment", ""))[:2000], id),
            )
            store.audit("event_updated", {"id": id, "state": state})
        return {"ok": True}

    @app.get("/api/history/{id}")
    def history(id: str, request: Request, start: float, end: float):
        owner(request)
        return store.history(id, start, end)

    @app.get("/api/clips")
    def clips(request: Request):
        owner(request)
        with store.lock:
            return store.rows("SELECT * FROM clips ORDER BY created DESC LIMIT 200")

    @app.get("/api/clips/{id}")
    def clip(id: str, request: Request):
        owner(request)
        with store.lock:
            return {
                "points": store.clip_rows(id)[::8],
                "clip": store.rows("SELECT * FROM clips WHERE id=?", (id,)),
            }

    def csv_response(rows, filename):
        def generate():
            for row in rows:
                f = io.StringIO()
                csv.writer(f).writerow(row)
                yield f.getvalue()

        return StreamingResponse(
            generate(),
            media_type="text/csv",
            headers={"Content-Disposition": f'attachment; filename="{filename}"'},
        )

    @app.get("/api/export/clip/{id}")
    def clip_csv(id: str, request: Request):
        owner(request)
        with store.lock:
            rows = store.clip_rows(id)
        return csv_response(
            [["seq", "raw_x", "raw_y", "raw_z", "x_g", "y_g", "z_g"]]
            + [[seq, *v, *[x * 0.0039 for x in v]] for seq, v in rows],
            "signal.csv",
        )

    @app.get("/api/export/events")
    def events_csv(request: Request):
        owner(request)
        with store.lock:
            rows = store.events(10000)
        return csv_response(
            [
                [
                    "device",
                    "time_utc_unix",
                    "level",
                    "score",
                    "reasons",
                    "state",
                    "comment",
                ]
            ]
            + [
                [
                    r["device"],
                    r["created"],
                    r["level"],
                    r["score"],
                    "; ".join(r["reasons"]),
                    r["state"],
                    r["comment"],
                ]
                for r in rows
            ],
            "events.csv",
        )

    @app.get("/api/export/features/{id}")
    def feature_csv(id: str, request: Request, start: float, end: float):
        owner(request)
        if not 0 < end - start <= 90 * 86400:
            raise ValueError("Неверный интервал")

        def rows():
            yield [
                "device",
                "captured_utc_unix",
                "received_utc_unix",
                "seq",
                "profile",
                "mode",
                "source",
                "quality",
                "rms_x",
                "rms_y",
                "rms_z",
            ]
            db = sqlite3.connect(store.path)
            try:
                for row in db.execute(
                    "SELECT captured,received,seq,profile,mode,source,quality,data FROM features WHERE device=? AND captured BETWEEN ? AND ? ORDER BY captured",
                    (id, start, end),
                ):
                    yield [id, *row[:7], *[a["rms"] for a in unpack(row[7])["axes"]]]
            finally:
                db.close()

        return csv_response(rows(), "features.csv")

    @app.get("/api/settings")
    def settings(request: Request):
        owner(request)
        with store.lock:
            return {
                "settings": {
                    r["key"]: unpack(r["value"])
                    for r in store.rows(
                        "SELECT * FROM settings WHERE key NOT IN ('owner_hash')"
                    )
                },
                "runtime": runtime,
                "audit": store.rows("SELECT * FROM audit ORDER BY at DESC LIMIT 50"),
                "links": store.rows("SELECT * FROM links ORDER BY at DESC LIMIT 100"),
            }

    @app.patch("/api/settings")
    async def set_settings(request: Request):
        owner(request)
        b = await request.json()
        limits = {
            "raw_days": (1, 7),
            "feature_days": (1, 7),
            "summary_days": (7, 90),
            "quota_bytes": (1024**3, 8 * 1024**3),
            "reserve_bytes": (2 * 1024**3, 8 * 1024**3),
        }
        with store.lock, store.db:
            for k, v in b.items():
                if (
                    k not in limits
                    or type(v) is not int
                    or not limits[k][0] <= v <= limits[k][1]
                ):
                    raise ValueError("Недопустимая настройка")
                store.set_setting(k, v)
            store.audit("settings_updated", b)
        return {"ok": True}

    @app.get("/api/backup")
    def backup(request: Request):
        owner(request)
        fd, path = tempfile.mkstemp(suffix=".sqlite3")
        os.close(fd)
        store.backup(path)
        return FileResponse(
            path,
            filename="vibration-backup.sqlite3",
            background=BackgroundTask(os.unlink, path),
        )

    if DIST.is_dir():
        app.mount("/", StaticFiles(directory=DIST, html=True), name="site")
    return app


def main():
    import uvicorn

    p = argparse.ArgumentParser()
    p.add_argument(
        "--data", type=Path, default=DEFAULT_DATA
    )
    p.add_argument(
        "--config",
        type=Path,
        default=DEFAULT_CONFIG,
    )
    p.add_argument("--port", type=int, default=8766 if LITE_LAYOUT else 8765)
    p.add_argument("--bind", default="127.0.0.1" if LITE_LAYOUT else "0.0.0.0")
    p.add_argument("--ble", action="store_true")
    a = p.parse_args()
    if LITE_LAYOUT and a.config == DEFAULT_CONFIG and not a.config.exists():
        a.config.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        # Publish a complete, private configuration even if two launchers start together.
        with tempfile.NamedTemporaryFile(mode="w", dir=a.config.parent) as tmp:
            json.dump({"setup_code": secrets.token_hex(8)}, tmp)
            tmp.flush()
            try:
                os.link(tmp.name, a.config)
            except FileExistsError:
                pass
    config = json.loads(a.config.read_text()) if a.config.exists() else {}
    app = create_app(a.data, config, a.ble)
    if LITE_LAYOUT and config.get("setup_code") and not app.state.store.setting("owner_hash"):
        print("Код первичной настройки:", config["setup_code"], flush=True)
    uvicorn.run(app, host=a.bind, port=a.port, access_log=False)


if __name__ == "__main__":
    main()
