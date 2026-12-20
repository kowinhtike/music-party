#!/bin/zsh
# Music Party launcher — double-click friendly, extra args are passed through.
cd "$(dirname "$0")" || exit 1
exec .venv/bin/python -u -m music_party --source blackhole --delay-ms 700 --port 8080 "$@"
