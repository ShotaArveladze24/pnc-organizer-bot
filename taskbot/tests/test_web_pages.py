# ruff: noqa: F811 - pytest fixtures imported from the older test module are used as arguments
"""The web pages added with the Todoist-style features."""
import re

from taskbot.models import Status

from .test_web import HUB, calls, client, csrf, make  # noqa: F401 - fixtures


def token(client):
    return csrf(client, "/settings")


def test_new_pages_render(client, svc):
    make(svc, "Shown", deadline="21/11/2026")
    for url in ("/upcoming", "/upcoming?days=7", "/board", "/filters", "/templates", "/templates/weekly-review",
                "/activity", "/import", "/settings", "/calendar", "/tasks?view=open&group=priority&sort=title"):
        r = client.get(url)
        assert r.status_code == 200, url
        assert 'class="side"' in r.text  # the sidebar
    assert "Shown" in client.get("/upcoming").text


def test_home_follows_preference(client, svc):
    assert client.get("/").headers["location"] == "/tasks?view=today"
    client.post("/settings", data={"csrf": token(client), "home": "/upcoming", "theme": "dark", "week_start": "sun"})
    assert client.get("/").headers["location"] == "/upcoming"
    page = client.get("/calendar").text
    assert 'data-theme="dark"' in page and page.index(">Sun<") < page.index(">Mon<")


def test_quick_add_understands_tokens(client, svc):
    svc.db.add_project("Website")
    r = client.post("/quick", data={"csrf": token(client), "text": "Fix header tomorrow 10:00 p1 >Website #ui",
                                    "back": "/tasks"})
    assert r.status_code == 303
    t = svc.db.find_tasks()[0]
    assert (t.title, t.due_time, int(t.priority), t.project, t.tags) == ("Fix header", "10:00", 1, "Website", ["ui"])
    j = client.get("/api/parse", params={"text": "Call @PNC friday"}).json()
    assert j["title"] == "Call" and {p[0] for p in j["parts"]} == {"owner", "date"}


def test_quick_add_on_a_day(client, svc):
    client.post("/quick", data={"csrf": token(client), "text": "On that day", "deadline": "2026-11-25"})
    assert svc.db.find_tasks()[0].deadline.isoformat() == "2026-11-25"


def test_delete_shows_undo_and_undo_works(client, svc):
    t = make(svc, "Oops")
    r = client.post(f"/tasks/{t.id}/delete", data={"csrf": token(client)})
    undo = r.cookies.get("pnc_undo") or re.search(r"pnc_undo=(\d+)", r.headers.get("set-cookie", "")).group(1)
    page = client.get("/tasks", cookies={"pnc_flash": "x", "pnc_undo": undo}).text
    assert f'action="/undo/{undo}"' in page
    client.post(f"/undo/{undo}", data={"csrf": token(client)})
    assert svc.db.get_task(t.id)


def test_board_move_api(client, svc):
    t = make(svc, "Card")
    r = client.post("/api/move", json={"id": t.id, "status": 1, "order": [t.id]}, headers={"X-CSRF": token(client)})
    assert r.json()["ok"] and svc.require_task(t.id).status == Status.IN_PROGRESS
    assert client.post("/api/move", json={"id": t.id, "status": 1}, headers={"X-CSRF": "bad"}).status_code == 403
    assert "Card" in client.get("/board").text


def test_bulk_and_reorder(client, svc):
    a, b = make(svc, "a"), make(svc, "b")
    client.post("/bulk", data={"csrf": token(client), "ids": [str(a.id), str(b.id)], "action": "priority",
                               "value": "0", "back": "/tasks"})
    assert all(int(svc.require_task(i).priority) == 0 for i in (a.id, b.id))
    client.post("/api/reorder", json={"order": [b.id, a.id]}, headers={"X-CSRF": token(client)})
    page = client.get("/tasks?view=open&sort=manual").text
    assert page.index(">b<") < page.index(">a<") and "sortable" in page


