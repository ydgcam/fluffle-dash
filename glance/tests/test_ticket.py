import json
import os
import stat

import httpx
import pytest

from glance import ticket
from glance.config import JiraConfig
from glance.jira_api import JiraClient
from glance.sources.jira_sprint import Sprint
from glance.ticket import (SEPARATOR, Draft, Resolved, TemplateError, build_payload, parse, render_template,
                           resolve, with_errors)

BASE = "https://api.atlassian.com/ex/jira/00000000-0000-0000-0000-000000000000"
CFG = JiraConfig(api_base=BASE, browse_base="https://example.atlassian.net", email="you@example.com")
ACCOUNT = "000000:00000000-0000-0000-0000-000000000000"
SPRINT_FIELD = "customfield_10020"
S42 = Sprint(42, "Sprint 42", "active", None)
S43 = Sprint(43, "Sprint 43", "active", None)

TEMPLATE = f"""# New Jira issue. Lines starting with # are ignored.
# Save with an empty Summary to cancel.
Project: DEMO
Type: Story
Summary:
Priority:
Labels:
Sprint: current
Assign: me
{SEPARATOR}
"""

TYPES = [{"id": "1", "name": "Bug"}, {"id": "2", "name": "Story"}, {"id": "3", "name": "Task"}]


def field(fid, name=None, required=False, default=False, allowed=None):
    f = {"fieldId": fid, "name": name or fid, "required": required, "hasDefaultValue": default}
    if allowed is not None:
        f["allowedValues"] = allowed
    return f


PRIORITY = field("priority", "Priority", allowed=[{"id": "10", "name": "High"}, {"id": "11", "name": "Low"}])
BASIC_FIELDS = [field("summary", required=True), field("project", required=True), PRIORITY]


class Fake:
    """MockTransport handler recording the requests it sees."""

    def __init__(self, fields=None, types=TYPES, search_issues=None, project_ok=True):
        self.fields = BASIC_FIELDS if fields is None else fields
        self.types = types
        self.search_issues = search_issues or []
        self.project_ok = project_ok
        self.paths: list[tuple[str, str]] = []

    def __call__(self, req):
        self.paths.append((req.method, req.url.path))
        p = req.url.path
        if p.endswith("/myself"):
            return httpx.Response(200, json={"accountId": ACCOUNT})
        if p.endswith("/search/jql"):
            self.search_body = json.loads(req.content)
            return httpx.Response(200, json={"issues": self.search_issues, "isLast": True})
        if "/createmeta/" in p and p.endswith("/issuetypes"):
            if not self.project_ok:
                return httpx.Response(404, json={"errorMessages": ["No project could be found"]})
            return httpx.Response(200, json={"issueTypes": self.types, "total": len(self.types), "isLast": True})
        if "/createmeta/" in p:
            return httpx.Response(200, json={"fields": self.fields, "total": len(self.fields), "isLast": True})
        return httpx.Response(500)

    def count(self, part):
        return sum(1 for _, p in self.paths if part in p)


def client(fake):
    return JiraClient(CFG, token=lambda: "tok", transport=httpx.MockTransport(fake))


def draft(**kw):
    base = dict(project="DEMO", type="Story", summary="Do it", priority=None, labels=(), sprint="none",
                assign="none", description="")
    base.update(kw)
    return Draft(**base)


async def run(d, fake, known=(), cache=None, sprint_field=SPRINT_FIELD):
    return await resolve(d, client(fake), known_sprints=list(known), sprint_field=sprint_field,
                         meta_cache={} if cache is None else cache)


# --- template / parse ---

def test_template_matches_spec():
    assert render_template("DEMO", "Story") == TEMPLATE


def test_template_roundtrip():
    assert parse(render_template("DEMO", "Story")) is None


def test_parse_full():
    desc = "Intro\n\n- a\n- b\n\n```py\nx = 1\n```"
    text = (f"# c\nproject: demo\nType: Bug\nsummary: Fix it\nPriority: High\nLabels: a, b c\n"
            f"Sprint: none\nassign: me\n{SEPARATOR}\n{desc}\n")
    d = parse(text)
    assert d == Draft("DEMO", "Bug", "Fix it", "High", ("a", "b", "c"), "none", "me", desc)


