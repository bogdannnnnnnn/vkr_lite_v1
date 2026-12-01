#!/bin/zsh
set -e
cd "${0:A:h}/project"
export PYTHONDONTWRITEBYTECODE=1
if [[ ! -x ../.local/venv/bin/python ]]; then
  "${VKR_PYTHON:-/usr/bin/python3}" -m venv ../.local/venv
fi
if [[ ! -x ../.local/venv/bin/pio ]]; then
  ../.local/venv/bin/python -m pip install -r requirements.txt
fi
echo 'Закройте подключение в приложении перед прошивкой.'
echo 'Если плата не отвечает: зажмите BOOT, нажмите RESET, отпустите BOOT.'
../.local/venv/bin/pio run --target upload
echo 'Прошивка загружена. При необходимости нажмите RESET и запустите Запустить.command.'
read '?Нажмите Enter, чтобы закрыть окно.'
