"""Typing a task "like you say it": dates, times, repeats, priority, owner, project, folder, tags and
reminders are read out of the text, and what is left is the title.

    Call Anna tomorrow at 15:00 p1 @Anna >Website/Checkout ~Work #client !-1h every monday

Tokens (the document's proposal, chosen by the owner):
    a date phrase   deadline     today, tomorrow, friday, next monday, 25/12, +3d, in 2 weeks, next week,
                                 end of month, no date
    at + time       due time     at 15:00, at 3pm, 15:00
    every …         repeat       every day, every 2 weeks, every weekday, every mon and fri, every 1st monday,
                                 every! 3 days (counted from completion)
    p0 … p3         priority     p0 Critical, p1 High, p2 Medium, p3 Low
    @Name           owner        @Anna, @"Anna Maria" or @Anna_Maria
    >Project[/Feature]           >Website/Checkout, >"New site"/"Check out"
    ~Folder         folder       ~Work
    #tag            tags         #urgent
    !spec           reminder     !-1d, !-2h, !in 2h, !+3d, !09:30

Also the repeat rules themselves (parse_rule, next_occurrence), shared by the bot, the web app and templates.
"""

from __future__ import annotations

import calendar
import re
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Optional

WEEKDAYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
WD_SHORT = tuple(d[:3] for d in WEEKDAYS)
ORDINALS = {"1st": 1, "first": 1, "2nd": 2, "second": 2, "3rd": 3, "third": 3, "4th": 4, "fourth": 4,
            "last": -1}
UNITS = {"day": "day", "days": "day", "week": "week", "weeks": "week", "month": "month", "months": "month",
         "year": "year", "years": "year"}
LEGACY = {"daily": "every day", "weekly": "every week", "monthly": "every month", "yearly": "every year"}
NO_DATE = object()  # the text said "no date"


class RuleError(ValueError):
    pass


# ------------------------------------------------------------------ helpers
def add_months(d: date, months: int) -> date:
    index = d.month - 1 + months
    year, month = d.year + index // 12, index % 12 + 1
    return date(year, month, min(d.day, calendar.monthrange(year, month)[1]))


def _weekday_index(word: str) -> Optional[int]:
    """monday, mon, tues, mondays → 0 …; None if it is not a day name."""
    w = word.lower()
    if w.endswith("s") and w[:-1] in WEEKDAYS:
        w = w[:-1]
    for i, name in enumerate(WEEKDAYS):
        if len(w) >= 3 and name.startswith(w):
            return i
    return None


def nth_weekday(year: int, month: int, weekday: int, n: int) -> date:
    days = [d for d in calendar.Calendar().itermonthdates(year, month) if d.month == month and d.weekday() == weekday]
    return days[-1] if n == -1 else days[min(n, len(days)) - 1]


# -------------------------------------------------------------- repeat rules
_WD_LIST = r"(?:mon|tue|wed|thu|fri|sat|sun)[a-z]*"


def parse_rule(text: str) -> Optional[str]:
    """A repeat as written by people → its canonical form, or None for "no repeat".

    Canonical forms: "every day", "every 3 weeks", "every weekday", "every mon,fri", "every 1st mon",
    "every last fri"; "every!" instead of "every" counts from the completion day. The old values
    daily, weekly, monthly and yearly keep working.
    """
    s = re.sub(r"\s+", " ", (text or "").strip().lower())
    if s in ("", "none", "no", "-", "off", "stop", "never", "nessuna"):
        return None
    if s in LEGACY:
        return s
    m = re.fullmatch(r"every(!?) (.+)", s)
    if not m:
        raise RuleError("A repeat starts with 'every', e.g. every day, every 2 weeks, every weekday, "
                        "every mon and fri, every 1st monday, every! 3 days (or daily, weekly, monthly, yearly)")
    bang, rest = m.group(1), m.group(2)
    head = f"every{bang}"
    m = re.fullmatch(r"(?:(\d+)|other) ?(days?|weeks?|months?|years?)", rest)
    if m:
        n = int(m.group(1)) if m.group(1) else 2
        if n < 1 or n > 999:
            raise RuleError("The repeat interval must be between 1 and 999")
        unit = UNITS[m.group(2)]
        return f"{head} {unit}" if n == 1 else f"{head} {n} {unit}s"
    if rest in UNITS:
        return f"{head} {UNITS[rest]}"
    if rest in ("weekday", "workday", "work day", "weekdays", "workdays"):
        return f"{head} weekday"
    m = re.fullmatch(r"(1st|2nd|3rd|4th|first|second|third|fourth|last) (" + _WD_LIST + ")", rest)
    if m:
        wd = _weekday_index(m.group(2))
        if wd is None:
            raise RuleError(f"Unknown day '{m.group(2)}'")
        n = ORDINALS[m.group(1)]
        return f"{head} {'last' if n == -1 else ('1st', '2nd', '3rd', '4th')[n - 1]} {WD_SHORT[wd]}"
    parts = [p for p in re.split(r"\s*(?:,|and|&|\s)\s*", rest) if p]
    days = []
    for p in parts:
        wd = _weekday_index(p)
        if wd is None:
            raise RuleError(f"Could not understand the repeat '{text}'")
        days.append(wd)
    return f"{head} " + ",".join(WD_SHORT[d] for d in sorted(set(days)))


