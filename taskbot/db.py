"""SQLite persistence layer."""

from __future__ import annotations

import json
import re
import sqlite3
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date, datetime, timezone
from typing import Iterable, Iterator, Optional, Sequence

from .models import Attachment, Link, Note, Priority, Reminder, Status, Task

SCHEMA = """
CREATE TABLE IF NOT EXISTS owners (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL UNIQUE COLLATE NOCASE,
    telegram_user_id INTEGER
);
CREATE TABLE IF NOT EXISTS projects (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL UNIQUE COLLATE NOCASE,
    is_default INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS features (
    id INTEGER PRIMARY KEY,
    project_id INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    name TEXT NOT NULL COLLATE NOCASE,
    UNIQUE (project_id, name)
);
CREATE TABLE IF NOT EXISTS folders (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL UNIQUE COLLATE NOCASE
);
CREATE TABLE IF NOT EXISTS tasks (
    id INTEGER PRIMARY KEY,
    title TEXT NOT NULL,
    description TEXT,
    priority INTEGER NOT NULL DEFAULT 9,
    status INTEGER NOT NULL DEFAULT 0,
    owner_id INTEGER REFERENCES owners(id),
    deadline TEXT,
    project_id INTEGER REFERENCES projects(id),
    feature_id INTEGER REFERENCES features(id) ON DELETE SET NULL,
    folder_id INTEGER REFERENCES folders(id) ON DELETE SET NULL,
    parent_id INTEGER REFERENCES tasks(id) ON DELETE CASCADE,
    recurrence TEXT,
    chat_id INTEGER,
    created_by INTEGER,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    completed_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_tasks_deadline ON tasks(deadline);
CREATE INDEX IF NOT EXISTS idx_tasks_parent ON tasks(parent_id);
CREATE TABLE IF NOT EXISTS task_tags (
    task_id INTEGER NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
    tag TEXT NOT NULL,
    PRIMARY KEY (task_id, tag)
);
CREATE TABLE IF NOT EXISTS links (
    id INTEGER PRIMARY KEY,
    task_id INTEGER NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
    url TEXT NOT NULL,
    kind TEXT NOT NULL,
    title TEXT
);
CREATE TABLE IF NOT EXISTS attachments (
    id INTEGER PRIMARY KEY,
    task_id INTEGER NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
    file_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    file_name TEXT,
    mime_type TEXT,
    added_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS reminders (
    id INTEGER PRIMARY KEY,
    task_id INTEGER NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
    at TEXT,
    offset_minutes INTEGER,
    sent_at TEXT
);
CREATE TABLE IF NOT EXISTS notes (
    id INTEGER PRIMARY KEY,
    task_id INTEGER NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
    text TEXT NOT NULL,
    author TEXT,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS history (
    id INTEGER PRIMARY KEY,
    task_id INTEGER NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
    at TEXT NOT NULL,
    actor TEXT,
    action TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS chats (
    chat_id INTEGER PRIMARY KEY,
    digest_enabled INTEGER NOT NULL DEFAULT 0,
    last_digest TEXT
);
CREATE TABLE IF NOT EXISTS saved_filters (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    query TEXT NOT NULL,
    owner_id INTEGER REFERENCES owners(id) ON DELETE CASCADE,  -- NULL = shared with the team
    color TEXT,
    favourite INTEGER NOT NULL DEFAULT 0,
    position REAL
);
CREATE TABLE IF NOT EXISTS templates (
    id INTEGER PRIMARY KEY,
    slug TEXT NOT NULL UNIQUE,
    name TEXT NOT NULL,
    kind TEXT NOT NULL DEFAULT 'project',
    category TEXT,
    layout TEXT NOT NULL DEFAULT 'list',
    source TEXT NOT NULL DEFAULT 'user',
    body TEXT NOT NULL,
    created_by TEXT,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS prefs (
    user_id INTEGER NOT NULL,
    key TEXT NOT NULL,
    value TEXT NOT NULL,
    PRIMARY KEY (user_id, key)
);
CREATE TABLE IF NOT EXISTS notifications (
    id INTEGER PRIMARY KEY,
    chat_id INTEGER NOT NULL,
    text TEXT NOT NULL,
    task_id INTEGER,
    created_at TEXT NOT NULL,
    sent_at TEXT
);
CREATE TABLE IF NOT EXISTS undo (
    id INTEGER PRIMARY KEY,
    at TEXT NOT NULL,
    actor TEXT,
    kind TEXT NOT NULL,
    task_id INTEGER NOT NULL,
    data TEXT NOT NULL,
    done_at TEXT
);
CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_history_at ON history(at);
"""

# Columns added after the first release: (table, column, definition). Added in place on existing databases.
MIGRATIONS = (
    ("tasks", "due_time", "TEXT"),
    ("tasks", "position", "REAL"),
    ("tasks", "is_info", "INTEGER NOT NULL DEFAULT 0"),
    ("tasks", "template_id", "INTEGER"),
    ("tasks", "deleted_at", "TEXT"),
    ("projects", "color", "TEXT"),
    ("projects", "favourite", "INTEGER NOT NULL DEFAULT 0"),
    ("projects", "archived", "INTEGER NOT NULL DEFAULT 0"),
    ("owners", "notify_assigned", "INTEGER NOT NULL DEFAULT 1"),
    ("owners", "notify_completed", "INTEGER NOT NULL DEFAULT 1"),
    ("owners", "notify_mentions", "INTEGER NOT NULL DEFAULT 1"),
    ("owners", "notify_status", "INTEGER NOT NULL DEFAULT 0"),
    ("owners", "quiet_start", "TEXT"),
    ("owners", "quiet_end", "TEXT"),
    ("owners", "daily_goal", "INTEGER NOT NULL DEFAULT 0"),
    ("owners", "weekly_goal", "INTEGER NOT NULL DEFAULT 0"),
    ("owners", "days_off", "TEXT NOT NULL DEFAULT ''"),
    ("owners", "vacation", "INTEGER NOT NULL DEFAULT 0"),
)

