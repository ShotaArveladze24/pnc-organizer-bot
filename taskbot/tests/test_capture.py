from datetime import date

import pytest

from taskbot import capture
from taskbot.capture import NO_DATE, RuleError, next_occurrence, parse_capture, parse_date_phrase, parse_rule

FRI = date(2026, 11, 20)  # a Friday


@pytest.mark.parametrize("text,expected", [
    ("today", date(2026, 11, 20)), ("tomorrow", date(2026, 11, 21)), ("domani", date(2026, 11, 21)),
    ("monday", date(2026, 11, 23)), ("next monday", date(2026, 11, 23)), ("friday", date(2026, 11, 27)),
    ("next week", date(2026, 11, 23)), ("end of month", date(2026, 11, 30)), ("in 3 days", date(2026, 11, 23)),
    ("+2w", date(2026, 12, 4)), ("25/12", date(2026, 12, 25)), ("2027-01-05", date(2027, 1, 5)),
    ("next month", date(2026, 12, 1)),
])
def test_date_phrases(text, expected):
    assert parse_date_phrase(text, FRI) == expected


def test_no_date_and_unknown():
    assert parse_date_phrase("no date", FRI) is NO_DATE
    assert parse_date_phrase("banana", FRI) is None


@pytest.mark.parametrize("text,rule", [
    ("daily", "daily"), ("every day", "every day"), ("every 2 weeks", "every 2 weeks"),
    ("every weekday", "every weekday"), ("every mon and fri", "every mon,fri"), ("every 1st monday", "every 1st mon"),
    ("every! 3 days", "every! 3 days"), ("every last friday", "every last fri"),
])
def test_rules(text, rule):
    assert parse_rule(text) == rule


def test_bad_rule():
    with pytest.raises(RuleError):
        parse_rule("every so often")


def test_next_occurrence():
    assert next_occurrence(FRI, "every weekday") == date(2026, 11, 23)
    assert next_occurrence(FRI, "every mon,fri") == date(2026, 11, 23)
    assert next_occurrence(date(2026, 11, 2), "every 1st mon") == date(2026, 12, 7)
    assert next_occurrence(FRI, "every 2 weeks") == date(2026, 12, 4)
    # every! counts from the completion day, not from the deadline
    assert next_occurrence(date(2026, 11, 1), "every! 3 days", done_on=FRI) == date(2026, 11, 23)
    assert next_occurrence(date(2026, 1, 31), "monthly") == date(2026, 2, 28)


def test_capture_everything():
    cap = parse_capture('Call Anna about the offer friday 15:00 p1 @Anna >Website/Checkout ~Work #client !-30m every 2 weeks',
                        FRI, owners=["PNC", "Anna"], projects=["Website"], features={"Website": ["Checkout"]},
                        folders=["Work"])
    assert cap.title == "Call Anna about the offer"
    assert (cap.deadline, cap.due_time, cap.priority) == (date(2026, 11, 27), "15:00", 1)
    assert (cap.owner, cap.project, cap.feature, cap.folder) == ("Anna", "Website", "Checkout", "Work")
    assert cap.tags == ["client"] and cap.reminders == ["-30m"] and cap.recurrence == "every 2 weeks"
    assert {k for k, _ in cap.parts} >= {"date", "time", "priority", "owner", "project"}


def test_capture_unknown_names_stay_in_title():
    cap = parse_capture("Ask @Nobody about >Mars", FRI, owners=["PNC"], projects=["Website"])
    assert cap.owner is None and cap.project is None
    assert "@Nobody" in cap.title and ("owner", "Nobody") in [tuple(u) for u in cap.unknown]


def test_capture_repeat_without_date_starts_at_first_occurrence():
    cap = parse_capture("Standup every weekday", date(2026, 11, 21), owners=[], projects=[])  # Saturday
    assert cap.deadline == date(2026, 11, 23) and cap.title == "Standup"


def test_capture_plain_text_untouched():
    cap = parse_capture("Buy 2 tickets for the 3pm show", FRI, owners=[], projects=[])
    assert capture.describe_rule("every! 3 days").startswith("every 3 days")
    assert cap.title == "Buy 2 tickets for the show" and cap.due_time == "15:00"
