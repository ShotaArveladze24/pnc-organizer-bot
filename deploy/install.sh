#!/usr/bin/env bash
# Install PNC Organizer Bot as a systemd service (Raspberry Pi OS / Debian).
# Run from the repository folder:  ./deploy/install.sh
set -euo pipefail

DIR="$(cd "$(dirname "$0")/.." && pwd)"
SERVICE=pnc-organizer-bot
cd "$DIR"

echo "==> Installing system packages"
sudo apt-get update -qq
sudo apt-get install -y python3 python3-venv sqlite3

echo "==> Creating virtualenv"
python3 -m venv .venv
.venv/bin/pip install --upgrade pip -q
.venv/bin/pip install -r requirements.txt -q

mkdir -p data backups

if [ ! -f .env ]; then
  echo "==> Creating .env"
  cp .env.sample .env
  read -rsp "Telegram bot token (from @BotFather, input hidden): " TOKEN; echo
  read -rp  "Allowed Telegram user ids, comma separated (leave empty, then use /whoami): " USERS
  sed -i "s#^TASKBOT_TOKEN=.*#TASKBOT_TOKEN=${TOKEN}#" .env
  sed -i "s#^TASKBOT_ALLOWED_USERS=.*#TASKBOT_ALLOWED_USERS=${USERS}#" .env
fi
chmod 600 .env

echo "==> Installing systemd service"
sed -e "s#__USER__#$(id -un)#g" -e "s#__DIR__#${DIR}#g" deploy/${SERVICE}.service \
  | sudo tee /etc/systemd/system/${SERVICE}.service >/dev/null
sudo systemctl daemon-reload
sudo systemctl enable --now ${SERVICE}

echo "==> Installing daily database backup (03:30)"
( crontab -l 2>/dev/null | grep -v "deploy/backup.sh" ; echo "30 3 * * * ${DIR}/deploy/backup.sh" ) | crontab -

sleep 3
systemctl --no-pager --lines=5 status ${SERVICE} || true
echo
echo "Done. Logs: journalctl -u ${SERVICE} -f"
echo "If TASKBOT_ALLOWED_USERS is empty: send /whoami to the bot, put the id in .env, then"
echo "  sudo systemctl restart ${SERVICE}"
