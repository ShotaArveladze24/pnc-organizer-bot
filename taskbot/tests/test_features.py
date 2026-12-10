"""Services added with the Todoist-style features: capture drafts, due times, undo, notifications, bulk edits,
CSV import, upcoming, goals and templates."""
from datetime import date, datetime, timedelta, timezone

import pytest

from taskbot import templates_engine as te
from taskbot.db import TaskFilter
from taskbot.models import Priority, Status
from taskbot.services import ACTOR_ID, ServiceError


def make(svc, title="Task", **fields):
    draft = svc.new_draft(title)
    for k, v in fields.items():
        svc.set_draft_field(draft, k, v)
    return svc.create_from_draft(draft, chat_id=1, user_id=1, actor="t")


def test_capture_draft_fills_fields_and_reminders(svc):
    svc.db.add_project("Website")
    d = svc.capture_draft("Ship it monday 09:30 p0 >Website #release !-1h")
    assert (d.title, d.deadline, d.due_time, d.priority, d.project, d.tags) == (
        "Ship it", "2026-11-23", "09:30", Priority.CRITICAL, "Website", ["release"])
    t = svc.create_from_draft(d, 1, 1, "t")
    assert t.due_time == "09:30"
    rem = svc.db.reminders(t.id)[0]
    # reminder 1h before the due time, not before TASKBOT_DEADLINE_TIME
    fire = svc.reminder_fire_time(rem, t).astimezone(svc.cfg.timezone)
    assert (fire.hour, fire.minute) == (8, 30)


def test_capture_draft_defaults_and_no_date(svc):
    assert svc.capture_draft("Plain").deadline == "2026-11-27"  # today + 7
    assert svc.capture_draft("Someday no date").deadline is None


def test_time_needs_deadline(svc):
    t = make(svc, "x", deadline="none")
    with pytest.raises(ServiceError):
        svc.set_field(t.id, "time", "10:00", "t")
    t2 = make(svc, "y", deadline="25/11/2026")
    svc.set_field(t2.id, "time", "3pm", "t")
    assert svc.require_task(t2.id).due_time == "15:00"
    svc.set_field(t2.id, "deadline", "none", "t")
    assert svc.require_task(t2.id).due_time is None


def test_every_bang_counts_from_completion(svc):
    t = make(svc, "water plants", deadline="10/11/2026")
    svc.set_field(t.id, "recurrence", "every! 3 days", "t")
    spawned = svc.set_status(t.id, Status.COMPLETED, "t")
    assert spawned[0].deadline == date(2026, 11, 23)  # 20/11 + 3


def test_recurring_subtasks_come_back(svc):
    t = make(svc, "weekly review", deadline="20/11/2026", recurrence="weekly")
    svc.add_subtask(t.id, "inbox zero", 1, 1, "t")
    new = svc.set_status(t.id, Status.COMPLETED, "t")[0]
    assert [s.title for s in svc.db.subtasks(new.id)] == ["inbox zero"]


def test_undo_complete_with_spawn(svc):
    t = make(svc, "r", deadline="20/11/2026", recurrence="daily")
    spawned = svc.set_status(t.id, Status.COMPLETED, "t")
    svc.undo(svc.last_undo, "t")
    assert svc.require_task(t.id).status == Status.TO_START
    assert svc.db.get_task(spawned[0].id) is None  # the next occurrence is taken back


def test_delete_is_soft_and_undoable(svc):
    t = make(svc, "parent")
    sub = svc.add_subtask(t.id, "child", 1, 1, "t")
    undo_id = svc.delete_task(t.id, "t")
    assert svc.db.get_task(t.id) is None and svc.db.get_task(sub.id) is None
    assert svc.db.find_tasks(TaskFilter(statuses=None)) == []
    svc.undo(undo_id, "t")
    assert svc.db.get_task(sub.id).parent_id == t.id
    with pytest.raises(ServiceError):
        svc.undo(undo_id, "t")  # only once


def test_purge_after_window(svc):
    t = make(svc, "old")
    svc.delete_task(t.id, "t")
    assert svc.purge_deleted() == 0
    svc.current = svc.current + timedelta(days=31)
    assert svc.purge_deleted() == 1
    assert svc.db.get_task(t.id, include_deleted=True) is None


def test_undo_move(svc):
    svc.db.add_project("A")
    t = make(svc, "m")
    before = t.project
    svc.move(t.id, "A", None, "t")
    svc.undo(svc.last_undo, "t")
    assert svc.require_task(t.id).project == before


def test_notifications_assign_complete_mention_and_quiet_hours(svc):
    svc.db.add_owner("Anna", 77)
    token = ACTOR_ID.set(1)
    try:
        t = make(svc, "for anna", owner="Anna")  # assigned → Anna is told
        svc.set_status(t.id, Status.COMPLETED, "Anna")  # creator is user 1 = the actor: not told
        svc.add_note(t.id, "thanks @Anna and @Ghost", "t")
    finally:
        ACTOR_ID.reset(token)
    texts = [(n["chat_id"], n["text"]) for n in svc.db.pending_notifications()]
    assert [c for c, _ in texts] == [77, 77]
    assert "assigned you" in texts[0][1] and "mentioned you" in texts[1][1]
    anna = svc.db.get_owner("Anna")
    svc.db.set_owner_settings(anna["id"], quiet_start="09:00", quiet_end="12:00", notify_mentions=False)
    assert svc.in_quiet_hours(77)  # 10:00 Rome
    svc.add_note(t.id, "@Anna again", "t")
    assert len(svc.db.pending_notifications()) == 2  # mentions turned off