def test_filters_crud(client, svc):
    make(svc, "critical", priority="0", deadline="none")
    r = client.post("/filters", data={"csrf": token(client), "name": "Crit", "query": "p0"})
    fid = int(r.headers["location"].rsplit("/", 1)[1])
    assert "critical" in client.get(f"/filters/{fid}").text
    bad = client.post("/filters", data={"csrf": token(client), "name": "Bad", "query": "p0 & project: Mars"})
    assert bad.status_code == 400 and "Unknown project" in bad.text
    client.post(f"/filters/{fid}/delete", data={"csrf": token(client)})
    assert client.get(f"/filters/{fid}").status_code == 404
    multi = svc.db.find_filter("Matrix as lists")
    assert client.get(f"/filters/{multi['id']}").status_code == 200


def test_use_and_save_template(client, svc):
    r = client.post("/templates/meeting-agenda/use", data={"csrf": token(client), "project": "Board meeting",
                                                            "start": "23/11/2026", "owner": "PNC"})
    assert r.status_code == 303 and svc.db.get_project("Board meeting")
    r = client.post("/templates/save", data={"csrf": token(client), "project": "Board meeting", "name": "Our agenda"})
    assert r.headers["location"] == "/templates/my-our-agenda"
    assert "Our agenda" in client.get("/templates").text
    client.post("/templates/my-our-agenda/delete", data={"csrf": token(client)})
    assert svc.db.get_template("my-our-agenda") is None


def test_import_preview_then_confirm(client, svc):
    data = "title;priority;deadline\nFrom file;1;30/11/2026\n".encode()
    r = client.post("/import", data={"csrf": token(client)}, files={"file": ("t.csv", data, "text/csv")})
    assert r.status_code == 200 and "From file" in r.text and svc.db.find_tasks() == []
    text = re.search(r'<textarea name="csv_text" hidden>(.*?)</textarea>', r.text, re.S).group(1)
    client.post("/import", data={"csrf": token(client), "confirm": "1", "csv_text": text.replace("&#34;", '"')})
    assert svc.db.find_tasks()[0].title == "From file"


def test_activity_and_csv(client, svc):
    make(svc, "logged")
    assert "logged" in client.get("/activity").text
    r = client.get("/activity?csv=1")
    assert r.headers["content-type"].startswith("text/csv") and "created" in r.text


def test_quick_find(client, svc):
    t = make(svc, "Needle in haystack")
    res = client.get("/api/find", params={"q": "needle"}).json()["results"]
    assert any(x["url"] == f"/tasks/{t.id}" for x in res)
    assert any(x["kind"] == "page" for x in client.get("/api/find", params={"q": "board"}).json()["results"])


def test_owner_settings(client, svc):
    svc.db.set_owner_user("PNC", 1)  # the hub user in HUB is 1
    client.post("/settings", data={"csrf": token(client), "section": "owner", "notify_assigned": "1",
                                   "quiet_start": "22:00", "quiet_end": "07:00", "daily_goal": "3",
                                   "days_off": ["sat", "sun"]})
    o = svc.db.owner_by_user(1)
    assert (o["notify_assigned"], o["notify_mentions"], o["quiet_start"], o["daily_goal"], o["days_off"]) == (
        1, 0, "22:00", 3, "sat,sun")
    assert "Bad" not in client.get("/settings").text


def test_setup_project_style_and_archive(client, svc):
    svc.db.add_project("Side")
    client.post("/setup/project/style", data={"csrf": token(client), "name": "Side", "color": "#2f6fdb", "favourite": "1"})
    p = svc.db.get_project("Side")
    assert (p["color"], p["favourite"]) == ("#2f6fdb", 1)
    client.post("/setup/project/archive", data={"csrf": token(client), "name": "Side"})
    assert "Side" not in [x["name"] for x in svc.db.list_projects()]
    assert "Archived projects" in client.get("/setup").text


def test_hub_button_on_every_page(client, svc):
    for url in ("/tasks", "/board", "/settings"):
        assert '<a href="/hub" class="hubbtn"' in client.get(url).text
