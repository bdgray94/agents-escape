#!/usr/bin/env bash
set -euo pipefail

export AE_SUPERVISED=1
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
cd "$SCRIPT_DIR"

OLD_HEAD=""
NEW_HEAD=""
if [ "${AE_SKIP_UPDATE:-0}" != "1" ] && [ -d ".git" ] && command -v git >/dev/null 2>&1; then
  echo "[Update] Checking GitHub for latest updates..."
  OLD_HEAD="$(git rev-parse HEAD 2>/dev/null || true)"
  if git pull --ff-only; then
    NEW_HEAD="$(git rev-parse HEAD 2>/dev/null || true)"
  else
    echo "[Update] Warning: git pull failed (offline or local edits). Starting with current files."
  fi
  echo ""
fi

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
elif [ -n "$OLD_HEAD" ] && [ -n "$NEW_HEAD" ] && [ "$OLD_HEAD" != "$NEW_HEAD" ]; then
  if git -C "$SCRIPT_DIR" diff --name-only "$OLD_HEAD" "$NEW_HEAD" | grep -q "server/requirements.txt"; then
    echo "[Update] requirements.txt changed — updating server dependencies..."
    .venv/bin/python -m pip install -r requirements.txt -q
  fi
fi

HOST_DISPLAY="${AE_HOST:-127.0.0.1}"
echo ""
echo "============================================================"
echo "  Agent's Escape — Authoritative World Server"
echo "  Game WebSocket : ws://${HOST_DISPLAY}:8765/game/ws"
echo "  Web Play (UI)  : http://${HOST_DISPLAY}:8765/play"
echo "  Observer Mode  : http://${HOST_DISPLAY}:8766/observer"
echo "  Press Ctrl+C to save a clean SQLite checkpoint and stop."
echo "============================================================"
echo ""

# Prevent idle sleep on macOS while the world simulation is running
SERVER_EXIT=0
if command -v caffeinate >/dev/null 2>&1; then
  caffeinate -s .venv/bin/python run_server.py || SERVER_EXIT=$?
else
  .venv/bin/python run_server.py || SERVER_EXIT=$?
fi

if [ "$SERVER_EXIT" -eq 42 ]; then
  echo ""
  echo "============================================================"
  echo "  [Reboot] Update & Reboot requested from Observer UI."
  echo "  Pulling latest changes from GitHub and restarting..."
  echo "============================================================"
  echo ""
  sleep 1
  exec "$SCRIPT_DIR/Start_Server.command" "$@"
fi

exit "$SERVER_EXIT"