def test_completion_told_to_creator(svc):
    svc.db.add_owner("Anna", 77)
    t = make(svc, "mine")  # created by user 1
    token = ACTOR_ID.set(77)
    try:
        svc.set_status(t.id, Status.COMPLETED, "Anna")
    finally:
        ACTOR_ID.reset(token)
    assert [n["chat_id"] for n in svc.db.pending_notifications()] == [1]


def test_bulk(svc):
    a, b = make(svc, "a"), make(svc, "b")
    done, errors = svc.bulk([a.id, b.id, 999], "priority", "1", "t")
    assert done == 2 and len(errors) == 1
    svc.bulk([a.id, b.id], "tag", "x y", "t")
    assert svc.require_task(a.id).tags == ["x", "y"]
    svc.bulk([a.id], "status", "done", "t")
    assert svc.require_task(a.id).status == Status.COMPLETED
    svc.bulk([a.id, b.id], "delete", "", "t")
    assert svc.db.get_task(b.id) is None


def test_reorder_manual(svc):
    a, b, c = make(svc, "a"), make(svc, "b"), make(svc, "c")
    svc.reorder([c.id, a.id, b.id])
    assert [t.id for t in svc.db.find_tasks(TaskFilter(order="manual"))] == [c.id, a.id, b.id]


def test_upcoming(svc):
    make(svc, "late", deadline="01/11/2026")
    make(svc, "today", deadline="20/11/2026")
    make(svc, "next", deadline="22/11/2026")
    overdue, days = svc.upcoming(7)
    assert [t.title for t in overdue] == ["late"] and len(days) == 7
    assert [t.title for t in days[0][1]] == ["today"] and [t.title for t in days[2][1]] == ["next"]


def test_import_roundtrip(svc):
    make(svc, "exported", priority="1", tags="a b", deadline="30/11/2026")
    data = svc.export_csv()
    report = svc.import_csv(data, "t", dry_run=True)
    assert report["rows"] == 1 and not report["errors"] and len(svc.db.find_tasks()) == 1
    svc.import_csv(data, "t", dry_run=False)
    tasks = svc.db.find_tasks()
    assert len(tasks) == 2 and tasks[1].tags == ["a", "b"] and tasks[1].priority == Priority.HIGH


def test_import_creates_names_and_parents(svc):
    csv = ("id,title,owner,project,feature,parent,deadline,due_time\n"
           "1,Parent,Zoe,Newproj,Phase 1,,25/11/2026,10:00\n2,Child,,Newproj,,1,,\n").encode()
    report = svc.import_csv(csv, "t", dry_run=True)
    assert report["new"]["owner"] == ["Zoe"] and report["new"]["project"] == ["Newproj"]
    svc.import_csv(csv, "t", dry_run=False)
    parent, child = svc.db.find_tasks(TaskFilter(statuses=None, order="created"))[::-1]
    assert child.parent_id == parent.id and parent.due_time == "10:00" and parent.feature == "Phase 1"


def test_import_errors_block(svc):
    report = svc.import_csv(b"title;priority\nok;1\nbad;77\n", "t", dry_run=False)
    assert report["errors"] and "created" not in report and svc.db.find_tasks() == []
    with pytest.raises(ServiceError):
        svc.import_csv(b"name\nx\n", "t")


def test_goals_and_streak(svc):
    svc.db.set_owner_user("PNC", 1)
    owner = svc.db.owner_by_user(1)
    svc.db.set_owner_settings(owner["id"], daily_goal=1, weekly_goal=5)
    tz = svc.cfg.timezone
    for days_ago in (0, 1, 2):
        t = make(svc, f"t{days_ago}")
        when = datetime(2026, 11, 20, 12, tzinfo=tz) - timedelta(days=days_ago)
        svc.db.update_task(t.id, status=Status.COMPLETED, completed_at=when.astimezone(timezone.utc))
    g = svc.goal_status(svc.db.owner_by_user(1))
    assert (g["today"], g["streak"]) == (1, 3)


def test_info_items_are_not_counted(svc):
    t = make(svc, "read me", deadline="01/11/2026")
    svc.set_info(t.id, True, "t")
    assert svc.overdue() == [] and svc.stats()["total"] == 0
    with pytest.raises(ServiceError):
        svc.set_status(t.id, Status.COMPLETED, "t")


def test_every_builtin_template_applies(svc):
    for tpl in te.all_templates(svc.db):
        plan = te.plan(svc, tpl, tpl["name"], date(2026, 11, 20), "PNC")
        te.apply(svc, plan, "t", 1, 1)
        assert svc.db.get_project(tpl["name"])
    assert len(te.builtin()) >= 16
    assert svc.db.find_filter("Do first")  # the Eisenhower setup's filters


def test_save_project_as_template_and_reuse(svc):
    tpl = te.get(svc.db, "weekly-review")
    te.apply(svc, te.plan(svc, tpl, "Mine", date(2026, 11, 20), "PNC"), "t", 1, 1)
    body = te.from_project(svc, "Mine", "Copy", "Mine")
    svc.db.save_template("my-copy", "Copy", "project", "Mine", "list", body, "t")
    again = te.plan(svc, te.get(svc.db, "my-copy"), "Second", date(2026, 12, 1), "PNC")
    assert again.count == te.plan(svc, tpl, "x", date(2026, 11, 20), "PNC").count
    assert any(t.recurrence for t in again.tasks)
