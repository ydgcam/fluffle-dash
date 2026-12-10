import base64
import json

import httpx
import pytest

from glance.config import JiraConfig
from glance.jira_api import JiraClient, JiraError, error_text
from glance.secret import SecretMissing

# Split so the privacy test's URL scan does not try to parse these bad URLs.
HTTPS = "https://"
BASE = "https://api.atlassian.com/ex/jira/00000000-0000-0000-0000-000000000000"
TOKEN = "t0k-SECRET"
CFG = JiraConfig(api_base=BASE, browse_base="https://example.atlassian.net", email="you@example.com")


def make(handler, token=None, cfg=CFG):
    calls = []

    def tok():
        calls.append(1)
        return TOKEN

    client = JiraClient(cfg, token=token or tok, transport=httpx.MockTransport(handler))
    return client, calls


def no_leak(exc):
    for s in (str(exc), repr(exc)):
        assert TOKEN not in s
        assert "Authorization" not in s
        assert BASE not in s
        assert "atlassian" not in s


async def test_search_paginates_and_caps():
    bodies = []

    def handler(req):
        body = json.loads(req.content)
        bodies.append(body)
        assert req.url.path.endswith("/rest/api/3/search/jql")
        if "nextPageToken" not in body:
            return httpx.Response(200, json={"issues": [{"key": f"D-{i}"} for i in range(100)], "nextPageToken": "p2"})
        return httpx.Response(200, json={"issues": [{"key": f"E-{i}"} for i in range(100)], "isLast": True})

    c, _ = make(handler)
    out = await c.search("project = DEMO", ["summary"])
    assert len(out) == 200
    assert "nextPageToken" not in bodies[0]
    assert bodies[1]["nextPageToken"] == "p2"
    assert bodies[0]["jql"] == "project = DEMO" and bodies[0]["fields"] == ["summary"]
    assert bodies[0]["maxResults"] == 100

    bodies.clear()

    def endless(req):
        body = json.loads(req.content)
        bodies.append(body)
        return httpx.Response(200, json={"issues": [{"key": "X"}] * body["maxResults"], "nextPageToken": "more"})

    c, _ = make(endless)
    out = await c.search("j", [], cap=150, page=100)
    assert len(out) == 150
    assert len(bodies) == 2
    assert bodies[1]["maxResults"] == 50


async def test_search_stops_when_token_absent():
    def handler(req):
        return httpx.Response(200, json={"issues": [{"key": "A"}]})

    c, _ = make(handler)
    assert await c.search("j", []) == [{"key": "A"}]


async def test_auth_header_and_gateway_base():
    seen = []

    def handler(req):
        seen.append(req)
        return httpx.Response(200, json={"accountId": "x"})

    c, calls = make(handler)
    assert await c.myself() == {"accountId": "x"}
    await c.myself()
    assert all(str(r.url).startswith(BASE + "/rest/api/3/myself") for r in seen)
    expect = "Basic " + base64.b64encode(f"you@example.com:{TOKEN}".encode()).decode()
    assert seen[0].headers["authorization"] == expect
    assert len(calls) == 2


async def test_401_pauses_without_leaking():
    def handler(req):
        return httpx.Response(401, json={"errorMessages": ["nope"]})

    c, _ = make(handler)
    with pytest.raises(JiraError) as ei:
        await c.myself()
    assert ei.value.pause is True
    assert ei.value.status == 401
    assert str(ei.value) == "auth failed (run glance doctor)"
    no_leak(ei.value)


async def test_403_pauses():
    c, _ = make(lambda req: httpx.Response(403, json={}))
    with pytest.raises(JiraError) as ei:
        await c.myself()
    assert ei.value.pause is True


async def test_429_retry_after():
    c, _ = make(lambda req: httpx.Response(429, headers={"Retry-After": "90"}, json={}))
    with pytest.raises(JiraError) as ei:
        await c.myself()
    assert ei.value.retry_after == 90.0
    assert ei.value.status == 429


async def test_503_without_retry_after():
    c, _ = make(lambda req: httpx.Response(503, json={}))
    with pytest.raises(JiraError) as ei:
        await c.myself()
    assert ei.value.retry_after is None
    assert ei.value.pause is False


async def test_html_200_is_unexpected():
    c, _ = make(lambda req: httpx.Response(200, headers={"content-type": "text/html"}, text="<html>login</html>"))
    with pytest.raises(JiraError) as ei:
        await c.myself()
    assert str(ei.value) == "unexpected response"


