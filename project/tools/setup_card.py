#!/usr/bin/env python3
"""Print the individual setup credentials over the physically attached USB port."""
import argparse
import json
import time

import serial
from esp_usb import select_port

p = argparse.ArgumentParser(description="Получить пароль сети настройки ESP через USB/OTG.")
p.add_argument("--port", help="USB-порт ESP (обычно определяется автоматически)")
a = p.parse_args()
a.port = select_port(p, a.port)
try:
    with serial.Serial(a.port, 115200, timeout=0.3, exclusive=True) as port:
        print("Чтение карточки через", a.port, flush=True)
        port.write(b'{"command":"setup_info"}\n')
        end = time.monotonic() + 5
        while time.monotonic() < end:
            try:
                row = json.loads(port.readline())
            except ValueError:
                continue
            if isinstance(row, dict) and "ssid" in row and "password" in row:
                print("Датчик:", row.get("device_id", "не указан"))
                print("Сеть настройки:", row["ssid"])
                print("Пароль:", row["password"])
                print("Страница настройки: http://192.168.4.1")
                break
        else:
            raise SystemExit(
                "ESP не ответил на запрос карточки за 5 секунд. Проверьте разъём USB/OTG"
                " и запущенную прошивку. Если плата осталась в загрузчике,"
                " коротко нажмите RESET/EN без BOOT и повторите команду."
            )
except serial.SerialException as exc:
    raise SystemExit(
        f"Не удалось открыть или прочитать порт {a.port}: {exc}. "
        "Закройте монитор порта и проверьте подключение USB."
    ) from None
