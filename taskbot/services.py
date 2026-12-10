"""Business logic, independent of Telegram."""

from __future__ import annotations

import contextvars
import csv
import io
import json
import logging
import re
import sqlite3
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, time, timedelta, timezone
from html import escape
from typing import Optional

from . import capture

from .config import Config
from .db import Database, TaskFilter
from .models import (
    CLOSED_STATUSES,
    HIGH_PRIORITIES,
    OPEN_STATUSES,
    Priority,
    Reminder,
    Status,
    Task,
)
from .parsing import (
    ParseError,
    format_date,
    format_offset,
    is_drive_url,
    next_occurrence,
    normalize_tag,
    parse_date,
    parse_priority,
    parse_recurrence,
    parse_reminder,
    parse_status,
    parse_time,
)

# Telegram user id of whoever is acting (set by the bot per update and by the web app per request), so
# notifications are not sent to the person who made the change.
ACTOR_ID: contextvars.ContextVar[Optional[int]] = contextvars.ContextVar("actor_id", default=None)
UNDO_KEEP_DAYS = 30  # deleted tasks can be brought back for this long

log = logging.getLogger(__name__)

EDITABLE_FIELDS = (
    "title",
    "description",
    "priority",
    "status",
    "owner",
    "deadline",
    "project",
    "feature",
    "folder",
    "tags",
    "recurrence",
    "parent",
    "time",
)

# Accepted alternative names for fields in /set and multi-field edits
FIELD_ALIASES = {
    "name": "title",
    "desc": "description",
    "prio": "priority",
    "due": "deadline",
    "date": "deadline",
    "tag": "tags",
    "repeat": "recurrence",
    "owner": "owner",
    "due_time": "time",
    "at": "time",
}

# Order in which a multi-field edit is applied
APPLY_ORDER = (
    "title",
    "description",
    "priority",
    "owner",
    "folder",
    "tags",
    "deadline",
    "time",
    "project",
    "feature",
    "parent",
    "recurrence",
    "status",
)

QUADRANTS = {
    "Q1": ("🔥 Do first", "Urgent & Important"),
    "Q2": ("📅 Schedule", "Important, not urgent"),
    "Q3": ("🤝 Delegate", "Urgent, not important"),
    "Q4": ("🗑 Eliminate", "Neither urgent nor important"),
}


# Saved filters installed on the first start (the analysis document's suggestions)
DEFAULT_FILTERS = (
    ("My next 7 days", "owner: me & (overdue | next 7 days)"),
    ("Waiting on others", "status: waiting"),
    ("Critical without a date", "p0 & no date"),
    ("Matrix as lists", "urgent & important, important & !urgent, urgent & !important, !urgent & !important"),
)

IMPORT_COLUMNS = ("title", "priority", "status", "owner", "deadline", "project", "feature", "folder", "parent",
                  "tags", "recurrence", "links", "due_time", "description")


class ServiceError(Exception):
    """A user-facing error."""


@dataclass
class Draft:
    """A task that has not been created yet (waiting for confirmation)."""

    title: str
    priority: int
    owner: str
    deadline: Optional[str]  # ISO date
    status: int
    project: str
    feature: Optional[str] = None
    folder: Optional[str] = None
    description: Optional[str] = None
    tags: list[str] = field(default_factory=list)
    urls: list[str] = field(default_factory=list)
    attachment: Optional[dict] = None
    parent_id: Optional[int] = None
    due_time: Optional[str] = None
    recurrence: Optional[str] = None
    reminders: list[str] = field(default_factory=list)
    understood: list[list[str]] = field(default_factory=list)  # [label, value] read from the text
    unknown: list[list[str]] = field(default_factory=list)  # [kind, name] not found
    warnings: list[str] = field(default_factory=list)  # filled when created

    @property
    def deadline_date(self) -> Optional[date]:
        return date.fromisoformat(self.deadline) if self.deadline else None

    def to_dict(self) -> dict:
        return asdict(self)


