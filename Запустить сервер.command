#!/bin/zsh
set -e
cd "${0:A:h}"
umask 077
server_url=http://127.0.0.1:8766
if curl -fsS --max-time 1 "$server_url/api/health" 2>/dev/null | /usr/bin/grep -q '"service":"vibration-lab"'; then
  open "$server_url"
  exit 0
fi
if [[ ! -x .local/venv/bin/python ]]; then
  mkdir -p .local
  "${VKR_PYTHON:-/usr/bin/python3}" -m venv .local/venv
fi
python="$PWD/.local/venv/bin/python"
if ! "$python" -B -c 'import fastapi, numpy, uvicorn, bleak, websockets, httpx, serial' 2>/dev/null; then
  "$python" -m pip install -r project/requirements-hub.txt pyserial==3.5
fi
cd project
(
  for attempt in {1..60}; do
    if curl -fsS --max-time 1 "$server_url/api/health" >/dev/null 2>&1; then
      open "$server_url"
      break
    fi
    sleep 0.5
  done
) &
exec "$python" -B -m vibration.server --bind 127.0.0.1 --port 8766
