# PNC Organizer Bot

Telegram task manager bot ([@pnc_organizer_bot](https://t.me/pnc_organizer_bot)).
Python 3.11+, `python-telegram-bot`, SQLite (single file, no external services).

## Install on a Raspberry Pi 5

Raspberry Pi OS (Bookworm, 64-bit) with internet access:

```bash
sudo apt-get install -y git
git clone https://github.com/<your-account>/pnc-organizer-bot.git
cd pnc-organizer-bot
./deploy/install.sh
```

The script installs Python dependencies in `.venv`, asks for the bot token (stored only in `.env`, mode 600,
never committed), installs the `pnc-organizer-bot` systemd service (starts at boot, restarts on failure) and a
daily database backup at 03:30 into `backups/` (last 14 kept).

First run: leave the allowed users empty, send `/whoami` to the bot, put your id (and your team's) in
`TASKBOT_ALLOWED_USERS` in `.env`, then `sudo systemctl restart pnc-organizer-bot`.

| Action          | Command                                   |
|-----------------|-------------------------------------------|
| Logs            | `journalctl -u pnc-organizer-bot -f`      |
| Restart         | `sudo systemctl restart pnc-organizer-bot`|
| Update          | `./deploy/update.sh`                      |
| Manual backup   | `./deploy/backup.sh`                      |
| Change settings | edit `.env`, then restart                 |

The database is `data/taskbot.db`. Copy `backups/` off the Pi from time to time (the SD card is the single point
of failure).

Alternative with Docker: `docker compose up -d --build` (uses the same `.env`, data in `./data`).

Tests: `pip install -r requirements.txt pytest && python -m pytest taskbot/tests`

## Web app (through Pineapple Hub)

The same tasks can be managed in the browser: lists with filters and search, today / week / overdue / no date /
high-priority views, the Eisenhower Matrix, a month calendar, a task page (status buttons, edit every field at
once, subtasks, reminders, links, files, notes, history), Setup (owners with their Telegram ID, projects,
features, folders: add, rename, delete), statistics, tags, the daily digest switch and the CSV export.

The web app does not have its own login: it is opened from Pineapple Hub (the `mini-pineapple` repository),
which logs people in with their Telegram ID and decides who may use which app (Admin → Access). Every request
must carry the hub's link key (`HUB_SECRET` in `.env`, written by the hub when it registers the app); without
it the app answers 403. Changes made on the web are recorded in the task history as "<name> (web)".

With `HUB_SECRET` set, the bot follows the same list: once it has reached the hub, the people allowed in
Admin → Access (and the hub Admin's Telegram ID) may use it, removals included, within a minute.
`TASKBOT_ALLOWED_USERS` is used only until the hub answers.

Files stay on Telegram: the web app downloads them through the bot, and an upload is sent by the bot to the
uploader's own chat (that is how Telegram stores it), then attached to the task. Up to 20 MB.

Install on the Pi (services of the Pi user, no sudo needed to restart them; the web app listens on
127.0.0.1:8002 only):

```bash
bash deploy/install-user-services.sh
# once, to move the bot from the system service too (then ./deploy/update.sh needs no sudo):
sudo systemctl disable --now pnc-organizer-bot && bash deploy/install-user-services.sh
```

| Action      | Command                                                       |
|-------------|---------------------------------------------------------------|
| Logs        | `journalctl --user -u pnc-organizer-web -f` (bot: `-u pnc-organizer-bot`) |
| Restart     | `systemctl --user restart pnc-organizer-web pnc-organizer-bot` |

Run locally for development: `HUB_SECRET=dev python -m taskbot.web` and send the header `X-Hub-Secret: dev`.

## Data model

```
Project ─┬─ Feature ─┬─ Task ─┬─ Subtask ─ …
         │           │        └─ links (source / Google Drive / other), attachments, reminders, notes, tags, history
         └─ (tasks without feature)
Folder   — independent classification (e.g. Work, Home), orthogonal to Project/Feature
Owner    — managed list (/owner); default "PNC"; optionally linked to a Telegram user to receive reminders
```

| Field    | Values                                                                                   | Default       |
|----------|------------------------------------------------------------------------------------------|---------------|
| Priority | 0-Critical, 1-High, 2-Medium, 3-Low, 9-Undefined                                         | 9-Undefined   |
| Status   | 0-To_Start, 1-In_Progress, 2-Postponed, 3-Canceled, 4-Waiting_for_Other, 5-Completed, 9-Suspended | 0-To_Start |
| Owner    | from `/owners`                                                                           | PNC           |
| Deadline | DD/MM/YYYY or none                                                                       | today + 7     |
| Project  | from `/projects`                                                                         | No PROJECT    |

## How to use

* **Create** — in a private chat, send any text, link or file. The bot shows a draft with the defaults and buttons
  *Create* / *Edit fields* / *Cancel*. Hashtags in the text become tags. For a bare link the page title is used
  as task title. In groups use `/new …`.
* **Files** — send a file: choose *New task with this file* or *Attach to existing task*. A file with caption `#12`
  is attached to task 12 directly. `/files 12` sends them back. Files stay on Telegram's servers (only the file id
  is stored).
* **Google Drive** — `/link 12 https://drive.google.com/… [title]` (only drive.google.com / docs.google.com).
* **Look up** — `/task 12` opens a card with buttons (Done, Start, Edit, Reminder, Drive link, Subtask, Files, Note,
  History, Delete).
* **Lists** — `/list` (open tasks sorted by deadline; tasks without date last), `/list all`, filters
  `owner= project= feature= folder= tag= status= priority=`; `/today` (plus overdue), `/week`, `/nextweek`
  (Monday–Sunday), `/overdue`, `/nodate`, `/search`.
* **High priority view** — `/high`: priority 0/1 with status 0, 1, 2 or 4.
* **Eisenhower Matrix** — `/matrix`: Important = priority 0/1; Urgent = deadline within `TASKBOT_URGENT_DAYS`
  (default 3) or overdue. `/matrix Q1` lists one quadrant.
* **Calendar** — `/calendar`: month grid, days with open tasks marked `•n`; tap a day to list its tasks.
* **Edit / move** — press ✏️ on the card: the edit menu stays open after each change, so you can change several
  fields in a row, then press ✅ *Done editing*. *📝 Several fields at once* lets you send them in one message.
  The same works with a command:
  `/set 12 priority=1 owner=Anna deadline=30/11/2026 title="New title"` or one `field: value` per line:

  ```
  /set 12
  status: 1
  deadline: 30/11/2026
  tags: work urgent
  ```

  All values are checked first: if one is wrong, nothing is changed and every problem is listed.
  `/move <id> project="X" feature="Y"` (subtasks move too), `/tag <id> +a -b`, shortcuts `/done`, `/status`,
  `/prio`, `/deadline`, `/assign`.
* **Reminders** — `/remind <id> -1d` (before the deadline, counted from `TASKBOT_DEADLINE_TIME`, default 09:00;
  they follow the deadline if it changes), `in 2h`, `25/11/2026 14:30`, `tomorrow 10:00`; several per task.
  Sent to the chat where the task was created and to the owner's linked Telegram account.
* **Setup** — `/owner add|link|rename|del`, `/project add|rename|del`, `/feature add|del <project> | <name>`,
  `/folder add|del`.
* **Rename** — `/projects` and `/folders` show ✏️ buttons; tap one and send the new name. Or:
  `/project rename <old> | <new>`, `/feature rename <project> | <old> | <new>`, `/folder rename <old> | <new>`.
  Tasks keep their links to the renamed item. The default project ("No PROJECT") can be renamed too and stays
  the default for new tasks.

### Extras

* Subtasks with progress (`/sub`), recurring tasks (`/repeat <id> weekly`: completing it creates the next occurrence
  with tags, links and relative reminders), notes (`/note`, `/notes`), change history (`/history`), daily digest
  (`/digest on`), statistics (`/stats`), CSV export (`/export`), multi-user access via `TASKBOT_ALLOWED_USERS`
  or, behind Pineapple Hub, its Admin → Access page.

## Configuration

See [`.env.sample`](.env.sample). Drafts and pending inputs live in memory, so a draft that was not confirmed is
lost if the bot restarts. Tasks themselves are always in the database.
