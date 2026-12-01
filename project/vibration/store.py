import csv, io, json, math, os, secrets, shutil, sqlite3, threading, time, zlib
from collections import deque
from pathlib import Path
from .dsp import analyze, make_baseline, classify, Detector
from .protocol import digest
from .lora_view import read_lora_history, read_lora_summaries


def dump(x):
    return json.dumps(x, separators=(",", ":"), ensure_ascii=False, allow_nan=False)


def unpack(s):
    return json.loads(s) if s else None


def ident():
    return secrets.token_hex(8)


class Runtime:
    def __init__(self, odr):
        self.raw = deque(maxlen=odr * 30)
        self.odr = odr
        self.last_seq = -1
        self.boot = ""
        self.at = 0
        self.seen = 0.0
        self.sample_seen = 0.0
        self.last_window = -1
        self.last_capture = -1
        self.last_overrun = 0
        self.gaps = 0
        self.status = {}
        self.features = None
        self.detector = Detector()
        self.level = "untrained"
        self.score = 0.0
        self.reasons = []
        self.quality = []
        self.transport = ""
        self.changed = 0.0
        self.boots = set()


class Store:
    def __init__(self, folder, legacy_token="", legacy_device=""):
        self.folder = Path(folder)
        self.folder.mkdir(parents=True, exist_ok=True)
        self.path = self.folder / "fleet.sqlite3"
        self.lock = threading.RLock()
        self.db = sqlite3.connect(self.path, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA busy_timeout=5000")
        self.db.executescript(
            """
        CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY,value TEXT);
        CREATE TABLE IF NOT EXISTS assets(id TEXT PRIMARY KEY,name TEXT,type TEXT,location TEXT,description TEXT,mode TEXT);
        CREATE TABLE IF NOT EXISTS points(id TEXT PRIMARY KEY,asset_id TEXT,name TEXT,mount_revision INTEGER DEFAULT 1);
        CREATE TABLE IF NOT EXISTS devices(id TEXT PRIMARY KEY,name TEXT,point_id TEXT,token TEXT,profile TEXT,created REAL,enabled INTEGER DEFAULT 1,demo INTEGER DEFAULT 0);
        CREATE TABLE IF NOT EXISTS messages(device TEXT,boot TEXT,id INTEGER,digest TEXT,received REAL,PRIMARY KEY(device,boot,id));
        CREATE INDEX IF NOT EXISTS messages_time ON messages(received);
        CREATE TABLE IF NOT EXISTS boots(device TEXT,boot TEXT,first_seen REAL,last_uptime INTEGER,anchor REAL,PRIMARY KEY(device,boot));
        CREATE TABLE IF NOT EXISTS features(device TEXT,boot TEXT,seq INTEGER,captured REAL,received REAL,profile TEXT,mode TEXT,data TEXT,quality TEXT,source TEXT,PRIMARY KEY(device,boot,seq,profile));
        CREATE INDEX IF NOT EXISTS feature_time ON features(captured,device);
        CREATE INDEX IF NOT EXISTS feature_device_time ON features(device,captured);
        CREATE TABLE IF NOT EXISTS minutes(device TEXT,minute INTEGER,data TEXT,PRIMARY KEY(device,minute));
        CREATE TABLE IF NOT EXISTS baselines(id TEXT PRIMARY KEY,device TEXT,point TEXT,mode TEXT,profile TEXT,mount_revision INTEGER,created REAL,state TEXT,data TEXT,windows INTEGER);
        CREATE TABLE IF NOT EXISTS training(id TEXT PRIMARY KEY,device TEXT,started REAL,mode TEXT,profile TEXT,point TEXT,mount_revision INTEGER,state TEXT);
        CREATE TABLE IF NOT EXISTS training_windows(training TEXT,seq INTEGER,boot TEXT,data TEXT,PRIMARY KEY(training,seq,boot));
        CREATE TABLE IF NOT EXISTS events(id TEXT PRIMARY KEY,device TEXT,boot TEXT,created REAL,last_seen REAL,level TEXT,score REAL,reasons TEXT,state TEXT,comment TEXT,clip TEXT);
        CREATE TABLE IF NOT EXISTS clips(id TEXT PRIMARY KEY,device TEXT,boot TEXT,start_seq INTEGER,end_seq INTEGER,odr INTEGER,created REAL,state TEXT,reason TEXT);
        CREATE TABLE IF NOT EXISTS chunks(clip TEXT,seq INTEGER,data BLOB,PRIMARY KEY(clip,seq));
        CREATE TABLE IF NOT EXISTS links(id INTEGER PRIMARY KEY,device TEXT,at REAL,channel TEXT);
        CREATE TABLE IF NOT EXISTS audit(id INTEGER PRIMARY KEY,at REAL,action TEXT,details TEXT);
        CREATE TABLE IF NOT EXISTS enroll(code TEXT PRIMARY KEY,expires REAL,device TEXT,token TEXT);
        """
        )
        self.db.commit()
        self.replays = {}
        self.runtime = {}
        self.legacy_token = legacy_token
        self.legacy_device = legacy_device
        self.last_cleanup = 0
        self.storage_blocked = False
        defaults = {
            "raw_days": 7,
            "feature_days": 7,
            "summary_days": 90,
            "quota_bytes": 8 * 1024**3,
            "reserve_bytes": 2 * 1024**3,
            "ble_enabled": True,
            "lorawan_enabled": False,
        }
        for k, v in defaults.items():
            self.db.execute("INSERT OR IGNORE INTO settings VALUES(?,?)", (k, dump(v)))
        self.db.commit()

    def rows(self, sql, args=()):
        with self.lock:
            return [dict(x) for x in self.db.execute(sql, args)]

    def setting(self, key, default=None):
        with self.lock:
            row = self.db.execute(
                "SELECT value FROM settings WHERE key=?", (key,)
            ).fetchone()
            return unpack(row[0]) if row else default

    def set_setting(self, key, value):
        self.db.execute(
            "INSERT OR REPLACE INTO settings VALUES(?,?)", (key, dump(value))
        )

    def audit(self, action, details):
        self.db.execute(
            "INSERT INTO audit(at,action,details) VALUES(?,?,?)",
            (time.time(), action, dump(details)),
        )

    def device(self, id):
        with self.lock:
            row = self.db.execute("SELECT * FROM devices WHERE id=?", (id,)).fetchone()
            return dict(row) if row else None

    def register(self, id, token=None, demo=False):
        with self.lock, self.db:
            if not self.device(id):
                if (
                    self.db.execute(
                        "SELECT COUNT(*) FROM devices WHERE enabled=1"
                    ).fetchone()[0]
                    >= 10
                ):
                    raise ValueError("Лимит пилота: 10 датчиков")
                self.db.execute(
                    "INSERT INTO devices(id,name,token,profile,created,demo) VALUES(?,?,?,?,?,?)",
                    (
                        id,
                        id,
                        token or secrets.token_hex(32),
                        "800-4g-v1",
                        time.time(),
                        int(demo),
                    ),
                )
            return self.device(id)

    def baseline(self, device, profile):
        d = self.device(device)
        if not d or not d["point_id"]:
            return None
        p = self.db.execute(
            "SELECT p.*,a.mode FROM points p JOIN assets a ON a.id=p.asset_id WHERE p.id=?",
            (d["point_id"],),
        ).fetchone()
        if not p:
            return None
        row = self.db.execute(
            "SELECT * FROM baselines WHERE device=? AND point=? AND mode=? AND profile=? AND mount_revision=? AND state='approved' ORDER BY created DESC LIMIT 1",
            (device, p["id"], p["mode"], profile, p["mount_revision"]),
        ).fetchone()
        return dict(row) if row else None

    def config(self, id):
        d = self.device(id)
        b = self.baseline(id, d["profile"]) if d else None
        mode = "default"
        if d and d["point_id"]:
            row = self.db.execute(
                "SELECT a.mode FROM assets a JOIN points p ON a.id=p.asset_id WHERE p.id=?",
                (d["point_id"],),
            ).fetchone()
            if row:
                mode = row[0]
        return {
            "odr": int(d["profile"].split("-")[0]) if d else 800,
            "mode": mode,
            "baseline": unpack(b["data"]) if b else None,
            "baseline_id": b["id"] if b else "",
            "server_time": time.time(),
        }

    def ingest(self, p, channel="wifi"):
        now = time.time()
        mon = time.monotonic()
        o = p.model_dump()
        device = p.device_id
        with self.lock, self.db:
            d = self.device(device)
            if not d or not d["enabled"]:
                raise ValueError("Датчик не зарегистрирован")
            if self.storage_blocked:
                raise RuntimeError(
                    "Архив заполнен: приём приостановлен до освобождения места"
                )
            old = self.db.execute(
                "SELECT digest FROM messages WHERE device=? AND boot=? AND id=?",
                (device, p.boot_id, p.message_id),
            ).fetchone()
            hashed = digest(o)
            if old:
                if old[0] != hashed:
                    raise ValueError("Один ID сообщения с разным содержимым")
                return {"ok": True, "duplicate": True, "message_id": p.message_id}
            boot = self.db.execute(
                "SELECT * FROM boots WHERE device=? AND boot=?", (device, p.boot_id)
            ).fetchone()
            if not boot:
                anchor = now - p.uptime_ms / 1000
                self.db.execute(
                    "INSERT INTO boots VALUES(?,?,?,?,?)",
                    (device, p.boot_id, now, p.uptime_ms, anchor),
                )
            else:
                anchor = boot["anchor"]
                # Pi may boot with an old wall clock, then receive a time correction.
                # Only a new live packet can re-anchor this boot; delayed/reordered
                # packets must retain the current mapping and never move it back.
                correction = now - p.uptime_ms / 1000 - anchor
                if (
                    not p.backlog
                    and p.uptime_ms > boot["last_uptime"]
                    and p.uptime_ms - p.captured_ms < 5000
                    and abs(correction) > 30
                ):
                    anchor += correction
                    self.db.execute(
                        "UPDATE boots SET anchor=? WHERE device=? AND boot=?",
                        (anchor, device, p.boot_id),
                    )
                    self.audit(
                        "clock_reanchored",
                        {
                            "device": device,
                            "boot": p.boot_id,
                            "shift_seconds": round(correction, 3),
                        },
                    )
                self.db.execute(
                    "UPDATE boots SET last_uptime=MAX(last_uptime,?) WHERE device=? AND boot=?",
                    (p.uptime_ms, device, p.boot_id),
                )
            captured = anchor + p.captured_ms / 1000
            newest = self.db.execute(
                "SELECT boot FROM boots WHERE device=? ORDER BY rowid DESC LIMIT 1",
                (device,),
            ).fetchone()[0]
            current = (
                newest == p.boot_id
                and not p.backlog
                and p.uptime_ms - p.captured_ms < 5000
            )
            rt = self.runtime.get(device)
            if not rt:
                self.runtime[device] = rt = Runtime(p.odr)
            if current and (rt.boot != p.boot_id or rt.odr != p.odr):
                self.runtime[device] = rt = Runtime(p.odr)
                rt.boot = p.boot_id
            # A feature window can arrive ahead of its raw blocks. Compare raw
            # ordering by sample sequence, not against the feature timestamp.
            if current and not p.samples and p.captured_ms < rt.last_capture:
                current = False
            if current and p.samples and rt.last_seq >= p.first_seq:
                current = False
            if current:
                rt.seen = mon
                rt.last_capture = max(rt.last_capture, p.captured_ms)
                rt.status = p.status
                rt.quality = p.quality[:]
                if p.quality:
                    rt.level = "invalid"
                if rt.transport != channel:
                    rt.transport = channel
                    rt.changed = now
                    self.db.execute(
                        "INSERT INTO links(device,at,channel) VALUES(?,?,?)",
                        (device, now, channel),
                    )
                self.db.execute(
                    "UPDATE devices SET profile=? WHERE id=?", (p.profile, device)
                )
            if p.samples:
                self.fill_clips(device, p.boot_id, p.first_seq, p.samples)
                if current:
                    if rt.last_seq >= 0 and p.first_seq != rt.last_seq + 1:
                        if p.first_seq <= rt.last_seq:
                            current = False
                        else:
                            rt.gaps += p.first_seq - rt.last_seq - 1
                            rt.raw.clear()
                    if current:
                        if p.status.get("overrun_events", 0) != rt.last_overrun:
                            rt.raw.clear()
                            rt.quality.append("fifo_overrun")
                        rt.last_overrun = p.status.get("overrun_events", 0)
                        rt.raw.extend(
                            [(p.first_seq + i, *row) for i, row in enumerate(p.samples)]
                        )
                        rt.last_seq = p.first_seq + len(p.samples) - 1
                        rt.sample_seen = mon
                        n = 2048 if p.odr == 800 else 256
                        if rt.last_seq - rt.last_window >= p.odr and len(rt.raw) >= n:
                            raw = list(rt.raw)[-n:]
                            quality = p.quality[:]
                            if any(abs(v) >= 1020 for r in raw for v in r[1:]):
                                quality.append("saturation")
                            feat = analyze([r[1:] for r in raw], p.odr)
                            self.feature(
                                device,
                                p.boot_id,
                                raw[-1][0],
                                captured,
                                p.profile,
                                p.mode,
                                feat,
                                quality,
                                channel,
                                True,
                            )
                            rt.last_window = rt.last_seq
                if not current:
                    key = (device, p.boot_id, p.profile)
                    if key not in self.replays:
                        if len(self.replays) >= 20:
                            self.replays.pop(next(iter(self.replays)))
                        self.replays[key] = Runtime(p.odr)
                    replay = self.replays[key]
                    if (
                        replay.last_seq + 1 != p.first_seq
                        or replay.last_overrun != p.status.get("overrun_events", 0)
                    ):
                        replay.raw.clear()
                    replay.last_overrun = p.status.get("overrun_events", 0)
                    replay.raw.extend(
                        [(p.first_seq + i, *r) for i, r in enumerate(p.samples)]
                    )
                    replay.last_seq = p.first_seq + len(p.samples) - 1
                    n = 2048 if p.odr == 800 else 256
                    if (
                        len(replay.raw) >= n
                        and replay.last_seq - replay.last_window >= p.odr
                    ):
                        raw = list(replay.raw)
                        window = raw[-n:]
                        quality = p.quality[:]
                        if any(abs(v) >= 1020 for r in window for v in r[1:]):
                            quality.append("saturation")
                        feat = analyze([r[1:] for r in window], p.odr)
                        self.feature(
                            device,
                            p.boot_id,
                            replay.last_seq,
                            captured,
                            p.profile,
                            p.mode,
                            feat,
                            quality,
                            channel,
                            False,
                        )
                        replay.last_window = replay.last_seq
                        b = self.baseline(device, p.profile)
                        if b and b["mode"] == p.mode and not quality:
                            m = unpack(b["data"])
                            score, reasons = classify(feat["vector"], m)
                            if replay.detector.update(score, m) in ("warning", "alarm"):
                                existing = self.db.execute(
                                    "SELECT id FROM events WHERE device=? AND boot=? AND created BETWEEN ? AND ?",
                                    (device, p.boot_id, captured - 60, captured + 60),
                                ).fetchone()
                                if not existing:
                                    clip = self.start_clip(
                                        device,
                                        p.boot_id,
                                        replay.last_seq,
                                        p.odr,
                                        "delayed_anomaly",
                                    )
                                    self.db.execute(
                                        "INSERT INTO events VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                                        (
                                            ident(),
                                            device,
                                            p.boot_id,
                                            captured,
                                            captured,
                                            replay.detector.level,
                                            score,
                                            dump(reasons),
                                            "new",
                                            "Получено после восстановления связи",
                                            clip,
                                        ),
                                    )
                                    self.fill_clips(
                                        device,
                                        p.boot_id,
                                        raw[0][0],
                                        [r[1:] for r in raw],
                                    )
            # Pi owns Wi-Fi analysis; edge metrics fill the gap when raw data is
            # unavailable. Counting both would advance hysteresis twice as fast.
            if p.features and not (
                channel == "wifi" and rt.features and mon - rt.sample_seen < 3
            ):
                seq = p.first_seq + (2048 if p.odr == 800 else 256) - 1
                self.feature(
                    device,
                    p.boot_id,
                    seq,
                    captured,
                    p.profile,
                    p.mode,
                    p.features,
                    p.quality,
                    channel,
                    current,
                )
            self.db.execute(
                "INSERT INTO messages VALUES(?,?,?,?,?)",
                (device, p.boot_id, p.message_id, hashed, now),
            )
            return {"ok": True, "duplicate": False, "message_id": p.message_id}

    def feature(
        self, device, boot, seq, captured, profile, mode, feat, quality, source, current
    ):
        if not feat:
            return
        clean = {k: v for k, v in feat.items() if k not in ("amplitude", "frequency")}
        existing = self.db.execute(
            "SELECT source FROM features WHERE device=? AND boot=? AND seq=? AND profile=?",
            (device, boot, seq, profile),
        ).fetchone()
        if existing:
            return
        self.db.execute(
            "INSERT INTO features VALUES(?,?,?,?,?,?,?,?,?,?)",
            (
                device,
                boot,
                seq,
                captured,
                time.time(),
                profile,
                mode,
                dump(clean),
                dump(quality),
                source,
            ),
        )
        if not current:
            return
        rt = self.runtime[device]
        rt.features = feat
        rt.quality = quality
        b = self.baseline(device, profile)
        if quality:
            rt.level = "invalid"
            rt.detector = Detector()
            return
        if not b or b["mode"] != mode:
            rt.level = "untrained"
            rt.detector = Detector()
        else:
            model = unpack(b["data"])
            rt.score, rt.reasons = classify(feat["vector"], model)
            rt.level = rt.detector.update(rt.score, model)
            if rt.level in ("warning", "alarm"):
                active = self.db.execute(
                    "SELECT * FROM events WHERE device=? AND boot=? AND last_seen>? AND state IN ('new','acknowledged') ORDER BY created DESC LIMIT 1",
                    (device, boot, time.time() - 60),
                ).fetchone()
                if active:
                    self.db.execute(
                        "UPDATE events SET last_seen=?,level=?,score=?,reasons=? WHERE id=?",
                        (
                            time.time(),
                            rt.level,
                            rt.score,
                            dump(rt.reasons),
                            active["id"],
                        ),
                    )
                else:
                    clip = self.start_clip(device, boot, seq, rt.odr, "anomaly")
                    self.db.execute(
                        "INSERT INTO events VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                        (
                            ident(),
                            device,
                            boot,
                            captured,
                            time.time(),
                            rt.level,
                            rt.score,
                            dump(rt.reasons),
                            "new",
                            "",
                            clip,
                        ),
                    )
        training = self.db.execute(
            "SELECT * FROM training WHERE device=? AND state='recording'", (device,)
        ).fetchone()
        if training and training["profile"] == profile and training["mode"] == mode:
            self.db.execute(
                "INSERT OR IGNORE INTO training_windows VALUES(?,?,?,?)",
                (training["id"], seq, boot, dump(feat["vector"])),
            )
            count = self.db.execute(
                "SELECT COUNT(*) FROM training_windows WHERE training=?",
                (training["id"],),
            ).fetchone()[0]
            if count >= 600 and time.time() - training["started"] >= 600:
                vectors = [
                    unpack(x[0])
                    for x in self.db.execute(
                        "SELECT data FROM training_windows WHERE training=?",
                        (training["id"],),
                    )
                ]
                model = make_baseline(vectors)
                bid = ident()
                self.db.execute(
                    "INSERT INTO baselines VALUES(?,?,?,?,?,?,?,?,?,?)",
                    (
                        bid,
                        device,
                        training["point"],
                        mode,
                        profile,
                        training["mount_revision"],
                        time.time(),
                        "draft",
                        dump(model),
                        count,
                    ),
                )
                self.db.execute(
                    "UPDATE training SET state='ready' WHERE id=?", (training["id"],)
                )
                self.audit("baseline_draft", {"id": bid})

    def start_clip(self, device, boot, seq, odr, reason):
        id = ident()
        start = max(0, seq - odr * 10)
        end = seq + odr * 20
        self.db.execute(
            "INSERT INTO clips VALUES(?,?,?,?,?,?,?,?,?)",
            (id, device, boot, start, end, odr, time.time(), "collecting", reason),
        )
        rt = self.runtime.get(device)
        if rt and rt.boot == boot and rt.raw:
            raw = [r for r in rt.raw if start <= r[0] <= end]
            if raw:
                self.db.execute(
                    "INSERT OR IGNORE INTO chunks VALUES(?,?,?)",
                    (id, raw[0][0], zlib.compress(dump([r[1:] for r in raw]).encode())),
                )
        return id

    def fill_clips(self, device, boot, first, raw):
        for clip in self.rows(
            "SELECT * FROM clips WHERE device=? AND boot=? AND state='collecting'",
            (device, boot),
        ):
            lo = max(first, clip["start_seq"])
            hi = min(first + len(raw), clip["end_seq"] + 1)
            if lo < hi:
                self.db.execute(
                    "INSERT OR IGNORE INTO chunks VALUES(?,?,?)",
                    (
                        clip["id"],
                        lo,
                        zlib.compress(dump(raw[lo - first : hi - first]).encode()),
                    ),
                )

    def clip_rows(self, id):
        values = {}
        for row in self.db.execute(
            "SELECT seq,data FROM chunks WHERE clip=? ORDER BY seq", (id,)
        ):
            for i, v in enumerate(unpack(zlib.decompress(row[1]))):
                values[row[0] + i] = v
        return sorted(values.items())

    def train(self, device):
        with self.lock, self.db:
            d = self.device(device)
            p = (
                self.db.execute(
                    "SELECT p.*,a.mode FROM points p JOIN assets a ON a.id=p.asset_id WHERE p.id=?",
                    (d["point_id"],),
                ).fetchone()
                if d
                else None
            )
            if not p:
                raise ValueError("Сначала назначьте точку измерения")
            rt = self.runtime.get(device)
            if not rt or time.monotonic() - rt.seen > 35:
                raise ValueError("Нет свежих данных")
            self.db.execute(
                "UPDATE training SET state='cancelled' WHERE device=? AND state='recording'",
                (device,),
            )
            id = ident()
            self.db.execute(
                "INSERT INTO training VALUES(?,?,?,?,?,?,?,?)",
                (
                    id,
                    device,
                    time.time(),
                    p["mode"],
                    d["profile"],
                    p["id"],
                    p["mount_revision"],
                    "recording",
                ),
            )
            self.audit("training_start", {"device": device})
            return id

    def lora_summary(self, device):
        with self.lock:
            registered = self.device(device)
            if not registered or not registered["enabled"]:
                return None
            return read_lora_summaries(
                self.folder / "lora-link.sqlite3", [device]
            ).get(device)

    def lora_history(self, device, start=None, end=None):
        with self.lock:
            registered = self.device(device)
            if not registered or not registered["enabled"]:
                return None
            end = time.time() if end is None else end
            start = end - 3600 if start is None else start
            return read_lora_history(
                self.folder / "lora-link.sqlite3", device, start, end
            )

    def snapshot(self):
        with self.lock:
            devices = []
            now = time.monotonic()
            wall_now = time.time()
            registered = self.rows(
                "SELECT id,name,point_id,profile,created,enabled,demo FROM devices"
            )
            lora_summaries = read_lora_summaries(
                self.folder / "lora-link.sqlite3",
                [d["id"] for d in registered if d["enabled"]],
                now=wall_now,
            )
            for d in registered:
                rt = self.runtime.get(d["id"])
                age = now - rt.seen if rt and rt.seen else None
                online = bool(
                    age is not None and age < (35 if rt.transport == "ble" else 5)
                )
                d.update(
                    {
                        "online": online,
                        "age": age,
                        "channel": rt.transport if rt else "",
                        "level": rt.level if online else "unknown",
                        "quality": rt.quality if online else ["offline"],
                        "score": rt.score if rt else 0,
                        "reasons": rt.reasons if rt else [],
                        "status": rt.status if rt else {},
                        "gaps": rt.gaps if rt else 0,
                        "features": (
                            {
                                k: v
                                for k, v in rt.features.items()
                                if k not in ("amplitude", "frequency")
                            }
                            if rt and rt.features
                            else None
                        ),
                        "lora": lora_summaries.get(d["id"]),
                    }
                )
                if not online and d["lora"]:
                    lora = d["lora"]
                    summary = lora["summary"]
                    quality = []
                    if not summary["sensor_ok"]:
                        quality.append("sensor_error")
                    if not summary["features_valid"]:
                        quality.append("invalid_summary")
                    d.update(
                        online=lora["online"], age=lora["age"], channel="lora",
                        level=("invalid" if quality else "summary")
                        if lora["online"] else "unknown",
                        quality=quality if lora["online"] else ["offline"],
                        score=0, reasons=[], gaps=None, features=None,
                        status={"ok": summary["sensor_ok"], "odr": summary["odr"],
                                "features_valid": summary["features_valid"],
                                "overrun_events": summary["overrun_events"]},
                    )
                devices.append(d)
            return {
                "server_time": wall_now,
                "devices": devices,
                "assets": self.rows("SELECT * FROM assets"),
                "points": self.rows("SELECT * FROM points"),
                "events": self.events(30),
                "disk_free_bytes": shutil.disk_usage(self.folder).free,
                "demo": any(d["demo"] for d in devices),
            }

    def events(self, limit=200):
        rows = self.rows(
            "SELECT e.*,c.state AS clip_state FROM events e LEFT JOIN clips c ON c.id=e.clip ORDER BY e.created DESC LIMIT ?",
            (limit,),
        )
        for r in rows:
            r["reasons"] = unpack(r["reasons"])
        return rows

    def history(self, device, start, end):
        if not math.isfinite(start + end) or not 0 < end - start <= 90 * 86400:
            raise ValueError("Период от 1 секунды до 90 дней")
        with self.lock:
            step = max(1, math.ceil((end - start) / 800))
            groups = {}

            def accumulate(target, t, raw):
                value = unpack(raw)
                key = int(t // step) * step
                agg = target.setdefault(
                    key, {"count": 0, "rms": [0.0, 0.0, 0.0], "peak": 0.0}
                )
                agg["count"] += 1
                for i, a in enumerate(value["axes"]):
                    agg["rms"][i] += a["rms"]
                    agg["peak"] = max(agg["peak"], a["peak"])

            for row in self.db.execute(
                "SELECT minute,data FROM minutes WHERE device=? AND minute BETWEEN ? AND ?",
                (device, int(start // 60), int(end // 60)),
            ):
                accumulate(groups, row[0] * 60, row[1])
            detailed = {}
            for row in self.db.execute(
                "SELECT captured,data FROM features WHERE device=? AND captured BETWEEN ? AND ? AND quality='[]' ORDER BY captured",
                (device, start, end),
            ):
                accumulate(detailed, row[0], row[1])
            groups.update(detailed)
            result = []
            for t, agg in sorted(groups.items()):
                result.append(
                    {
                        "time": t,
                        "rms": [v / agg["count"] for v in agg["rms"]],
                        "peak": agg["peak"],
                    }
                )
            return {"points": result, "step_seconds": step}

    def maintenance(self):
        with self.lock, self.db:
            now = time.time()
            for c in self.rows("SELECT * FROM clips WHERE state='collecting'"):
                rows = self.clip_rows(c["id"])
                count = len(rows)
                if count == c["end_seq"] - c["start_seq"] + 1:
                    self.db.execute(
                        "UPDATE clips SET state='complete' WHERE id=?", (c["id"],)
                    )
                elif now - c["created"] > 340:
                    self.db.execute(
                        "UPDATE clips SET state='incomplete' WHERE id=?", (c["id"],)
                    )
            if now - self.last_cleanup < 60:
                return
            self.last_cleanup = now
            # Roll up only finished minutes. Recompute a 7-minute tail to include delayed packets.
            for d in self.rows("SELECT id FROM devices"):
                for minute in range(int(now // 60) - 7, int(now // 60)):
                    rows = [
                        unpack(r[0])
                        for r in self.db.execute(
                            "SELECT data FROM features WHERE device=? AND captured>=? AND captured<? AND quality=?",
                            (d["id"], minute * 60, (minute + 1) * 60, "[]"),
                        )
                    ]
                    if rows:
                        summary = {
                            "axes": [
                                {
                                    "rms": sum(r["axes"][i]["rms"] for r in rows)
                                    / len(rows),
                                    "peak": max(r["axes"][i]["peak"] for r in rows),
                                }
                                for i in range(3)
                            ]
                        }
                        self.db.execute(
                            "INSERT OR REPLACE INTO minutes VALUES(?,?,?)",
                            (d["id"], minute, dump(summary)),
                        )
            for table, column, cutoff in [
                ("messages", "received", now - 86400),
                ("features", "captured", now - self.setting("feature_days") * 86400),
                (
                    "minutes",
                    "minute",
                    int((now - self.setting("summary_days") * 86400) // 60),
                ),
                ("events", "created", now - self.setting("summary_days") * 86400),
                ("links", "at", now - 90 * 86400),
                ("audit", "at", now - 90 * 86400),
            ]:
                self.db.execute(f"DELETE FROM {table} WHERE {column}<?", (cutoff,))
            for c in self.rows(
                "SELECT id FROM clips WHERE created<? AND state!='deleted'",
                (now - self.setting("raw_days") * 86400,),
            ):
                self.delete_clip(c["id"])
            size = (
                self.db.execute("PRAGMA page_count").fetchone()[0]
                - self.db.execute("PRAGMA freelist_count").fetchone()[0]
            ) * self.db.execute("PRAGMA page_size").fetchone()[0]
            free = shutil.disk_usage(self.folder).free
            if size > self.setting("quota_bytes") or free < self.setting(
                "reserve_bytes"
            ):
                for c in self.rows(
                    "SELECT id FROM clips WHERE state NOT IN ('deleted','collecting') ORDER BY created LIMIT 100"
                ):
                    self.delete_clip(c["id"])
                self.set_setting(
                    "storage_warning",
                    "Достигнут лимит архива; старые фрагменты удаляются. SQLite повторно использует освобождённые страницы.",
                )
            else:
                self.set_setting("storage_warning", "")
            used = (
                self.db.execute("PRAGMA page_count").fetchone()[0]
                - self.db.execute("PRAGMA freelist_count").fetchone()[0]
            ) * self.db.execute("PRAGMA page_size").fetchone()[0]
            self.storage_blocked = used > self.setting(
                "quota_bytes"
            ) or shutil.disk_usage(self.folder).free < self.setting("reserve_bytes")
            self.db.execute("DELETE FROM enroll WHERE expires<?", (now - 3600,))
            self.db.execute(
                "DELETE FROM training_windows WHERE training IN (SELECT id FROM training WHERE state!='recording')"
            )

    def delete_clip(self, id):
        self.db.execute("DELETE FROM chunks WHERE clip=?", (id,))
        self.db.execute("UPDATE clips SET state='deleted' WHERE id=?", (id,))

    def backup(self, target):
        with self.lock:
            dest = sqlite3.connect(target)
            self.db.backup(dest)
            dest.close()

    def close(self):
        with self.lock:
            self.db.close()