INDEXES = """
CREATE INDEX IF NOT EXISTS idx_tasks_status ON tasks(status);
CREATE INDEX IF NOT EXISTS idx_tasks_owner ON tasks(owner_id);
CREATE INDEX IF NOT EXISTS idx_tasks_project ON tasks(project_id);
CREATE INDEX IF NOT EXISTS idx_tasks_feature ON tasks(feature_id);
CREATE INDEX IF NOT EXISTS idx_tasks_deleted ON tasks(deleted_at);
"""

# Full-text search over title, description and notes, kept in sync by triggers.
FTS_SCHEMA = """
CREATE VIRTUAL TABLE IF NOT EXISTS tasks_fts USING fts5(title, description, notes, tokenize = 'unicode61 remove_diacritics 2');
CREATE TRIGGER IF NOT EXISTS tasks_fts_ins AFTER INSERT ON tasks BEGIN
  INSERT INTO tasks_fts(rowid, title, description, notes) VALUES (new.id, new.title, coalesce(new.description, ''), '');
END;
CREATE TRIGGER IF NOT EXISTS tasks_fts_upd AFTER UPDATE OF title, description ON tasks BEGIN
  UPDATE tasks_fts SET title = new.title, description = coalesce(new.description, '') WHERE rowid = new.id;
END;
CREATE TRIGGER IF NOT EXISTS tasks_fts_del AFTER DELETE ON tasks BEGIN
  DELETE FROM tasks_fts WHERE rowid = old.id;
END;
CREATE TRIGGER IF NOT EXISTS notes_fts_ins AFTER INSERT ON notes BEGIN
  UPDATE tasks_fts SET notes = (SELECT group_concat(text, ' ') FROM notes WHERE task_id = new.task_id)
  WHERE rowid = new.task_id;
END;
CREATE TRIGGER IF NOT EXISTS notes_fts_del AFTER DELETE ON notes BEGIN
  UPDATE tasks_fts SET notes = coalesce((SELECT group_concat(text, ' ') FROM notes WHERE task_id = old.task_id), '')
  WHERE rowid = old.task_id;
END;
"""

ALIVE = "t.deleted_at IS NULL"

TASK_SELECT = """
SELECT t.*, o.name AS owner_name, p.name AS project_name, f.name AS feature_name,
       fo.name AS folder_name,
       (SELECT group_concat(tag, ' ') FROM (SELECT tag FROM task_tags WHERE task_id = t.id ORDER BY tag)) AS tag_list
FROM tasks t
LEFT JOIN owners o ON o.id = t.owner_id
LEFT JOIN projects p ON p.id = t.project_id
LEFT JOIN features f ON f.id = t.feature_id
LEFT JOIN folders fo ON fo.id = t.folder_id
"""

ORDER_BY_DEADLINE = " ORDER BY t.deadline IS NULL, t.deadline, t.due_time IS NULL, t.due_time, t.priority, t.id"
ORDERS = {
    "deadline": ORDER_BY_DEADLINE,
    "priority": " ORDER BY t.priority, t.deadline IS NULL, t.deadline, t.id",
    "created": " ORDER BY t.created_at DESC, t.id DESC",
    "title": " ORDER BY t.title COLLATE NOCASE, t.id",
    "manual": " ORDER BY t.position IS NULL, t.position, t.id",
    "completed": " ORDER BY t.completed_at DESC, t.id DESC",
}


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def fts_query(text: str) -> str:
    """Words of a search box as an FTS5 query: every word must appear, as a word or the start of one."""
    words = [w for w in re.findall(r"\w+", text or "", re.UNICODE)]
    return " ".join(f'"{w}"*' for w in words)


def _dt(value: Optional[str]) -> Optional[datetime]:
    return datetime.fromisoformat(value) if value else None


def _d(value: Optional[str]) -> Optional[date]:
    return date.fromisoformat(value) if value else None


@dataclass
class TaskFilter:
    statuses: Optional[Sequence[Status]] = None
    priorities: Optional[Sequence[Priority]] = None
    deadline_from: Optional[date] = None
    deadline_to: Optional[date] = None
    has_deadline: Optional[bool] = None
    owner: Optional[str] = None
    project_id: Optional[int] = None
    feature_id: Optional[int] = None
    folder_id: Optional[int] = None
    tag: Optional[str] = None
    parent_id: Optional[int] = None
    top_level_only: bool = False
    text: Optional[str] = None
    limit: Optional[int] = None
    ids: Optional[Sequence[int]] = None
    exclude_info: bool = False
    # Compiled saved-filter clause ("(...)", [params]) from query.py
    where_sql: Optional[str] = None
    where_params: Sequence = ()
    order: str = "deadline"  # a key of ORDERS, or "rank" (best text match first)