def test_parse_collects_all_errors():
    text = f"Project: DEMO\nType: Bug\nType: Task\nColour: red\nSummary: x\nSprint: later\n{SEPARATOR}\n"
    with pytest.raises(TemplateError) as ei:
        parse(text)
    assert len(ei.value.errors) == 3
    joined = " ".join(ei.value.errors)
    assert "Colour" in joined and "Type" in joined and "later" in joined


def test_parse_other_errors():
    text = "Project: DEMO\nType: Bug\nSummary: " + "x" * 256 + "\nAssign: you\n"
    with pytest.raises(TemplateError) as ei:
        parse(text)
    assert len(ei.value.errors) == 3  # summary length, assign, missing separator


def test_parse_cancel_on_empty():
    assert parse("") is None
    assert parse(f"Summary:   \n{SEPARATOR}\nbody") is None


def test_with_errors_replaces_previous():
    first = with_errors(TEMPLATE, ["one", "two"])
    assert first.startswith("# ERROR: one\n# ERROR: two\n# New Jira issue")
    second = with_errors(first, ["three"])
    assert second.startswith("# ERROR: three\n# New Jira issue")
    assert second.count("# ERROR: ") == 1
    assert second.endswith(TEMPLATE)


# --- resolve ---

async def test_resolve_project_not_found():
    with pytest.raises(TemplateError) as ei:
        await run(draft(), Fake(project_ok=False))
    assert ei.value.errors == ["project DEMO not found or not visible"]


async def test_resolve_unknown_type():
    with pytest.raises(TemplateError) as ei:
        await run(draft(type="Epic"), Fake())
    assert ei.value.errors == ["type Epic not in: Bug, Story, Task"]


async def test_resolve_type_case_insensitive():
    r = await run(draft(type="story"), Fake())
    assert r.type_id == "2"


async def test_resolve_bad_priority():
    with pytest.raises(TemplateError) as ei:
        await run(draft(priority="Urgent"), Fake())
    assert ei.value.errors == ["priority Urgent not in: High, Low"]
    r = await run(draft(priority="high"), Fake())
    assert r.priority_id == "10"


async def test_resolve_required_unsupported():
    fields = BASIC_FIELDS + [
        field("customfield_9", "Team", required=True),
        field("customfield_8", "Env", required=True, default=True),
        field("labels", required=True),
    ]
    with pytest.raises(TemplateError) as ei:
        await run(draft(), Fake(fields=fields))
    assert ei.value.errors == ["required field not supported: Team; file this one in the browser"]


async def test_resolve_gathers_all_errors():
    fields = BASIC_FIELDS + [field("customfield_9", "Team", required=True)]
    with pytest.raises(TemplateError) as ei:
        await run(draft(priority="Urgent"), Fake(fields=fields))
    assert len(ei.value.errors) == 2
    with pytest.raises(TemplateError) as ei:
        await run(draft(type="Epic", priority="Urgent"), Fake())
    assert len(ei.value.errors) == 1


async def test_resolve_sprint_from_known():
    fake = Fake()
    r = await run(draft(sprint="current"), fake, known=[S42])
    assert r.sprint_choices == (S42,)
    assert fake.count("/search/jql") == 0


async def test_resolve_sprint_fallback_search():
    issue = {"key": "DEMO-1", "fields": {SPRINT_FIELD: [
        {"id": 7, "name": "Sprint 7", "state": "active", "endDate": None},
        {"id": 6, "name": "Sprint 6", "state": "closed"},
    ]}}
    fake = Fake(search_issues=[issue])
    r = await run(draft(sprint="current"), fake)
    assert r.sprint_choices == (Sprint(7, "Sprint 7", "active", None),)
    assert fake.search_body["jql"] == "project = DEMO AND sprint in openSprints()"
    assert fake.search_body["maxResults"] == 1
    assert fake.search_body["fields"] == [SPRINT_FIELD]


async def test_resolve_no_sprint_error():
    with pytest.raises(TemplateError) as ei:
        await run(draft(sprint="current"), Fake())
    assert ei.value.errors == ["no open sprint found for DEMO; use `Sprint: none`"]


async def test_resolve_two_sprints_choices():
    r = await run(draft(sprint="current"), Fake(), known=[S42, S43])
    assert r.sprint_choices == (S42, S43)


async def test_resolve_sprint_none_skips_lookup():
    fake = Fake()
    r = await run(draft(sprint="none"), fake)
    assert r.sprint_choices == ()
    assert fake.count("/search/jql") == 0


