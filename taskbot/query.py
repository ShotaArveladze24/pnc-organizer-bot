"""Saved-filter queries, in the style of Todoist filters, mapped to PNC Organizer's fields.

    owner: me & (overdue | next 7 days)
    urgent & important, important & !urgent        ← a comma makes several lists in one filter

Operators: & (and), | (or), ! (not), parentheses, and "," between lists.

Terms:
    today · tomorrow · overdue · no date · next 7 days (or "7 days") · this week · next week
    due before: 31/12 · due after: today · date: 25/12
    p0 p1 p2 p3 p9          priority (0 Critical … 3 Low, 9 Undefined)
    #tag                    tag
    project: Website · feature: Checkout · folder: Work
    owner: me · owner: Anna · owner: none
    status: waiting (any status name or number) · open · closed · all
    created: 7 days         created in the last 7 days
    recurring · subtask · info · has time
    urgent · important      the Eisenhower Matrix rules
    search: words           words in title, description or notes

A list shows open tasks unless it names a status (or "all", "closed").

A query is parsed into a small tree and compiled to a parameterised SQL WHERE clause on the task query,
never by pasting text into SQL.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Callable, Optional

from .db import fts_query
from .models import OPEN_STATUSES, Status
from .parsing import ParseError, parse_date, parse_status

OPEN_SQL = f"t.status IN ({','.join(str(int(s)) for s in OPEN_STATUSES)})"


class QueryError(ValueError):
    pass


@dataclass
class Ctx:
    today: date
    urgent_days: int
    me_owner: Optional[str]
    project_id: Callable[[str], Optional[int]]
    feature_ids: Callable[[str], list[int]]  # feature name → ids (in any project)
    folder_id: Callable[[str], Optional[int]]
    owner_exists: Callable[[str], bool]
    has_fts: bool = True


@dataclass
class Compiled:
    label: str
    sql: str
    params: list


# ------------------------------------------------------------------- tokens
TOKEN_RE = re.compile(r"\s*([&|!(),])\s*|([^&|!(),]+)")


def tokenize(query: str) -> list[str]:
    tokens, pos = [], 0
    query = query.strip()
    while pos < len(query):
        m = TOKEN_RE.match(query, pos)
        if not m or m.end() == pos:
            raise QueryError(f"Could not read the filter near '{query[pos:pos + 15]}'")
        tok = (m.group(1) or m.group(2)).strip()
        if tok:
            tokens.append(tok)
        pos = m.end()
    return tokens


# ------------------------------------------------------------------- parser
class _Parser:
    def __init__(self, tokens: list[str]):
        self.tokens, self.i = tokens, 0

    def peek(self) -> Optional[str]:
        return self.tokens[self.i] if self.i < len(self.tokens) else None

    def take(self) -> str:
        tok = self.peek()
        if tok is None:
            raise QueryError("The filter ends too early")
        self.i += 1
        return tok

    def parse_or(self):
        node = self.parse_and()
        while self.peek() == "|":
            self.take()
            node = ("or", node, self.parse_and())
        return node

    def parse_and(self):
        node = self.parse_not()
        while self.peek() == "&":
            self.take()
            node = ("and", node, self.parse_not())
        return node

    def parse_not(self):
        if self.peek() == "!":
            self.take()
            return ("not", self.parse_not())
        return self.parse_atom()

    def parse_atom(self):
        tok = self.take()
        if tok == "(":
            node = self.parse_or()
            if self.take() != ")":
                raise QueryError("A '(' is not closed")
            return node
        if tok in "&|),":
            raise QueryError(f"Unexpected '{tok}'")
        return ("term", tok)


def parse(query: str) -> list[tuple[str, tuple]]:
    """[(text of the list, tree)] — one per comma-separated list."""
    if not query.strip():
        raise QueryError("The filter is empty")
    out = []
    for part in _split_lists(query):
        tokens = tokenize(part)
        if not tokens:
            raise QueryError("A list in the filter is empty")
        p = _Parser(tokens)
        tree = p.parse_or()
        if p.peek() is not None:
            raise QueryError(f"Unexpected '{p.peek()}'")
        out.append((part.strip(), tree))
    return out


def _split_lists(query: str) -> list[str]:
    parts, depth, cur = [], 0, ""
    for ch in query:
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
        if ch == "," and depth == 0:
            parts.append(cur)
            cur = ""
        else:
            cur += ch
    parts.append(cur)
    return parts


# ------------------------------------------------------------------ compile
def _term(text: str, ctx: Ctx) -> tuple[str, list, bool]:
    """A term → (sql, params, names a status?)."""
    s = re.sub(r"\s+", " ", text.strip())
    low = s.lower()
    today = ctx.today
    iso = today.isoformat()

    if low == "today":
        return "t.deadline = ?", [iso], False
    if low == "tomorrow":
        return "t.deadline = ?", [(today + timedelta(days=1)).isoformat()], False
    if low == "overdue":
        return "t.deadline < ?", [iso], False
    if low in ("no date", "nodate", "no deadline"):
        return "t.deadline IS NULL", [], False
    m = re.fullmatch(r"(?:next )?(\d+) days?", low)
    if m:
        return "t.deadline BETWEEN ? AND ?", [iso, (today + timedelta(days=int(m.group(1)))).isoformat()], False
    if low in ("this week", "next week"):
        start = today - timedelta(days=today.weekday()) + timedelta(weeks=low == "next week")
        return "t.deadline BETWEEN ? AND ?", [start.isoformat(), (start + timedelta(days=6)).isoformat()], False
    m = re.fullmatch(r"(due before|due after|date|due):\s*(.+)", low)
    if m:
        try:
            d = parse_date(m.group(2), today)
        except ParseError as exc:
            raise QueryError(str(exc)) from None
        if d is None:
            return "t.deadline IS NULL", [], False
        op = {"due before": "<", "due after": ">"}.get(m.group(1), "=")
        return f"t.deadline {op} ?", [d.isoformat()], False
    m = re.fullmatch(r"p([0-3]|9)", low)
    if m:
        return "t.priority = ?", [int(m.group(1))], False
    if low.startswith("#") and len(low) > 1:
        return "EXISTS (SELECT 1 FROM task_tags tt WHERE tt.task_id = t.id AND tt.tag = ?)", [low[1:]], False
    m = re.fullmatch(r"(project|feature|folder|owner|status|created|search):\s*(.+)", s, re.IGNORECASE)
    if m:
        key, value = m.group(1).lower(), m.group(2).strip().strip('"')
        if key == "project":
            pid = ctx.project_id(value)
            if pid is None:
                raise QueryError(f"Unknown project '{value}'")
            return "t.project_id = ?", [pid], False
        if key == "feature":
            ids = ctx.feature_ids(value)
            if not ids:
                raise QueryError(f"Unknown feature '{value}'")
            return f"t.feature_id IN ({','.join('?' * len(ids))})", ids, False
        if key == "folder":
            fid = ctx.folder_id(value)
            if fid is None:
                raise QueryError(f"Unknown folder '{value}'")
            return "t.folder_id = ?", [fid], False
        if key == "owner":
            if value.lower() == "none":
                return "t.owner_id IS NULL", [], False
            if value.lower() == "me":
                if not ctx.me_owner:
                    raise QueryError("'owner: me' needs your Telegram account linked to an owner (Setup → Owners)")
                value = ctx.me_owner
            elif not ctx.owner_exists(value):
                raise QueryError(f"Unknown owner '{value}'")
            return "o.name = ? COLLATE NOCASE", [value], False
        if key == "status":
            if value.lower() == "open":
                return OPEN_SQL, [], True
            if value.lower() in ("closed", "done or canceled"):
                return "t.status IN (3, 5)", [], True
            try:
                return "t.status = ?", [int(parse_status(value))], True
            except ParseError as exc:
                raise QueryError(str(exc)) from None
        if key == "created":
            mm = re.fullmatch(r"(\d+) days?", value.lower())
            if not mm:
                raise QueryError("Use created: 7 days")
            return "t.created_at >= ?", [(today - timedelta(days=int(mm.group(1)))).isoformat()], False
        if key == "search":
            fts = fts_query(value) if ctx.has_fts else ""
            if fts:
                return "t.id IN (SELECT rowid FROM tasks_fts WHERE tasks_fts MATCH ?)", [fts], False
            like = f"%{value}%"
            return ("(t.title LIKE ? OR t.description LIKE ? OR EXISTS (SELECT 1 FROM notes n "
                    "WHERE n.task_id = t.id AND n.text LIKE ?))", [like, like, like], False)
    if low == "open":
        return OPEN_SQL, [], True
    if low == "closed":
        return "t.status IN (3, 5)", [], True
    if low == "completed":
        return f"t.status = {int(Status.COMPLETED)}", [], True
    if low == "all":
        return "1 = 1", [], True
    if low == "recurring":
        return "t.recurrence IS NOT NULL", [], False
    if low in ("subtask", "subtasks"):
        return "t.parent_id IS NOT NULL", [], False
    if low == "info":
        return "t.is_info = 1", [], False
    if low == "has time":
        return "t.due_time IS NOT NULL", [], False
    if low == "urgent":
        return "(t.deadline IS NOT NULL AND t.deadline <= ?)", [(today + timedelta(days=ctx.urgent_days)).isoformat()], False
    if low == "important":
        return "t.priority IN (0, 1)", [], False
    raise QueryError(f"Unknown filter term '{s}'. See the list of terms on the Filters page.")


def _compile(node, ctx: Ctx) -> tuple[str, list, bool]:
    kind = node[0]
    if kind == "term":
        return _term(node[1], ctx)
    if kind == "not":
        sql, params, st = _compile(node[1], ctx)
        return f"NOT ({sql})", params, st
    left, lp, ls = _compile(node[1], ctx)
    right, rp, rs = _compile(node[2], ctx)
    return f"({left} {'AND' if kind == 'and' else 'OR'} {right})", lp + rp, ls or rs


def compile_query(query: str, ctx: Ctx) -> list[Compiled]:
    out = []
    for label, tree in parse(query):
        sql, params, names_status = _compile(tree, ctx)
        if not names_status:
            sql = f"({sql}) AND {OPEN_SQL}"
        out.append(Compiled(label, f"({sql})", params))
    return out
