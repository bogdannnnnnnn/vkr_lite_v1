# Карта vkr_lite_v1

Разработка сосредоточена в `project/`. Материалы ВКР и эксплуатационные инструкции находятся в `docs/`. Для поиска по путям откройте [полную карту форка](workspace-inventory.html).

## Запуск с Mac

| Команда в корне | Назначение |
|---|---|
| [Запустить.command](../Запустить.command) | Открыть сайт на Raspberry Pi или локальный USB-стенд с акселерометром. |
| [Запустить сервер.command](../Запустить%20сервер.command) | Запустить локальный сервер вибромониторинга с готовым веб-интерфейсом. |
| [Собрать сайт.command](../Собрать%20сайт.command) | Собрать интерфейс из исходников; результат доступен в `runtime/web-dist/`. |
| [Прошить.command](../Прошить.command) | Собрать основную прошивку и загрузить её на подключённую ESP32-S3. |

## Где искать реализацию

| Задача | Путь и назначение |
|---|---|
| Основная прошивка ESP32-S3 | [platformio.ini](../project/platformio.ini) задаёт плату и окружение. [config.h](../project/include/config.h) задаёт выводы и профиль ADXL345. [main.cpp](../project/src/main.cpp) запускает сбор, обработку и обмен. |
| Вибрация и передача | [acquisition.cpp](../project/src/acquisition.cpp) принимает XYZ из FIFO в кольцевой буфер. [processing.cpp](../project/src/processing.cpp) считает RMS и спектр. [transport.cpp](../project/src/transport.cpp) отправляет исходные отсчёты и признаки по Wi-Fi, предоставляет признаки по BLE. |
| Сервер | [server.py](../project/vibration/server.py) создаёт FastAPI-приложение и обслуживает HTTP/WebSocket. [store.py](../project/vibration/store.py) ведёт состояние датчиков и SQLite. [dsp.py](../project/vibration/dsp.py) обрабатывает сигнал. |
| Интерфейс | [App.vue](../project/frontend/src/App.vue) и [Chart.vue](../project/frontend/src/Chart.vue) выводят показания. [loraHistory.ts](../project/frontend/src/loraHistory.ts) обрабатывает сессии и разрывы истории RMS. |
| USB-режим и совместимость | [app.py](../project/app.py) обслуживает локальный USB-стенд и каталог [web/](../project/web/). [hub.py](../project/hub.py) предоставляет валидатор, который использует совместимый вход сервера. |
| Raw LoRa | [lora_probe.cpp](../project/src/lora_probe.cpp) отправляет RMS-сводки или пачки по 33 отсчёта. [tools/e106/](../project/tools/e106/) и [lora_link.py](../project/vibration/transports/lora_link.py) принимают и сохраняют кадры на Pi. [lora_view.py](../project/vibration/lora_view.py) читает RMS-сводки для сайта. [Профиль и эксплуатация](lora-link.md). |
| Экспериментальная пара ESP-NOW | [experiments/espnow-link/](../project/experiments/espnow-link/) содержит самостоятельный образ. Приёмная ESP передаёт данные по USB, [espnow_receiver.py](../project/tools/espnow_receiver.py) сохраняет их в SQLite и выгружает JSONL. [Руководство](espnow-link.md) и [полевой режим с Telegram](espnow-telegram.md). |
| Развёртывание на Pi | [deploy_fleet.py](../project/tools/deploy_fleet.py) и [install_fleet.py](../project/tools/install_fleet.py) обслуживают парк датчиков. [deploy_pi.py](../project/tools/deploy_pi.py) и [install_pi.py](../project/tools/install_pi.py) поддерживают прежний способ установки. |
| Отчёт и чертежи | [Комплект НИР](nir/README.md) содержит отчёт, листы А3, презентационные материалы, формулы, исходники рисунков и таблиц. [Электрическая схема](circuit/sensor-connections-gost.pdf) и оригинальные фотографии находятся в [circuit/](circuit/). |

## Рабочие каталоги

- `runtime/web-dist/` содержит готовый сайт. `runtime/pi-wheels/` содержит комплект Python-пакетов для офлайн-установки на Pi.
- Скрипты создают `.local/` по мере работы. В `.local/venv/` располагается Python-окружение, в `.local/platformio/` — SDK и компиляторы, в `.local/pio/` — сборки. `.local/data/` служит для локальных рабочих данных, `.local/verification/` — для новых измерений.
- В отчётах сохранены даты и результаты прежних опытов. Ссылки на их исходные записи и образы отката рассчитаны на расположение полной рабочей папки `VKR/` рядом с форком. Запуск прошивок, сервера и просмотр готовых документов обходятся собственными файлами форка.