async def test_400_error_text():
    c, _ = make(lambda req: httpx.Response(400, json={"errors": {"summary": "required"}}))
    with pytest.raises(JiraError) as ei:
        await c.create_issue({"fields": {}})
    assert "400" in str(ei.value)
    assert "summary: required" in str(ei.value)
    no_leak(ei.value)


def test_error_text_truncates():
    r = httpx.Response(400, json={"errorMessages": ["x" * 500]})
    assert len(error_text(r)) == 200


def test_error_text_non_json():
    assert error_text(httpx.Response(404, text="<html>secret</html>")) == "404"


async def test_network_error_has_type_only():
    def handler(req):
        raise httpx.ConnectError(f"boom {req.url} {TOKEN}")

    c, _ = make(handler)
    with pytest.raises(JiraError) as ei:
        await c.myself()
    assert str(ei.value) == "network: ConnectError"
    assert ei.value.status is None
    no_leak(ei.value)
    assert ei.value.__cause__ is None
    assert ei.value.__context__ is None


async def test_secret_missing_pauses():
    def tok():
        raise SecretMissing("no secret for service jira-api-token")

    c, _ = make(lambda req: httpx.Response(200, json={}), token=tok)
    with pytest.raises(JiraError) as ei:
        await c.myself()
    assert str(ei.value) == "token not found in secret store"
    assert ei.value.pause is True


async def test_create_and_add_to_sprint_requests():
    seen = []

    def handler(req):
        seen.append((req.method, req.url.path, json.loads(req.content) if req.content else None))
        if req.url.path.endswith("/issue"):
            return httpx.Response(201, json={"key": "DEMO-1"})
        return httpx.Response(204)

    c, _ = make(handler)
    assert await c.create_issue({"fields": {"summary": "s"}}) == "DEMO-1"
    assert await c.add_to_sprint(7, "DEMO-1") is None
    assert seen[0] == ("POST", "/ex/jira/00000000-0000-0000-0000-000000000000/rest/api/3/issue",
                       {"fields": {"summary": "s"}})
    assert seen[1] == ("POST", "/ex/jira/00000000-0000-0000-0000-000000000000/rest/agile/1.0/sprint/7/issue",
                       {"issues": ["DEMO-1"]})


async def test_fields_and_create_meta():
    def handler(req):
        p = req.url.path
        q = dict(req.url.params)
        if p.endswith("/rest/api/3/field"):
            return httpx.Response(200, json=[{"id": "summary"}])
        if p.endswith("/issuetypes/10001"):
            return httpx.Response(200, json={"fields": [{"fieldId": "summary"}], "total": 1})
        if p.endswith("/createmeta/DEMO/issuetypes"):
            start = int(q.get("startAt", 0))
            if start == 0:
                return httpx.Response(200, json={"issueTypes": [{"id": "1"}], "startAt": 0, "maxResults": 1,
                                                 "total": 2, "isLast": False})
            return httpx.Response(200, json={"issueTypes": [{"id": "2"}], "startAt": 1, "maxResults": 1,
                                             "total": 2, "isLast": True})
        return httpx.Response(404, json={})

    c, _ = make(handler)
    assert await c.fields() == [{"id": "summary"}]
    assert await c.issue_types("DEMO") == [{"id": "1"}, {"id": "2"}]
    assert await c.create_fields("DEMO", "10001") == [{"fieldId": "summary"}]


async def test_issue_types_total_fallback_and_values():
    def handler(req):
        start = int(req.url.params.get("startAt", 0))
        return httpx.Response(200, json={"values": [{"id": str(start)}], "startAt": start, "total": 2})

    c, _ = make(handler)
    assert await c.issue_types("DEMO") == [{"id": "0"}, {"id": "1"}]


async def test_decoding_error_is_sanitized():
    c, _ = make(lambda req: httpx.Response(200, headers={"content-encoding": "gzip"}, content=b"not gzip"))
    with pytest.raises(JiraError) as ei:
        await c.myself()
    assert str(ei.value) == "network: DecodingError"
    assert ei.value.__cause__ is None
    no_leak(ei.value)


async def test_invalid_url_is_sanitized():
    cfg = JiraConfig(api_base="https://example.atlassian.net" + chr(0), browse_base="https://example.atlassian.net", email="you@example.com")
    c, _ = make(lambda req: httpx.Response(200, json={}), cfg=cfg)
    with pytest.raises(JiraError) as ei:
        await c.myself()
    assert str(ei.value).startswith("network: ")
    no_leak(ei.value)


