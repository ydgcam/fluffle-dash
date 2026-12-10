import json
from datetime import datetime, timezone
from pathlib import Path

import httpx
import pytest

from glance.config import JiraConfig
from glance.jira_api import JiraClient, JiraError
from glance.sources.jira_sprint import (
    Sprint,
    SprintSource,
    build_view,
    days_left,
    find_sprint_field,
    last_status_change,
    parse_issues,
)

BASE = "https://api.atlassian.com/ex/jira/00000000-0000-0000-0000-000000000000"
CFG = JiraConfig(api_base=BASE, browse_base="https://example.atlassian.net", email="you@example.com")
PAGE = json.loads((Path(__file__).parent / "fixtures" / "search_page.json").read_text())
FIELDS = [
    {"id": "customfield_10099", "clauseNames": ["sprint points"], "schema": {"custom": "x:other"}},
    {"id": "customfield_10020", "clauseNames": ["Sprint"], "schema": {"custom": "com.pyxis.greenhopper.jira:gh-sprint"}},
]


def make(handler, cfg=CFG):
    client = JiraClient(cfg, token=lambda: "tok", transport=httpx.MockTransport(handler))
    return SprintSource(client, cfg)


def test_find_sprint_field():
    assert find_sprint_field(FIELDS) == "customfield_10020"
    assert find_sprint_field(FIELDS[:1]) is None
    assert find_sprint_field([{"id": "s", "clauseNames": ["sprint"]}]) == "s"


def test_parse_issues_categories_points():
    issues = parse_issues(PAGE["issues"], "customfield_10020", "customfield_10016")
    assert [i.key for i in issues] == ["DEMO-1", "DEMO-2", "DEMO-3", "DEMO-4"]
    one = issues[0]
    assert (one.summary, one.status, one.category, one.type, one.priority, one.points) == (
        "Wire up the demo widget", "In Progress", "indeterminate", "Story", "High", 3.0)
    assert [s.id for s in one.sprints] == [42, 43]
    assert one.sprints[0].end == datetime(2026, 12, 10, 7, 0, tzinfo=timezone.utc)
    assert one.sprints[1].end == datetime(2026, 12, 17, 7, 0, tzinfo=timezone.utc)
    assert issues[1].priority is None and issues[1].points == 2.5
    assert issues[2].sprints == () and issues[2].points is None
    # dict missing id/name skipped, bad endDate -> None, non-numeric points -> None
    assert [(s.id, s.end) for s in issues[3].sprints] == [(45, None)]
    assert issues[3].points is None
    assert parse_issues(PAGE["issues"], "customfield_10020", None)[0].points is None


def test_build_view_two_sprints():
    issues = parse_issues(PAGE["issues"], "customfield_10020", "customfield_10016")
    view = build_view(issues)
    assert [g.sprint.id if g.sprint else None for g in view.groups] == [42, 43, 45, None]
    g42, g43, g45, none = view.groups
    assert [i.key for i in g42.issues] == ["DEMO-1", "DEMO-2"]
    assert g42.counts == {"new": 0, "indeterminate": 1, "done": 1}
    assert (g42.points_done, g42.points_total) == (2.5, 5.5)
    assert [i.key for i in g43.issues] == ["DEMO-1"]
    assert (g43.points_done, g43.points_total) == (0.0, 3.0)
    assert (g45.points_done, g45.points_total) == (None, None)
    assert [i.key for i in none.issues] == ["DEMO-3"]
    assert none.counts == {"new": 1, "indeterminate": 0, "done": 0}


def test_days_left_offsets():
    s = Sprint(1, "Sprint 42", "active", datetime.fromisoformat("2026-12-10T17:00:00.000+10:00"))
    assert days_left(s, datetime(2026, 12, 4, tzinfo=timezone.utc)) == 6
    assert days_left(s, datetime(2026, 12, 11, tzinfo=timezone.utc)) == 0
    assert days_left(Sprint(1, "n", "active", None), datetime(2026, 12, 4, tzinfo=timezone.utc)) is None


