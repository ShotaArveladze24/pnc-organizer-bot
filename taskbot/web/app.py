"""PNC Organizer web app: the bot's commands plus list, board, matrix, calendar, upcoming, filters, templates
and activity views in the browser.

It runs behind Pineapple Hub (mini-pineapple/hub), which does the login: every request must carry
the hub's link key (X-Hub-Secret = HUB_SECRET in .env) and says who is using the app (X-Hub-User,
X-Hub-Name). Tasks are shared by the whole team, as in the bot. Files stay on Telegram: the web
app shows and downloads them through the bot, and uploads go through the bot too.

Routes for planning, filters, templates, activity, import and settings are in pages.py.
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import secrets
from datetime import date, timedelta
from itertools import groupby
from pathlib import Path
from typing import Optional
from urllib.parse import quote, unquote, urlencode

import httpx
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.datastructures import UploadFile

from .. import capture
from ..config import Config
from ..db import Database, TaskFilter
from ..models import BOARD_STATUSES, HIGH_PRIORITIES, OPEN_STATUSES, RECURRENCES, Priority, Status
from ..parsing import ParseError, format_date, is_drive_url, parse_priority, parse_status
from ..services import ACTOR_ID, EDITABLE_FIELDS, QUADRANTS, ServiceError, TaskService
from ..views import deadline_badge

log = logging.getLogger(__name__)
HERE = Path(__file__).parent
MAX_UPLOAD = 20 * 1024 * 1024  # Telegram bots can send and fetch files up to 20 MB
STATIC_VERSION = "4"

VIEWS = {
    "open": "Open", "today": "Today", "week": "This week", "nextweek": "Next week", "overdue": "Overdue",
    "nodate": "No date", "high": "High priority", "all": "All",
}
GROUPS = {"none": "No grouping", "date": "Date", "status": "Status", "priority": "Priority", "owner": "Owner",
          "project": "Project", "feature": "Feature", "folder": "Folder", "tag": "Tag"}
SORTS = {"deadline": "Deadline", "priority": "Priority", "created": "Newest first", "title": "Title",
         "manual": "Manual (drag to reorder)"}
COLORS = ("", "#d9534f", "#f0ad4e", "#5cb85c", "#2f6fdb", "#8e44ad", "#16a085", "#7f8c8d")


class Me:
    def __init__(self, user_id: int, name: str, admin: bool):
        self.id, self.name, self.admin = user_id, name, admin

    @property
    def actor(self) -> str:
        return f"{self.name or self.id} (web)"


def group_tasks(tasks, by: str, today: date):
    """[(group label, tasks)] in a sensible order."""
    if by == "none" or not by:
        return [("", tasks)]

    def key(t):
        if by == "date":
            if not t.deadline:
                return (3, "", "No date")
            if t.deadline < today and not t.is_closed:
                return (0, "", "Overdue")
            return (1, t.deadline.isoformat(), t.deadline.strftime("%A %d/%m/%Y"))
        if by == "status":
            return (BOARD_STATUSES.index(t.status), "", f"{t.status.icon} {t.status.label}")
        if by == "priority":
            return (int(t.priority), "", f"{t.priority.icon} {t.priority.label}")
        if by == "owner":
            return (t.owner is None, (t.owner or "").lower(), t.owner or "No owner")
        if by == "project":
            return (t.project is None, (t.project or "").lower(), t.project or "No project")
        if by == "feature":
            label = f"{t.project} / {t.feature}" if t.feature else f"{t.project or 'No project'} (no feature)"
            return (t.feature is None, label.lower(), label)
        if by == "folder":
            return (t.folder is None, (t.folder or "").lower(), t.folder or "No folder")
        return (0, "", "")

    if by == "tag":
        groups: dict[str, list] = {}
        for t in tasks:
            for tag in t.tags or ["(no tag)"]:
                groups.setdefault(tag, []).append(t)
        return sorted(((f"#{k}" if k != "(no tag)" else k, v) for k, v in groups.items()),
                      key=lambda g: (g[0] == "(no tag)", g[0]))
    ordered = sorted(tasks, key=key)  # stable: keeps the chosen sort inside each group
    return [(k[2], list(g)) for k, g in groupby(ordered, key=key)]


class Helpers:
    """What the route modules share."""

    def __init__(self, app: FastAPI, svc: TaskService, cfg: Config, templates: Jinja2Templates):
        self.app, self.svc, self.cfg, self.templates = app, svc, cfg, templates

    def csrf_for(self, user_id: int) -> str:
        return hmac.new(self.cfg.hub_secret.encode(), f"csrf:{user_id}".encode(), hashlib.sha256).hexdigest()[:32]

    def prefs(self, request: Request) -> dict[str, str]:
        if not hasattr(request.state, "prefs"):
            request.state.prefs = self.svc.db.get_prefs(request.state.me.id)
        return request.state.prefs

    def me_owner(self, request: Request):
        return self.svc.db.owner_by_user(request.state.me.id)

    def render(self, request: Request, name: str, status_code: int = 200, **ctx) -> HTMLResponse:
        me: Me = request.state.me
        flash = request.cookies.get("pnc_flash")
        undo = request.cookies.get("pnc_undo", "")
        owner = self.me_owner(request)
        ctx.update(me=me, csrf=self.csrf_for(me.id), today=self.svc.today(), path=request.url.path,
                   flash=unquote(flash) if flash else None, undo_id=int(undo) if undo.isdigit() else None,
                   prefs=self.prefs(request), nav_projects=self.svc.db.list_projects(),
                   nav_filters=self.svc.db.list_filters(owner["id"] if owner else None), static_v=STATIC_VERSION,
                   full_url=str(request.url.path) + (f"?{request.url.query}" if request.url.query else ""))
        response = self.templates.TemplateResponse(request, name, ctx, status_code=status_code)
        if flash:
            response.delete_cookie("pnc_flash")
        if undo:
            response.delete_cookie("pnc_undo")
        return response

    @staticmethod
    def go(url: str, message: str = "", undo_id: Optional[int] = None) -> RedirectResponse:
        response = RedirectResponse(url, status_code=303)
        if message:
            response.set_cookie("pnc_flash", quote(message), max_age=60, httponly=True, samesite="lax")
        if undo_id:
            response.set_cookie("pnc_undo", str(undo_id), max_age=60, httponly=True, samesite="lax")
        return response

    @staticmethod
    def form(request: Request) -> dict[str, str]:
        f = getattr(request.state, "form", None) or {}
        return {k: v for k, v in f.items() if isinstance(v, str)}

    @staticmethod
    def safe_back(url: str, default: str) -> str:
        return url if url.startswith("/") and not url.startswith("//") else default

    def task_or_404(self, task_id: int):
        task = self.svc.db.get_task(task_id)
        if not task:
            raise HTTPException(404, "That task does not exist.")
        return task

    def choices(self) -> dict:
        db = self.svc.db
        return {"owners": db.list_owners(), "projects": db.list_projects(), "features": db.list_features(),
                "folders": db.list_folders(), "tags": db.all_tags()}


def create_app(cfg: Optional[Config] = None, svc: Optional[TaskService] = None,
               telegram: Optional[httpx.AsyncClient] = None) -> FastAPI:
    cfg = cfg or Config.from_env()
    svc = svc or TaskService(Database(cfg.db_path), cfg)
    app = FastAPI(title="PNC Organizer", docs_url=None, redoc_url=None, openapi_url=None)
    app.state.svc, app.state.cfg = svc, cfg
    app.state.telegram = telegram  # injected in tests; otherwise one client per call
    templates = Jinja2Templates(directory=str(HERE / "templates"))
    templates.env.globals.update(Priority=Priority, Status=Status, VIEWS=VIEWS, QUADRANTS=QUADRANTS,
                                 RECURRENCES=RECURRENCES, fmt=format_date, badge=deadline_badge, GROUPS=GROUPS,
                                 SORTS=SORTS, COLORS=COLORS, BOARD_STATUSES=BOARD_STATUSES,
                                 describe_rule=capture.describe_rule)
    app.mount("/static", StaticFiles(directory=str(HERE / "static")), name="static")
    h = Helpers(app, svc, cfg, templates)
    render, go, form, task_or_404, choices = h.render, h.go, h.form, h.task_or_404, h.choices

    # ------------------------------------------------------------ hub, user, CSRF
    @app.middleware("http")
    async def from_hub_only(request: Request, call_next):
        if request.url.path.startswith("/static/"):
            return await call_next(request)
        sent = request.headers.get("x-hub-secret", "")
        if not cfg.hub_secret or not secrets.compare_digest(sent.encode(), cfg.hub_secret.encode()):
            return HTMLResponse(
                "<!doctype html><meta charset=utf-8><title>PNC Organizer</title><p style='font:1.1rem system-ui;"
                "margin:2rem'>Open PNC Organizer from the apps page, after logging in there.</p>",
                status_code=403, headers={"X-Hub-Required": "1"})
        raw = request.headers.get("x-hub-user", "0")
        request.state.me = Me(int(raw) if raw.isdigit() else 0, unquote(request.headers.get("x-hub-name", "")),
                              request.headers.get("x-hub-admin") == "1")
        ACTOR_ID.set(request.state.me.id or None)
        if request.method == "POST":
            if request.headers.get("content-type", "").startswith("application/json"):
                token = request.headers.get("x-csrf", "")
            else:
                f = await request.form()
                token = str(f.get("csrf", ""))
                request.state.form = f
            if not secrets.compare_digest(token, h.csrf_for(request.state.me.id)):
                return HTMLResponse("Your page was out of date. Go back, reload and try again.", status_code=403)
        response = await call_next(request)
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("Referrer-Policy", "same-origin")
        return response

    @app.exception_handler(HTTPException)
    async def http_error(request: Request, exc: HTTPException):
        if not hasattr(request.state, "me"):
            return HTMLResponse(str(exc.detail), status_code=exc.status_code)
        return render(request, "message.html", status_code=exc.status_code,
                      title="Not found" if exc.status_code == 404 else "Something went wrong", detail=exc.detail)

    # ------------------------------------------------------------------ lists
    def build_filter(params: dict[str, str]) -> tuple[TaskFilter, list[str]]:
        today = svc.today()
        view = params.get("view") or "open"
        flt = TaskFilter(statuses=list(OPEN_STATUSES))
        if view == "all":
            flt.statuses = None
        elif view == "today":
            flt.deadline_to = today
        elif view in ("week", "nextweek"):
            flt.deadline_from, flt.deadline_to = svc.week_range(1 if view == "nextweek" else 0)
        elif view == "overdue":
            flt.deadline_to = today - timedelta(days=1)
        elif view == "nodate":
            flt.has_deadline = False
        elif view == "high":
            flt.priorities = list(HIGH_PRIORITIES)
        elif view == "day" and params.get("day"):
            try:
                flt.deadline_from = flt.deadline_to = date.fromisoformat(params["day"])
            except ValueError:
                pass
        errors = []
        if params.get("owner"):
            flt.owner = params["owner"]
        if params.get("project"):
            p = svc.db.get_project(params["project"])
            if p:
                flt.project_id = p["id"]
                if params.get("feature"):
                    f = svc.db.get_feature(p["id"], params["feature"])
                    flt.feature_id = f["id"] if f else -1
            else:
                errors.append(f"Unknown project '{params['project']}'")
        if params.get("folder"):
            fo = svc.db.get_folder(params["folder"])
            flt.folder_id = fo["id"] if fo else -1
        if params.get("tag"):
            flt.tag = params["tag"].lstrip("#").lower()
        try:
            if params.get("status"):
                flt.statuses = [parse_status(params["status"])]
            if params.get("priority"):
                flt.priorities = [parse_priority(params["priority"])]
        except ParseError as exc:
            errors.append(str(exc))
        if params.get("q"):
            flt.text = params["q"].strip()
        return flt, errors

    def display_options(request: Request, key: str, params: dict[str, str]) -> tuple[str, str]:
        """Grouping and sorting of a list: from the URL if given (and then remembered), else remembered."""
        prefs = h.prefs(request)
        saved_group, _, saved_sort = prefs.get(f"display:{key}", "none|deadline").partition("|")
        group = params.get("group") if params.get("group") in GROUPS else saved_group
        sort = params.get("sort") if params.get("sort") in SORTS else saved_sort
        if group not in GROUPS:
            group = "none"
        if sort not in SORTS:
            sort = "deadline"
        if (params.get("group") or params.get("sort")) and request.state.me.id:
            svc.db.set_pref(request.state.me.id, f"display:{key}", f"{group}|{sort}")
        return group, sort

    @app.get("/")
    async def home(request: Request):
        target = h.prefs(request).get("home", "/tasks?view=today")
        return go(h.safe_back(target, "/tasks"))

    @app.get("/tasks", response_class=HTMLResponse)
    async def task_list(request: Request):
        params = {k: v for k, v in request.query_params.items() if v}
        flt, errors = build_filter(params)
        view = params.get("view") or "open"
        group, sort = display_options(request, f"view:{view}", params)
        flt.order = sort
        tasks = svc.db.find_tasks(flt)
        title = VIEWS.get(view, "Tasks")
        if view == "day" and flt.deadline_from:
            title = f"Due {format_date(flt.deadline_from)}"
        if params.get("project") and not errors:
            title = params["project"] + (f" / {params['feature']}" if params.get("feature") else "")
        filters_on = {k: v for k, v in params.items() if k not in ("view", "day", "group", "sort")}
        query = urlencode({k: v for k, v in params.items() if k not in ("group", "sort")})
        project = svc.db.get_project(params["project"]) if params.get("project") else None
        return render(request, "tasks.html", groups=group_tasks(tasks, group, svc.today()), count=len(tasks),
                      view=view, title=title, params=params, errors=errors, filters_on=filters_on, query=query,
                      group=group, sort=sort, project=project, keep={"view": view, **{
                          k: v for k, v in params.items() if k not in ("group", "sort", "view")}}, **choices())

    @app.get("/matrix", response_class=HTMLResponse)
    async def matrix(request: Request):
        return render(request, "matrix.html", matrix=svc.eisenhower(), urgent_days=cfg.urgent_days)

    # ------------------------------------------------------------- one task
    @app.post("/quick")
    async def quick_add(request: Request):
        """One-line capture: the tokens of capture.py fill the fields, the rest is the title."""
        f, me = form(request), request.state.me
        text = f.get("text", "").strip()
        back = h.safe_back(f.get("back", ""), "/tasks")
        if not text:
            return go(back, "❗ Type the task first.")
        urls = [u for u in text.split() if u.startswith(("http://", "https://"))]
        for u in urls:
            text = text.replace(u, " ")
        draft = svc.capture_draft(text, urls=urls, default_title=urls[0] if urls else "")
        if f.get("project") and not any(k == "project" for k, _ in draft.understood):
            p = svc.db.get_project(f["project"])
            if p:
                draft.project, draft.feature = p["name"], None
                if f.get("feature") and svc.db.get_feature(p["id"], f["feature"]):
                    draft.feature = f["feature"]
        if f.get("deadline") and not any(k == "date" for k, _ in draft.understood):
            draft.deadline = f["deadline"]
        try:
            task = svc.create_from_draft(draft, me.id or None, me.id or None, me.actor)
        except ServiceError as exc:
            return go(back, f"❗ {exc}")
        msg = f"Task #{task.id} “{task.title[:60]}” created"
        if draft.understood:
            msg += " · " + ", ".join(f"{k}: {v}" for k, v in draft.understood)
        notes = [f"{kind} '{name}' does not exist, so it stayed in the title" for kind, name in draft.unknown]
        notes += draft.warnings
        if notes:
            msg += ".\n❗ " + "\n❗ ".join(notes)
        return go(back, msg + ("" if notes else "."))

    @app.get("/tasks/new", response_class=HTMLResponse)
    async def new_form(request: Request, parent: int = 0, deadline: str = "", project: str = ""):
        parent_task = svc.db.get_task(parent) if parent else None
        draft = svc.new_draft("", parent_id=parent_task.id if parent_task else None)
        values = {"priority": str(draft.priority), "status": str(draft.status), "owner": draft.owner,
                  "deadline": format_date(draft.deadline_date) if draft.deadline else "", "project": draft.project,
                  "feature": draft.feature or ""}
        if deadline:
            try:
                values["deadline"] = format_date(date.fromisoformat(deadline))
            except ValueError:
                pass
        if project and svc.db.get_project(project):
            values["project"] = project
        return render(request, "task_form.html", task=None, parent=parent_task, errors=[], values=values,
                      **choices())

    @app.post("/tasks/new", response_class=HTMLResponse)
    async def create(request: Request):
        f, me = form(request), request.state.me
        parent_id = int(f["parent"]) if f.get("parent", "").isdigit() else None
        urls = [u.strip() for u in f.get("links", "").split() if u.strip().startswith(("http://", "https://"))]
        errors = []
        try:
            draft = svc.new_draft(f.get("title", ""), urls=urls, parent_id=parent_id)
            if not f.get("title", "").strip():
                errors.append("• title: cannot be empty")
            for name in ("description", "priority", "status", "owner", "deadline", "time", "project", "feature",
                         "folder", "tags", "recurrence"):
                if name in f and (f[name].strip() or name in ("deadline", "description")):
                    try:
                        svc.set_draft_field(draft, name, f[name] if f[name].strip() else ("none" if name == "deadline" else ""))
                    except ServiceError as exc:
                        errors.append(f"• {name}: {exc}")
            if draft.recurrence and not draft.deadline:
                errors.append("• recurrence: a repeating task needs a deadline")
            if draft.due_time and not draft.deadline:
                errors.append("• time: a due time needs a deadline")
        except ServiceError as exc:
            errors.append(str(exc))
        if errors:
            parent_task = svc.db.get_task(parent_id) if parent_id else None
            return render(request, "task_form.html", status_code=400, task=None, parent=parent_task,
                          errors=errors, values=f, **choices())
        task = svc.create_from_draft(draft, me.id or None, me.id or None, me.actor)
        if f.get("info") == "1":
            svc.set_info(task.id, True, me.actor)
        return go(f"/tasks/{task.id}", f"Task #{task.id} created.")

    @app.get("/tasks/{task_id}", response_class=HTMLResponse)
    async def task_page(request: Request, task_id: int):
        task = task_or_404(task_id)
        parent = svc.db.get_task(task.parent_id) if task.parent_id else None
        reminders = [(r, svc.describe_reminder(r, task)) for r in svc.db.reminders(task_id)]
        siblings = svc.db.find_tasks(TaskFilter(statuses=list(OPEN_STATUSES), project_id=task.project_id,
                                                top_level_only=task.parent_id is None,
                                                parent_id=task.parent_id))
        ids = [t.id for t in siblings]
        idx = ids.index(task_id) if task_id in ids else -1
        prev_id = ids[idx - 1] if idx > 0 else None
        next_id = ids[idx + 1] if 0 <= idx < len(ids) - 1 else None
        return render(request, "task.html", task=task, parent=parent, subtasks=svc.db.subtasks(task_id),
                      links=svc.db.links(task_id), attachments=svc.db.attachments(task_id), reminders=reminders,
                      notes=svc.db.notes(task_id), history=svc.db.history(task_id)[-30:],
                      can_upload=bool(cfg.token and request.state.me.id), prev_id=prev_id, next_id=next_id,
                      owners=svc.db.list_owners())

    @app.get("/tasks/{task_id}/edit", response_class=HTMLResponse)
    async def edit_form(request: Request, task_id: int):
        task = task_or_404(task_id)
        return render(request, "task_form.html", task=task, parent=None, errors=[], values=current_values(task),
                      **choices())

    def current_values(task) -> dict[str, str]:
        return {
            "title": task.title, "description": task.description or "", "priority": str(int(task.priority)),
            "status": str(int(task.status)), "owner": task.owner or "",
            "deadline": format_date(task.deadline) if task.deadline else "", "project": task.project or "",
            "feature": task.feature or "", "folder": task.folder or "", "tags": " ".join(task.tags),
            "recurrence": task.recurrence or "", "parent": str(task.parent_id or ""), "time": task.due_time or "",
            "info": "1" if task.is_info else "",
        }

    @app.post("/tasks/{task_id}/edit", response_class=HTMLResponse)
    async def edit(request: Request, task_id: int):
        task, f, me = task_or_404(task_id), form(request), request.state.me
        old = current_values(task)
        changed = {}
        for name in EDITABLE_FIELDS:
            if name not in f:
                continue
            if name == "status" and task.is_info:
                continue
            new = f[name].strip()
            if name == "deadline" and new and "-" in new:  # <input type=date> sends YYYY-MM-DD
                try:
                    new = format_date(date.fromisoformat(new))
                except ValueError:
                    pass
            if new != old[name]:
                changed[name] = new if new else ("none" if name in ("deadline", "feature", "folder", "recurrence",
                                                                     "parent", "time") else "")
        info = f.get("info") == "1"
        if not changed and info == task.is_info:
            return go(f"/tasks/{task_id}", "Nothing changed.")
        spawned = []
        if changed:
            try:
                _, spawned = svc.set_fields(task_id, changed, me.actor)
            except ServiceError as exc:
                errors = str(exc).replace("Nothing was changed:\n", "").splitlines()
                return render(request, "task_form.html", status_code=400, task=task, parent=None,
                              errors=errors, values=f, **choices())
        if info != task.is_info:
            svc.set_info(task_id, info, me.actor)
        extra = f" Next occurrence: #{spawned[0].id}." if spawned else ""
        return go(f"/tasks/{task_id}", "Saved." + extra)

    @app.post("/tasks/{task_id}/status")
    async def set_status(request: Request, task_id: int):
        task_or_404(task_id)
        f = form(request)
        back = h.safe_back(f.get("back", ""), f"/tasks/{task_id}")
        try:
            status = parse_status(f.get("status", ""))
            svc.last_undo = None
            spawned = svc.set_status(task_id, status, request.state.me.actor)
        except (ParseError, ServiceError) as exc:
            return go(back, f"❗ {exc}")
        msg = f"#{task_id}: {status.label}." + (f" Next occurrence: #{spawned[0].id}." if spawned else "")
        return go(back, msg, svc.last_undo)

    @app.post("/tasks/{task_id}/note")
    async def add_note(request: Request, task_id: int):
        task_or_404(task_id)
        try:
            mentioned = svc.add_note(task_id, form(request).get("text", ""), request.state.me.actor)
        except ServiceError as exc:
            return go(f"/tasks/{task_id}#notes", f"❗ {exc}")
        return go(f"/tasks/{task_id}#notes", "Note added." + (f" Told: {', '.join(mentioned)}." if mentioned else ""))

    @app.post("/tasks/{task_id}/link")
    async def add_link(request: Request, task_id: int):
        task_or_404(task_id)
        f = form(request)
        url = f.get("url", "").strip()
        if not url.startswith(("http://", "https://")):
            return go(f"/tasks/{task_id}#links", "A link starts with http:// or https://")
        if is_drive_url(url):
            svc.add_drive_link(task_id, url, request.state.me.actor, f.get("title", "").strip() or None)
        else:
            svc.add_link(task_id, url, request.state.me.actor)
        return go(f"/tasks/{task_id}#links", "Link added.")

    @app.post("/tasks/{task_id}/link/{link_id}/delete")
    async def delete_link(request: Request, task_id: int, link_id: int):
        task_or_404(task_id)
        if svc.db.delete_link(task_id, link_id):
            svc.db.log(task_id, request.state.me.actor, "link removed")
        return go(f"/tasks/{task_id}#links", "Link removed.")

    @app.post("/tasks/{task_id}/reminder")
    async def add_reminder(request: Request, task_id: int):
        task_or_404(task_id)
        try:
            svc.add_reminder(task_id, form(request).get("spec", ""), request.state.me.actor)
        except ServiceError as exc:
            return go(f"/tasks/{task_id}#reminders", str(exc))
        return go(f"/tasks/{task_id}#reminders", "Reminder added.")

    @app.post("/tasks/{task_id}/reminder/{rem_id}/delete")
    async def delete_reminder(request: Request, task_id: int, rem_id: int):
        task_or_404(task_id)
        if svc.db.delete_reminder(task_id, rem_id):
            svc.db.log(task_id, request.state.me.actor, "reminder removed")
        return go(f"/tasks/{task_id}#reminders", "Reminder removed.")

    @app.post("/tasks/{task_id}/subtask")
    async def add_subtask(request: Request, task_id: int):
        task_or_404(task_id)
        title = form(request).get("title", "").strip()
        if not title:
            return go(f"/tasks/{task_id}#subtasks", "Write the subtask title first.")
        me = request.state.me
        sub = svc.add_subtask(task_id, title, me.id or None, me.id or None, me.actor)
        return go(f"/tasks/{task_id}#subtasks", f"Subtask #{sub.id} added.")

    @app.post("/tasks/{task_id}/delete")
    async def delete_task(request: Request, task_id: int):
        task = task_or_404(task_id)
        undo_id = svc.delete_task(task_id, request.state.me.actor)
        return go("/tasks", f"Task #{task_id} “{task.title[:60]}” deleted.", undo_id)

    @app.post("/undo/{undo_id}")
    async def undo(request: Request, undo_id: int):
        back = h.safe_back(form(request).get("back", ""), "/tasks")
        try:
            msg = svc.undo(undo_id, request.state.me.actor)
        except ServiceError as exc:
            return go(back, f"❗ {exc}")
        return go(back, f"↩️ Undone: {msg}.")

    # ------------------------------------------------------- files (via Telegram)
    async def bot_api(method: str, **kw) -> dict:
        if not cfg.token:
            raise HTTPException(503, "The bot token is not set, so files cannot be reached.")
        url = f"https://api.telegram.org/bot{cfg.token}/{method}"
        client = app.state.telegram or httpx.AsyncClient(timeout=60)
        try:
            r = await client.post(url, **kw)
            data = r.json()
        except (httpx.HTTPError, ValueError):
            raise HTTPException(502, "Telegram could not be reached. Try again later.") from None
        finally:
            if app.state.telegram is None:
                await client.aclose()
        if not data.get("ok"):
            raise HTTPException(502, f"Telegram refused: {data.get('description', 'unknown error')}")
        return data["result"]

    @app.get("/tasks/{task_id}/files/{att_id}")
    async def download(request: Request, task_id: int, att_id: int):
        task_or_404(task_id)
        att = next((a for a in svc.db.attachments(task_id) if a.id == att_id), None)
        if not att:
            raise HTTPException(404, "That file does not exist.")
        info = await bot_api("getFile", data={"file_id": att.file_id})
        client = app.state.telegram or httpx.AsyncClient(timeout=120)
        try:
            r = await client.get(f"https://api.telegram.org/file/bot{cfg.token}/{info['file_path']}")
        except httpx.HTTPError:
            raise HTTPException(502, "Telegram could not be reached. Try again later.") from None
        finally:
            if app.state.telegram is None:
                await client.aclose()
        if r.status_code != 200:
            raise HTTPException(502, "Telegram did not send the file (files over 20 MB cannot be fetched by bots).")
        name = att.file_name or f"{att.kind}-{att.id}"
        return Response(r.content, media_type=att.mime_type or "application/octet-stream",
                        headers={"Content-Disposition": f"attachment; filename*=UTF-8''{quote(name)}"})

    @app.post("/tasks/{task_id}/attach")
    async def upload(request: Request, task_id: int):
        task_or_404(task_id)
        me = request.state.me
        upload_file = request.state.form.get("file")
        if not isinstance(upload_file, UploadFile) or not upload_file.filename:
            return go(f"/tasks/{task_id}#files", "Choose a file first.")
        data = await upload_file.read(MAX_UPLOAD + 1)
        if len(data) > MAX_UPLOAD:
            return go(f"/tasks/{task_id}#files", "That file is over 20 MB, the most a bot can store.")
        if not me.id:
            return go(f"/tasks/{task_id}#files", "Link your Telegram ID in the hub (Admin → Login) to upload files.")
        # The bot sends the file to the uploader's chat: Telegram keeps it and gives back its file id.
        msg = await bot_api("sendDocument", data={"chat_id": str(me.id), "disable_notification": "true",
                                                  "caption": f"📎 File for task #{task_id}"},
                            files={"document": (upload_file.filename, data,
                                                upload_file.content_type or "application/octet-stream")})
        doc = msg.get("document") or {}
        if not doc.get("file_id"):
            raise HTTPException(502, "Telegram did not keep the file.")
        svc.add_attachment(task_id, {"file_id": doc["file_id"], "kind": "document",
                                     "file_name": doc.get("file_name") or upload_file.filename,
                                     "mime_type": doc.get("mime_type")}, me.actor)
        return go(f"/tasks/{task_id}#files", "File attached.")

    @app.post("/tasks/{task_id}/files/{att_id}/delete")
    async def delete_file(request: Request, task_id: int, att_id: int):
        task_or_404(task_id)
        if svc.db.delete_attachment(task_id, att_id):
            svc.db.log(task_id, request.state.me.actor, "attachment removed")
        return go(f"/tasks/{task_id}#files", "File removed from the task.")

    # ------------------------------------------------------------------ setup
    @app.get("/setup", response_class=HTMLResponse)
    async def setup(request: Request):
        return render(request, "setup.html", default_owner=cfg.default_owner, archived=[
            p for p in svc.db.list_projects(include_archived=True) if p["archived"]], **choices())

    @app.post("/setup/{kind}/{action}")
    async def setup_action(request: Request, kind: str, action: str):
        f = form(request)
        name, new = f.get("name", "").strip(), f.get("new", "").strip()
        try:
            msg = setup_change(kind, action, name, new, f)
        except ServiceError as exc:
            return go(f"/setup#{kind}", f"❗ {exc}")
        return go(f"/setup#{kind}", msg)

    def setup_change(kind: str, action: str, name: str, new: str, f: dict) -> str:
        db = svc.db
        if kind == "owner":
            tg = f.get("telegram_id", "").strip()
            if tg and not tg.isdigit():
                raise ServiceError("The Telegram ID is a number")
            if action == "add":
                if not name:
                    raise ServiceError("Write the owner's name")
                if db.get_owner(name):
                    raise ServiceError(f"Owner '{name}' already exists")
                db.add_owner(name, int(tg) if tg else None)
                return f"👤 Owner '{name}' added."
            if not db.get_owner(name):
                raise ServiceError(f"Unknown owner '{name}'")
            if action == "link":
                db.set_owner_user(name, int(tg) if tg else None)
                return f"👤 '{name}' linked to Telegram {tg}." if tg else f"👤 '{name}' unlinked."
            if action == "rename":
                if name.lower() == cfg.default_owner.lower():
                    raise ServiceError("The default owner is set in TASKBOT_DEFAULT_OWNER and cannot be renamed here")
                if not new:
                    raise ServiceError("Write the new name")
                if db.get_owner(new) and new.lower() != name.lower():
                    raise ServiceError(f"Owner '{new}' already exists")
                db.rename_owner(name, new)
                return f"👤 '{name}' renamed to '{new}'."
            if action == "delete":
                if name.lower() == cfg.default_owner.lower():
                    raise ServiceError("The default owner cannot be deleted")
                n = db.owner_task_count(name)
                if n:
                    raise ServiceError(f"'{name}' owns {n} task(s). Reassign them first.")
                db.delete_owner(name)
                return f"👤 Owner '{name}' deleted."
        elif kind == "project":
            if action == "add":
                if not name:
                    raise ServiceError("Write the project name")
                if db.get_project(name):
                    raise ServiceError(f"Project '{name}' already exists")
                db.add_project(name)
                return f"📁 Project '{name}' created."
            p = db.get_project(name)
            if not p:
                raise ServiceError(f"Unknown project '{name}'")
            if action == "rename":
                old, new = svc.rename_project(p["id"], new)
                return f"📁 Project '{old}' renamed to '{new}'."
            if action == "style":
                color = f.get("color", "")
                if color not in COLORS:
                    raise ServiceError("Unknown colour")
                db.set_project_details(p["id"], color=color, favourite=f.get("favourite") == "1")
                return f"📁 '{name}' updated."
            if action in ("archive", "unarchive"):
                if p["is_default"]:
                    raise ServiceError("The default project cannot be archived")
                db.set_project_details(p["id"], archived=action == "archive")
                return f"📁 Project '{name}' {'archived: hidden from lists, tasks kept' if action == 'archive' else 'back from the archive'}."
            if action == "delete":
                if p["is_default"]:
                    raise ServiceError("The default project cannot be deleted")
                default = db.default_project()
                db.delete_project(p["id"], default["id"])
                return f"📁 Project '{name}' deleted; its tasks moved to '{default['name']}'."
        elif kind == "feature":
            p = db.get_project(f.get("project", ""))
            if not p:
                raise ServiceError(f"Unknown project '{f.get('project', '')}'")
            if action == "add":
                if not name:
                    raise ServiceError("Write the feature name")
                if db.get_feature(p["id"], name):
                    raise ServiceError("Feature already exists")
                db.add_feature(p["id"], name)
                return f"🧩 Feature '{name}' added to '{p['name']}'."
            feat = db.get_feature(p["id"], name)
            if not feat:
                raise ServiceError(f"Feature '{name}' not found in '{p['name']}'")
            if action == "rename":
                old, new = svc.rename_feature(feat["id"], new)
                return f"🧩 Feature '{old}' renamed to '{new}'."
            if action == "delete":
                db.delete_feature(feat["id"])
                return f"🧩 Feature '{name}' deleted (its tasks stay in '{p['name']}')."
        elif kind == "folder":
            if action == "add":
                if not name:
                    raise ServiceError("Write the folder name")
                if db.get_folder(name):
                    raise ServiceError("Folder already exists")
                db.add_folder(name)
                return f"🗄 Folder '{name}' created."
            fo = db.get_folder(name)
            if not fo:
                raise ServiceError(f"Unknown folder '{name}'")
            if action == "rename":
                old, new = svc.rename_folder(fo["id"], new)
                return f"🗄 Folder '{old}' renamed to '{new}'."
            if action == "delete":
                db.delete_folder(fo["id"])
                return f"🗄 Folder '{name}' deleted (tasks kept, folder cleared)."
        raise HTTPException(404, "Unknown action.")

    # ------------------------------------------------------------------ more
    @app.get("/more", response_class=HTMLResponse)
    async def more(request: Request):
        me = request.state.me
        row = svc.db.conn.execute("SELECT digest_enabled FROM chats WHERE chat_id = ?", (me.id,)).fetchone()
        owner = h.me_owner(request)
        goals = [(o["name"], svc.goal_status(o)) for o in svc.db.list_owners() if o["daily_goal"] or o["weekly_goal"]]
        return render(request, "more.html", stats=svc.stats(), tags=svc.db.all_tags(), goals=goals, owner=owner,
                      digest_on=bool(row and row["digest_enabled"]), digest_time=cfg.digest_time.strftime("%H:%M"))

    @app.post("/digest")
    async def digest(request: Request):
        me = request.state.me
        if not me.id:
            return go("/more", "Link your Telegram ID in the hub (Admin → Login) to receive the digest.")
        on = form(request).get("on") == "1"
        svc.db.set_digest(me.id, on)
        return go("/more", f"Daily digest {'on, sent at ' + cfg.digest_time.strftime('%H:%M') if on else 'off'}.")

    @app.get("/export")
    async def export():
        return Response(svc.export_csv(), media_type="text/csv; charset=utf-8", headers={
            "Content-Disposition": f'attachment; filename="tasks_{svc.today().isoformat()}.csv"'})

    @app.get("/healthz")
    async def healthz():
        return {"ok": True}

    from . import pages

    pages.register(h, build_filter, display_options)
    return app