async def test_302_is_an_error_for_add_to_sprint():
    c, _ = make(lambda req: httpx.Response(302, headers={"location": "https://example.atlassian.net/login"}))
    with pytest.raises(JiraError) as ei:
        await c.add_to_sprint(7, "DEMO-1")
    assert ei.value.status == 302
    assert "302" in str(ei.value)
    no_leak(ei.value)


def _search_counter(reply):
    bodies = []

    def handler(req):
        body = json.loads(req.content)
        bodies.append(body)
        return httpx.Response(200, json=reply(body))

    return handler, bodies


async def test_search_repeated_token_with_issues_is_bounded():
    handler, bodies = _search_counter(lambda body: {"issues": [{"key": "DEMO-1"}], "nextPageToken": "same"})
    c, _ = make(handler)
    out = await c.search("j", [], cap=200, page=100)
    assert len(out) == 2
    assert len(bodies) == 2


async def test_search_empty_page_with_token_stops():
    tokens = iter(f"p{i}" for i in range(1000))
    handler, bodies = _search_counter(lambda body: {"issues": [], "nextPageToken": next(tokens)})
    c, _ = make(handler)
    assert await c.search("j", []) == []
    assert len(bodies) == 1


async def test_search_page_zero_is_clamped_and_bounded():
    tokens = iter(f"p{i}" for i in range(1000))
    handler, bodies = _search_counter(
        lambda body: {"issues": [{"key": "DEMO-1"}] * body["maxResults"], "nextPageToken": next(tokens)},
    )
    c, _ = make(handler)
    out = await c.search("j", [], cap=3, page=0)
    assert len(out) == 3
    assert all(b["maxResults"] >= 1 for b in bodies)
    assert len(bodies) == 3


async def test_search_fresh_tokens_forever_hit_the_iteration_bound():
    tokens = iter(f"p{i}" for i in range(1000))
    # A page that claims issues but never fills the cap: the loop must still stop.
    handler, bodies = _search_counter(lambda body: {"issues": [{"key": "DEMO-1"}], "nextPageToken": next(tokens)})
    c, _ = make(handler)
    await c.search("j", [], cap=200, page=100)
    assert len(bodies) <= 200 // 100 + 2


@pytest.mark.parametrize("base", [
    "http://api.atlassian.com/ex/jira/00000000-0000-0000-0000-000000000000",
    HTTPS + "[bad",
    HTTPS + "/no-host",
    "https://example.atlassian.net:notaport",
])
def test_client_rejects_non_https_base_without_echoing_it(base):
    cfg = JiraConfig(api_base=base, browse_base="https://example.atlassian.net", email="you@example.com")
    with pytest.raises(ValueError) as ei:
        JiraClient(cfg, token=lambda: TOKEN, transport=httpx.MockTransport(lambda req: httpx.Response(200)))
    assert str(ei.value) == "api_base must be https"
    assert base not in str(ei.value)


async def test_create_meta_path_segments_are_percent_encoded():
    paths = []

    def handler(req):
        paths.append(req.url.raw_path.decode())
        return httpx.Response(200, json={"fields": [], "isLast": True})

    c, _ = make(handler)
    await c.create_fields("DEMO", "10/../x")
    assert "/rest/api/3/issue/createmeta/DEMO/issuetypes/10%2F..%2Fx?" in paths[0]


async def test_status_changes_posts_bulkfetch_and_pages():
    bodies = []

    def handler(req):
        assert req.method == "POST"
        assert req.url.path.endswith("/rest/api/3/changelog/bulkfetch")
        body = json.loads(req.content)
        bodies.append(body)
        if "nextPageToken" not in body:
            return httpx.Response(200, json={"issueChangeLogs": [{"issueId": "1", "changeHistories": []}],
                                             "nextPageToken": "p2"})
        return httpx.Response(200, json={"issueChangeLogs": [{"issueId": "2", "changeHistories": []}]})

    c, _ = make(handler)
    out = await c.status_changes(["1", "2"])
    assert [o["issueId"] for o in out] == ["1", "2"]
    assert bodies[0] == {"issueIdsOrKeys": ["1", "2"], "fieldIds": ["status"], "maxResults": 1000}
    assert bodies[1]["nextPageToken"] == "p2"


async def test_status_changes_stops_on_repeated_token():
    calls = []

    def handler(req):
        calls.append(1)
        return httpx.Response(200, json={"issueChangeLogs": [], "nextPageToken": "same"})

    c, _ = make(handler)
    assert await c.status_changes(["1"]) == []
    assert len(calls) == 2


async def test_status_changes_empty_ids_makes_no_request():
    def handler(req):
        raise AssertionError("no request expected")

    c, _ = make(handler)
    assert await c.status_changes([]) == []


