#!/usr/bin/env bash
# Launcher for Agent Tasks kanban app.
set -euo pipefail

DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$DIR"

PORT="${PORT:-8765}"
HOST="${HOST:-127.0.0.1}"

if [ ! -d ".venv" ]; then
    echo "venv missing. Run: python3 -m venv .venv && .venv/bin/pip install fastapi uvicorn[standard] sqlalchemy pydantic jinja2"
    exit 1
fi

exec ".venv/bin/python" -m uvicorn main:app \
    --host "$HOST" \
    --port "$PORT" \
    --log-level info \
    "$@"
