import json
from datetime import datetime, timezone

import httpx
import pytest

from glance.config import AVAILABLE_TEMPLATE, JiraConfig
from glance.jira_api import JiraClient, JiraError
from glance.snapshot import SourceError
from glance.sources.available import AvailableIssue, AvailableSource, AvailableView

BASE = "https://api.atlassian.com/ex/jira/00000000-0000-0000-0000-000000000000"
JQL = "project = DEMO AND assignee is EMPTY ORDER BY Rank"
CFG = JiraConfig(api_base=BASE, browse_base="https://example.atlassian.net", email="you@example.com",
                 available_jql=JQL)


def make(handler, cfg=CFG):
    client = JiraClient(cfg, token=lambda: "tok", transport=httpx.MockTransport(handler))
    return AvailableSource(client, cfg)


def row(n, created="2026-12-01T10:30:00.000+0000"):
    return {"key": f"DEMO-{n}", "fields": {
        "summary": f"Task {n}", "issuetype": {"name": "Bug"}, "priority": {"name": "High"}, "created": created}}


@pytest.mark.asyncio
async def test_parses_rows():
    body = {"issues": [row(1), {"key": "DEMO-2", "fields": {"summary": "Bare"}}], "isLast": True}
    view = await make(lambda req: httpx.Response(200, json=body)).fetch()
    assert isinstance(view, AvailableView)
    assert view.issues == [
        AvailableIssue("DEMO-1", "Task 1", "Bug", "High", datetime(2026, 12, 1, 10, 30, tzinfo=timezone.utc)),
        AvailableIssue("DEMO-2", "Bare", "", None, None),
    ]


@pytest.mark.asyncio
async def test_cap_50():
    sent = []

    def handler(req):
        sent.append(json.loads(req.content))
        return httpx.Response(200, json={"issues": [row(n) for n in range(80)], "nextPageToken": "t"})

    view = await make(handler).fetch()
    assert len(view.issues) == 50
    assert all(b["maxResults"] <= 50 for b in sent)


@pytest.mark.asyncio
async def test_uses_configured_jql():
    sent = []

    def handler(req):
        sent.append(json.loads(req.content))
        return httpx.Response(200, json={"issues": [], "isLast": True})

    await make(handler).fetch()
    assert sent[0]["jql"] == JQL
    assert sent[0]["fields"] == ["summary", "issuetype", "priority", "created"]


@pytest.mark.asyncio
async def test_bad_created_is_none():
    body = {"issues": [row(1, created="not a date"), row(2, created=None)], "isLast": True}
    view = await make(lambda req: httpx.Response(200, json=body)).fetch()
    assert [i.created for i in view.issues] == [None, None]


@pytest.mark.asyncio
async def test_default_project_fallback_jql():
    cfg = JiraConfig(api_base=BASE, browse_base="https://example.atlassian.net", email="you@example.com",
                     default_project="DEMO")
    sent = []

    def handler(req):
        sent.append(json.loads(req.content))
        return httpx.Response(200, json={"issues": [], "isLast": True})

    await make(handler, cfg).fetch()
    assert sent[0]["jql"] == AVAILABLE_TEMPLATE.format(project="DEMO")
    assert "project = DEMO" in sent[0]["jql"]


@pytest.mark.asyncio
async def test_not_configured_raises_without_request():
    cfg = JiraConfig(api_base=BASE, browse_base="https://example.atlassian.net", email="you@example.com")
    sent = []

    def handler(req):
        sent.append(req)
        return httpx.Response(200, json={"issues": []})

    with pytest.raises(SourceError) as exc:
        await make(handler, cfg).fetch()
    assert str(exc.value) == "not configured (see glance.example.toml)"
    assert exc.value.stop is True
    assert sent == []


@pytest.mark.asyncio
async def test_jira_error_propagates_unchanged():
    with pytest.raises(JiraError) as exc:
        await make(lambda req: httpx.Response(401, json={})).fetch()
    assert type(exc.value) is JiraError
    assert exc.value.pause is True and exc.value.status == 401
