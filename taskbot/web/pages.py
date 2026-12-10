"""Web pages beyond the task list: calendar, upcoming, board, saved filters, templates, activity, import,
personal settings, bulk edits and the small JSON endpoints used by the page script (all have form fallbacks)."""

from __future__ import annotations

import calendar
from datetime import date, datetime, time, timedelta
from typing import Callable

from fastapi import HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, Response
from starlette.datastructures import UploadFile

from .. import templates_engine as te
from ..db import TaskFilter
from ..models import BOARD_STATUSES, Status
from ..parsing import format_date, parse_date
from ..services import ServiceError

MAX_IMPORT = 2 * 1024 * 1024
HOME_CHOICES = {"/tasks?view=today": "Today", "/upcoming": "Upcoming", "/tasks?view=open": "Open tasks",
                "/board": "Board", "/matrix": "Matrix", "/calendar": "Calendar"}
THEMES = ("auto", "light", "dark")
DAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")


def register(h, build_filter: Callable, display_options: Callable) -> None:
    app, svc = h.app, h.svc
    render, go, form = h.render, h.go, h.form

    def week_start(request: Request) -> int:
        return 6 if h.prefs(request).get("week_start") == "sun" else 0

    # --------------------------------------------------------------- calendar
    @app.get("/calendar", response_class=HTMLResponse)
    async def month(request: Request, month: str = ""):
        today = svc.today()
        try:
            year, mon = (int(x) for x in month.split("-")) if month else (today.year, today.month)
            first = date(year, mon, 1)
        except ValueError:
            first = today.replace(day=1)
        first_day = week_start(request)
        weeks = calendar.Calendar(firstweekday=first_day).monthdatescalendar(first.year, first.month)
        names = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
        prev_m = (first - timedelta(days=1)).replace(day=1)
        next_m = (first + timedelta(days=32)).replace(day=1)
        return render(request, "calendar.html", first=first, weeks=weeks, counts=svc.month_counts(first.year, first.month),
                      prev=prev_m.strftime("%Y-%m"), next=next_m.strftime("%Y-%m"),
                      day_names=names[first_day:] + names[:first_day])

    # --------------------------------------------------------------- upcoming
    @app.get("/upcoming", response_class=HTMLResponse)
    async def upcoming(request: Request, days: int = 14):
        days = 7 if days <= 7 else 14
        overdue, by_day = svc.upcoming(days)
        return render(request, "upcoming.html", overdue=overdue, by_day=by_day, days=days)

    # ------------------------------------------------------------------ board
    @app.get("/board", response_class=HTMLResponse)
    async def board(request: Request):
        params = {k: v for k, v in request.query_params.items() if v}
        flt, errors = build_filter({**params, "view": "all"})
        if not params.get("status"):
            flt.statuses = None
        flt.order = "manual"
        flt.exclude_info = True
        tasks = svc.db.find_tasks(flt)
        recent = svc.today() - timedelta(days=14)
        columns = []
        for st in BOARD_STATUSES:
            col = [t for t in tasks if t.status == st]
            if st in (Status.COMPLETED, Status.CANCELED):  # done columns show the last two weeks only
                col = [t for t in col if not t.completed_at or t.completed_at.date() >= recent][:50]
            columns.append((st, col))
        return render(request, "board.html", columns=columns, params=params, errors=errors, **h.choices())

    @app.post("/api/move")
    async def api_move(request: Request):
        """Board drag and drop: {id, status, order: [ids of the column, top to bottom]}."""
        data = await request.json()
        try:
            task_id, status = int(data["id"]), Status(int(data["status"]))
        except (KeyError, ValueError, TypeError):
            return JSONResponse({"ok": False, "error": "bad request"}, status_code=400)
        task = svc.db.get_task(task_id)
        if not task:
            return JSONResponse({"ok": False, "error": "That task no longer exists"}, status_code=404)
        svc.last_undo = None
        spawned = []
        try:
            if task.status != status:
                spawned = svc.set_status(task_id, status, request.state.me.actor)
            order = [int(i) for i in data.get("order", []) if str(i).isdigit()]
            if order:
                svc.reorder(order)
        except ServiceError as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
        return {"ok": True, "undo": svc.last_undo, "spawned": [t.id for t in spawned]}

    @app.post("/api/reorder")
    async def api_reorder(request: Request):
        data = await request.json()
        svc.reorder([int(i) for i in data.get("order", []) if str(i).isdigit()])
        return {"ok": True}

    # ------------------------------------------------------------------- bulk
    @app.post("/bulk")
    async def bulk(request: Request):
        f = form(request)
        back = h.safe_back(f.get("back", ""), "/tasks")
        ids = [int(x) for x in request.state.form.getlist("ids") if str(x).isdigit()]
        if not ids:
            return go(back, "❗ Tick at least one task first.")
        action = f.get("action", "")
        try:
            done, errors = svc.bulk(ids, action, f.get("value", "").strip(), request.state.me.actor)
        except ServiceError as exc:
            return go(back, f"❗ {exc}")
        msg = f"{done} task{'s' if done != 1 else ''} updated."
        if errors:
            msg += "\n❗ " + "\n❗ ".join(errors[:10])
        return go(back, msg)

    # ------------------------------------------------------------ JSON helpers
    @app.get("/api/parse")
    async def api_parse(request: Request, text: str = ""):
        """What quick add will understand from the text (shown under the box while typing)."""
        draft = svc.capture_draft(text[:500])
        return {"title": draft.title if text.strip() else "", "parts": draft.understood, "unknown": draft.unknown}

    @app.get("/api/find")
    async def api_find(request: Request, q: str = ""):
        """Quick Find (Ctrl+K): tasks, projects, filters and pages matching the words."""
        q = q.strip()
        out = []
        low = q.lower()
        pages = [("Today", "/tasks?view=today"), ("Upcoming", "/upcoming"), ("Board", "/board"),
                 ("Matrix", "/matrix"), ("Calendar", "/calendar"), ("Filters", "/filters"),
                 ("Templates", "/templates"), ("Activity", "/activity"), ("Setup", "/setup"),
                 ("Settings", "/settings"), ("Import CSV", "/import"), ("New task", "/tasks/new")]
        out += [{"kind": "page", "label": n, "url": u} for n, u in pages if not q or low in n.lower()]
        for p in svc.db.list_projects():
            if not q or low in p["name"].lower():
                out.append({"kind": "project", "label": p["name"], "url": f"/tasks?view=all&project={p['name']}"})
        owner = h.me_owner(request)
        for fl in svc.db.list_filters(owner["id"] if owner else None):
            if not q or low in fl["name"].lower():
                out.append({"kind": "filter", "label": fl["name"], "url": f"/filters/{fl['id']}"})
        if q:
            if q.lstrip("#").isdigit():
                t = svc.db.get_task(int(q.lstrip("#")))
                if t:
                    out.insert(0, {"kind": "task", "label": f"#{t.id} {t.title}", "url": f"/tasks/{t.id}"})
            for t in svc.db.find_tasks(TaskFilter(statuses=None, text=q, order="rank", limit=12)):
                out.append({"kind": "task", "label": f"#{t.id} {t.title}" + (" ✓" if t.is_closed else ""),
                            "url": f"/tasks/{t.id}"})
        return {"results": out[:30]}

    # --------------------------------------------------------------- filters
    @app.get("/filters", response_class=HTMLResponse)
    async def filters(request: Request):
        owner = h.me_owner(request)
        return render(request, "filters.html", filters=svc.db.list_filters(owner["id"] if owner else None),
                      owner=owner, values={}, errors=[])

    @app.post("/filters", response_class=HTMLResponse)
    async def save_filter(request: Request):
        f, owner = form(request), h.me_owner(request)
        name, query = f.get("name", "").strip()[:80], f.get("query", "").strip()[:1000]
        fid = int(f["id"]) if f.get("id", "").isdigit() else None
        errors = []
        if not name:
            errors.append("Give the filter a name")
        try:
            svc.check_filter(query, request.state.me.id)
        except ServiceError as exc:
            errors.append(str(exc))
        private = f.get("private") == "1"
        if private and not owner:
            errors.append("A personal filter needs your Telegram account linked to an owner (Setup → Owners)")
        same = svc.db.find_filter(name, owner["id"] if owner else None)
        if same and same["id"] != fid:
            errors.append(f"A filter called '{name}' already exists")
        if errors:
            return render(request, "filters.html", status_code=400, owner=owner, values=f, errors=errors,
                          filters=svc.db.list_filters(owner["id"] if owner else None))
        new_id = svc.db.save_filter(name, query, owner_id=owner["id"] if private else None,
                                    color=f.get("color", ""), favourite=f.get("favourite") == "1", filter_id=fid)
        return go(f"/filters/{new_id}", f"Filter '{name}' saved.")

    def filter_or_404(request: Request, filter_id: int):
        fl = svc.db.get_filter(filter_id)
        owner = h.me_owner(request)
        if not fl or (fl["owner_id"] and (not owner or owner["id"] != fl["owner_id"])):
            raise HTTPException(404, "That filter does not exist.")
        return fl

    @app.get("/filters/{filter_id}", response_class=HTMLResponse)
    async def run_filter(request: Request, filter_id: int):
        fl = filter_or_404(request, filter_id)
        params = dict(request.query_params)
        group, sort = display_options(request, f"filter:{filter_id}", params)
        try:
            lists = svc.run_filter(fl["query"], request.state.me.id, order=sort)
            error = None
        except ServiceError as exc:
            lists, error = [], str(exc)
        from .app import group_tasks

        lists = [(label, group_tasks(tasks, group, svc.today()), len(tasks)) for label, tasks in lists]
        return render(request, "filter.html", fl=fl, lists=lists, error=error, group=group, sort=sort)

    @app.post("/filters/{filter_id}/delete")
    async def delete_filter(request: Request, filter_id: int):
        fl = filter_or_404(request, filter_id)
        svc.db.delete_filter(filter_id)
        return go("/filters", f"Filter '{fl['name']}' deleted.")

    # ------------------------------------------------------------- templates
    @app.get("/templates", response_class=HTMLResponse)
    async def templates_page(request: Request, category: str = ""):
        items = te.all_templates(svc.db)
        cats = sorted({t.get("category", "") for t in items})
        shown = [t for t in items if not category or t.get("category") == category]
        return render(request, "templates.html", items=shown, cats=cats, category=category,
                      projects=svc.db.list_projects())

    @app.get("/templates/{slug}", response_class=HTMLResponse)
    async def template_page(request: Request, slug: str):
        try:
            tpl = te.get(svc.db, slug)
        except te.TemplateError as exc:
            raise HTTPException(404, str(exc)) from None
        owner = h.me_owner(request)
        values = {"project": tpl["name"], "start": format_date(svc.today()),
                  "owner": owner["name"] if owner else h.cfg.default_owner}
        preview = te.plan(svc, tpl, "Preview " + tpl["name"], svc.today(), values["owner"])
        return render(request, "template.html", tpl=tpl, values=values, plan=preview, errors=[], **h.choices())

    @app.post("/templates/{slug}/use", response_class=HTMLResponse)
    async def use_template(request: Request, slug: str):
        f, me = form(request), request.state.me
        try:
            tpl = te.get(svc.db, slug)
        except te.TemplateError as exc:
            raise HTTPException(404, str(exc)) from None
        errors = []
        try:
            start = svc._parse(parse_date, f.get("start", "") or "today", svc.today()) or svc.today()
            p = te.plan(svc, tpl, f.get("project", ""), start, f.get("owner", "") or h.cfg.default_owner,
                        f.get("feature", "").strip() or None)
        except (ServiceError, te.TemplateError) as exc:
            errors.append(str(exc))
        if errors:
            preview = te.plan(svc, tpl, "Preview", svc.today(), h.cfg.default_owner)
            return render(request, "template.html", status_code=400, tpl=tpl, values=f, plan=preview,
                          errors=errors, **h.choices())
        project_id, warnings = te.apply(svc, p, me.actor, me.id or None, me.id or None)
        if tpl.get("layout") == "board":
            url = f"/board?project={p.project}"
        else:
            url = f"/tasks?view=all&project={p.project}&group=feature&sort=manual"
        msg = f"“{tpl['name']}” added {p.count} items to {p.project}."
        if p.filters:
            msg += f" Filters: {', '.join(x['name'] for x in p.filters)}."
        if warnings:
            msg += "\n❗ " + "\n❗ ".join(warnings[:5])
        return go(url, msg)

    @app.post("/templates/save")
    async def save_template(request: Request):
        f, me = form(request), request.state.me
        project, name = f.get("project", ""), f.get("name", "").strip()[:80]
        if not name:
            return go("/templates", "❗ Give the template a name.")
        try:
            body = te.from_project(svc, project, name, f.get("category", "").strip()[:40] or "My templates",
                                   f.get("feature", "").strip() or None)
        except te.TemplateError as exc:
            return go("/templates", f"❗ {exc}")
        slug = "my-" + te.slugify(name)
        if slug in te.builtin():
            slug += "-2"
        svc.db.save_template(slug, name, body["kind"], body["category"], body["layout"], body, me.actor)
        return go(f"/templates/{slug}", f"Template '{name}' saved from {project}.")

    @app.post("/templates/{slug}/delete")
    async def delete_template(request: Request, slug: str):
        if slug in te.builtin() or not svc.db.get_template(slug):
            return go("/templates", "❗ Only templates you saved can be deleted.")
        svc.db.delete_template(slug)
        return go("/templates", "Template deleted.")

    # --------------------------------------------------------------- activity
    def activity_rows(params: dict):
        tz = h.cfg.timezone
        since = until = None
        try:
            if params.get("since"):
                since = datetime.combine(date.fromisoformat(params["since"]), time(0), tzinfo=tz)
            if params.get("until"):
                until = datetime.combine(date.fromisoformat(params["until"]) + timedelta(days=1), time(0), tzinfo=tz)
        except ValueError:
            pass
        project = svc.db.get_project(params["project"]) if params.get("project") else None
        return svc.db.activity(actor=params.get("who") or None, project_id=project["id"] if project else None,
                               action=params.get("action") or None, since=since, until=until,
                               limit=2000 if params.get("csv") else 300)

    @app.get("/activity", response_class=HTMLResponse)
    async def activity(request: Request):
        params = {k: v for k, v in request.query_params.items() if v}
        if params.get("csv"):
            return Response(svc.activity_csv(activity_rows(params)), media_type="text/csv; charset=utf-8",
                            headers={"Content-Disposition": f'attachment; filename="activity_{svc.today()}.csv"'})
        rows = activity_rows(params)
        tz = h.cfg.timezone
        items = [(datetime.fromisoformat(r["at"]).astimezone(tz), r) for r in rows]
        return render(request, "activity.html", items=items, params=params, actors=svc.db.activity_actors(),
                      projects=svc.db.list_projects(include_archived=True),
                      query="&".join(f"{k}={v}" for k, v in params.items()))

    # ----------------------------------------------------------------- import
    @app.get("/import", response_class=HTMLResponse)
    async def import_page(request: Request):
        return render(request, "import.html", report=None, csv_text="")

    @app.post("/import", response_class=HTMLResponse)
    async def import_csv(request: Request):
        f, me = form(request), request.state.me
        upload = request.state.form.get("file")
        if isinstance(upload, UploadFile) and upload.filename:
            data = await upload.read(MAX_IMPORT + 1)
        else:
            data = f.get("csv_text", "").encode("utf-8")
        if not data:
            return go("/import", "❗ Choose a CSV file first.")
        if len(data) > MAX_IMPORT:
            return go("/import", "❗ The file is over 2 MB.")
        confirm = f.get("confirm") == "1"
        try:
            report = svc.import_csv(data, me.actor, dry_run=not confirm)
        except ServiceError as exc:
            return go("/import", f"❗ {exc}")
        if confirm and "created" in report:
            return go("/tasks?view=all&sort=created", f"Imported {report['created']} tasks.")
        text = data.decode("utf-8-sig", errors="replace")
        return render(request, "import.html", report=report, csv_text=text)

    # --------------------------------------------------------------- settings
    @app.get("/settings", response_class=HTMLResponse)
    async def settings_page(request: Request):
        owner = h.me_owner(request)
        goal = svc.goal_status(owner) if owner else None
        return render(request, "settings.html", owner=owner, goal=goal, HOME_CHOICES=HOME_CHOICES, THEMES=THEMES,
                      DAYS=DAYS)

    @app.post("/settings")
    async def save_settings(request: Request):
        f, me = form(request), request.state.me
        if not me.id:
            return go("/settings", "❗ Link your Telegram ID in the hub to keep personal settings.")
        if f.get("home") in HOME_CHOICES:
            svc.db.set_pref(me.id, "home", f["home"])
        if f.get("week_start") in ("mon", "sun"):
            svc.db.set_pref(me.id, "week_start", f["week_start"])
        if f.get("theme") in THEMES:
            svc.db.set_pref(me.id, "theme", f["theme"])
        owner = h.me_owner(request)
        if owner and f.get("section") == "owner":
            try:
                svc.db.set_owner_settings(owner["id"], **owner_settings_from_form(f, request))
            except ValueError as exc:
                return go("/settings", f"❗ {exc}")
        return go("/settings", "Settings saved.")

    def owner_settings_from_form(f: dict, request: Request) -> dict:
        def hhmm(value: str):
            value = value.strip()
            if not value:
                return None
            try:
                return time.fromisoformat(value).strftime("%H:%M")
            except ValueError:
                raise ValueError(f"'{value}' is not a time like 22:00") from None

        def number(value: str) -> int:
            return max(0, min(100, int(value))) if value.strip().isdigit() else 0

        days = [d for d in request.state.form.getlist("days_off") if d in DAYS]
        return {"notify_assigned": f.get("notify_assigned") == "1", "notify_completed": f.get("notify_completed") == "1",
                "notify_mentions": f.get("notify_mentions") == "1", "notify_status": f.get("notify_status") == "1",
                "quiet_start": hhmm(f.get("quiet_start", "")), "quiet_end": hhmm(f.get("quiet_end", "")),
                "daily_goal": number(f.get("daily_goal", "")), "weekly_goal": number(f.get("weekly_goal", "")),
                "days_off": ",".join(days), "vacation": f.get("vacation") == "1"}
