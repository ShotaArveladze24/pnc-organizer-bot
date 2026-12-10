import asyncio
import re

import httpx
import pytest

pytest.importorskip("fastapi")
from fastapi.testclient import TestClient  # noqa: E402

from taskbot import hub_access  # noqa: E402
from taskbot.config import Config  # noqa: E402
from taskbot.models import Priority, Status  # noqa: E402
from taskbot.web.app import create_app  # noqa: E402

SECRET = "test-hub-secret"
HUB = {"X-Hub-Secret": SECRET, "X-Hub-User": "1", "X-Hub-Name": "Anna%20B", "X-Hub-Admin": "0"}


def telegram_stub(calls):
    def handle(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        path = request.url.path
        if path.endswith("/sendDocument"):
            return httpx.Response(200, json={"ok": True, "result": {"message_id": 5, "document": {
                "file_id": "TG-FILE-1", "file_name": "plan.pdf", "mime_type": "application/pdf"}}})
        if path.endswith("/getFile"):
            return httpx.Response(200, json={"ok": True, "result": {"file_path": "documents/plan.pdf"}})
        if "/file/bot" in path:
            return httpx.Response(200, content=b"%PDF-1.4 test")
        return httpx.Response(404, json={"ok": False, "description": "not found"})
    return handle


@pytest.fixture
def calls():
    return []


@pytest.fixture
def client(svc, calls):
    svc.cfg.hub_secret = SECRET
    app = create_app(svc.cfg, svc, telegram=httpx.AsyncClient(transport=httpx.MockTransport(telegram_stub(calls))))
    return TestClient(app, headers=HUB, follow_redirects=False)


def csrf(client, url="/tasks/new"):
    return re.search(r'name="csrf" value="([0-9a-f]+)"', client.get(url).text).group(1)


def make(svc, title="Task", **fields):
    draft = svc.new_draft(title)
    for k, v in fields.items():
        svc.set_draft_field(draft, k, v)
    return svc.create_from_draft(draft, chat_id=100, user_id=1, actor="tester")


def test_refused_without_the_hub_key(svc):
    svc.cfg.hub_secret = SECRET
    plain = TestClient(create_app(svc.cfg, svc))
    r = plain.get("/tasks")
    assert r.status_code == 403 and r.headers["X-Hub-Required"] == "1"
    assert plain.get("/tasks", headers={"X-Hub-Secret": "wrong"}).status_code == 403
    # with no HUB_SECRET configured nobody gets in
    svc.cfg.hub_secret = ""
    assert TestClient(create_app(svc.cfg, svc)).get("/tasks", headers={"X-Hub-Secret": ""}).status_code == 403


def test_lists_views_and_filters(client, svc):
    make(svc, "Due today", deadline="today", priority="1")
    make(svc, "Later", deadline="+20d", tags="home")
    make(svc, "Overdue one", deadline="18/11/2026")
    make(svc, "Undated", deadline="none")
    r = client.get("/tasks")
    assert r.status_code == 200 and "Anna B" in r.text
    assert all(t in r.text for t in ("Due today", "Later", "Overdue one", "Undated"))
    assert r.text.index("Overdue one") < r.text.index("Due today") < r.text.index("Later") < r.text.index("Undated")
    today = client.get("/tasks?view=today").text
    assert "Due today" in today and "Overdue one" in today and "Later" not in today
    assert "Overdue one" in client.get("/tasks?view=overdue").text
    assert "Undated" in client.get("/tasks?view=nodate").text and "Later" not in client.get("/tasks?view=nodate").text
    assert "Due today" in client.get("/tasks?view=high").text and "Later" not in client.get("/tasks?view=high").text
    tagged = client.get("/tasks?tag=home").text
    assert "Later" in tagged and "Due today" not in tagged
    assert "Later" in client.get("/tasks?q=late").text
    assert "Unknown project" in client.get("/tasks?project=Nope").text
    day = client.get("/tasks?view=day&day=2026-11-20").text
    assert "Due 20/11/2026" in day and "Due today" in day and "Overdue one" not in day


def test_create_task_from_the_form(client, svc):
    token = csrf(client)
    svc.db.add_project("Website")
    svc.db.add_feature(svc.db.get_project("Website")["id"], "Login")
    r = client.post("/tasks/new", data={
        "csrf": token, "title": "Write specs", "priority": "1", "status": "0", "owner": "PNC",
        "deadline": "30/11/2026", "project": "Website", "feature": "Login", "folder": "", "tags": "work urgent",
        "recurrence": "weekly", "links": "https://example.com https://drive.google.com/d/x", "description": "Long text"})
    assert r.status_code == 303
    task = svc.db.find_tasks()[0]
    assert r.headers["location"] == f"/tasks/{task.id}"
    assert (task.title, task.priority, task.project, task.feature, task.recurrence) == (
        "Write specs", Priority.HIGH, "Website", "Login", "weekly")
    assert sorted(task.tags) == ["urgent", "work"] and task.description == "Long text"
    assert [link.kind for link in svc.db.links(task.id)] == ["source", "drive"]
    assert "(web)" in svc.db.history(task.id)[0]["actor"]
    page = client.get(f"/tasks/{task.id}")
    assert "Task #%d created." % task.id in page.text and "30/11/2026" in page.text


def test_create_shows_every_problem(client, svc):
    r = client.post("/tasks/new", data={"csrf": csrf(client), "title": "", "owner": "Nobody", "deadline": "31/02/2026",
                                        "project": "No PROJECT"})
    assert r.status_code == 400
    assert "title: cannot be empty" in r.text and "owner:" in r.text and "deadline:" in r.text
    assert svc.db.find_tasks() == []


def test_edit_several_fields_all_or_nothing(client, svc):
    t = make(svc, "Old")
    token = csrf(client, f"/tasks/{t.id}/edit")
    base = {"csrf": token, "title": "Old", "description": "", "priority": "9", "status": "0", "owner": "PNC",
            "deadline": "27/11/2026", "project": "No PROJECT", "feature": "", "folder": "", "tags": "",
            "recurrence": "", "parent": ""}
    bad = dict(base, title="New", owner="Ghost")
    r = client.post(f"/tasks/{t.id}/edit", data=bad)
    assert r.status_code == 400 and "owner" in r.text
    assert svc.db.get_task(t.id).title == "Old"
    good = dict(base, title="New", priority="0", deadline="2026-12-01", tags="a b")
    r = client.post(f"/tasks/{t.id}/edit", data=good)
    assert r.status_code == 303
    t2 = svc.db.get_task(t.id)
    assert (t2.title, t2.priority, t2.deadline.isoformat(), sorted(t2.tags)) == ("New", Priority.CRITICAL,
                                                                                  "2026-12-01", ["a", "b"])
    r = client.post(f"/tasks/{t.id}/edit", data=dict(good, deadline="01/12/2026"))
    assert r.status_code == 303 and "Nothing changed" in client.get(r.headers["location"]).text


def test_status_buttons_and_recurrence(client, svc):
    t = make(svc, "Weekly report", deadline="20/11/2026")
    svc.set_field(t.id, "recurrence", "weekly", "x")
    token = csrf(client)
    r = client.post(f"/tasks/{t.id}/status", data={"csrf": token, "status": "5", "back": "/matrix"})
    assert r.status_code == 303 and r.headers["location"] == "/matrix"
    assert svc.db.get_task(t.id).status == Status.COMPLETED
    assert len(svc.db.find_tasks()) == 2  # the next occurrence
    r = client.post(f"/tasks/{t.id}/status", data={"csrf": token, "status": "1", "back": "//evil.example"})
    assert r.headers["location"] == f"/tasks/{t.id}"


def test_csrf_is_required(client, svc):
    t = make(svc)
    assert client.post(f"/tasks/{t.id}/status", data={"status": "5"}).status_code == 403
    assert client.post(f"/tasks/{t.id}/status", data={"csrf": "0" * 32, "status": "5"}).status_code == 403
    assert svc.db.get_task(t.id).status == Status.TO_START


def test_notes_links_reminders_subtasks_delete(client, svc):
    t = make(svc, "Main", deadline="27/11/2026")
    token = csrf(client)
    client.post(f"/tasks/{t.id}/note", data={"csrf": token, "text": "Called the supplier"})
    client.post(f"/tasks/{t.id}/link", data={"csrf": token, "url": "https://docs.google.com/x", "title": "Spec"})
    assert "http" in client.get(client.post(f"/tasks/{t.id}/link", data={"csrf": token, "url": "ftp://x"})
                                .headers["location"].split("#")[0]).text
    client.post(f"/tasks/{t.id}/reminder", data={"csrf": token, "spec": "-1d"})
    r = client.post(f"/tasks/{t.id}/reminder", data={"csrf": token, "spec": "nonsense"})
    assert r.status_code == 303
    client.post(f"/tasks/{t.id}/subtask", data={"csrf": token, "title": "Step one"})
    page = client.get(f"/tasks/{t.id}").text
    assert "Called the supplier" in page and "Spec" in page and "before deadline (26/11/2026 09:00)" in page
    assert "Step one" in page and "0/1 done" in page
    rem = svc.db.reminders(t.id)[0]
    link = svc.db.links(t.id)[0]
    client.post(f"/tasks/{t.id}/reminder/{rem.id}/delete", data={"csrf": token})
    client.post(f"/tasks/{t.id}/link/{link.id}/delete", data={"csrf": token})
    assert svc.db.reminders(t.id) == [] and svc.db.links(t.id) == []
    r = client.post(f"/tasks/{t.id}/delete", data={"csrf": token})
    assert r.status_code == 303 and svc.db.get_task(t.id) is None
    assert client.get(f"/tasks/{t.id}").status_code == 404


def test_files_go_through_telegram(client, svc, calls):
    t = make(svc, "With file")
    token = csrf(client)
    r = client.post(f"/tasks/{t.id}/attach", data={"csrf": token},
                    files={"file": ("plan.pdf", b"%PDF-1.4 test", "application/pdf")})
    assert r.status_code == 303, r.text
    att = svc.db.attachments(t.id)[0]
    assert (att.file_id, att.file_name) == ("TG-FILE-1", "plan.pdf")
    send = calls[0]
    assert send.url.path.endswith("/sendDocument") and b'name="chat_id"\r\n\r\n1\r\n' in send.content
    r = client.get(f"/tasks/{t.id}/files/{att.id}")
    assert r.status_code == 200 and r.content == b"%PDF-1.4 test"
    assert "plan.pdf" in r.headers["content-disposition"]
    client.post(f"/tasks/{t.id}/files/{att.id}/delete", data={"csrf": token})
    assert svc.db.attachments(t.id) == []


def test_setup_owners_projects_features_folders(client, svc):
    token = csrf(client, "/setup")
    post = lambda url, **d: client.get(client.post(url, data=dict(csrf=token, **d)).headers["location"]  # noqa: E731
                                       .split("#")[0]).text
    assert "Owner &#39;Anna&#39; added" in post("/setup/owner/add", name="Anna", telegram_id="42")
    assert svc.db.get_owner("Anna")["telegram_user_id"] == 42
    post("/setup/owner/link", name="Anna", telegram_id="")
    assert svc.db.get_owner("Anna")["telegram_user_id"] is None
    assert "cannot be deleted" in post("/setup/owner/delete", name="PNC")
    post("/setup/owner/rename", name="Anna", new="Annie")
    assert svc.db.get_owner("Annie")
    post("/setup/project/add", name="Website")
    post("/setup/feature/add", project="Website", name="Login")
    post("/setup/feature/rename", project="Website", name="Login", new="Sign-in")
    post("/setup/project/rename", name="Website", new="Site")
    p = svc.db.get_project("Site")
    assert p and svc.db.get_feature(p["id"], "Sign-in")
    post("/setup/folder/add", name="Work")
    post("/setup/folder/rename", name="Work", new="Office")
    assert svc.db.get_folder("Office")
    t = make(svc, "In site", project="Site")
    post("/setup/project/delete", name="Site")
    assert svc.db.get_task(t.id).project == "No PROJECT"
    assert "default project cannot be deleted" in post("/setup/project/delete", name="No PROJECT")
    page = client.get("/setup").text
    assert "Annie" in page and "Office" in page


def test_matrix_calendar_more_export(client, svc):
    make(svc, "Urgent important", deadline="today", priority="0")
    make(svc, "Plan later", deadline="+30d", priority="1")
    m = client.get("/matrix").text
    assert m.index("Urgent important") < m.index("Plan later")
    cal = client.get("/calendar?month=2026-11").text
    assert "November 2026" in " ".join(cal.split()) and "•1" in cal and "/tasks?view=day&amp;day=2026-11-20" in cal
    assert client.get("/calendar?month=garbage").status_code == 200
    more = client.get("/more").text
    assert "Statistics" in more and "is <b>off</b>" in more
    client.post("/digest", data={"csrf": csrf(client, "/more"), "on": "1"})
    assert "is <b>on</b>" in client.get("/more").text
    csv = client.get("/export")
    assert csv.status_code == 200 and "Urgent important" in csv.content.decode("utf-8-sig")


def test_hub_access_list(monkeypatch):
    cfg = Config(token="x", allowed_users={1}, hub_secret="k", hub_url="http://hub", hub_app_slug="pnc")
    seen = {}
    answer = {"status": 200}

    def handle(request):
        seen["url"], seen["key"] = str(request.url), request.headers.get("x-hub-secret")
        if answer["status"] != 200:
            return httpx.Response(answer["status"])
        return httpx.Response(200, json={"telegram_ids": [8], "admin_telegram_id": 7})

    class Fake(httpx.AsyncClient):
        def __init__(self, **kw):
            super().__init__(transport=httpx.MockTransport(handle), **kw)

    monkeypatch.setattr(hub_access.httpx, "AsyncClient", Fake)
    monkeypatch.setattr(hub_access, "_ids", None)
    # before the hub answers: TASKBOT_ALLOWED_USERS
    assert hub_access.is_allowed(cfg, 1) and not hub_access.is_allowed(cfg, 8)
    answer["status"] = 500
    asyncio.run(hub_access.refresh(cfg))
    assert hub_access.is_allowed(cfg, 1)
    # once it answers, the hub decides (people with access + the Admin's ID)
    answer["status"] = 200
    asyncio.run(hub_access.refresh(cfg))
    assert seen == {"url": "http://hub/hub/api/apps/pnc/telegram-ids", "key": "k"}
    assert hub_access.is_allowed(cfg, 8) and hub_access.is_allowed(cfg, 7) and not hub_access.is_allowed(cfg, 1)
    # the hub goes down: the last list is kept
    answer["status"] = 500
    asyncio.run(hub_access.refresh(cfg))
    assert hub_access.is_allowed(cfg, 8) and not hub_access.is_allowed(cfg, 1)
    # without HUB_SECRET only TASKBOT_ALLOWED_USERS counts
    cfg.hub_secret = ""
    assert hub_access.is_allowed(cfg, 1) and not hub_access.is_allowed(cfg, 8)
