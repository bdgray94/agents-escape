#!/usr/bin/env bash
set -euo pipefail

export AE_HOST="0.0.0.0"
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"

echo "[LAN Mode] Binding on 0.0.0.0 so other devices on Wi-Fi or Tailscale can connect."
if command -v ipconfig >/dev/null 2>&1; then
  LAN_IP="$(ipconfig getifaddr en0 2>/dev/null || ipconfig getifaddr en1 2>/dev/null || true)"
  if [ -n "$LAN_IP" ]; then
    echo "  Mac Wi-Fi IP   : $LAN_IP"
    echo "  Observer (LAN) : http://${LAN_IP}:8766/observer"
    echo "  Game WS (LAN)  : ws://${LAN_IP}:8765/game/ws"
  fi
fi

exec "$SCRIPT_DIR/Start_Server.command"