class Database:
    def __init__(self, path: str = ":memory:"):
        self.conn = sqlite3.connect(path, check_same_thread=False, detect_types=0)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA foreign_keys = ON")
        # The bot and the web app are two processes on the same file: WAL lets them read while the
        # other writes, and a short wait replaces "database is locked" errors.
        self.conn.execute("PRAGMA busy_timeout = 5000")
        self.conn.execute("PRAGMA journal_mode = WAL")
        self.conn.executescript(SCHEMA)
        self._migrate()
        self.conn.executescript(INDEXES)
        self.has_fts = self._setup_fts()
        self.conn.commit()

    def _migrate(self) -> None:
        """Add the columns of newer versions to an existing database (never drops or renames)."""
        existing: dict[str, set[str]] = {}
        for table, column, definition in MIGRATIONS:
            if table not in existing:
                existing[table] = {r[1] for r in self.conn.execute(f"PRAGMA table_info({table})")}
            if column not in existing[table]:
                self.conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")
                existing[table].add(column)

    def _setup_fts(self) -> bool:
        try:
            self.conn.executescript(FTS_SCHEMA)
        except sqlite3.OperationalError:  # SQLite built without FTS5: search falls back to LIKE
            return False
        indexed = self.conn.execute("SELECT count(*) FROM tasks_fts").fetchone()[0]
        total = self.conn.execute("SELECT count(*) FROM tasks").fetchone()[0]
        if indexed != total:  # first start with FTS, or an index out of step: rebuild it
            self.conn.execute("DELETE FROM tasks_fts")
            self.conn.execute(
                """INSERT INTO tasks_fts(rowid, title, description, notes)
                   SELECT t.id, t.title, coalesce(t.description, ''),
                          coalesce((SELECT group_concat(text, ' ') FROM notes n WHERE n.task_id = t.id), '')
                   FROM tasks t""")
        return True

    # --------------------------------------------------------------- settings
    def get_setting(self, key: str, default: Optional[str] = None) -> Optional[str]:
        row = self.conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
        return row[0] if row else default

    def set_setting(self, key: str, value: str) -> None:
        with self.tx() as c:
            c.execute("INSERT INTO settings(key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET "
                      "value = excluded.value", (key, value))

    def get_prefs(self, user_id: int) -> dict[str, str]:
        return {r[0]: r[1] for r in self.conn.execute("SELECT key, value FROM prefs WHERE user_id = ?", (user_id,))}

    def set_pref(self, user_id: int, key: str, value: str) -> None:
        with self.tx() as c:
            c.execute("INSERT INTO prefs(user_id, key, value) VALUES (?, ?, ?) ON CONFLICT(user_id, key) DO UPDATE "
                      "SET value = excluded.value", (user_id, key, value))

    def close(self) -> None:
        self.conn.close()

    @contextmanager
    def tx(self) -> Iterator[sqlite3.Connection]:
        try:
            yield self.conn
            self.conn.commit()
        except Exception:
            self.conn.rollback()
            raise

    # ------------------------------------------------------------------ setup
    def seed(self, default_owner: str, default_project: str) -> None:
        with self.tx() as c:
            c.execute("INSERT OR IGNORE INTO owners(name) VALUES (?)", (default_owner,))
            # The default project is identified by is_default, so it can be renamed later.
            if not c.execute("SELECT 1 FROM projects WHERE is_default = 1").fetchone():
                c.execute("INSERT OR IGNORE INTO projects(name) VALUES (?)", (default_project,))
                c.execute("UPDATE projects SET is_default = 1 WHERE name = ?", (default_project,))

    # ----------------------------------------------------------------- owners
    def list_owners(self) -> list[sqlite3.Row]:
        return self.conn.execute("SELECT * FROM owners ORDER BY name").fetchall()

    def get_owner(self, name: str) -> Optional[sqlite3.Row]:
        return self.conn.execute("SELECT * FROM owners WHERE name = ?", (name,)).fetchone()

    def add_owner(self, name: str, telegram_user_id: Optional[int] = None) -> int:
        with self.tx() as c:
            cur = c.execute("INSERT INTO owners(name, telegram_user_id) VALUES (?, ?)", (name, telegram_user_id))
            return cur.lastrowid

    def set_owner_user(self, name: str, telegram_user_id: Optional[int]) -> bool:
        with self.tx() as c:
            return c.execute(
                "UPDATE owners SET telegram_user_id = ? WHERE name = ?", (telegram_user_id, name)
            ).rowcount > 0

    def rename_owner(self, old: str, new: str) -> bool:
        with self.tx() as c:
            return c.execute("UPDATE owners SET name = ? WHERE name = ?", (new, old)).rowcount > 0

    def owner_task_count(self, name: str) -> int:
        row = self.conn.execute(
            "SELECT count(*) FROM tasks t JOIN owners o ON o.id = t.owner_id WHERE o.name = ? AND t.deleted_at IS NULL",
            (name,)
        ).fetchone()
        return row[0]

    def delete_owner(self, name: str) -> bool:
        with self.tx() as c:
            return c.execute("DELETE FROM owners WHERE name = ?", (name,)).rowcount > 0

    # --------------------------------------------------------------- projects
    def list_projects(self, include_archived: bool = False) -> list[sqlite3.Row]:
        return self.conn.execute(
            """SELECT p.*, (SELECT count(*) FROM tasks t WHERE t.project_id = p.id
                              AND t.status NOT IN (3, 5) AND t.deleted_at IS NULL AND t.is_info = 0) AS open_tasks
               FROM projects p WHERE ? OR p.archived = 0
               ORDER BY p.is_default DESC, p.favourite DESC, p.name""", (int(include_archived),)
        ).fetchall()

    def get_project(self, name: str) -> Optional[sqlite3.Row]:
        return self.conn.execute("SELECT * FROM projects WHERE name = ?", (name,)).fetchone()

    def get_project_by_id(self, project_id: int) -> Optional[sqlite3.Row]:
        return self.conn.execute("SELECT * FROM projects WHERE id = ?", (project_id,)).fetchone()

    def default_project(self) -> sqlite3.Row:
        return self.conn.execute("SELECT * FROM projects WHERE is_default = 1 ORDER BY id LIMIT 1").fetchone()

    def add_project(self, name: str) -> int:
        with self.tx() as c:
            return c.execute("INSERT INTO projects(name) VALUES (?)", (name,)).lastrowid

    def rename_project(self, project_id: int, new: str) -> bool:
        with self.tx() as c:
            return c.execute("UPDATE projects SET name = ? WHERE id = ?", (new, project_id)).rowcount > 0

    def delete_project(self, project_id: int, fallback_project_id: int) -> None:
        """Delete a project, moving its tasks to the fallback project."""
        with self.tx() as c:
            c.execute(
                "UPDATE tasks SET project_id = ?, feature_id = NULL WHERE project_id = ?",
                (fallback_project_id, project_id),
            )
            c.execute("DELETE FROM projects WHERE id = ?", (project_id,))

    # --------------------------------------------------------------- features
    def list_features(self, project_id: Optional[int] = None) -> list[sqlite3.Row]:
        sql = """SELECT f.*, p.name AS project_name,
                   (SELECT count(*) FROM tasks t WHERE t.feature_id = f.id AND t.status NOT IN (3, 5)
                    AND t.deleted_at IS NULL) AS open_tasks
                 FROM features f JOIN projects p ON p.id = f.project_id"""
        if project_id is not None:
            return self.conn.execute(sql + " WHERE f.project_id = ? ORDER BY f.name", (project_id,)).fetchall()
        return self.conn.execute(sql + " ORDER BY p.name, f.name").fetchall()

    def get_feature(self, project_id: int, name: str) -> Optional[sqlite3.Row]:
        return self.conn.execute(
            "SELECT * FROM features WHERE project_id = ? AND name = ?", (project_id, name)
        ).fetchone()

    def get_feature_by_id(self, feature_id: int) -> Optional[sqlite3.Row]:
        return self.conn.execute("SELECT * FROM features WHERE id = ?", (feature_id,)).fetchone()

    def add_feature(self, project_id: int, name: str) -> int:
        with self.tx() as c:
            return c.execute("INSERT INTO features(project_id, name) VALUES (?, ?)", (project_id, name)).lastrowid

    def rename_feature(self, feature_id: int, new: str) -> bool:
        with self.tx() as c:
            return c.execute("UPDATE features SET name = ? WHERE id = ?", (new, feature_id)).rowcount > 0

    def delete_feature(self, feature_id: int) -> None:
        with self.tx() as c:
            c.execute("DELETE FROM features WHERE id = ?", (feature_id,))

    # ---------------------------------------------------------------- folders
    def list_folders(self) -> list[sqlite3.Row]:
        return self.conn.execute(
            """SELECT fo.*, (SELECT count(*) FROM tasks t WHERE t.folder_id = fo.id
                               AND t.status NOT IN (3, 5) AND t.deleted_at IS NULL) AS open_tasks
               FROM folders fo ORDER BY fo.name"""
        ).fetchall()

    def get_folder(self, name: str) -> Optional[sqlite3.Row]:
        return self.conn.execute("SELECT * FROM folders WHERE name = ?", (name,)).fetchone()

    def add_folder(self, name: str) -> int:
        with self.tx() as c:
            return c.execute("INSERT INTO folders(name) VALUES (?)", (name,)).lastrowid

    def get_folder_by_id(self, folder_id: int) -> Optional[sqlite3.Row]:
        return self.conn.execute("SELECT * FROM folders WHERE id = ?", (folder_id,)).fetchone()

    def rename_folder(self, folder_id: int, new: str) -> bool:
        with self.tx() as c:
            return c.execute("UPDATE folders SET name = ? WHERE id = ?", (new, folder_id)).rowcount > 0

    def delete_folder(self, folder_id: int) -> None:
        with self.tx() as c:
            c.execute("DELETE FROM folders WHERE id = ?", (folder_id,))

    # ------------------------------------------------------------------ tasks
    def _row_to_task(self, row: sqlite3.Row) -> Task:
        return Task(
            id=row["id"],
            title=row["title"],
            description=row["description"],
            priority=Priority(row["priority"]),
            status=Status(row["status"]),
            owner=row["owner_name"],
            deadline=_d(row["deadline"]),
            project_id=row["project_id"],
            project=row["project_name"],
            feature_id=row["feature_id"],
            feature=row["feature_name"],
            folder_id=row["folder_id"],
            folder=row["folder_name"],
            parent_id=row["parent_id"],
            recurrence=row["recurrence"],
            chat_id=row["chat_id"],
            created_by=row["created_by"],
            created_at=_dt(row["created_at"]),
            updated_at=_dt(row["updated_at"]),
            completed_at=_dt(row["completed_at"]),
            tags=row["tag_list"].split() if row["tag_list"] else [],
            due_time=row["due_time"],
            position=row["position"],
            is_info=bool(row["is_info"]),
            template_id=row["template_id"],
            deleted_at=_dt(row["deleted_at"]),
        )

    def create_task(
        self,
        title: str,
        *,
        priority: Priority = Priority.UNDEFINED,
        status: Status = Status.TO_START,
        owner_id: Optional[int] = None,
        deadline: Optional[date] = None,
        project_id: Optional[int] = None,
        feature_id: Optional[int] = None,
        folder_id: Optional[int] = None,
        parent_id: Optional[int] = None,
        description: Optional[str] = None,
        recurrence: Optional[str] = None,
        chat_id: Optional[int] = None,
        created_by: Optional[int] = None,
        due_time: Optional[str] = None,
        is_info: bool = False,
        template_id: Optional[int] = None,
        position: Optional[float] = None,
    ) -> int:
        now = utcnow().isoformat()
        with self.tx() as c:
            if position is None:
                position = c.execute("SELECT coalesce(max(position), 0) + 1 FROM tasks").fetchone()[0]
            cur = c.execute(
                """INSERT INTO tasks (title, description, priority, status, owner_id, deadline, project_id,
                                      feature_id, folder_id, parent_id, recurrence, chat_id, created_by,
                                      created_at, updated_at, due_time, is_info, template_id, position)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    title,
                    description,
                    int(priority),
                    int(status),
                    owner_id,
                    deadline.isoformat() if deadline else None,
                    project_id,
                    feature_id,
                    folder_id,
                    parent_id,
                    recurrence,
                    chat_id,
                    created_by,
                    now,
                    now,
                    due_time,
                    int(is_info),
                    template_id,
                    position,
                ),
            )
            return cur.lastrowid

    def get_task(self, task_id: int, include_deleted: bool = False) -> Optional[Task]:
        sql = TASK_SELECT + " WHERE t.id = ?" + ("" if include_deleted else f" AND {ALIVE}")
        row = self.conn.execute(sql, (task_id,)).fetchone()
        return self._row_to_task(row) if row else None

    _UPDATABLE = {
        "title",
        "description",
        "priority",
        "status",
        "owner_id",
        "deadline",
        "project_id",
        "feature_id",
        "folder_id",
        "parent_id",
        "recurrence",
        "completed_at",
        "due_time",
        "is_info",
        "position",
        "deleted_at",
    }

    def update_task(self, task_id: int, **fields) -> None:
        bad = set(fields) - self._UPDATABLE
        if bad:
            raise ValueError(f"Cannot update fields: {bad}")
        values = []
        for value in fields.values():
            if isinstance(value, datetime):
                value = value.isoformat()
            elif isinstance(value, date):
                value = value.isoformat()
            elif isinstance(value, (Priority, Status)):
                value = int(value)
            values.append(value)
        sets = ", ".join(f"{k} = ?" for k in fields)
        with self.tx() as c:
            c.execute(
                f"UPDATE tasks SET {sets}, updated_at = ? WHERE id = ?",
                (*values, utcnow().isoformat(), task_id),
            )

    def delete_task(self, task_id: int) -> bool:
        with self.tx() as c:
            return c.execute("DELETE FROM tasks WHERE id = ?", (task_id,)).rowcount > 0

    def find_tasks(self, flt: Optional[TaskFilter] = None) -> list[Task]:
        flt = flt or TaskFilter()
        where, params = [ALIVE], []
        if flt.ids is not None:
            where.append(f"t.id IN ({','.join('?' * len(flt.ids)) or 'NULL'})")
            params += list(flt.ids)
        if flt.exclude_info:
            where.append("t.is_info = 0")
        if flt.where_sql:
            where.append(flt.where_sql)
            params += list(flt.where_params)
        if flt.statuses is not None:
            where.append(f"t.status IN ({','.join('?' * len(flt.statuses))})")
            params += [int(s) for s in flt.statuses]
        if flt.priorities is not None:
            where.append(f"t.priority IN ({','.join('?' * len(flt.priorities))})")
            params += [int(p) for p in flt.priorities]
        if flt.deadline_from is not None:
            where.append("t.deadline >= ?")
            params.append(flt.deadline_from.isoformat())
        if flt.deadline_to is not None:
            where.append("t.deadline <= ?")
            params.append(flt.deadline_to.isoformat())
        if flt.has_deadline is True:
            where.append("t.deadline IS NOT NULL")
        elif flt.has_deadline is False:
            where.append("t.deadline IS NULL")
        if flt.owner is not None:
            where.append("o.name = ? COLLATE NOCASE")
            params.append(flt.owner)
        if flt.project_id is not None:
            where.append("t.project_id = ?")
            params.append(flt.project_id)
        if flt.feature_id is not None:
            where.append("t.feature_id = ?")
            params.append(flt.feature_id)
        if flt.folder_id is not None:
            where.append("t.folder_id = ?")
            params.append(flt.folder_id)
        if flt.tag is not None:
            where.append("EXISTS (SELECT 1 FROM task_tags tt WHERE tt.task_id = t.id AND tt.tag = ?)")
            params.append(flt.tag)
        if flt.parent_id is not None:
            where.append("t.parent_id = ?")
            params.append(flt.parent_id)
        elif flt.top_level_only:
            where.append("t.parent_id IS NULL")
        rank = False
        if flt.text:
            fts = fts_query(flt.text) if self.has_fts else ""
            if fts:
                where.append("t.id IN (SELECT rowid FROM tasks_fts WHERE tasks_fts MATCH ?)")
                params.append(fts)
                rank = flt.order == "rank"
            else:
                where.append(
                    "(t.title LIKE ? OR t.description LIKE ? OR EXISTS "
                    "(SELECT 1 FROM notes n WHERE n.task_id = t.id AND n.text LIKE ?))"
                )
                like = f"%{flt.text}%"
                params += [like, like, like]
        sql = TASK_SELECT
        if rank:
            sql += " LEFT JOIN (SELECT rowid AS fid, bm25(tasks_fts) AS score FROM tasks_fts WHERE tasks_fts MATCH ?) " \
                   "r ON r.fid = t.id"
            params.insert(0, fts)
        sql += " WHERE " + " AND ".join(where)
        sql += " ORDER BY r.score, t.id" if rank else ORDERS.get(flt.order, ORDER_BY_DEADLINE)
        if flt.limit:
            sql += f" LIMIT {int(flt.limit)}"
        return [self._row_to_task(r) for r in self.conn.execute(sql, params).fetchall()]

    def subtasks(self, task_id: int) -> list[Task]:
        return self.find_tasks(TaskFilter(parent_id=task_id))

    def deadline_counts(self, start: date, end: date, statuses: Sequence[Status]) -> dict[date, int]:
        rows = self.conn.execute(
            f"""SELECT deadline, count(*) FROM tasks WHERE deadline BETWEEN ? AND ? AND deleted_at IS NULL
                AND is_info = 0 AND status IN ({','.join('?' * len(statuses))}) GROUP BY deadline""",
            (start.isoformat(), end.isoformat(), *[int(s) for s in statuses]),
        ).fetchall()
        return {date.fromisoformat(r[0]): r[1] for r in rows}

    # ------------------------------------------------------------------- tags
    def set_tags(self, task_id: int, tags: Iterable[str]) -> None:
        with self.tx() as c:
            c.execute("DELETE FROM task_tags WHERE task_id = ?", (task_id,))
            c.executemany(
                "INSERT OR IGNORE INTO task_tags(task_id, tag) VALUES (?, ?)", [(task_id, t) for t in tags]
            )

    def add_tags(self, task_id: int, tags: Iterable[str]) -> None:
        with self.tx() as c:
            c.executemany(
                "INSERT OR IGNORE INTO task_tags(task_id, tag) VALUES (?, ?)", [(task_id, t) for t in tags]
            )

    def remove_tags(self, task_id: int, tags: Iterable[str]) -> None:
        with self.tx() as c:
            c.executemany("DELETE FROM task_tags WHERE task_id = ? AND tag = ?", [(task_id, t) for t in tags])

    def all_tags(self) -> list[sqlite3.Row]:
        return self.conn.execute(
            """SELECT tt.tag, count(*) AS n FROM task_tags tt JOIN tasks t ON t.id = tt.task_id
               WHERE t.status NOT IN (3, 5) AND t.deleted_at IS NULL GROUP BY tt.tag ORDER BY tt.tag"""
        ).fetchall()

    # ------------------------------------------------------------------ links
    def add_link(self, task_id: int, url: str, kind: str, title: Optional[str] = None) -> int:
        with self.tx() as c:
            return c.execute(
                "INSERT INTO links(task_id, url, kind, title) VALUES (?, ?, ?, ?)", (task_id, url, kind, title)
            ).lastrowid

    def links(self, task_id: int) -> list[Link]:
        rows = self.conn.execute("SELECT * FROM links WHERE task_id = ? ORDER BY id", (task_id,)).fetchall()
        return [Link(id=r["id"], task_id=r["task_id"], url=r["url"], kind=r["kind"], title=r["title"]) for r in rows]

    def delete_link(self, task_id: int, link_id: int) -> bool:
        with self.tx() as c:
            return c.execute("DELETE FROM links WHERE id = ? AND task_id = ?", (link_id, task_id)).rowcount > 0

    # ------------------------------------------------------------ attachments
    def add_attachment(
        self, task_id: int, file_id: str, kind: str, file_name: Optional[str] = None, mime_type: Optional[str] = None
    ) -> int:
        with self.tx() as c:
            return c.execute(
                """INSERT INTO attachments(task_id, file_id, kind, file_name, mime_type, added_at)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                (task_id, file_id, kind, file_name, mime_type, utcnow().isoformat()),
            ).lastrowid

    def attachments(self, task_id: int) -> list[Attachment]:
        rows = self.conn.execute("SELECT * FROM attachments WHERE task_id = ? ORDER BY id", (task_id,)).fetchall()
        return [
            Attachment(
                id=r["id"],
                task_id=r["task_id"],
                file_id=r["file_id"],
                kind=r["kind"],
                file_name=r["file_name"],
                mime_type=r["mime_type"],
                added_at=_dt(r["added_at"]),
            )
            for r in rows
        ]

    def delete_attachment(self, task_id: int, attachment_id: int) -> bool:
        with self.tx() as c:
            return (
                c.execute("DELETE FROM attachments WHERE id = ? AND task_id = ?", (attachment_id, task_id)).rowcount
                > 0
            )

    # -------------------------------------------------------------- reminders
    def add_reminder(self, task_id: int, at: Optional[datetime] = None, offset_minutes: Optional[int] = None) -> int:
        if (at is None) == (offset_minutes is None):
            raise ValueError("Exactly one of 'at' or 'offset_minutes' must be given")
        with self.tx() as c:
            return c.execute(
                "INSERT INTO reminders(task_id, at, offset_minutes) VALUES (?, ?, ?)",
                (task_id, at.astimezone(timezone.utc).isoformat() if at else None, offset_minutes),
            ).lastrowid

    def _row_to_reminder(self, r: sqlite3.Row) -> Reminder:
        return Reminder(
            id=r["id"],
            task_id=r["task_id"],
            at=_dt(r["at"]),
            offset_minutes=r["offset_minutes"],
            sent_at=_dt(r["sent_at"]),
        )

    def reminders(self, task_id: int) -> list[Reminder]:
        rows = self.conn.execute("SELECT * FROM reminders WHERE task_id = ? ORDER BY id", (task_id,)).fetchall()
        return [self._row_to_reminder(r) for r in rows]

    def pending_reminders(self) -> list[Reminder]:
        rows = self.conn.execute(
            """SELECT r.* FROM reminders r JOIN tasks t ON t.id = r.task_id
               WHERE r.sent_at IS NULL AND t.status NOT IN (3, 5) AND t.deleted_at IS NULL"""
        ).fetchall()
        return [self._row_to_reminder(r) for r in rows]

    def mark_reminder_sent(self, reminder_id: int) -> None:
        with self.tx() as c:
            c.execute("UPDATE reminders SET sent_at = ? WHERE id = ?", (utcnow().isoformat(), reminder_id))

    def reset_relative_reminders(self, task_id: int) -> None:
        """Re-arm relative reminders (e.g. after the deadline changed)."""
        with self.tx() as c:
            c.execute(
                "UPDATE reminders SET sent_at = NULL WHERE task_id = ? AND offset_minutes IS NOT NULL", (task_id,)
            )

    def delete_reminder(self, task_id: int, reminder_id: int) -> bool:
        with self.tx() as c:
            return c.execute("DELETE FROM reminders WHERE id = ? AND task_id = ?", (reminder_id, task_id)).rowcount > 0

    # ------------------------------------------------------------------ notes
    def add_note(self, task_id: int, text: str, author: Optional[str]) -> int:
        with self.tx() as c:
            return c.execute(
                "INSERT INTO notes(task_id, text, author, created_at) VALUES (?, ?, ?, ?)",
                (task_id, text, author, utcnow().isoformat()),
            ).lastrowid

    def notes(self, task_id: int) -> list[Note]:
        rows = self.conn.execute("SELECT * FROM notes WHERE task_id = ? ORDER BY id", (task_id,)).fetchall()
        return [
            Note(id=r["id"], task_id=r["task_id"], text=r["text"], author=r["author"], created_at=_dt(r["created_at"]))
            for r in rows
        ]

    # ---------------------------------------------------------------- history
    def log(self, task_id: int, actor: Optional[str], action: str) -> None:
        with self.tx() as c:
            c.execute(
                "INSERT INTO history(task_id, at, actor, action) VALUES (?, ?, ?, ?)",
                (task_id, utcnow().isoformat(), actor, action),
            )

    def history(self, task_id: int) -> list[sqlite3.Row]:
        return self.conn.execute("SELECT * FROM history WHERE task_id = ? ORDER BY id", (task_id,)).fetchall()

    # ------------------------------------------------------------------ chats
    def set_digest(self, chat_id: int, enabled: bool) -> None:
        with self.tx() as c:
            c.execute(
                """INSERT INTO chats(chat_id, digest_enabled) VALUES (?, ?)
                   ON CONFLICT(chat_id) DO UPDATE SET digest_enabled = excluded.digest_enabled""",
                (chat_id, int(enabled)),
            )

    def digest_chats(self) -> list[sqlite3.Row]:
        return self.conn.execute("SELECT * FROM chats WHERE digest_enabled = 1").fetchall()

    def mark_digest_sent(self, chat_id: int, day: date) -> None:
        with self.tx() as c:
            c.execute("UPDATE chats SET last_digest = ? WHERE chat_id = ?", (day.isoformat(), chat_id))

    # -------------------------------------------------------- project details
    def set_project_details(self, project_id: int, *, color: Optional[str] = None, favourite: Optional[bool] = None,
                            archived: Optional[bool] = None) -> None:
        sets, vals = [], []
        for col, val in (("color", color), ("favourite", favourite), ("archived", archived)):
            if val is not None:
                sets.append(f"{col} = ?")
                vals.append(int(val) if isinstance(val, bool) else (val or None))
        if sets:
            with self.tx() as c:
                c.execute(f"UPDATE projects SET {', '.join(sets)} WHERE id = ?", (*vals, project_id))

    # ------------------------------------------------- owners: notifications/goals
    OWNER_SETTINGS = ("notify_assigned", "notify_completed", "notify_mentions", "notify_status", "quiet_start",
                      "quiet_end", "daily_goal", "weekly_goal", "days_off", "vacation")

    def set_owner_settings(self, owner_id: int, **values) -> None:
        bad = set(values) - set(self.OWNER_SETTINGS)
        if bad:
            raise ValueError(f"Unknown owner settings: {bad}")
        if values:
            with self.tx() as c:
                c.execute(f"UPDATE owners SET {', '.join(f'{k} = ?' for k in values)} WHERE id = ?",
                          (*values.values(), owner_id))

    def owner_by_user(self, telegram_user_id: Optional[int]) -> Optional[sqlite3.Row]:
        if not telegram_user_id:
            return None
        return self.conn.execute("SELECT * FROM owners WHERE telegram_user_id = ? ORDER BY id LIMIT 1",
                                 (telegram_user_id,)).fetchone()

    # ------------------------------------------------------------ soft delete
    def soft_delete(self, ids: Sequence[int], at: Optional[datetime] = None) -> None:
        when = (at or utcnow()).astimezone(timezone.utc).isoformat()
        with self.tx() as c:
            c.executemany("UPDATE tasks SET deleted_at = ? WHERE id = ?", [(when, i) for i in ids])

    def restore(self, ids: Sequence[int]) -> None:
        with self.tx() as c:
            c.executemany("UPDATE tasks SET deleted_at = NULL WHERE id = ?", [(i,) for i in ids])

    def purge_deleted(self, before: datetime) -> int:
        """Delete for good the tasks deleted before `before` (kept until then so they can be undone)."""
        with self.tx() as c:
            return c.execute("DELETE FROM tasks WHERE deleted_at IS NOT NULL AND deleted_at < ?",
                             (before.astimezone(timezone.utc).isoformat(),)).rowcount

    def set_positions(self, ordered_ids: Sequence[int]) -> None:
        with self.tx() as c:
            c.executemany("UPDATE tasks SET position = ? WHERE id = ?",
                          [(float(i + 1), tid) for i, tid in enumerate(ordered_ids)])

    # ---------------------------------------------------------- saved filters
    def list_filters(self, owner_id: Optional[int] = None) -> list[sqlite3.Row]:
        """Shared filters plus the personal ones of `owner_id`."""
        return self.conn.execute(
            """SELECT sf.*, o.name AS owner_name FROM saved_filters sf LEFT JOIN owners o ON o.id = sf.owner_id
               WHERE sf.owner_id IS NULL OR sf.owner_id = ?
               ORDER BY sf.favourite DESC, sf.position IS NULL, sf.position, sf.name""", (owner_id or -1,)).fetchall()

    def get_filter(self, filter_id: int) -> Optional[sqlite3.Row]:
        return self.conn.execute("SELECT * FROM saved_filters WHERE id = ?", (filter_id,)).fetchone()

    def find_filter(self, name: str, owner_id: Optional[int] = None) -> Optional[sqlite3.Row]:
        return self.conn.execute(
            "SELECT * FROM saved_filters WHERE name = ? COLLATE NOCASE AND (owner_id IS NULL OR owner_id = ?) "
            "ORDER BY owner_id IS NULL LIMIT 1", (name, owner_id or -1)).fetchone()

    def save_filter(self, name: str, query: str, owner_id: Optional[int] = None, color: Optional[str] = None,
                    favourite: bool = False, filter_id: Optional[int] = None) -> int:
        with self.tx() as c:
            if filter_id:
                c.execute("UPDATE saved_filters SET name = ?, query = ?, owner_id = ?, color = ?, favourite = ? "
                          "WHERE id = ?", (name, query, owner_id, color, int(favourite), filter_id))
                return filter_id
            pos = c.execute("SELECT coalesce(max(position), 0) + 1 FROM saved_filters").fetchone()[0]
            return c.execute("INSERT INTO saved_filters(name, query, owner_id, color, favourite, position) "
                             "VALUES (?, ?, ?, ?, ?, ?)", (name, query, owner_id, color, int(favourite), pos)).lastrowid

    def delete_filter(self, filter_id: int) -> bool:
        with self.tx() as c:
            return c.execute("DELETE FROM saved_filters WHERE id = ?", (filter_id,)).rowcount > 0

    # -------------------------------------------------------------- templates
    def list_templates(self) -> list[sqlite3.Row]:
        return self.conn.execute("SELECT * FROM templates ORDER BY category, name").fetchall()

    def get_template(self, slug: str) -> Optional[sqlite3.Row]:
        return self.conn.execute("SELECT * FROM templates WHERE slug = ?", (slug,)).fetchone()

    def save_template(self, slug: str, name: str, kind: str, category: str, layout: str, body: dict,
                      created_by: Optional[str]) -> int:
        with self.tx() as c:
            return c.execute(
                """INSERT INTO templates(slug, name, kind, category, layout, source, body, created_by, created_at)
                   VALUES (?, ?, ?, ?, ?, 'user', ?, ?, ?)""",
                (slug, name, kind, category, layout, json.dumps(body), created_by, utcnow().isoformat())).lastrowid

    def delete_template(self, slug: str) -> bool:
        with self.tx() as c:
            return c.execute("DELETE FROM templates WHERE slug = ?", (slug,)).rowcount > 0

    # ---------------------------------------------------------- notifications
    def queue_notification(self, chat_id: int, text: str, task_id: Optional[int] = None) -> int:
        with self.tx() as c:
            return c.execute("INSERT INTO notifications(chat_id, text, task_id, created_at) VALUES (?, ?, ?, ?)",
                             (chat_id, text, task_id, utcnow().isoformat())).lastrowid

    def pending_notifications(self) -> list[sqlite3.Row]:
        return self.conn.execute("SELECT * FROM notifications WHERE sent_at IS NULL ORDER BY id").fetchall()

    def mark_notification_sent(self, notification_id: int) -> None:
        with self.tx() as c:
            c.execute("UPDATE notifications SET sent_at = ? WHERE id = ?", (utcnow().isoformat(), notification_id))

    # ------------------------------------------------------------------- undo
    def add_undo(self, kind: str, task_id: int, data: dict, actor: Optional[str]) -> int:
        with self.tx() as c:
            return c.execute("INSERT INTO undo(at, actor, kind, task_id, data) VALUES (?, ?, ?, ?, ?)",
                             (utcnow().isoformat(), actor, kind, task_id, json.dumps(data))).lastrowid

    def get_undo(self, undo_id: int) -> Optional[sqlite3.Row]:
        return self.conn.execute("SELECT * FROM undo WHERE id = ?", (undo_id,)).fetchone()

    def last_undo(self, actor: str) -> Optional[sqlite3.Row]:
        return self.conn.execute("SELECT * FROM undo WHERE actor = ? AND done_at IS NULL ORDER BY id DESC LIMIT 1",
                                 (actor,)).fetchone()

    def mark_undone(self, undo_id: int) -> None:
        with self.tx() as c:
            c.execute("UPDATE undo SET done_at = ? WHERE id = ?", (utcnow().isoformat(), undo_id))

    # --------------------------------------------------------------- activity
    def activity(self, *, actor: Optional[str] = None, project_id: Optional[int] = None,
                 action: Optional[str] = None, since: Optional[datetime] = None, until: Optional[datetime] = None,
                 limit: int = 200) -> list[sqlite3.Row]:
        where, params = [], []
        if actor:
            where.append("h.actor LIKE ?")
            params.append(f"{actor}%")
        if project_id:
            where.append("t.project_id = ?")
            params.append(project_id)
        if action:
            where.append("h.action LIKE ?")
            params.append(f"{action}%")
        if since:
            where.append("h.at >= ?")
            params.append(since.isoformat())
        if until:
            where.append("h.at < ?")
            params.append(until.isoformat())
        sql = """SELECT h.*, t.title, t.deleted_at, p.name AS project_name FROM history h
                 JOIN tasks t ON t.id = h.task_id LEFT JOIN projects p ON p.id = t.project_id"""
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += f" ORDER BY h.id DESC LIMIT {int(limit)}"
        return self.conn.execute(sql, params).fetchall()

    def activity_actors(self) -> list[str]:
        rows = self.conn.execute("SELECT DISTINCT actor FROM history WHERE actor IS NOT NULL ORDER BY actor")
        return [r[0] for r in rows]

    def completions(self, owner_id: int, since: datetime) -> list[datetime]:
        """Completion times of the owner's tasks since `since` (for goals and streaks)."""
        rows = self.conn.execute(
            "SELECT completed_at FROM tasks WHERE owner_id = ? AND status = 5 AND completed_at >= ? "
            "AND deleted_at IS NULL AND is_info = 0", (owner_id, since.isoformat()))
        return [datetime.fromisoformat(r[0]) for r in rows]
