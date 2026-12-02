#!/bin/bash
# Run from the operator's own terminal with the freshly prepared series path.
set -eu
if [ "$#" -ne 1 ]; then
    printf 'Usage: bash %s FRESH_SERIES_DIR\n' "$0" >&2
    exit 2
fi
case "${BASH_SOURCE[0]}" in
    */*) tools_dir="${BASH_SOURCE[0]%/*}" ;;
    *) tools_dir=. ;;
esac
exec /usr/bin/python3 -I -B "$tools_dir/operator_live.py" --approve-and-watch --series-dir="$1"
