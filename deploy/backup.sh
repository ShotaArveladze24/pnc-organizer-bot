#!/usr/bin/env bash
# Consistent SQLite backup, keeps the last 14 copies.
set -euo pipefail
DIR="$(cd "$(dirname "$0")/.." && pwd)"
DB="$DIR/data/taskbot.db"
[ -f "$DB" ] || exit 0
mkdir -p "$DIR/backups"
sqlite3 "$DB" ".backup '$DIR/backups/taskbot-$(date +%Y%m%d-%H%M%S).db'"
ls -1t "$DIR"/backups/taskbot-*.db | tail -n +15 | xargs -r rm --
