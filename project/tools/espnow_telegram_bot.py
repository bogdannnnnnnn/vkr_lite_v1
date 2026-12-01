#!/usr/bin/env python3
"""Private Telegram monitor for the autonomous ESP-NOW field receiver.

Only pyserial is external. Token, pairing and owner state live in private files;
no token-bearing URL or exception is ever logged. Bot API reference:
https://core.telegram.org/bots/api
"""
from __future__ import annotations

import argparse
from collections import deque
from datetime import datetime, timezone
import hashlib
import hmac
import json
import logging
from logging.handlers import RotatingFileHandler
import math
import os
from pathlib import Path
import re
import signal
import stat
import threading
import time
import urllib.error
import urllib.request

KEYBOARD = {"keyboard": [["📡 Статус", "🔔 Уведомления"], ["🔕 Тихо", "📍 Метка"]],
            "resize_keyboard": True, "is_persistent": True}
TOKEN_PATTERN = re.compile(r"\b\d{6,}:[A-Za-z0-9_-]{25,}\b")


def utc_now():
    return datetime.now(timezone.utc).isoformat()


def scrub(text, token=""):
    text = str(text)
    if token:
        text = text.replace(token, "[secret]")
    return TOKEN_PATTERN.sub("[secret]", text)


def private_write(path, value):
    path = Path(path)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(path.parent, 0o700)
    temporary = path.with_name(path.name + ".tmp")
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    os.fchmod(fd, 0o600)
    with os.fdopen(fd, "w") as handle:
        json.dump(value, handle, ensure_ascii=False)
        handle.write("\n")
    os.replace(temporary, path)
    os.chmod(path, 0o600)


def read_secret(path):
    path = Path(path)
    mode = path.stat().st_mode
    if path.is_symlink() or not stat.S_ISREG(mode) or mode & 0o077:
        raise ValueError("Secret file must be private and regular")
    return path.read_text().strip()


class BotAPIError(Exception):
    """Deliberately contains only a numeric status; never an HTTP request URL."""


class Telegram:
    def __init__(self, token):
        if not re.fullmatch(r"\d{5,}:[A-Za-z0-9_-]{20,}", token):
            raise ValueError("Invalid token format")
        self._token = token

    def call(self, method, payload=None, timeout=15):
        if method not in {"getMe", "getUpdates", "sendMessage", "setMyCommands", "getWebhookInfo"}:
            raise ValueError("Unsupported method")
        request = urllib.request.Request(
            "https://api.telegram.org/bot" + self._token + "/" + method,
            data=json.dumps(payload or {}).encode(),
            headers={"Content-Type": "application/json"}, method="POST")
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                value = json.loads(response.read(1024 * 1024))
        except urllib.error.HTTPError as error:
            raise BotAPIError("HTTP " + str(error.code)) from None
        except Exception:
            raise BotAPIError("Transport unavailable") from None
        if not isinstance(value, dict) or not value.get("ok"):
            code = value.get("error_code", 0) if isinstance(value, dict) else 0
            raise BotAPIError("API " + str(code)) from None
        return value.get("result")

    def send(self, chat_id, text):
        return self.call("sendMessage", {"chat_id": chat_id, "text": scrub(text, self._token),
                                         "reply_markup": KEYBOARD})


