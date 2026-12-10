import pytest

from taskbot.services import ServiceError


def make(svc, title, **fields):
    draft = svc.new_draft(title)
    for k, v in fields.items():
        svc.set_draft_field(draft, k, v)
    return svc.create_from_draft(draft, chat_id=1, user_id=1, actor="t")


@pytest.fixture
def data(svc):
    svc.db.add_owner("Anna", 7)
    svc.db.set_owner_user("PNC", 1)
    svc.db.add_project("Website")
    a = make(svc, "late critical", deadline="10/11/2026", priority="0")
    b = make(svc, "due tomorrow", deadline="21/11/2026", owner="Anna", tags="client")
    c = make(svc, "no date high", deadline="none", priority="1", project="Website")
    d = make(svc, "far away", deadline="31/12/2026", recurrence="weekly")
    e = make(svc, "waiting", deadline="none", status="4")
    return a, b, c, d, e


def ids(svc, query, user=1):
    return [[t.id for t in tasks] for _, tasks in svc.run_filter(query, user)]


def test_basic_terms(svc, data):
    a, b, c, d, e = data
    assert ids(svc, "overdue") == [[a.id]]
    assert ids(svc, "tomorrow") == [[b.id]]
    assert sorted(ids(svc, "no date")[0]) == sorted([c.id, e.id])
    assert ids(svc, "#client") == [[b.id]]
    assert ids(svc, "project: Website") == [[c.id]]
    assert ids(svc, "recurring") == [[d.id]]
    assert ids(svc, "status: waiting") == [[e.id]]
    assert ids(svc, "search: tomorrow") == [[b.id]]


def test_owner_me_and_operators(svc, data):
    a, b, c, d, e = data
    assert sorted(ids(svc, "owner: me & (overdue | next 7 days)")[0]) == [a.id]
    assert ids(svc, "owner: Anna & !overdue") == [[b.id]]
    assert sorted(ids(svc, "p0 | p1")[0]) == sorted([a.id, c.id])
    assert sorted(ids(svc, "important & no date")[0]) == [c.id]


def test_several_lists(svc, data):
    lists = svc.run_filter("urgent & important, important & !urgent", 1)
    assert [label for label, _ in lists] == ["urgent & important", "important & !urgent"]


def test_errors(svc, data):
    for bad in ("project: Mars", "(overdue", "foo bar", "", "owner: me & p1 &"):
        with pytest.raises(ServiceError):
            svc.run_filter(bad, 1)
    with pytest.raises(ServiceError, match="linked"):
        svc.run_filter("owner: me", 12345)


def test_default_filters_installed_once(svc):
    names = [f["name"] for f in svc.db.list_filters()]
    assert names.count("My next 7 days") == 1 and "Matrix as lists" in names
    for f in svc.db.list_filters():
        svc.db.set_owner_user("PNC", 1)
        svc.run_filter(f["query"], 1)  # every default compiles
