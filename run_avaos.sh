#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "$0")" && pwd)"
VENV="$ROOT_DIR/../.venv"

if [[ -x "$VENV/bin/python" ]]; then
  exec "$VENV/bin/python" "$ROOT_DIR/main.py"
fi

exec python3 "$ROOT_DIR/main.py"