class LinkStats:
    """Rates use independent receiver counters; radio silence is separate from USB."""
    def __init__(self):
        self.lock = threading.Lock()
        self.history = deque(maxlen=120)
        self.latest = None
        self.last_usb = None
        self.sessions = 0
        self.receiver_restarts = 0
        self.bad_serial_lines = 0
        self.port_connected = False

    def ingest(self, row, now=None):
        now = time.monotonic() if now is None else now
        if row.get("type") == "response" and isinstance(row.get("status"), dict):
            row = row["status"]
        if row.get("type") != "field_stats":
            return False
        required = ("rx_unique", "rx_samples", "uptime_ms")
        if any(isinstance(row.get(key), bool) or not isinstance(row.get(key), (int, float))
               or not math.isfinite(row[key]) or row[key] < 0 for key in required):
            return False
        age = row.get("last_rx_age_ms")
        if age is not None and (isinstance(age, bool) or not isinstance(age, (int, float)) or not math.isfinite(age) or age < 0):
            return False
        numeric = {"session_elapsed_ms", "rx_gaps", "rx_sample_gaps", "rx_bad_crc", "rx_bad_format",
                   "rx_queue_drops", "rx_duplicates", "sensor_invalid", "fifo_overruns", "channel"}
        if any(key in row and (isinstance(row[key], bool) or not isinstance(row[key], (int, float))
               or not math.isfinite(row[key]) or row[key] < 0) for key in numeric):
            return False
        sender = row.get("sender")
        if sender is not None and (not isinstance(sender, dict) or any(
                isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value < 0
                for value in sender.values())):
            return False
        # Keep only fields emitted by firmware; neither raw frames nor arbitrary serial text.
        allowed = {"session", "running", "role", "rate", "channel", "encrypted", "uptime_ms",
                   "session_elapsed_ms", "last_rx_age_ms", "rx_unique", "rx_samples", "rx_gaps",
                   "rx_sample_gaps", "rx_bad_crc", "rx_bad_format", "rx_queue_drops", "rx_duplicates",
                   "sensor_invalid", "fifo_overruns", "rssi_available", "sender"}
        clean = {key: row[key] for key in allowed if key in row}
        with self.lock:
            previous = self.latest
            restarted = previous is not None and clean["uptime_ms"] < previous["uptime_ms"]
            rollback = previous is not None and (clean["rx_unique"] < previous["rx_unique"] or clean["rx_samples"] < previous["rx_samples"])
            changed = previous is None or clean.get("session") != previous.get("session") or restarted or rollback
            if restarted:
                self.receiver_restarts += 1
            if changed:
                self.sessions += 1
                self.history.clear()
            self.latest = clean
            self.last_usb = now
            self.port_connected = True
            self.history.append((now, clean["rx_unique"], clean["rx_samples"]))
        return True

    def snapshot(self, now=None):
        now = time.monotonic() if now is None else now
        with self.lock:
            row = dict(self.latest or {})
            history = list(self.history)
            usb_age = None if self.last_usb is None else max(0, now - self.last_usb)
            connected = self.port_connected
            sessions, restarts = self.sessions, self.receiver_restarts
        usb_ok = connected and usb_age is not None and usb_age < 4
        reported_age = row.get("last_rx_age_ms")
        data_age = None if reported_age is None or usb_age is None else reported_age / 1000 + usb_age
        live = usb_ok and data_age is not None and data_age < 5 and row.get("rx_unique", 0) > 0
        pps = xyz = None
        if usb_ok and len(history) >= 2:
            newest = history[-1]
            eligible = [item for item in history if item[0] >= newest[0] - 10]
            oldest = eligible[0]
            span = newest[0] - oldest[0]
            if span >= .5:
                pps = max(0, newest[1] - oldest[1]) / span
                xyz = max(0, newest[2] - oldest[2]) / span
        if not live and data_age is not None and data_age >= 10:
            pps = xyz = 0.0
        return {"utc": utc_now(), "usb_ok": usb_ok, "usb_age_s": usb_age,
                "live": live, "data_age_s": data_age, "packets_per_s": pps,
                "xyz_per_s": xyz, "sessions_seen": sessions,
                "receiver_restarts": restarts, "receiver": row}


def format_status(snapshot):
    row = snapshot["receiver"]
    if not snapshot["usb_ok"]:
        title = "⚠️ Нет свежих данных USB-приёмника"
    elif snapshot["live"]:
        title = "🟢 Радиосвязь есть"
    else:
        title = "🔴 Нет свежих пакетов от датчика"
    lines = [title]
    age = snapshot["data_age_s"]
    lines.append("Последний радиопакет: " + ("ещё не получен" if age is None else f"{age:.1f} с назад"))
    pps, xyz = snapshot["packets_per_s"], snapshot["xyz_per_s"]
    lines.append("За последние ~10 с: " + ("накапливаю статистику" if pps is None else f"{pps:.1f} пак/с · {xyz:.0f} XYZ-отсчётов/с"))
    if row:
        lines.append(f"Режим: {row.get('rate', '?')} · канал {row.get('channel', '?')} · " +
                     ("шифрование" if row.get("encrypted") else "без шифрования"))
        lines.append(f"Сессия: {row.get('session', '?')} · принято {int(row.get('rx_unique', 0))} пакетов / {int(row.get('rx_samples', 0))} XYZ")
        lines.append(f"Пропуски номеров: {int(row.get('rx_gaps', 0))} пакетов · {int(row.get('rx_sample_gaps', 0))} XYZ")
        lines.append(f"CRC: {int(row.get('rx_bad_crc', 0))} · ошибки формата: {int(row.get('rx_bad_format', 0))} · сбросы очереди RX: {int(row.get('rx_queue_drops', 0))}")
        sender = row.get("sender")
        if isinstance(sender, dict):
            lines.append(f"Датчик: локально потеряно {int(sender.get('sensor_local_drops', 0))} XYZ · FIFO {int(sender.get('fifo_overruns', 0))} · невалидных блоков {int(sender.get('sensor_invalid', 0))}")
            generated = int(sender.get("generated", 0))
            if generated:
                lines.append(f"Телеметрия TX: создано {generated} · принято SDK {int(sender.get('send_enqueued', 0))} · возраст {int(sender.get('age_ms', 0)) / 1000:.1f} с")
        else:
            lines.append("Телеметрия передатчика ещё не получена")
    lines.append("Счётчики относятся к текущей радиосессии. RSSI эта прошивка не измеряет.")
    return "\n".join(lines)