async def test_fetch_discovers_field_once():
    hits = {"field": 0, "search": 0}
    bodies = []

    def handler(req):
        if req.url.path.endswith("/rest/api/3/field"):
            hits["field"] += 1
            return httpx.Response(200, json=FIELDS)
        hits["search"] += 1
        bodies.append(json.loads(req.content))
        return httpx.Response(200, json=PAGE)

    src = make(handler)
    view = await src.fetch()
    await src.fetch()
    assert hits == {"field": 1, "search": 2}
    assert bodies[0]["fields"] == ["summary", "status", "issuetype", "priority", "created", "customfield_10020"]
    assert len(view.groups) == 4
    assert [s.id for s in src.latest_sprints] == [42, 43, 45]


async def test_fetch_uses_configured_fields():
    cfg = JiraConfig(api_base=BASE, browse_base="https://example.atlassian.net", email="you@example.com",
                     sprint_field="customfield_10020", points_field="customfield_10016")
    seen = []

    def handler(req):
        assert not req.url.path.endswith("/field")
        seen.append(json.loads(req.content)["fields"])
        return httpx.Response(200, json=PAGE)

    view = await make(handler, cfg).fetch()
    assert seen[0][-2:] == ["customfield_10020", "customfield_10016"]
    assert view.groups[0].points_total == 5.5


async def test_fetch_no_sprint_field_found():
    src = make(lambda req: httpx.Response(200, json=FIELDS[:1]))
    with pytest.raises(JiraError, match="no sprint field found; set jira.sprint_field"):
        await src.fetch()


def _history(created, *field_ids):
    return {"created": created, "items": [{"fieldId": f, "field": f} for f in field_ids]}


def test_last_status_change_picks_latest_status_history():
    logs = [
        {"issueId": "1", "changeHistories": [
            _history("2026-12-01T10:00:00.000+0000", "status"),
            _history("2026-12-03T09:30:00.000+0000", "status"),
            _history("2026-12-05T08:00:00.000+0000", "assignee"),
        ]},
        {"issueId": "2", "changeHistories": [_history("2026-12-02T00:00:00.000-0500", "summary")]},
        {"issueId": "3", "changeHistories": [{"created": "garbage", "items": [{"fieldId": "status"}]}]},
        "not a dict",
    ]
    out = last_status_change(logs)
    assert out == {"1": datetime(2026, 12, 3, 9, 30, tzinfo=timezone.utc)}


def _fetch_handler(changelog):
    page = {"isLast": True, "issues": [
        {"id": "101", "key": "DEMO-1", "fields": {"summary": "a", "status": {"name": "To Do"},
                                                   "created": "2026-11-20T00:00:00.000+0000"}},
        {"id": "102", "key": "DEMO-2", "fields": {"summary": "b", "status": {"name": "To Do"},
                                                   "created": "2026-11-21T00:00:00.000+0000"}},
    ]}
    sent = []

    def handler(req):
        if req.url.path.endswith("/changelog/bulkfetch"):
            sent.append(json.loads(req.content))
            return changelog(req)
        return httpx.Response(200, json=page)

    return handler, sent


async def test_fetch_fills_since_from_changelog_or_created():
    cfg = JiraConfig(api_base=BASE, browse_base="https://example.atlassian.net", email="you@example.com",
                     sprint_field="customfield_10020")
    handler, sent = _fetch_handler(lambda req: httpx.Response(200, json={"issueChangeLogs": [
        {"issueId": "101", "changeHistories": [_history("2026-12-04T12:00:00.000+0000", "status")]},
    ]}))
    view = await make(handler, cfg).fetch()
    by_key = {i.key: i for g in view.groups for i in g.issues}
    assert sent[0]["issueIdsOrKeys"] == ["101", "102"]
    assert by_key["DEMO-1"].since == datetime(2026, 12, 4, 12, tzinfo=timezone.utc)
    assert by_key["DEMO-2"].since == datetime(2026, 11, 21, tzinfo=timezone.utc)
    assert by_key["DEMO-2"].created == datetime(2026, 11, 21, tzinfo=timezone.utc)
    assert view.note is None


async def test_fetch_changelog_error_degrades_to_note():
    cfg = JiraConfig(api_base=BASE, browse_base="https://example.atlassian.net", email="you@example.com",
                     sprint_field="customfield_10020")
    handler, _ = _fetch_handler(lambda req: httpx.Response(404, json={"errorMessages": ["nope"]}))
    view = await make(handler, cfg).fetch()
    issues = [i for g in view.groups for i in g.issues]
    assert [i.since for i in issues] == [None, None]
    assert view.note == "time in status unavailable"
