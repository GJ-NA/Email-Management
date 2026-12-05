#!/bin/sh
set -e

DATA_DIR="/app/data"
if [ -n "${DATABASE_PATH:-}" ]; then
    DATA_DIR="$(dirname "$DATABASE_PATH")"
fi

if [ "$(id -u)" = "0" ]; then
    mkdir -p "$DATA_DIR"
    chown -R appuser:appuser "$DATA_DIR"
    exec gosu appuser "$@"
fi

exec "$@"