class State:
    def __init__(self, directory, owner=None, pair_code=None):
        self.directory = Path(directory)
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(self.directory, 0o700)
        self.path = self.directory / "state.json"
        self.value = json.loads(self.path.read_text()) if self.path.exists() else {}
        if owner is not None:
            existing = self.value.get("owner_chat_id")
            if existing is not None and existing != owner:
                raise ValueError("Owner mismatch")
            self.value["owner_chat_id"] = owner
        # Provisioners may supply a one-use plaintext pairing code in state.json.
        pair_code = self.value.pop("pair_code", None) or pair_code
        if pair_code and not self.value.get("owner_chat_id"):
            self.value["pair_code_hash"] = hashlib.sha256(pair_code.encode()).hexdigest()
        self.value.setdefault("update_offset", 0)
        self.value.setdefault("watch", False)
        self.save()

    def save(self):
        private_write(self.path, self.value)

    def authorize(self, message):
        chat, sender = message.get("chat", {}), message.get("from", {})
        chat_id = chat.get("id")
        if chat.get("type") != "private" or not isinstance(chat_id, int) or sender.get("id") != chat_id:
            return False
        owner = self.value.get("owner_chat_id")
        if owner is not None:
            return owner == chat_id
        text = message.get("text", "").strip().split(maxsplit=1)
        digest = self.value.get("pair_code_hash")
        if len(text) != 2 or text[0].split("@")[0] != "/start" or not digest:
            return False
        actual = hashlib.sha256(text[1].encode()).hexdigest()
        if not hmac.compare_digest(actual, digest):
            return False
        self.value["owner_chat_id"] = chat_id
        self.value.pop("pair_code_hash", None)
        self.save()
        return True


HELP = ("Проверка ESP-NOW с телефона.\n"
        "/status — свежесть, скорость, пропуски\n/watch — сообщения каждые 10 с и изменения связи\n"
        "/mute — выключить автоматические сообщения\n/mark 100 м — сохранить отметку с текущей статистикой\n"
        "Датчик включается от power bank; приёмник и сервер остаются дома с интернетом. "
        "Приём на 100 м определяется фактическим испытанием.")


def serial_loop(port, stats, stop, logger):
    import serial
    while not stop.is_set():
        connection = None
        try:
            connection = serial.Serial(port=None, baudrate=921600, timeout=.5, write_timeout=2, exclusive=True)
            connection.dtr = True
            connection.rts = False
            connection.port = port
            connection.open()
            with stats.lock:
                stats.port_connected = True
            logger.info("serial_connected")
            while not stop.is_set():
                line = connection.readline(16385)
                if not line:
                    continue
                try:
                    if len(line) > 16384 or not line.endswith(b"\n"):
                        raise ValueError("Bad frame")
                    row = json.loads(line)
                    if isinstance(row, dict):
                        stats.ingest(row)
                except (ValueError, TypeError, UnicodeError):
                    stats.bad_serial_lines += 1
        except Exception as error:
            logger.warning("serial_unavailable %s", type(error).__name__)
        finally:
            with stats.lock:
                stats.port_connected = False
            if connection:
                try:
                    connection.close()
                except Exception:
                    pass
        stop.wait(2)