class TaskService:
    def __init__(self, db: Database, config: Config):
        self.db = db
        self.cfg = config
        self.last_undo: Optional[int] = None  # id of the last undoable change made through this service
        db.seed(config.default_owner, config.default_project)
        if not db.get_setting("default_filters"):
            for name, query in DEFAULT_FILTERS:
                db.save_filter(name, query)
            db.set_setting("default_filters", "1")

    # ---------------------------------------------------------------- time
    def now(self) -> datetime:
        return datetime.now(timezone.utc)

    def today(self) -> date:
        return self.now().astimezone(self.cfg.timezone).date()

    # --------------------------------------------------------------- drafts
    def new_draft(
        self,
        title: str,
        urls: Optional[list[str]] = None,
        attachment: Optional[dict] = None,
        tags: Optional[list[str]] = None,
        parent_id: Optional[int] = None,
    ) -> Draft:
        project = self.default_project_name()
        feature = None
        if parent_id is not None:
            parent = self.require_task(parent_id)
            project = parent.project or project
            feature = parent.feature
        return Draft(
            title=(title or "Untitled task").strip()[:500],
            priority=int(Priority.UNDEFINED),
            owner=self.cfg.default_owner,
            deadline=(self.today() + timedelta(days=self.cfg.default_deadline_days)).isoformat(),
            status=int(Status.TO_START),
            project=project,
            feature=feature,
            tags=list(dict.fromkeys(tags or [])),
            urls=list(dict.fromkeys(urls or [])),
            attachment=attachment,
            parent_id=parent_id,
        )

    def capture_names(self) -> dict:
        features: dict[str, list[str]] = {}
        for f in self.db.list_features():
            features.setdefault(f["project_name"], []).append(f["name"])
        return {"owners": [o["name"] for o in self.db.list_owners()],
                "projects": [p["name"] for p in self.db.list_projects()],
                "features": features, "folders": [f["name"] for f in self.db.list_folders()]}

    def capture_draft(self, text: str, urls: Optional[list[str]] = None, attachment: Optional[dict] = None,
                      parent_id: Optional[int] = None, default_title: str = "") -> Draft:
        """A draft from text typed "like you say it" (see capture.py): the tokens fill the fields."""
        cap = capture.parse_capture(text or "", self.today(), **self.capture_names())
        title = cap.title or default_title or re.sub(r"\s+", " ", text or "").strip() or "Untitled task"
        draft = self.new_draft(title[:500], urls=urls, attachment=attachment,
                               tags=cap.tags, parent_id=parent_id)
        if cap.deadline is capture.NO_DATE:
            draft.deadline = None
        elif cap.deadline is not None:
            draft.deadline = cap.deadline.isoformat()
        draft.due_time = cap.due_time
        draft.recurrence = cap.recurrence
        if cap.priority is not None:
            draft.priority = cap.priority
        if cap.owner:
            draft.owner = cap.owner
        if cap.project:
            draft.project, draft.feature = cap.project, cap.feature
        if cap.folder:
            draft.folder = cap.folder
        draft.reminders = list(cap.reminders)
        draft.understood = [list(p) for p in cap.parts]
        draft.unknown = [list(u) for u in cap.unknown]
        return draft

    def set_draft_field(self, draft: Draft, name: str, value: str) -> None:
        """Validate and set a draft field from user text."""
        if name == "title":
            if not value.strip():
                raise ServiceError("Title cannot be empty")
            draft.title = value.strip()[:500]
        elif name == "description":
            draft.description = value.strip() or None
        elif name == "priority":
            draft.priority = int(self._parse(parse_priority, value))
        elif name == "status":
            draft.status = int(self._parse(parse_status, value))
        elif name == "owner":
            draft.owner = self._require_owner(value)["name"]
        elif name == "deadline":
            d = self._parse(parse_date, value, self.today())
            draft.deadline = d.isoformat() if d else None
        elif name == "project":
            proj = self._require_project(value)
            if proj["name"] != draft.project:
                draft.feature = None
            draft.project = proj["name"]
        elif name == "feature":
            if value.strip().lower() in ("", "none", "-"):
                draft.feature = None
            else:
                proj = self._require_project(draft.project)
                draft.feature = self._require_feature(proj, value)["name"]
        elif name == "folder":
            draft.folder = None if value.strip().lower() in ("", "none", "-") else self._require_folder(value)["name"]
        elif name == "tags":
            draft.tags = [t for t in (normalize_tag(x) for x in value.replace(",", " ").split()) if t]
        elif name in ("time", "due_time"):
            draft.due_time = self._parse(parse_time, value)
        elif name in ("recurrence", "repeat"):
            draft.recurrence = self._parse(parse_recurrence, value)
        else:
            raise ServiceError(f"Field '{name}' cannot be set on a new task")

    def create_from_draft(self, draft: Draft, chat_id: Optional[int], user_id: Optional[int], actor: str) -> Task:
        owner = self._require_owner(draft.owner)
        project = self._require_project(draft.project)
        feature = self._require_feature(project, draft.feature) if draft.feature else None
        folder = self._require_folder(draft.folder) if draft.folder else None
        task_id = self.db.create_task(
            draft.title,
            priority=Priority(draft.priority),
            status=Status(draft.status),
            owner_id=owner["id"],
            deadline=draft.deadline_date,
            project_id=project["id"],
            feature_id=feature["id"] if feature else None,
            folder_id=folder["id"] if folder else None,
            parent_id=draft.parent_id,
            description=draft.description,
            chat_id=chat_id,
            created_by=user_id,
            due_time=draft.due_time if draft.deadline else None,
            recurrence=draft.recurrence if draft.deadline else None,
        )
        if draft.recurrence and not draft.deadline:
            draft.warnings.append("the repeat needs a deadline, so it was not set")
        if draft.tags:
            self.db.set_tags(task_id, draft.tags)
        for i, url in enumerate(draft.urls):
            kind = "drive" if is_drive_url(url) else ("source" if i == 0 else "other")
            self.db.add_link(task_id, url, kind)
        if draft.attachment:
            a = draft.attachment
            self.db.add_attachment(task_id, a["file_id"], a["kind"], a.get("file_name"), a.get("mime_type"))
        self.db.log(task_id, actor, "created")
        for spec in draft.reminders:
            try:
                self.add_reminder(task_id, spec, actor)
            except ServiceError as exc:
                draft.warnings.append(f"reminder {spec}: {exc}")
        task = self.require_task(task_id)
        self.notify_assigned(task, actor)
        return task

    # --------------------------------------------------------------- lookups
    def default_project_name(self) -> str:
        return self.db.default_project()["name"]

    def require_task(self, task_id: int) -> Task:
        task = self.db.get_task(task_id)
        if not task:
            raise ServiceError(f"Task #{task_id} not found")
        return task

    def _require_owner(self, name: str) -> sqlite3.Row:
        row = self.db.get_owner(name.strip())
        if not row:
            names = ", ".join(o["name"] for o in self.db.list_owners())
            raise ServiceError(f"Unknown owner '{name}'. Known owners: {names}. Add one with /owner add <name>")
        return row

    def _require_project(self, name: str) -> sqlite3.Row:
        row = self.db.get_project(name.strip())
        if not row:
            raise ServiceError(f"Unknown project '{name}'. Create it with /project add <name>")
        return row

    def _require_feature(self, project: sqlite3.Row, name: str) -> sqlite3.Row:
        row = self.db.get_feature(project["id"], name.strip())
        if not row:
            raise ServiceError(
                f"Feature '{name}' not found in project '{project['name']}'. "
                f"Create it with /feature add {project['name']} | {name}"
            )
        return row

    def _require_folder(self, name: str) -> sqlite3.Row:
        row = self.db.get_folder(name.strip())
        if not row:
            raise ServiceError(f"Unknown folder '{name}'. Create it with /folder add <name>")
        return row

    @staticmethod
    def _parse(fn, *args):
        try:
            return fn(*args)
        except ParseError as exc:
            raise ServiceError(str(exc)) from exc

    # --------------------------------------------------------------- editing
    def set_field(self, task_id: int, name: str, value: str, actor: str) -> tuple[Task, list[Task]]:
        """Set a field from user text. Returns (task, newly spawned recurring tasks)."""
        task = self.require_task(task_id)
        spawned: list[Task] = []
        name = name.lower()
        if name == "title":
            if not value.strip():
                raise ServiceError("Title cannot be empty")
            self.db.update_task(task_id, title=value.strip()[:500])
        elif name in ("description", "desc"):
            name = "description"
            self.db.update_task(task_id, description=value.strip() or None)
        elif name == "priority":
            self.db.update_task(task_id, priority=self._parse(parse_priority, value))
        elif name == "status":
            spawned = self.set_status(task_id, self._parse(parse_status, value), actor, log=False)
        elif name == "owner":
            owner = self._require_owner(value)
            self.db.update_task(task_id, owner_id=owner["id"])
            if (task.owner or "").lower() != owner["name"].lower():
                self.notify_assigned(self.require_task(task_id), actor)
        elif name == "deadline":
            d = self._parse(parse_date, value, self.today())
            self.db.update_task(task_id, deadline=d, **({} if d else {"due_time": None}))
            self.db.reset_relative_reminders(task_id)
        elif name in ("time", "due_time"):
            name = "time"
            t = self._parse(parse_time, value)
            if t and not self.require_task(task_id).deadline:
                raise ServiceError("A due time needs a deadline")
            self.db.update_task(task_id, due_time=t)
            self.db.reset_relative_reminders(task_id)
        elif name == "project":
            self.move(task_id, value, None, actor, log=False)
        elif name == "feature":
            project = task.project or self.default_project_name()
            feature = None if value.strip().lower() in ("", "none", "-") else value
            self.move(task_id, project, feature, actor, log=False)
        elif name == "folder":
            folder = None if value.strip().lower() in ("", "none", "-") else self._require_folder(value)["id"]
            self.db.update_task(task_id, folder_id=folder)
        elif name == "tags":
            self.db.set_tags(task_id, [t for t in (normalize_tag(x) for x in value.replace(",", " ").split()) if t])
        elif name in ("recurrence", "repeat"):
            name = "recurrence"
            rec = self._parse(parse_recurrence, value)
            if rec and not task.deadline:
                raise ServiceError("A recurring task needs a deadline")
            self.db.update_task(task_id, recurrence=rec)
        elif name == "parent":
            self.set_parent(task_id, value, actor, log=False)
        else:
            raise ServiceError(f"Unknown field '{name}'. Editable: {', '.join(EDITABLE_FIELDS)}")
        self.db.log(task_id, actor, f"{name} → {value.strip() or '(empty)'}")
        return self.require_task(task_id), spawned

    def validate_fields(self, task: Task, fields: dict[str, str]) -> dict[str, str]:
        """Check every value without writing anything. Returns the fields with canonical names.

        Raises ServiceError listing all the problems found.
        """
        canonical: dict[str, str] = {}
        for raw_name, value in fields.items():
            name = FIELD_ALIASES.get(raw_name.lower().strip(), raw_name.lower().strip())
            if name in canonical:
                raise ServiceError(f"Field '{name}' given twice")
            canonical[name] = value
        errors = []
        project_name = canonical.get("project", task.project or self.default_project_name())
        new_deadline = task.deadline
        for name, value in canonical.items():
            try:
                none = value.strip().lower() in ("", "none", "-")
                if name not in EDITABLE_FIELDS:
                    raise ServiceError(f"unknown field (editable: {', '.join(EDITABLE_FIELDS)})")
                if name == "title" and not value.strip():
                    raise ServiceError("cannot be empty")
                elif name == "priority":
                    self._parse(parse_priority, value)
                elif name == "status":
                    self._parse(parse_status, value)
                elif name == "owner":
                    self._require_owner(value)
                elif name == "deadline":
                    new_deadline = self._parse(parse_date, value, self.today())
                elif name == "time":
                    self._parse(parse_time, value)
                elif name == "project":
                    self._require_project(value)
                elif name == "feature" and not none:
                    proj = self.db.get_project(project_name.strip())
                    if proj:  # an unknown project is already reported on its own
                        self._require_feature(proj, value)
                elif name == "folder" and not none:
                    self._require_folder(value)
                elif name == "parent" and not none:
                    v = value.strip().lstrip("#")
                    if not v.isdigit():
                        raise ServiceError("must be a task id or 'none'")
                    pid = int(v)
                    if pid == task.id or pid in {t.id for t in self._descendants(task.id)}:
                        raise ServiceError("a task cannot be a subtask of itself or of its own subtasks")
                    self.require_task(pid)
            except ServiceError as exc:
                errors.append(f"• {name}: {exc}")
        if "time" in canonical and not new_deadline:
            try:
                if self._parse(parse_time, canonical["time"]):
                    errors.append("• time: a due time needs a deadline")
            except ServiceError:
                pass
        if "recurrence" in canonical:
            try:
                if self._parse(parse_recurrence, canonical["recurrence"]) and not new_deadline:
                    errors.append("• recurrence: a recurring task needs a deadline")
            except ServiceError as exc:
                errors.append(f"• recurrence: {exc}")
        if errors:
            raise ServiceError("Nothing was changed:\n" + "\n".join(errors))
        return canonical

    def set_fields(self, task_id: int, fields: dict[str, str], actor: str) -> tuple[Task, list[Task]]:
        """Change several fields at once. All values are validated first: either all change or none."""
        if not fields:
            raise ServiceError("No fields given. Example: priority=1 owner=PNC deadline=30/11/2026")
        task = self.require_task(task_id)
        canonical = self.validate_fields(task, fields)
        spawned: list[Task] = []
        # project before feature, deadline before recurrence, status last (it may spawn a recurrence)
        for name in sorted(canonical, key=lambda n: APPLY_ORDER.index(n)):
            _, new = self.set_field(task_id, name, canonical[name], actor)
            spawned += new
        return self.require_task(task_id), spawned

    # ---------------------------------------------------------------- rename
    def _check_new_name(self, new: str) -> str:
        new = new.strip()
        if not new:
            raise ServiceError("The new name cannot be empty")
        if len(new) > 100:
            raise ServiceError("The new name is too long (max 100 characters)")
        return new

    def rename_project(self, project_id: int, new: str) -> tuple[str, str]:
        new = self._check_new_name(new)
        proj = self.db.get_project_by_id(project_id)
        if not proj:
            raise ServiceError("Project not found")
        other = self.db.get_project(new)
        if other and other["id"] != project_id:
            raise ServiceError(f"A project named '{other['name']}' already exists")
        self.db.rename_project(project_id, new)
        return proj["name"], new

    def rename_feature(self, feature_id: int, new: str) -> tuple[str, str]:
        new = self._check_new_name(new)
        feat = self.db.get_feature_by_id(feature_id)
        if not feat:
            raise ServiceError("Feature not found")
        other = self.db.get_feature(feat["project_id"], new)
        if other and other["id"] != feature_id:
            raise ServiceError(f"This project already has a feature named '{other['name']}'")
        self.db.rename_feature(feature_id, new)
        return feat["name"], new

    def rename_folder(self, folder_id: int, new: str) -> tuple[str, str]:
        new = self._check_new_name(new)
        folder = self.db.get_folder_by_id(folder_id)
        if not folder:
            raise ServiceError("Folder not found")
        other = self.db.get_folder(new)
        if other and other["id"] != folder_id:
            raise ServiceError(f"A folder named '{other['name']}' already exists")
        self.db.rename_folder(folder_id, new)
        return folder["name"], new

    def set_status(self, task_id: int, status: Status, actor: str, log: bool = True) -> list[Task]:
        task = self.require_task(task_id)
        if task.is_info:
            raise ServiceError("This is an information item: it has no status")
        completed_at = self.now() if status == Status.COMPLETED else None
        self.db.update_task(task_id, status=status, completed_at=completed_at)
        if log:
            self.db.log(task_id, actor, f"status → {status.label}")
        spawned = []
        if status == Status.COMPLETED and task.status != Status.COMPLETED and task.recurrence and task.deadline:
            spawned.append(self._spawn_next_occurrence(task, actor))
        if status != task.status:
            self.last_undo = self.db.add_undo("status", task_id, {
                "status": int(task.status), "completed_at": task.completed_at.isoformat() if task.completed_at else None,
                "recurrence": task.recurrence, "spawned": [t.id for t in spawned]}, actor)
            self.notify_status(self.require_task(task_id), task.status, actor)
        return spawned

    def _spawn_next_occurrence(self, task: Task, actor: str) -> Task:
        today = self.today()
        new_deadline = next_occurrence(task.deadline, task.recurrence, done_on=today)
        while new_deadline < today:
            new_deadline = next_occurrence(new_deadline, task.recurrence)
        owner = self.db.get_owner(task.owner) if task.owner else None
        new_id = self.db.create_task(
            task.title,
            priority=task.priority,
            status=Status.TO_START,
            owner_id=owner["id"] if owner else None,
            deadline=new_deadline,
            project_id=task.project_id,
            feature_id=task.feature_id,
            folder_id=task.folder_id,
            parent_id=task.parent_id,
            description=task.description,
            recurrence=task.recurrence,
            chat_id=task.chat_id,
            created_by=task.created_by,
            due_time=task.due_time,
            template_id=task.template_id,
        )
        self.db.set_tags(new_id, task.tags)
        for sub in self.db.subtasks(task.id):  # checklists come back unticked on the next occurrence
            sub_owner = self.db.get_owner(sub.owner) if sub.owner else None
            self.db.create_task(sub.title, priority=sub.priority, owner_id=sub_owner["id"] if sub_owner else None,
                                deadline=new_deadline if sub.deadline else None, project_id=sub.project_id,
                                feature_id=sub.feature_id, folder_id=sub.folder_id, parent_id=new_id,
                                description=sub.description, chat_id=sub.chat_id, created_by=sub.created_by,
                                is_info=sub.is_info)
        for link in self.db.links(task.id):
            self.db.add_link(new_id, link.url, link.kind, link.title)
        for rem in self.db.reminders(task.id):
            if rem.is_relative:
                self.db.add_reminder(new_id, offset_minutes=rem.offset_minutes)
        # the recurrence moves to the new occurrence
        self.db.update_task(task.id, recurrence=None)
        self.db.log(new_id, actor, f"created as next occurrence of #{task.id}")
        return self.require_task(new_id)

    def move(
        self, task_id: int, project_name: Optional[str], feature_name: Optional[str], actor: str, log: bool = True
    ) -> Task:
        """Move a task (and its subtasks) under another project and/or feature."""
        task = self.require_task(task_id)
        project = self._require_project(project_name) if project_name else self._require_project(
            task.project or self.default_project_name()
        )
        feature = self._require_feature(project, feature_name) if feature_name else None
        ids = [task_id] + [t.id for t in self._descendants(task_id)]
        before = {tid: [t.project_id, t.feature_id] for tid in ids if (t := self.db.get_task(tid))}
        for tid in ids:
            self.db.update_task(tid, project_id=project["id"], feature_id=feature["id"] if feature else None)
        if log:
            self.last_undo = self.db.add_undo("move", task_id, {"before": before}, actor)
        if log:
            dest = project["name"] + (f" / {feature['name']}" if feature else "")
            self.db.log(task_id, actor, f"moved to {dest}")
        return self.require_task(task_id)

    def set_parent(self, task_id: int, value: str, actor: str, log: bool = True) -> Task:
        task = self.require_task(task_id)
        v = value.strip().lstrip("#").lower()
        if v in ("", "none", "-", "0"):
            self.db.update_task(task_id, parent_id=None)
        else:
            if not v.isdigit():
                raise ServiceError("Parent must be a task id or 'none'")
            parent_id = int(v)
            if parent_id == task_id or parent_id in {t.id for t in self._descendants(task_id)}:
                raise ServiceError("A task cannot be a subtask of itself or of its own subtasks")
            parent = self.require_task(parent_id)
            self.db.update_task(task_id, parent_id=parent_id)
            if parent.project_id != task.project_id or parent.feature_id != task.feature_id:
                self.move(task_id, parent.project, parent.feature, actor, log=False)
        if log:
            self.db.log(task_id, actor, f"parent → {value}")
        return self.require_task(task_id)

    def _descendants(self, task_id: int) -> list[Task]:
        out, stack = [], [task_id]
        while stack:
            for child in self.db.subtasks(stack.pop()):
                out.append(child)
                stack.append(child.id)
        return out

    def edit_tags(self, task_id: int, add: list[str], remove: list[str], actor: str) -> Task:
        self.require_task(task_id)
        if add:
            self.db.add_tags(task_id, add)
        if remove:
            self.db.remove_tags(task_id, remove)
        parts = [f"+{t}" for t in add] + [f"-{t}" for t in remove]
        self.db.log(task_id, actor, "tags " + " ".join(parts))
        return self.require_task(task_id)

    def add_drive_link(self, task_id: int, url: str, actor: str, title: Optional[str] = None) -> int:
        self.require_task(task_id)
        if not is_drive_url(url):
            raise ServiceError("This is not a Google Drive/Docs link (drive.google.com or docs.google.com)")
        link_id = self.db.add_link(task_id, url, "drive", title)
        self.db.log(task_id, actor, "Drive link added")
        return link_id

    def add_link(self, task_id: int, url: str, actor: str) -> int:
        self.require_task(task_id)
        link_id = self.db.add_link(task_id, url, "drive" if is_drive_url(url) else "other")
        self.db.log(task_id, actor, "link added")
        return link_id

    def add_attachment(self, task_id: int, attachment: dict, actor: str) -> int:
        self.require_task(task_id)
        att_id = self.db.add_attachment(
            task_id, attachment["file_id"], attachment["kind"], attachment.get("file_name"), attachment.get("mime_type")
        )
        self.db.log(task_id, actor, f"attachment added: {attachment.get('file_name') or attachment['kind']}")
        return att_id

    def add_subtask(self, parent_id: int, title: str, chat_id: Optional[int], user_id: Optional[int], actor: str):
        draft = self.new_draft(title, parent_id=parent_id)
        parent = self.require_task(parent_id)
        draft.owner = parent.owner or draft.owner
        draft.deadline = parent.deadline.isoformat() if parent.deadline else draft.deadline
        return self.create_from_draft(draft, chat_id, user_id, actor)

    def delete_task(self, task_id: int, actor: str = "system") -> int:
        """Delete a task and its subtasks. They are kept UNDO_KEEP_DAYS days so it can be undone; returns the
        undo id."""
        self.require_task(task_id)
        ids = [task_id] + [t.id for t in self._descendants(task_id)]
        self.db.soft_delete(ids, self.now())
        self.db.log(task_id, actor, "deleted")
        self.last_undo = self.db.add_undo("delete", task_id, {"ids": ids}, actor)
        return self.last_undo

    def undo(self, undo_id: int, actor: str) -> str:
        """Reverse a completion/status change, a move or a deletion. Returns what was done."""
        row = self.db.get_undo(undo_id)
        if not row or row["done_at"]:
            raise ServiceError("Nothing to undo (it was already undone or has expired)")
        data, task_id = json.loads(row["data"]), row["task_id"]
        if row["kind"] == "delete":
            self.db.restore(data["ids"])
            msg = f"#{task_id} restored"
        elif row["kind"] == "status":
            task = self.db.get_task(task_id)
            if not task:
                raise ServiceError(f"Task #{task_id} no longer exists")
            self.db.update_task(task_id, status=Status(data["status"]),
                                completed_at=datetime.fromisoformat(data["completed_at"]) if data["completed_at"] else None,
                                recurrence=data["recurrence"])
            spawned = [i for i in data.get("spawned", []) if self.db.get_task(i)]
            if spawned:
                self.db.soft_delete(spawned + [t.id for i in spawned for t in self._descendants(i)], self.now())
            msg = f"#{task_id} back to {Status(data['status']).label}"
        elif row["kind"] == "move":
            for tid, (pid, fid) in data["before"].items():
                if self.db.get_task(int(tid)):
                    self.db.update_task(int(tid), project_id=pid, feature_id=fid)
            msg = f"#{task_id} moved back"
        else:
            raise ServiceError("Unknown undo")
        self.db.mark_undone(undo_id)
        self.db.log(task_id, actor, f"undo: {msg}")
        return msg

    def purge_deleted(self) -> int:
        return self.db.purge_deleted(self.now() - timedelta(days=UNDO_KEEP_DAYS))

    # ------------------------------------------------------------- reminders
    def add_reminder(self, task_id: int, spec: str, actor: str) -> Reminder:
        task = self.require_task(task_id)
        kind, value = self._parse(parse_reminder, spec, self.now(), self.cfg.timezone, self.cfg.deadline_time)
        if kind == "rel":
            if not task.deadline:
                raise ServiceError("Relative reminders (e.g. -1d) need a deadline. Set one or use an absolute date.")
            rid = self.db.add_reminder(task_id, offset_minutes=value)
        else:
            if value <= self.now():
                raise ServiceError("That reminder time is in the past")
            rid = self.db.add_reminder(task_id, at=value)
        rem = next(r for r in self.db.reminders(task_id) if r.id == rid)
        self.db.log(task_id, actor, f"reminder added: {self.describe_reminder(rem, task)}")
        return rem

    def reminder_fire_time(self, rem: Reminder, task: Task) -> Optional[datetime]:
        if rem.at:
            return rem.at
        if task.deadline is None:
            return None
        return self.due_datetime(task) - timedelta(minutes=rem.offset_minutes)

    def due_datetime(self, task: Task) -> Optional[datetime]:
        """Deadline day at its due time (or at TASKBOT_DEADLINE_TIME when it has none)."""
        if task.deadline is None:
            return None
        t = time.fromisoformat(task.due_time) if task.due_time else self.cfg.deadline_time
        return datetime.combine(task.deadline, t, tzinfo=self.cfg.timezone)

    def describe_reminder(self, rem: Reminder, task: Task) -> str:
        fire = self.reminder_fire_time(rem, task)
        when = fire.astimezone(self.cfg.timezone).strftime("%d/%m/%Y %H:%M") if fire else "no deadline"
        if rem.is_relative:
            return f"{format_offset(rem.offset_minutes)} before deadline ({when})"
        return when

    def due_reminders(self) -> list[tuple[Reminder, Task]]:
        now = self.now()
        due = []
        for rem in self.db.pending_reminders():
            task = self.db.get_task(rem.task_id)
            if not task:
                continue
            fire = self.reminder_fire_time(rem, task)
            if fire is not None and fire <= now:
                due.append((rem, task))
        return due

    def reminder_recipients(self, task: Task) -> set[int]:
        recipients = set()
        if task.chat_id:
            recipients.add(task.chat_id)
        if task.owner:
            owner = self.db.get_owner(task.owner)
            if owner and owner["telegram_user_id"]:
                recipients.add(owner["telegram_user_id"])
        return recipients

    # ----------------------------------------------------------------- views
    def week_range(self, offset_weeks: int = 0) -> tuple[date, date]:
        today = self.today()
        start = today - timedelta(days=today.weekday()) + timedelta(weeks=offset_weeks)
        return start, start + timedelta(days=6)

    def tasks_between(self, start: date, end: date, include_closed: bool = False) -> list[Task]:
        statuses = None if include_closed else list(OPEN_STATUSES)
        return self.db.find_tasks(TaskFilter(statuses=statuses, deadline_from=start, deadline_to=end))

    def overdue(self) -> list[Task]:
        return self.db.find_tasks(
            TaskFilter(statuses=list(OPEN_STATUSES), deadline_to=self.today() - timedelta(days=1), exclude_info=True)
        )

    def high_priority_open(self) -> list[Task]:
        """Point 9: priority 0/1 with status in 0,1,2,4."""
        return self.db.find_tasks(TaskFilter(priorities=list(HIGH_PRIORITIES), statuses=list(OPEN_STATUSES),
                                             exclude_info=True))

    def is_urgent(self, task: Task) -> bool:
        return task.deadline is not None and task.deadline <= self.today() + timedelta(days=self.cfg.urgent_days)

    @staticmethod
    def is_important(task: Task) -> bool:
        return task.priority in HIGH_PRIORITIES

    def eisenhower(self) -> dict[str, list[Task]]:
        matrix: dict[str, list[Task]] = {q: [] for q in QUADRANTS}
        for task in self.db.find_tasks(TaskFilter(statuses=list(OPEN_STATUSES), exclude_info=True)):
            urgent, important = self.is_urgent(task), self.is_important(task)
            q = "Q1" if urgent and important else "Q2" if important else "Q3" if urgent else "Q4"
            matrix[q].append(task)
        return matrix

    def month_counts(self, year: int, month: int) -> dict[date, int]:
        start = date(year, month, 1)
        end = date(year + (month == 12), month % 12 + 1, 1) - timedelta(days=1)
        return self.db.deadline_counts(start, end, list(OPEN_STATUSES))

    def stats(self) -> dict:
        all_tasks = self.db.find_tasks(TaskFilter(exclude_info=True))
        today = self.today()
        by_status = {s: 0 for s in Status}
        for t in all_tasks:
            by_status[t.status] += 1
        week_start, week_end = self.week_range()
        return {
            "total": len(all_tasks),
            "by_status": by_status,
            "overdue": sum(1 for t in all_tasks if t.status in OPEN_STATUSES and t.deadline and t.deadline < today),
            "open": sum(1 for t in all_tasks if t.status in OPEN_STATUSES),
            "completed_this_week": sum(
                1
                for t in all_tasks
                if t.status == Status.COMPLETED
                and t.completed_at
                and week_start <= t.completed_at.astimezone(self.cfg.timezone).date() <= week_end
            ),
        }

    # --------------------------------------------------------- notifications
    def _owner_settings(self, telegram_user_id: Optional[int]) -> Optional[sqlite3.Row]:
        return self.db.owner_by_user(telegram_user_id)

    def _notify(self, chat_id: Optional[int], text: str, task: Task, setting: str, default: bool = True) -> None:
        """Queue a Telegram message for `chat_id` unless it is the person acting or they turned it off.
        The bot sends the queue every minute, holding messages during the person's quiet hours."""
        if not chat_id or chat_id == ACTOR_ID.get():
            return
        owner = self._owner_settings(chat_id)
        if not (owner[setting] if owner is not None else default):
            return
        self.db.queue_notification(chat_id, text, task.id)

    def _task_ref(self, task: Task) -> str:
        return f"<b>#{task.id}</b> {escape(task.title)}"

    def notify_assigned(self, task: Task, actor: str) -> None:
        owner = self.db.get_owner(task.owner) if task.owner else None
        if owner and owner["telegram_user_id"]:
            self._notify(owner["telegram_user_id"], f"👤 {escape(actor)} assigned you {self._task_ref(task)}",
                         task, "notify_assigned")

    def notify_status(self, task: Task, old: Status, actor: str) -> None:
        if task.status == Status.COMPLETED and task.created_by:
            self._notify(task.created_by, f"✅ {escape(actor)} completed {self._task_ref(task)}", task,
                         "notify_completed")
        owner = self.db.get_owner(task.owner) if task.owner else None
        if owner and owner["telegram_user_id"] and owner["telegram_user_id"] != task.created_by:
            self._notify(owner["telegram_user_id"],
                         f"🔄 {escape(actor)} changed {self._task_ref(task)}: {old.label} → {task.status.label}",
                         task, "notify_status", default=False)

    def add_note(self, task_id: int, text: str, actor: str) -> list[str]:
        """Add a note; @Owner in it sends that owner a message. Returns the names mentioned."""
        task = self.require_task(task_id)
        text = text.strip()[:4000]
        if not text:
            raise ServiceError("Write the note first")
        self.db.add_note(task_id, text, actor)
        self.db.log(task_id, actor, "note added")
        mentioned = []
        owners = {o["name"].lower(): o for o in self.db.list_owners()}
        for raw in re.findall(r"(?<![\w@])@(\"[^\"]+\"|[\w.\-]+)", text):
            name = raw.strip('"').replace("_", " ").lower()
            owner = owners.get(name) or owners.get(raw.strip('"').lower())
            if owner and owner["name"] not in mentioned:
                mentioned.append(owner["name"])
                self._notify(owner["telegram_user_id"],
                             f"💬 {escape(actor)} mentioned you on {self._task_ref(task)}:\n{escape(text[:500])}",
                             task, "notify_mentions")
        return mentioned

    def in_quiet_hours(self, chat_id: int) -> bool:
        owner = self._owner_settings(chat_id)
        if owner is None or not owner["quiet_start"] or not owner["quiet_end"]:
            return False
        now = self.now().astimezone(self.cfg.timezone).time()
        start, end = time.fromisoformat(owner["quiet_start"]), time.fromisoformat(owner["quiet_end"])
        return start <= now < end if start < end else (now >= start or now < end)

    # ------------------------------------------------------------------ bulk
    BULK_ACTIONS = ("status", "priority", "owner", "deadline", "move", "tag", "untag", "delete")

    def bulk(self, ids: list[int], action: str, value: str, actor: str) -> tuple[int, list[str]]:
        """Apply one change to several tasks. Returns (how many changed, errors)."""
        if action not in self.BULK_ACTIONS:
            raise ServiceError(f"Unknown bulk action '{action}'")
        done, errors = 0, []
        for tid in ids:
            try:
                if action == "status":
                    self.set_status(tid, self._parse(parse_status, value), actor)
                elif action in ("priority", "owner", "deadline"):
                    self.set_field(tid, action, value, actor)
                elif action == "move":
                    project, _, feature = value.partition("/")
                    self.move(tid, project.strip(), feature.strip() or None, actor)
                elif action in ("tag", "untag"):
                    tags = [t for t in (normalize_tag(x) for x in value.replace(",", " ").split()) if t]
                    if not tags:
                        raise ServiceError("write the tag")
                    self.edit_tags(tid, tags if action == "tag" else [], tags if action == "untag" else [], actor)
                elif action == "delete":
                    if self.db.get_task(tid):  # may already be gone with its parent
                        self.delete_task(tid, actor)
                done += 1
            except ServiceError as exc:
                errors.append(f"#{tid}: {exc}")
        return done, errors

    def reorder(self, ordered_ids: list[int]) -> None:
        """Manual order: give the listed tasks consecutive positions, keeping them before the others."""
        self.db.set_positions([i for i in ordered_ids if self.db.get_task(i)])

    def set_info(self, task_id: int, info: bool, actor: str) -> Task:
        self.require_task(task_id)
        self.db.update_task(task_id, is_info=int(info))
        self.db.log(task_id, actor, "made an information item" if info else "made a task again")
        return self.require_task(task_id)

    # ---------------------------------------------------------- saved filters
    def filter_ctx(self, me_user_id: Optional[int]):
        from .query import Ctx

        me = self.db.owner_by_user(me_user_id)

        def feature_ids(name: str) -> list[int]:
            return [f["id"] for f in self.db.list_features() if f["name"].lower() == name.lower()]

        return Ctx(today=self.today(), urgent_days=self.cfg.urgent_days, me_owner=me["name"] if me else None,
                   project_id=lambda n: (r := self.db.get_project(n)) and r["id"],
                   feature_ids=feature_ids, folder_id=lambda n: (r := self.db.get_folder(n)) and r["id"],
                   owner_exists=lambda n: self.db.get_owner(n) is not None, has_fts=self.db.has_fts)

    def run_filter(self, query: str, me_user_id: Optional[int], order: str = "deadline") -> list[tuple[str, list[Task]]]:
        """Run a filter query: [(list label, tasks)], one per comma-separated list."""
        from .query import QueryError, compile_query

        try:
            compiled = compile_query(query, self.filter_ctx(me_user_id))
        except QueryError as exc:
            raise ServiceError(str(exc)) from exc
        return [(c.label, self.db.find_tasks(TaskFilter(statuses=None, where_sql=c.sql, where_params=c.params,
                                                        order=order))) for c in compiled]

    def check_filter(self, query: str, me_user_id: Optional[int]) -> None:
        self.run_filter(query, me_user_id)

    # --------------------------------------------------------------- upcoming
    def upcoming(self, days: int = 14) -> tuple[list[Task], list[tuple[date, list[Task]]]]:
        """(overdue tasks, [(day, tasks due that day)] for the next `days` days, today included)."""
        today = self.today()
        tasks = self.db.find_tasks(TaskFilter(statuses=list(OPEN_STATUSES), deadline_from=today,
                                              deadline_to=today + timedelta(days=days - 1)))
        by_day: dict[date, list[Task]] = {today + timedelta(days=i): [] for i in range(days)}
        for t in tasks:
            by_day[t.deadline].append(t)
        return self.overdue(), list(by_day.items())

    # ----------------------------------------------------------------- import
    def import_csv(self, data: bytes, actor: str, dry_run: bool = True) -> dict:
        """Import tasks from the CSV that /export writes (";" separated; "," also accepted).

        Missing owners, projects, features and folders are created. A row's `parent` refers to the `id`
        column of another row in the same file. With dry_run nothing is written: the report says what would be.
        """
        try:
            text = data.decode("utf-8-sig")
        except UnicodeDecodeError:
            text = data.decode("latin-1")
        sample = text[:2000]
        delimiter = ";" if sample.count(";") >= sample.count(",") else ","
        rows = list(csv.DictReader(io.StringIO(text), delimiter=delimiter))
        if not rows:
            raise ServiceError("The file has no rows")
        if "title" not in {(k or "").strip().lower() for k in rows[0]}:
            raise ServiceError("The file needs at least a 'title' column (the columns of /export)")
        report = {"rows": len(rows), "tasks": [], "errors": [], "new": {"owner": set(), "project": set(),
                                                                       "feature": set(), "folder": set()}}
        today = self.today()
        clean = []
        for n, raw in enumerate(rows, start=2):
            r = {(k or "").strip().lower(): (v or "").strip() for k, v in raw.items()}
            try:
                if not r.get("title"):
                    raise ServiceError("empty title")
                item = {"line": n, "old_id": r.get("id", ""), "title": r["title"][:500],
                        "priority": self._parse(parse_priority, r["priority"]) if r.get("priority") else Priority.UNDEFINED,
                        "status": self._parse(parse_status, r["status"]) if r.get("status") else Status.TO_START,
                        "owner": r.get("owner") or self.cfg.default_owner,
                        "deadline": self._parse(parse_date, r["deadline"], today) if r.get("deadline") else None,
                        "project": r.get("project") or self.default_project_name(), "feature": r.get("feature") or None,
                        "folder": r.get("folder") or None, "parent": r.get("parent", ""),
                        "tags": [t for t in (normalize_tag(x) for x in r.get("tags", "").split()) if t],
                        "recurrence": self._parse(parse_recurrence, r["recurrence"]) if r.get("recurrence") else None,
                        "links": [u for u in r.get("links", "").split() if u.startswith(("http://", "https://"))],
                        "due_time": self._parse(parse_time, r["due_time"]) if r.get("due_time") else None,
                        "description": r.get("description") or None}
            except ServiceError as exc:
                report["errors"].append(f"line {n}: {exc}")
                continue
            if not self.db.get_owner(item["owner"]):
                report["new"]["owner"].add(item["owner"])
            proj = self.db.get_project(item["project"])
            if not proj:
                report["new"]["project"].add(item["project"])
            if item["feature"] and not (proj and self.db.get_feature(proj["id"], item["feature"])):
                report["new"]["feature"].add(f"{item['project']} / {item['feature']}")
            if item["folder"] and not self.db.get_folder(item["folder"]):
                report["new"]["folder"].add(item["folder"])
            clean.append(item)
            report["tasks"].append(item)
        report["new"] = {k: sorted(v) for k, v in report["new"].items()}
        if dry_run or report["errors"]:
            return report
        id_map: dict[str, int] = {}
        for item in clean:
            owner = self.db.get_owner(item["owner"]) or {"id": self.db.add_owner(item["owner"])}
            proj = self.db.get_project(item["project"]) or self.db.get_project_by_id(self.db.add_project(item["project"]))
            feat = None
            if item["feature"]:
                feat = self.db.get_feature(proj["id"], item["feature"]) or \
                    self.db.get_feature_by_id(self.db.add_feature(proj["id"], item["feature"]))
            folder = None
            if item["folder"]:
                folder = self.db.get_folder(item["folder"]) or self.db.get_folder_by_id(self.db.add_folder(item["folder"]))
            tid = self.db.create_task(
                item["title"], priority=item["priority"], status=item["status"], owner_id=owner["id"],
                deadline=item["deadline"], project_id=proj["id"], feature_id=feat["id"] if feat else None,
                folder_id=folder["id"] if folder else None, description=item["description"],
                recurrence=item["recurrence"] if item["deadline"] else None,
                due_time=item["due_time"] if item["deadline"] else None)
            if item["status"] == Status.COMPLETED:
                self.db.update_task(tid, completed_at=self.now())
            if item["tags"]:
                self.db.set_tags(tid, item["tags"])
            for i, url in enumerate(item["links"]):
                self.db.add_link(tid, url, "drive" if is_drive_url(url) else ("source" if i == 0 else "other"))
            self.db.log(tid, actor, "created by CSV import")
            if item["old_id"]:
                id_map[item["old_id"]] = tid
            item["new_id"] = tid
        for item in clean:
            if item["parent"] and item["parent"] in id_map:
                self.db.update_task(item["new_id"], parent_id=id_map[item["parent"]])
        report["created"] = len(clean)
        return report

    # --------------------------------------------------------------- activity
    def activity_csv(self, rows) -> bytes:
        buf = io.StringIO()
        writer = csv.writer(buf, delimiter=";")
        writer.writerow(["when", "who", "task", "title", "project", "action"])
        for r in rows:
            writer.writerow([datetime.fromisoformat(r["at"]).astimezone(self.cfg.timezone).strftime("%d/%m/%Y %H:%M"),
                             r["actor"] or "", r["task_id"], r["title"], r["project_name"] or "", r["action"]])
        return buf.getvalue().encode("utf-8-sig")

    # ------------------------------------------------------------------ goals
    def goal_status(self, owner: sqlite3.Row) -> dict:
        """Completions today and this week against the owner's goals, and the daily-goal streak."""
        tz = self.cfg.timezone
        today = self.today()
        since = datetime.combine(today - timedelta(days=400), time(0), tzinfo=tz)
        per_day: dict[date, int] = {}
        for c in self.db.completions(owner["id"], since):
            d = c.astimezone(tz).date()
            per_day[d] = per_day.get(d, 0) + 1
        week_start, _ = self.week_range()
        days_off = {x.strip()[:3].lower() for x in (owner["days_off"] or "").split(",") if x.strip()}
        streak = 0
        if owner["daily_goal"]:
            d = today
            for _ in range(400):
                off = d.strftime("%a").lower() in days_off or owner["vacation"]
                if per_day.get(d, 0) >= owner["daily_goal"]:
                    streak += 1
                elif not off and d != today:
                    break
                d -= timedelta(days=1)
        return {"today": per_day.get(today, 0), "week": sum(n for d, n in per_day.items() if d >= week_start),
                "daily_goal": owner["daily_goal"], "weekly_goal": owner["weekly_goal"], "streak": streak,
                "vacation": bool(owner["vacation"]), "days_off": owner["days_off"] or ""}

    # ---------------------------------------------------------------- export
    def export_csv(self) -> bytes:
        buf = io.StringIO()
        writer = csv.writer(buf, delimiter=";")
        writer.writerow(
            ["id", "title", "priority", "status", "owner", "deadline", "project", "feature", "folder", "parent",
             "tags", "recurrence", "links", "created_at", "completed_at", "due_time", "description"]
        )
        for t in self.db.find_tasks():
            writer.writerow(
                [
                    t.id,
                    t.title,
                    t.priority.label,
                    t.status.label,
                    t.owner or "",
                    format_date(t.deadline) if t.deadline else "",
                    t.project or "",
                    t.feature or "",
                    t.folder or "",
                    t.parent_id or "",
                    " ".join(t.tags),
                    t.recurrence or "",
                    " ".join(link.url for link in self.db.links(t.id)),
                    t.created_at.astimezone(self.cfg.timezone).strftime("%d/%m/%Y %H:%M") if t.created_at else "",
                    t.completed_at.astimezone(self.cfg.timezone).strftime("%d/%m/%Y %H:%M") if t.completed_at else "",
                    t.due_time or "",
                    t.description or "",
                ]
            )
        return buf.getvalue().encode("utf-8-sig")


__all__ = ["TaskService", "Draft", "ServiceError", "QUADRANTS", "EDITABLE_FIELDS", "CLOSED_STATUSES"]
