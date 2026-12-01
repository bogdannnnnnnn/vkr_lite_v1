#!/bin/zsh
set -e
cd "${0:A:h}/project"
export PYTHONDONTWRITEBYTECODE=1
if curl -fsS --connect-timeout 1 --max-time 2 http://192.168.1.20:8765/api/health >/dev/null 2>&1; then
  open http://192.168.1.20:8765
  exit 0
fi
if [[ ! -x ../.local/venv/bin/python ]]; then
  "${VKR_PYTHON:-/usr/bin/python3}" -m venv ../.local/venv
fi
if ! ../.local/venv/bin/python -c 'import serial' 2>/dev/null; then
  ../.local/venv/bin/python -m pip install pyserial==3.5
fi
if curl -fsS --max-time 2 http://127.0.0.1:8765/api/state >/dev/null 2>&1; then
  open http://127.0.0.1:8765
else
  ../.local/venv/bin/python app.py
fi