async def test_resolve_sprint_on_create_when_listed():
    fake = Fake(fields=BASIC_FIELDS + [field(SPRINT_FIELD, "Sprint")])
    assert (await run(draft(), fake)).sprint_field_on_create == SPRINT_FIELD
    assert (await run(draft(), Fake())).sprint_field_on_create is None


async def test_resolve_account_id_only_for_me_and_cached():
    fake = Fake()
    cache: dict = {}
    assert (await run(draft(assign="none"), fake, cache=cache)).account_id is None
    assert fake.count("/myself") == 0
    assert (await run(draft(assign="me"), fake, cache=cache)).account_id == ACCOUNT
    assert (await run(draft(assign="me"), fake, cache=cache)).account_id == ACCOUNT
    assert fake.count("/myself") == 1
    assert cache[("me",)] == ACCOUNT


async def test_resolve_meta_cached():
    fake = Fake()
    cache: dict = {}
    await run(draft(), fake, cache=cache)
    first = fake.count("/createmeta/")
    assert first == 2
    assert ("types", "DEMO") in cache and ("fields", "DEMO", "2") in cache
    await run(draft(), fake, cache=cache)
    assert fake.count("/createmeta/") == first


async def test_resolve_never_writes():
    fake = Fake()
    await run(draft(assign="me", sprint="current"), fake, known=[S42])
    assert all(m in ("GET", "POST") for m, _ in fake.paths)
    assert not any(p.endswith("/rest/api/3/issue") or "/agile/" in p for _, p in fake.paths)


# --- payload ---

def resolved(**kw):
    base = dict(type_id="2", priority_id=None, account_id=None, sprint_choices=(), sprint_field_on_create=None)
    base.update(kw)
    return Resolved(**base)


def test_build_payload_shapes():
    d = draft(description="hello", priority="High", labels=("a",), assign="me", sprint="current")
    r = resolved(priority_id="10", account_id=ACCOUNT, sprint_field_on_create=SPRINT_FIELD)
    f = build_payload(d, r, S42)["fields"]
    assert f["project"] == {"key": "DEMO"} and f["issuetype"] == {"id": "2"} and f["summary"] == "Do it"
    assert f["description"]["type"] == "doc"
    assert f["priority"] == {"id": "10"} and f["labels"] == ["a"]
    assert f["assignee"] == {"accountId": ACCOUNT}
    assert f[SPRINT_FIELD] == 42

    f = build_payload(d, resolved(priority_id="10", account_id=ACCOUNT), S42)["fields"]
    assert SPRINT_FIELD not in f

    f = build_payload(draft(), resolved(sprint_field_on_create=SPRINT_FIELD), None)["fields"]
    assert set(f) == {"project", "issuetype", "summary", "description"}

    f = build_payload(draft(assign="none"), resolved(account_id=ACCOUNT), None)["fields"]
    assert "assignee" not in f


# --- drafts ---

def test_draft_file_modes(tmp_path, monkeypatch):
    monkeypatch.setenv("GLANCE_STATE_DIR", str(tmp_path / "state"))
    assert ticket.load_draft() is None
    ticket.save_draft("hello")
    d = ticket.state_dir()
    assert stat.S_IMODE(d.stat().st_mode) == 0o700
    f = d / "draft.txt"
    assert stat.S_IMODE(f.stat().st_mode) == 0o600
    assert ticket.load_draft() == "hello"
    ticket.save_draft("again")
    assert ticket.load_draft() == "again"
    assert sorted(os.listdir(d)) == ["draft.txt"]
    ticket.clear_draft()
    assert not f.exists()
    ticket.clear_draft()  # idempotent


def test_state_dir_default(tmp_path, monkeypatch):
    monkeypatch.delenv("GLANCE_STATE_DIR", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    assert ticket.state_dir() == tmp_path / ".local" / "state" / "glance"


@pytest.mark.parametrize("project", ["../../x", "DEMO OR x", "9DEMO", "DE-MO", "DEMO/1"])
def test_parse_rejects_non_key_project(project):
    text = f"Project: {project}\nType: Bug\nSummary: Fix it\n{SEPARATOR}\n"
    with pytest.raises(TemplateError) as ei:
        parse(text)
    assert "Project must be a Jira project key such as DEMO" in ei.value.errors


def test_parse_accepts_key_with_digits_and_underscore():
    d = parse(f"Project: demo_2\nType: Bug\nSummary: Fix it\n{SEPARATOR}\n")
    assert d.project == "DEMO_2"
