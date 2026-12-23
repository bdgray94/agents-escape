#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
cd "$SCRIPT_DIR/server"

if ! command -v python3 >/dev/null 2>&1; then
  echo "[ERROR] python3 was not found. Install Python 3.12+ (e.g. via https://www.python.org or Homebrew)."
  read -r -p "Press Enter to close..."
  exit 1
fi

if [ ! -x ".venv/bin/python" ]; then
  echo "[Setup] Creating Python virtual environment..."
  python3 -m venv .venv
  echo "[Setup] Installing server dependencies..."
  .venv/bin/python -m pip install --upgrade pip -q
  .venv/bin/python -m pip install -r requirements.txt
fi

HOST_DISPLAY="${AE_HOST:-127.0.0.1}"
echo ""
echo "============================================================"
echo "  Agent's Escape — Authoritative World Server"
echo "  Game WebSocket : ws://${HOST_DISPLAY}:8765/game/ws"
echo "  Observer Mode  : http://${HOST_DISPLAY}:8766/observer"
echo "  Press Ctrl+C to save a clean SQLite checkpoint and stop."
echo "============================================================"
echo ""

# Prevent idle sleep on macOS while the world simulation is running
if command -v caffeinate >/dev/null 2>&1; then
  caffeinate -s .venv/bin/python run_server.py
else
  .venv/bin/python run_server.py
fi
