# Instructions for Claude

## Project

PNC Organizer Bot: a Telegram task manager (`taskbot/`), Python + python-telegram-bot + SQLite.
It runs on the owner's Raspberry Pi 5 as the systemd service `pnc-organizer-bot` and updates itself from
`main` with `./deploy/update.sh`. The repository must stay deployable: `main` is what runs in production.

## Standing workflow (requested by the owner)

For every change or upgrade, without asking for confirmation:

1. Make the change, add/update tests, update `README.md` and the bot `/help` text when behaviour changes.
2. Run `python -m pytest taskbot/tests -q` and `ruff check taskbot --select F,E9,B --line-length 120`.
   Only continue if both pass. If they fail, fix them; never skip or delete tests to get green.
3. Commit on `main` with a clear message and push it to GitHub (`git push origin main`), retrying network
   errors with backoff. If the push is rejected because `main` moved, fetch, merge, re-run the tests, push again.
4. Tell the owner what changed and remind them to run `./deploy/update.sh` on the Pi. Mention it when
   `.env.sample` gained new settings they may want to copy into `.env`.

If the session has no GitHub access to this repository, restore it before giving up: attach
`ShotaArveladze24/pnc-organizer-bot` to the session with push access (the `add_repo` tool) and clone it.
If GitHub itself refuses (account not connected or app not installed), tell the owner to reconnect at
claude.ai (Settings → Connectors → GitHub) and to install the Claude GitHub app on this repository.

## Rules

- Never commit secrets: the bot token and user ids live only in `.env` on the Pi (`.env` is gitignored).
- Keep database changes backward compatible (`CREATE TABLE IF NOT EXISTS`, additive migrations), because
  the Pi upgrades an existing `data/taskbot.db` in place.
- Bot texts are in English; dates are shown as DD/MM/YYYY; timezone Europe/Rome.
- Before changing behaviour in a way that is not clearly what the owner asked for, ask instead of guessing.