def describe_rule(rule: Optional[str]) -> str:
    if not rule:
        return ""
    text = LEGACY.get(rule, rule)
    return text.replace("every!", "every") + (" after completion" if text.startswith("every!") else "")


def next_occurrence(d: date, rule: str, done_on: Optional[date] = None) -> date:
    """The next deadline after `d` (or after `done_on` for "every!" rules)."""
    rule = LEGACY.get(rule, rule)
    if not rule.startswith("every"):
        raise RuleError(f"Unknown repeat '{rule}'")
    base = done_on if rule.startswith("every!") and done_on else d
    rest = rule.split(" ", 1)[1]
    m = re.fullmatch(r"(?:(\d+) )?(day|week|month|year)s?", rest)
    if m:
        n = int(m.group(1) or 1)
        unit = m.group(2)
        if unit == "day":
            return base + timedelta(days=n)
        if unit == "week":
            return base + timedelta(weeks=n)
        return add_months(base, n if unit == "month" else 12 * n)
    if rest == "weekday":
        nxt = base + timedelta(days=1)
        while nxt.weekday() > 4:
            nxt += timedelta(days=1)
        return nxt
    m = re.fullmatch(r"(1st|2nd|3rd|4th|last) (\w{3})", rest)
    if m:
        n, wd = ORDINALS[m.group(1)], WD_SHORT.index(m.group(2))
        cand = nth_weekday(base.year, base.month, wd, n)
        if cand <= base:
            nm = add_months(base.replace(day=1), 1)
            cand = nth_weekday(nm.year, nm.month, wd, n)
        return cand
    days = {WD_SHORT.index(x) for x in rest.split(",")}
    nxt = base + timedelta(days=1)
    while nxt.weekday() not in days:
        nxt += timedelta(days=1)
    return nxt


def first_occurrence(rule: str, today: date) -> date:
    """The first deadline of a new repeating task: today if the rule allows it, else the next match."""
    rule = LEGACY.get(rule, rule)
    rest = rule.split(" ", 1)[1]
    if re.fullmatch(r"(?:\d+ )?(day|week|month|year)s?", rest):
        return today
    return next_occurrence(today - timedelta(days=1), rule.replace("every!", "every"))


# ------------------------------------------------------------- date phrases
def parse_date_phrase(s: str, today: date):
    """A date phrase → date, NO_DATE, or None when it is not a date phrase."""
    s = re.sub(r"\s+", " ", s.strip().lower())
    if s in ("no date", "nodate", "no deadline"):
        return NO_DATE
    if s in ("today", "tod", "oggi"):
        return today
    if s in ("tomorrow", "tmr", "domani"):
        return today + timedelta(days=1)
    if s in ("day after tomorrow", "dopodomani"):
        return today + timedelta(days=2)
    if s == "next week":
        return today + timedelta(days=7 - today.weekday())
    if s in ("weekend", "this weekend"):
        return today + timedelta(days=(5 - today.weekday()) % 7)
    if s == "next month":
        return add_months(today.replace(day=1), 1)
    if s in ("end of month", "end of the month", "eom"):
        return today.replace(day=calendar.monthrange(today.year, today.month)[1])
    if s in ("end of week", "end of the week", "eow"):
        return today + timedelta(days=(4 - today.weekday()) % 7)
    m = re.fullmatch(r"(?:in |\+)(\d+) ?(d|w|m|days?|weeks?|months?)", s)
    if m:
        n, unit = int(m.group(1)), m.group(2)[0]
        return today + timedelta(days=n) if unit == "d" else today + timedelta(weeks=n) if unit == "w" \
            else add_months(today, n)
    m = re.fullmatch(r"(?:next |on |this )?(" + "|".join(WEEKDAYS) + ")", s)
    if m:  # the coming one, never today
        return today + timedelta(days=(WEEKDAYS.index(m.group(1)) - today.weekday()) % 7 or 7)
    m = re.fullmatch(r"(\d{4})-(\d{1,2})-(\d{1,2})", s)
    if m:
        try:
            return date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        except ValueError:
            return None
    m = re.fullmatch(r"(\d{1,2})[/.](\d{1,2})(?:[/.](\d{2}|\d{4}))?", s)
    if m:
        day, month, year = int(m.group(1)), int(m.group(2)), m.group(3)
        y = today.year if year is None else (2000 + int(year) if len(year) == 2 else int(year))
        try:
            d = date(y, month, day)
        except ValueError:
            return None
        if year is None and d < today - timedelta(days=60):
            d = date(y + 1, month, day)  # "05/01" written in December means next January
        return d
    return None


