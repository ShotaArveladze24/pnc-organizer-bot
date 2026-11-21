#!/usr/bin/env bash
# Pull the latest version and restart the bot.
set -euo pipefail
DIR="$(cd "$(dirname "$0")/.." && pwd)"
cd "$DIR"
./deploy/backup.sh
git pull --ff-only
.venv/bin/pip install -r requirements.txt -q
sudo systemctl restart pnc-organizer-bot
systemctl --no-pager --lines=5 status pnc-organizer-bot || true
