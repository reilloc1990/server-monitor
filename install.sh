#!/usr/bin/env bash
# Install or update the server monitor as a systemd service.
# Run from inside the cloned repo:   sudo ./install.sh
# Safe to re-run: it updates the code, keeps your .env, and restarts the service.
set -euo pipefail

DEST=/opt/server-monitor
SRC="$(cd "$(dirname "$0")" && pwd)"

[ "$(id -u)" -eq 0 ] || { echo "Run with sudo: sudo ./install.sh"; exit 1; }
command -v python3 >/dev/null || { echo "python3 is missing. Install it (apt install python3) and re-run."; exit 1; }
python3 -c 'import sys, zoneinfo; zoneinfo.ZoneInfo("America/New_York"); sys.exit(sys.version_info < (3, 9))' 2>/dev/null \
  || { echo "Needs Python 3.9+ with time zone data (apt install tzdata)."; exit 1; }
command -v systemctl >/dev/null || { echo "This script needs systemd."; exit 1; }

id monitor >/dev/null 2>&1 || useradd -r -s /usr/sbin/nologin monitor

mkdir -p "$DEST"
install -m 644 "$SRC/monitor.py" "$SRC/README.md" "$SRC/.env.example" "$DEST/"

# First install: ask for each secret (input is hidden) and write .env.
if [ ! -f "$DEST/.env" ]; then
  echo "First-time setup. Paste each value and press Enter (input is hidden; leave blank to skip)."
  umask 077
  : > "$DEST/.env"
  while IFS= read -r line; do
    case "$line" in
      ""|\#*) echo "$line" >> "$DEST/.env" ;;
      *=)
        name="${line%=}"
        read -r -s -p "  $name: " val < /dev/tty; echo
        echo "$name=$val" >> "$DEST/.env" ;;
      *) echo "$line" >> "$DEST/.env" ;;
    esac
  done < "$SRC/.env.example"
fi
chown -R monitor: "$DEST"
chmod 600 "$DEST/.env"

install -m 644 "$SRC/server-monitor.service" /etc/systemd/system/server-monitor.service
systemctl daemon-reload
systemctl enable server-monitor >/dev/null
systemctl restart server-monitor
sleep 5
systemctl --no-pager --lines=15 status server-monitor || true
echo
echo "Installed. A fleet check-in should appear in Slack/Discord within a minute."
echo "Follow the log:   journalctl -u server-monitor -f"
echo "Change settings:  sudo nano $DEST/.env && sudo systemctl restart server-monitor"