_DATE_PATTERNS = [
    r"no date|no deadline",
    r"day after tomorrow|dopodomani",
    r"today|tomorrow|tmr|oggi|domani",
    r"next week|next month|(?:this )?weekend|end of (?:the )?(?:month|week)|eom|eow",
    r"(?:in |\+)\d+ ?(?:days?|weeks?|months?|d|w|m)",
    r"(?:next |on |this )?(?:" + "|".join(WEEKDAYS) + ")",
    r"\d{4}-\d{1,2}-\d{1,2}",
    r"\d{1,2}[/.]\d{1,2}(?:[/.](?:\d{4}|\d{2}))?",
]
DATE_RE = re.compile(r"(?<![\w/.@>~#!+-])(" + "|".join(_DATE_PATTERNS) + r")(?![\w/])", re.IGNORECASE)
TIME_RE = re.compile(r"(?<![\w:!])(?:at )?(\d{1,2})(?::(\d{2}))? ?(am|pm)(?!\w)|(?<![\w:!/.])(?:at )?(\d{1,2}):(\d{2})(?![\w:])",
                     re.IGNORECASE)
RULE_RE = re.compile(
    r"(?<!\w)every!? (?:(?:\d+|other) ?(?:days?|weeks?|months?|years?)|day|week|month|year|weekdays?|workdays?|"
    r"(?:1st|2nd|3rd|4th|first|second|third|fourth|last) " + _WD_LIST + r"|"
    + _WD_LIST + r"(?:(?: ?, ?| and | & )" + _WD_LIST + r")*)(?!\w)", re.IGNORECASE)
PRIORITY_RE = re.compile(r"(?<!\w)[pP]([0-3])(?!\w)")
NAME = r"(\"[^\"]+\"|[\w.\-]+)"
OWNER_RE = re.compile(r"(?<![\w@])@" + NAME)
PROJECT_RE = re.compile(r"(?<!\S)>" + r"(\"[^\"]+\"|[^\s/\"]+)(?:/(\"[^\"]+\"|[^\s\"]+))?")
FOLDER_RE = re.compile(r"(?<!\S)~" + NAME)
TAG_RE = re.compile(r"(?<!\w)#(\w[\w\-]*)")
REMINDER_RE = re.compile(r"(?<!\S)!(-\d+[wdhm][\dwdhm]*|in \d+[wdhm][\dwdhm]*|\+\d+[wdhm][\dwdhm]*|\d{1,2}:\d{2})",
                         re.IGNORECASE)


def _unquote(name: str) -> str:
    return name[1:-1].strip() if name.startswith('"') else name.replace("_", " ").strip()


def _match_name(name: str, known) -> Optional[str]:
    """Case-insensitive match against known names; underscores stand for spaces."""
    want = name.lower()
    for k in known:
        if k.lower() == want or k.lower().replace(" ", "_") == want:
            return k
    return None


@dataclass
class Capture:
    title: str
    deadline: object = None  # date, NO_DATE, or None (not mentioned)
    due_time: Optional[str] = None
    recurrence: Optional[str] = None
    priority: Optional[int] = None
    owner: Optional[str] = None
    project: Optional[str] = None
    feature: Optional[str] = None
    folder: Optional[str] = None
    tags: list[str] = field(default_factory=list)
    reminders: list[str] = field(default_factory=list)
    unknown: list[tuple[str, str]] = field(default_factory=list)  # (kind, name) not found
    parts: list[tuple[str, str]] = field(default_factory=list)  # what was understood, for the preview

    @property
    def understood(self) -> bool:
        return bool(self.parts)


