#!/bin/zsh
set -eu
cd "${0:A:h}"
export PATH="$PATH:/opt/homebrew/bin:/usr/local/bin"
if ! command -v npm >/dev/null; then
  echo "Для сборки интерфейса установите Node.js с npm. Готовая версия сайта находится в runtime/web-dist/." >&2
  exit 1
fi
mkdir -p .local
stage=$(mktemp -d "$PWD/.local/frontend-build.XXXXXXXX")
trap 'rm -rf -- "$stage"' EXIT
/usr/bin/rsync -a --exclude node_modules --exclude dist --exclude .DS_Store project/frontend/ "$stage/"
(
  cd "$stage"
  npm ci --no-audit --no-fund --prefer-offline
  VKR_WEB_OUT_DIR="$stage/dist" npm run build
)
test -s "$stage/dist/index.html"
mkdir -p runtime/web-dist
/usr/bin/rsync -a --delay-updates --delete-after "$stage/dist/" runtime/web-dist/
echo 'Сайт собран в runtime/web-dist/.'
