#!/usr/bin/env bash
# Pull the latest version and restart the bot (and the web app, if installed).
set -euo pipefail
DIR="$(cd "$(dirname "$0")/.." && pwd)"
cd "$DIR"
./deploy/backup.sh
git pull --ff-only
.venv/bin/pip install -r requirements.txt -q
if systemctl --user is-enabled --quiet pnc-organizer-bot 2>/dev/null; then
  systemctl --user restart pnc-organizer-bot
  systemctl --user --no-pager --lines=5 status pnc-organizer-bot || true
else
  sudo systemctl restart pnc-organizer-bot
  systemctl --no-pager --lines=5 status pnc-organizer-bot || true
fi
if systemctl --user is-enabled --quiet pnc-organizer-web 2>/dev/null; then
  systemctl --user restart pnc-organizer-web
  echo "==> Web app restarted"
fi