def parse_capture(text: str, today: date, owners=(), projects=(), features=None, folders=()) -> Capture:
    """Read the tokens out of `text`. `features` maps a project name to its feature names."""
    features = features or {}
    spans: list[tuple[int, int]] = []
    cap = Capture(title="")

    def take(m: re.Match) -> None:
        spans.append(m.span())

    def free(m: re.Match) -> bool:
        return not any(a < m.end() and m.start() < b for a, b in spans)

    for m in RULE_RE.finditer(text):
        try:
            cap.recurrence = parse_rule(m.group(0))
        except RuleError:
            continue
        take(m)
        cap.parts.append(("repeat", describe_rule(cap.recurrence)))
        break
    for m in REMINDER_RE.finditer(text):
        if free(m):
            take(m)
            cap.reminders.append(m.group(1))
            cap.parts.append(("reminder", m.group(1)))
    for m in OWNER_RE.finditer(text):
        if not free(m):
            continue
        name = _unquote(m.group(1))
        found = _match_name(name, owners)
        if found:
            take(m)
            cap.owner = found
            cap.parts.append(("owner", found))
            break
        cap.unknown.append(("owner", name))
    for m in PROJECT_RE.finditer(text):
        if not free(m):
            continue
        pname = _unquote(m.group(1))
        found = _match_name(pname, projects)
        if not found:
            cap.unknown.append(("project", pname))
            continue
        take(m)
        cap.project = found
        label = found
        if m.group(2):
            fname = _unquote(m.group(2))
            ffound = _match_name(fname, features.get(found, ()))
            if ffound:
                cap.feature = ffound
                label += f" / {ffound}"
            else:
                cap.unknown.append(("feature", f"{found}/{fname}"))
        cap.parts.append(("project", label))
        break
    for m in FOLDER_RE.finditer(text):
        if not free(m):
            continue
        name = _unquote(m.group(1))
        found = _match_name(name, folders)
        if found:
            take(m)
            cap.folder = found
            cap.parts.append(("folder", found))
            break
        cap.unknown.append(("folder", name))
    for m in TAG_RE.finditer(text):
        if free(m):
            take(m)
            tag = re.sub(r"[^\w\-]", "", m.group(1).lower())
            if tag and tag not in cap.tags:
                cap.tags.append(tag)
    if cap.tags:
        cap.parts.append(("tags", " ".join(f"#{t}" for t in cap.tags)))
    for m in PRIORITY_RE.finditer(text):
        if free(m):
            take(m)
            cap.priority = int(m.group(1))
            cap.parts.append(("priority", f"p{m.group(1)}"))
            break
    for m in TIME_RE.finditer(text):
        if not free(m):
            continue
        if m.group(3):  # 3pm, at 9:30am
            h, mi = int(m.group(1)), int(m.group(2) or 0)
            if not 1 <= h <= 12:
                continue
            h = h % 12 + (12 if m.group(3).lower() == "pm" else 0)
        else:
            h, mi = int(m.group(4)), int(m.group(5))
        if h > 23 or mi > 59:
            continue
        take(m)
        cap.due_time = f"{h:02d}:{mi:02d}"
        cap.parts.append(("time", cap.due_time))
        break
    for m in DATE_RE.finditer(text):
        if not free(m):
            continue
        value = parse_date_phrase(m.group(1), today)
        if value is None:
            continue
        take(m)
        cap.deadline = value
        cap.parts.append(("date", "no date" if value is NO_DATE else value.strftime("%a %d/%m/%Y")))
        break
    if cap.recurrence and cap.deadline in (None, NO_DATE):
        cap.deadline = first_occurrence(cap.recurrence, today)
        cap.parts.append(("date", cap.deadline.strftime("%a %d/%m/%Y")))

    out, pos = [], 0
    for a, b in sorted(spans):
        out.append(text[pos:a])
        pos = max(pos, b)
    out.append(text[pos:])
    title = re.sub(r"\s+", " ", "".join(out)).strip(" ,;:-–\t\n")
    cap.title = title  # may be empty when the text was only dates, owners…: the caller chooses a fallback
    return cap
