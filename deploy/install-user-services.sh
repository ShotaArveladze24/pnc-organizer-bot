#!/usr/bin/env bash
# Install (or update) the web app and the bot as services of the Pi user (no sudo needed to restart them).
# Run from the project folder:  bash deploy/install-user-services.sh
# The bot moves from the system service pnc-organizer-bot to a user service of the same name. Only one copy
# may poll Telegram, so the user bot is enabled only once the system service is off.
set -euo pipefail

APP_DIR="$(cd "$(dirname "$0")/.." && pwd)"
UNIT_DIR="$HOME/.config/systemd/user"
cd "$APP_DIR"

.venv/bin/pip install -r requirements.txt -q
mkdir -p "$UNIT_DIR"
sed -e "s|__DIR__|$APP_DIR|g" deploy/pnc-organizer-web.service > "$UNIT_DIR/pnc-organizer-web.service"
sed -e "s|__DIR__|$APP_DIR|g" deploy/pnc-organizer-bot.user.service > "$UNIT_DIR/pnc-organizer-bot.service"
systemctl --user daemon-reload
# Services of the user keep running after logout and start at boot only with "linger" on.
loginctl show-user "$USER" -p Linger 2>/dev/null | grep -q yes || echo "!! Run once: sudo loginctl enable-linger $USER"

if ! grep -q '^HUB_SECRET=.' .env 2>/dev/null; then
  echo "!! HUB_SECRET is not in .env yet: Pineapple Hub writes it when it registers the app (restart the hub)."
fi
systemctl --user enable pnc-organizer-web >/dev/null
systemctl --user restart pnc-organizer-web
echo "==> Web app: pnc-organizer-web user service on 127.0.0.1:${TASKBOT_WEB_PORT:-8002}"

if systemctl is-active --quiet pnc-organizer-bot 2>/dev/null || systemctl is-enabled --quiet pnc-organizer-bot 2>/dev/null; then
  echo "!! The bot still runs as the system service. To move it (then updates need no sudo):"
  echo "   sudo systemctl disable --now pnc-organizer-bot && bash deploy/install-user-services.sh"
  exit 0
fi
systemctl --user enable pnc-organizer-bot >/dev/null
systemctl --user restart pnc-organizer-bot
sleep 3
systemctl --user is-active --quiet pnc-organizer-bot && echo "==> Bot running as the pnc-organizer-bot user service" \
  || { echo "!! The bot did not start: journalctl --user -u pnc-organizer-bot -n 50"; exit 1; }
