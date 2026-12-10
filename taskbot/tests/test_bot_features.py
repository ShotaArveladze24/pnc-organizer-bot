# ruff: noqa: F811 - pytest fixtures imported from the older test module are used as arguments
"""Telegram commands added with the Todoist-style features."""
from taskbot.models import Status

from .test_bot import env, find_button, sent_texts  # noqa: F401 - fixture


def test_capture_card_shows_what_was_understood(env):
    bot, svc, send, press = env
    send("Pay rent end of month 09:00 p1 every month !-1d")
    card = sent_texts(bot)[-1]
    assert "Understood" in card and "at 09:00" in card and "Repeats" in card
    press(find_button(bot, "dc:"))
    t = svc.require_task(1)
    assert (t.title, t.deadline.isoformat(), t.due_time, t.recurrence) == ("Pay rent", "2026-11-30", "09:00",
                                                                           "every month")
    assert len(svc.db.reminders(1)) == 1


def test_link_only_still_named_after_link(env):
    bot, svc, send, press = env
    svc.cfg.fetch_link_titles = False
    send("https://example.com/page tomorrow")
    press(find_button(bot, "dc:"))
    t = svc.require_task(1)
    assert t.title == "https://example.com/page" and t.deadline.isoformat() == "2026-11-21"


def test_done_has_undo(env):
    bot, svc, send, press = env
    send("x")
    press(find_button(bot, "dc:"))
    send("/done 1")
    press(find_button(bot, "u:"))
    assert svc.require_task(1).status == Status.TO_START
    assert "Undone" in sent_texts(bot)[-1]


def test_delete_then_undo_command(env):
    bot, svc, send, press = env
    send("x")
    press(find_button(bot, "dc:"))
    press("ta:1:delok")
    assert svc.db.get_task(1) is None
    send("/undo")
    assert svc.db.get_task(1) and "restored" in sent_texts(bot)[-1]


def test_upcoming_filters_templates_activity_goals(env):
    bot, svc, send, press = env
    send("Due soon tomorrow p0")
    press(find_button(bot, "dc:"))
    send("/upcoming 7")
    assert "Due soon" in sent_texts(bot)[-1]
    send("/filter save Crit | p0")
    assert "Due soon" in sent_texts(bot)[-1]
    send("/filters")
    press(find_button(bot, "fl:"))
    send("/filter del Crit")
    assert svc.db.find_filter("Crit") is None
    send("/templates")
    assert "Weekly Review" in sent_texts(bot)[-1]
    send("/template Weekly Review | My week")
    assert svc.db.get_project("My week")
    send("/template save My week | Week copy")
    assert svc.db.get_template("my-week-copy")
    send("/activity 2")
    assert "created" in sent_texts(bot)[-1]
    send("/goals daily 2")
    assert "Link your Telegram" in sent_texts(bot)[-1]
    svc.db.set_owner_user("PNC", 1)
    send("/goals daily 2")
    assert "today 0/2" in sent_texts(bot)[-1]


def test_note_mentions_queue_notification(env):
    bot, svc, send, press = env
    svc.db.add_owner("Anna", 55)
    send("x")
    press(find_button(bot, "dc:"))
    send("/note 1 please check @Anna")
    assert "Told: Anna" in sent_texts(bot)[-1]
    assert [n["chat_id"] for n in svc.db.pending_notifications()] == [55]
