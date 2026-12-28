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
install -m 644 "$SRC/monitor.py" "$SRC/advisor.py" "$SRC/slackbot.py" "$SRC/README.md" "$SRC/.env.example" "$DEST/"

# Python environment with the Anthropic SDK, for the AI fix advisor.
if [ ! -x "$DEST/venv/bin/python" ]; then
  python3 -m venv "$DEST/venv" 2>/dev/null || {
    echo "Installing python3-venv..."; apt-get install -y python3-venv >/dev/null && python3 -m venv "$DEST/venv"; }
fi
"$DEST/venv/bin/pip" install -q --upgrade anthropic slack_bolt

# Ask for each setting that .env doesn't have yet (input is hidden). On first install
# that is all of them; on an update, only newly added ones.
umask 077
touch "$DEST/.env"
asked=0
while IFS= read -r line; do
  case "$line" in
    *=)
      name="${line%=}"
      if ! grep -q "^$name=" "$DEST/.env"; then
        [ $asked -eq 0 ] && echo "Paste each value and press Enter (input is hidden; leave blank to skip)."
        asked=1
        read -r -s -p "  $name: " val < /dev/tty; echo
        echo "$name=$val" >> "$DEST/.env"
      fi ;;
  esac
done < "$SRC/.env.example"
chown -R monitor: "$DEST"
chmod 600 "$DEST/.env"

install -m 755 "$SRC/server-monitor" /usr/local/bin/server-monitor
install -m 644 "$SRC/server-monitor.service" /etc/systemd/system/server-monitor.service
systemctl daemon-reload
systemctl enable server-monitor >/dev/null
systemctl restart server-monitor
sleep 5
systemctl --no-pager --lines=15 status server-monitor || true
echo
echo "Installed. A fleet check-in should appear in Slack/Discord within a minute."
echo "Pause a machine:  sudo server-monitor pause TC192-00012 4h \"working on it\""
echo "Follow the log:   sudo server-monitor log"
echo "Change settings:  sudo nano $DEST/.env && sudo systemctl restart server-monitor"
