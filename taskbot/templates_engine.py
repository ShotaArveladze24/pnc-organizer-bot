"""Project templates and setups.

Built-in templates are TOML files in taskbot/starter/ (read with the standard library's tomllib); templates
saved by people are stored in the database (table templates, body as JSON). Both have the same shape:

    slug = "weekly-review"            name = "Weekly Review"
    kind = "project"                  # project | setup (a setup also installs saved filters)
    category = "Work"                 layout = "list"      # list | board
    about = "What it is for"

    [[features]]                      # become the project's features (sections)
    name = "Get clear"

    [[items]]
    title = "How to use this template"
    info = true                       # information item: no status, not counted
    description = "…"
    feature = "Get clear"
    date = "friday"                   # any date phrase, counted from the start date; or offset_days = 4
    due_time = "16:00"
    recurrence = "every friday"
    priority = 2
    owner = "{owner}"                 # the owner chosen when using the template
    reminders = ["-1h"]
    tags = ["review"]
    subtasks = ["Step one", "Step two"]

    [[filters]]                       # setups only
    name = "Do first"
    query = "urgent & important"

Dates are worked out when the template is used, from the start date (default today).
"""

from __future__ import annotations

import json
import re
import tomllib
from dataclasses import dataclass, field
from datetime import date, timedelta
from pathlib import Path
from typing import Optional

from . import capture
from .models import Priority, Status
from .parsing import format_offset, parse_recurrence, parse_time

STARTER_DIR = Path(__file__).parent / "starter"


class TemplateError(ValueError):
    pass


def load_builtin() -> dict[str, dict]:
    out = {}
    for path in sorted(STARTER_DIR.glob("*.toml")):
        with path.open("rb") as fh:
            body = tomllib.load(fh)
        body["source"] = "builtin"
        out[body["slug"]] = body
    return out


_BUILTIN: Optional[dict[str, dict]] = None


def builtin() -> dict[str, dict]:
    global _BUILTIN
    if _BUILTIN is None:
        _BUILTIN = load_builtin()
    return _BUILTIN


def all_templates(db) -> list[dict]:
    items = list(builtin().values())
    for row in db.list_templates():
        body = json.loads(row["body"])
        body.update(slug=row["slug"], name=row["name"], kind=row["kind"], category=row["category"] or "My templates",
                    layout=row["layout"], source="user", created_by=row["created_by"])
        items.append(body)
    return sorted(items, key=lambda t: (t["source"] != "builtin", t.get("category", ""), t["name"]))


def get(db, slug: str) -> dict:
    if slug in builtin():
        return builtin()[slug]
    row = db.get_template(slug)
    if not row:
        raise TemplateError(f"Unknown template '{slug}'")
    body = json.loads(row["body"])
    body.update(slug=row["slug"], name=row["name"], kind=row["kind"], category=row["category"], layout=row["layout"],
                source="user")
    return body


@dataclass
class PlannedTask:
    title: str
    feature: Optional[str]
    deadline: Optional[date]
    due_time: Optional[str]
    recurrence: Optional[str]
    priority: int
    owner: str
    info: bool
    description: Optional[str]
    reminders: list[str]
    tags: list[str]
    subtasks: list["PlannedTask"] = field(default_factory=list)


@dataclass
class Plan:
    template: dict
    project: str
    new_project: bool
    features: list[str]
    tasks: list[PlannedTask]
    filters: list[dict]

    @property
    def count(self) -> int:
        return sum(1 + len(t.subtasks) for t in self.tasks)


def _item_date(item: dict, start: date) -> Optional[date]:
    if "offset_days" in item:
        return start + timedelta(days=int(item["offset_days"]))
    phrase = item.get("date")
    if not phrase:
        return None
    value = capture.parse_date_phrase(str(phrase), start)
    if value is None or value is capture.NO_DATE:
        if value is None:
            raise TemplateError(f"Template date '{phrase}' is not a date phrase")
        return None
    return value


def plan(svc, tpl: dict, project: str, start: date, owner: str, feature: Optional[str] = None) -> Plan:
    """Work out what using the template will create (nothing is written)."""
    project = project.strip()
    if not project:
        raise TemplateError("Choose the project")
    existing = svc.db.get_project(project)
    owners = {o["name"].lower(): o["name"] for o in svc.db.list_owners()}
    if owner.lower() not in owners:
        raise TemplateError(f"Unknown owner '{owner}'")
    owner = owners[owner.lower()]
    features = [f["name"] for f in tpl.get("features", [])]

    def planned(item: dict, default_feature: Optional[str], parent_deadline: Optional[date] = None) -> PlannedTask:
        if isinstance(item, str):
            item = {"title": item}
        who = str(item.get("owner", "{owner}"))
        who = owner if who == "{owner}" else owners.get(who.lower(), owner)
        rec = item.get("recurrence")
        due = _item_date(item, start) or (parent_deadline if not item.get("info") else None)
        if rec:
            try:
                rec = parse_recurrence(str(rec))
            except ValueError as exc:
                raise TemplateError(f"{item.get('title')}: {exc}") from None
            if due is None:
                due = capture.first_occurrence(rec, start)
        t = parse_time(str(item["due_time"])) if item.get("due_time") else None
        pt = PlannedTask(
            title=str(item.get("title", "Untitled"))[:500], feature=item.get("feature", default_feature),
            deadline=due, due_time=t if due else None, recurrence=rec if due else None,
            priority=int(item.get("priority", int(Priority.UNDEFINED))), owner=who, info=bool(item.get("info")),
            description=item.get("description"), reminders=[str(r) for r in item.get("reminders", [])],
            tags=[str(x).lower() for x in item.get("tags", [])])
        pt.subtasks = [planned(s, pt.feature, None) for s in item.get("subtasks", [])]
        return pt

    if feature and not existing:
        raise TemplateError("A feature can only be chosen in an existing project")
    tasks = [planned(i, feature) for i in tpl.get("items", [])]
    for t in tasks:
        if t.feature and t.feature not in features and not feature:
            features.append(t.feature)
    if feature:  # everything goes in that feature of an existing project
        for t in tasks:
            t.feature = feature
            for s in t.subtasks:
                s.feature = feature
        features = [feature]
    return Plan(template=tpl, project=existing["name"] if existing else project, new_project=existing is None,
                features=features, tasks=tasks, filters=list(tpl.get("filters", [])))


