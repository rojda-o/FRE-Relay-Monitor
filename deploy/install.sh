#!/usr/bin/env bash
# Installs the relay logger as a systemd service on the Raspberry Pi.
# Usage:  bash deploy/install.sh /dev/serial/by-id/<esp-port>
#
# The data and the Python environment live OUTSIDE this code folder, so the
# code folder can be replaced or re-copied at any time without losing anything:
#   data:   ~/FRE-Relay-Data/          (override with FRE_RELAY_DATA=...)
#   python: ~/.venvs/fre-relay-monitor/
# Safe to re-run (after an update, or with a new port).
set -euo pipefail

DIR="$(cd "$(dirname "$0")/.." && pwd)"
PORT="${1:-}"
USER="${USER:-$(id -un)}"
DATA_DIR="${FRE_RELAY_DATA:-$HOME/FRE-Relay-Data}"
VENV="$HOME/.venvs/fre-relay-monitor"

if [ -z "$PORT" ]; then
  echo "Usage: bash deploy/install.sh /dev/serial/by-id/<esp-port>"
  echo "Serial devices currently plugged in:"
  ls -1 /dev/serial/by-id/ 2>/dev/null || echo "  (none found -- is the ESP plugged in?)"
  exit 1
fi
if [ ! -e "$PORT" ]; then
  echo "Port $PORT does not exist. Check: ls /dev/serial/by-id/"
  exit 1
fi

echo "== Data folder ($DATA_DIR)"
mkdir -p "$DATA_DIR"
# move data from the old location inside the code folder, if any (never overwrite)
if [ -d "$DIR/data" ] && [ -n "$(ls -A "$DIR/data" 2>/dev/null)" ]; then
  mv -n "$DIR/data"/* "$DATA_DIR"/ && echo "moved old data from $DIR/data"
fi

echo "== Python environment ($VENV)"
[ -x "$VENV/bin/python" ] || python3 -m venv "$VENV"
"$VENV/bin/pip" install -q -r "$DIR/requirements.txt"

echo "== Serial port permission (dialout group)"
sudo usermod -aG dialout "$USER"

echo "== systemd service"
sed -e "s|@DIR@|$DIR|g" -e "s|@PORT@|$PORT|g" -e "s|@USER@|$USER|g" \
    -e "s|@VENV@|$VENV|g" -e "s|@DATA@|$DATA_DIR|g" \
    "$DIR/deploy/fre-relay-logger.service" | sudo tee /etc/systemd/system/fre-relay-logger.service >/dev/null
sudo systemctl daemon-reload
sudo systemctl enable fre-relay-logger
sudo systemctl restart fre-relay-logger
sleep 3

echo
systemctl --no-pager status fre-relay-logger | head -n 5
echo
echo "Done. Live view:  journalctl -u fre-relay-logger -f"
echo "Data files:       $DATA_DIR/"