class MonitorBot:
    def __init__(self, api, state, stats, logger):
        self.api, self.state, self.stats, self.logger = api, state, stats, logger
        self.pending_mark = False
        self.last_notice = 0
        self.last_health = None
        self.last_persist = 0

    def process_message(self, message):
        if not self.state.authorize(message):
            return False
        owner = self.state.value["owner_chat_id"]
        text = str(message.get("text", "")).strip()
        command = text.split(maxsplit=1)[0].split("@")[0] if text else ""
        if text == "📡 Статус" or command == "/status":
            self.api.send(owner, format_status(self.stats.snapshot()))
        elif text == "🔔 Уведомления" or command == "/watch":
            self.state.value["watch"] = True
            self.state.save()
            self.last_notice = time.monotonic()
            self.api.send(owner, "Уведомления включены: раз в 10 секунд, а также при потере и восстановлении связи.\n" + format_status(self.stats.snapshot()))
        elif text == "🔕 Тихо" or command == "/mute":
            self.state.value["watch"] = False
            self.state.save()
            self.api.send(owner, "Автоматические сообщения выключены. Статус доступен по кнопке.")
        elif text == "📍 Метка":
            self.pending_mark = True
            self.api.send(owner, "Напиши отметку, например: 100 м, улица, прямая видимость.")
        elif command == "/mark" or (self.pending_mark and text and not text.startswith("/")):
            label = text.partition(" ")[2] if command == "/mark" else text
            label = scrub(label.replace("\n", " ")[:160])
            if not label:
                self.api.send(owner, "Пример: /mark 100 м, улица")
            else:
                self.pending_mark = False
                snapshot = self.stats.snapshot()
                self.logger.info("mark %s", json.dumps({"label": label, "status": snapshot}, ensure_ascii=False))
                private_write(self.state.directory / "last-mark.json", {"label": label, "status": snapshot})
                self.api.send(owner, "📍 " + label + "\n" + format_status(snapshot))
        else:
            self.api.send(owner, HELP + "\n\n" + format_status(self.stats.snapshot()))
        return True

    def tick(self, now=None):
        now = time.monotonic() if now is None else now
        snapshot = self.stats.snapshot(now)
        self.persist_latest(now, snapshot)
        owner = self.state.value.get("owner_chat_id")
        if not owner or not self.state.value.get("watch"):
            self.last_health = snapshot["live"]
            return
        changed = self.last_health is not None and self.last_health != snapshot["live"]
        # At most one unsolicited message every 5 s, even under radio flapping.
        if (changed and now - self.last_notice >= 5) or now - self.last_notice >= 10:
            self.api.send(owner, format_status(snapshot))
            self.logger.info("link_notice live=%s", snapshot["live"])
            self.last_notice = now
            self.last_health = snapshot["live"]
        elif self.last_health is None:
            self.last_health = snapshot["live"]

    def persist_latest(self, now=None, snapshot=None):
        now = time.monotonic() if now is None else now
        if now - self.last_persist >= 5:
            private_write(self.state.directory / "latest.json", snapshot or self.stats.snapshot(now))
            self.last_persist = now

    def run(self, stop):
        while not stop.is_set():
            try:
                updates = self.api.call("getUpdates", {"offset": self.state.value["update_offset"],
                                       "timeout": 2, "allowed_updates": ["message"]}, timeout=8) or []
                for update in updates:
                    if isinstance(update.get("message"), dict):
                        self.process_message(update["message"])
                    self.state.value["update_offset"] = max(self.state.value["update_offset"], int(update["update_id"]) + 1)
                    self.state.save()
                self.tick()
            except BotAPIError as error:
                # This exception is created by our API wrapper and contains no URL.
                self.logger.warning("telegram_unavailable %s", str(error))
                stop.wait(3)
            except Exception as error:
                self.logger.warning("monitor_retry %s", type(error).__name__)
                stop.wait(2)
            finally:
                # A Telegram/network outage must not stop local link snapshots.
                try:
                    self.persist_latest()
                except Exception as error:
                    self.logger.warning("snapshot_unavailable %s", type(error).__name__)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--token-file", required=True)
    parser.add_argument("--state-dir", required=True)
    parser.add_argument("--port", required=True)
    parser.add_argument("--owner-chat-id", type=int)
    parser.add_argument("--pair-code-file")
    args = parser.parse_args()
    os.umask(0o077)
    token = read_secret(args.token_file)
    pair_code = read_secret(args.pair_code_file) if args.pair_code_file else None
    state = State(args.state_dir, args.owner_chat_id, pair_code)
    if args.pair_code_file:
        Path(args.pair_code_file).unlink(missing_ok=True)
    logger = logging.getLogger("espnow-telegram")
    logger.setLevel(logging.INFO)
    handler = RotatingFileHandler(state.directory / "events.log", maxBytes=2 * 1024 * 1024, backupCount=2)
    handler.setFormatter(logging.Formatter("%(asctime)s %(message)s"))
    logger.addHandler(handler)
    logger.info("monitor_started")
    api, stats, stop = Telegram(token), LinkStats(), threading.Event()
    signal.signal(signal.SIGTERM, lambda *_: stop.set())
    signal.signal(signal.SIGINT, lambda *_: stop.set())
    thread = threading.Thread(target=serial_loop, args=(args.port, stats, stop, logger), daemon=True)
    thread.start()
    MonitorBot(api, state, stats, logger).run(stop)
    thread.join(timeout=3)
    logger.info("monitor_stopped")


if __name__ == "__main__":
    try:
        main()
    except Exception as error:
        # Avoid default urllib tracebacks (their URLs include the bot token).
        print("Monitor startup failed: " + type(error).__name__)
        raise SystemExit(1)