# ---- issue(): the description popup's on-demand read


ISSUE_PATH = "/ex/jira/00000000-0000-0000-0000-000000000000/rest/api/3/issue/DEMO-7"
ADF = {"type": "doc", "version": 1, "content": [{"type": "paragraph", "content": [{"type": "text", "text": "hi"}]}]}


def clocked(handler):
    now = {"t": 0.0}
    client = JiraClient(CFG, token=lambda: TOKEN, transport=httpx.MockTransport(handler), clock=lambda: now["t"])
    return client, now


async def test_issue_reads_summary_and_description_only():
    seen = []

    def handler(req):
        seen.append(req)
        return httpx.Response(200, json={"key": "DEMO-7", "fields": {"summary": "Fix it", "description": ADF}})

    client, _ = clocked(handler)
    assert await client.issue("DEMO-7") == {"key": "DEMO-7", "summary": "Fix it", "description": ADF}
    assert seen[0].method == "GET" and seen[0].url.path == ISSUE_PATH
    assert seen[0].url.params["fields"] == "summary,description"


async def test_issue_is_cached_for_a_minute_and_errors_are_not():
    replies = [httpx.Response(500), httpx.Response(200, json={"key": "DEMO-7", "fields": {"summary": "s"}})]
    seen = []

    def handler(req):
        seen.append(req)
        return replies.pop(0) if replies else httpx.Response(200, json={"key": "DEMO-7", "fields": {"summary": "t"}})

    client, now = clocked(handler)
    with pytest.raises(JiraError):
        await client.issue("DEMO-7")
    first = await client.issue("DEMO-7")  # the failure was not cached
    assert first == {"key": "DEMO-7", "summary": "s", "description": None}
    now["t"] = 59.9
    assert await client.issue("DEMO-7") is first and len(seen) == 2
    now["t"] = 60.0
    assert (await client.issue("DEMO-7"))["summary"] == "t" and len(seen) == 3


async def test_issue_shapes_odd_fields_and_quotes_the_key():
    seen = []

    def handler(req):
        seen.append(req)
        return httpx.Response(200, json={"fields": {"summary": 5, "description": "plain"}})

    client, _ = clocked(handler)
    assert await client.issue("DEMO-7/../x") == {"key": "DEMO-7/../x", "summary": "", "description": None}
    assert seen[0].url.raw_path.split(b"?")[0].endswith(b"/issue/DEMO-7%2F..%2Fx")

    client, _ = clocked(lambda req: httpx.Response(200, json=[1]))
    with pytest.raises(JiraError):
        await client.issue("DEMO-7")


async def test_issue_fresh_reads_past_the_cache_and_refills_it():
    seen = []

    def handler(req):
        seen.append(req)
        return httpx.Response(200, json={"key": "DEMO-7", "fields": {"summary": f"s{len(seen)}"}})

    client, _ = clocked(handler)
    assert (await client.issue("DEMO-7"))["summary"] == "s1"
    assert (await client.issue("DEMO-7", fresh=True))["summary"] == "s2"
    assert (await client.issue("DEMO-7"))["summary"] == "s2" and len(seen) == 2


async def test_update_description_puts_only_the_description_and_drops_the_cache():
    seen = []

    def handler(req):
        seen.append(req)
        if req.method == "PUT":
            return httpx.Response(204)
        return httpx.Response(200, json={"key": "DEMO-7", "fields": {"summary": "s", "description": ADF}})

    client, _ = clocked(handler)
    await client.issue("DEMO-7")
    await client.update_description("DEMO-7", ADF)
    put = seen[1]
    assert put.method == "PUT" and put.url.path == ISSUE_PATH
    assert json.loads(put.content) == {"fields": {"description": ADF}}
    await client.issue("DEMO-7")
    assert len(seen) == 3  # the write dropped the cached read

    await client.update_description("DEMO-7", None)
    assert json.loads(seen[-1].content) == {"fields": {"description": None}}


async def test_update_description_error_raises_and_still_drops_the_cache():
    seen = []

    def handler(req):
        seen.append(req)
        if req.method == "PUT":
            return httpx.Response(400, json={"errors": {"description": "bad"}})
        return httpx.Response(200, json={"key": "DEMO-7", "fields": {"summary": "s"}})

    client, _ = clocked(handler)
    await client.issue("DEMO-7")
    with pytest.raises(JiraError):
        await client.update_description("DEMO-7", ADF)
    await client.issue("DEMO-7")
    assert [r.method for r in seen] == ["GET", "PUT", "GET"]