def apply(svc, p: Plan, actor: str, chat_id: Optional[int], user_id: Optional[int]) -> tuple[int, list[str]]:
    """Create the plan. Returns (the project id, warnings)."""
    db = svc.db
    warnings = []
    proj = db.get_project(p.project)
    project_id = proj["id"] if proj else db.add_project(p.project)
    feature_ids = {}
    for name in p.features:
        f = db.get_feature(project_id, name)
        feature_ids[name] = f["id"] if f else db.add_feature(project_id, name)
    template_ref = None
    if p.template.get("source") == "user":
        row = db.get_template(p.template["slug"])
        template_ref = row["id"] if row else None

    def create(t: PlannedTask, parent_id: Optional[int]) -> int:
        owner = db.get_owner(t.owner)
        tid = db.create_task(t.title, priority=Priority(t.priority) if t.priority in Priority._value2member_map_
                             else Priority.UNDEFINED, status=Status.TO_START, owner_id=owner["id"] if owner else None,
                             deadline=t.deadline, project_id=project_id, feature_id=feature_ids.get(t.feature),
                             parent_id=parent_id, description=t.description, recurrence=t.recurrence,
                             chat_id=chat_id, created_by=user_id, due_time=t.due_time, is_info=t.info,
                             template_id=template_ref)
        if t.tags:
            db.set_tags(tid, t.tags)
        db.log(tid, actor, f"created from template {p.template['name']}")
        for spec in t.reminders:
            try:
                svc.add_reminder(tid, spec, actor)
            except Exception as exc:  # noqa: BLE001 - a reminder in the past is skipped, not fatal
                warnings.append(f"{t.title}: reminder {spec} skipped ({exc})")
        for s in t.subtasks:
            create(s, tid)
        return tid

    for t in p.tasks:
        create(t, None)
    me = db.owner_by_user(user_id)
    for f in p.filters:
        if not db.find_filter(f["name"], me["id"] if me else None):
            db.save_filter(f["name"], f["query"])
    return project_id, warnings


def slugify(name: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")
    return s or "template"


def from_project(svc, project_name: str, name: str, category: str, feature: Optional[str] = None) -> dict:
    """Turn a project (or one of its features) into a template body: dates become offsets from the earliest
    deadline, the owner becomes {owner}."""
    db = svc.db
    proj = db.get_project(project_name)
    if not proj:
        raise TemplateError(f"Unknown project '{project_name}'")
    from .db import TaskFilter

    flt = TaskFilter(statuses=None, project_id=proj["id"], order="manual")
    if feature:
        f = db.get_feature(proj["id"], feature)
        if not f:
            raise TemplateError(f"Unknown feature '{feature}'")
        flt.feature_id = f["id"]
    tasks = db.find_tasks(flt)
    if not tasks:
        raise TemplateError("There are no tasks to save")
    ids = {t.id for t in tasks}
    dated = [t.deadline for t in tasks if t.deadline]
    start = min(dated) if dated else None

    def item(t) -> dict:
        out: dict = {"title": t.title}
        if t.is_info:
            out["info"] = True
        if t.description:
            out["description"] = t.description
        if t.feature:
            out["feature"] = t.feature
        if t.deadline and start:
            out["offset_days"] = (t.deadline - start).days
        if t.due_time:
            out["due_time"] = t.due_time
        if t.recurrence:
            out["recurrence"] = t.recurrence
        if t.priority != Priority.UNDEFINED:
            out["priority"] = int(t.priority)
        out["owner"] = "{owner}"
        rel = [f"-{format_offset(r.offset_minutes)}" for r in db.reminders(t.id) if r.is_relative]
        if rel:
            out["reminders"] = rel
        if t.tags:
            out["tags"] = list(t.tags)
        subs = [s for s in tasks if s.parent_id == t.id]
        if subs:
            out["subtasks"] = [item(s) for s in subs]
        return out

    top = [t for t in tasks if t.parent_id not in ids]
    features = [{"name": f["name"]} for f in db.list_features(proj["id"])
                if not feature or f["name"] == feature]
    return {"name": name, "kind": "project", "category": category or "My templates", "layout": "list",
            "about": f"Saved from project {proj['name']}" + (f" / {feature}" if feature else ""),
            "features": features, "items": [item(t) for t in top]}
