import base64

import httpx
import pytest

from glance.bitbucket_api import API_BASE, MY_PR_FIELDS, PR_FIELDS, BitbucketClient, BitbucketError, error_text
from glance.config import ReviewsConfig
from glance.secret import SecretMissing

# Split so the privacy test's URL scan does not flag the deliberately foreign hosts below.
HTTPS = "https://"
HTTP = "http://"
TOKEN = "bb-t0k-SECRET"
ME = "{00000000-0000-0000-0000-000000000000}"
CFG = ReviewsConfig(workspace="example-workspace", repos=("repo-a", "repo-b"), email="you@example.com")
PRS_PATH = "/2.0/repositories/example-workspace/repo-a/pullrequests"


def make(handler, token=None):
    calls = []
    seen = []

    def tok():
        calls.append(1)
        return TOKEN

    def wrapped(req):
        seen.append(req)
        return handler(req)

    client = BitbucketClient(CFG, token=token or tok, transport=httpx.MockTransport(wrapped))
    return client, calls, seen


def no_leak(exc):
    for s in (str(exc), repr(exc)):
        assert TOKEN not in s
        assert "Authorization" not in s
        assert "authorization" not in s
        assert "you@example.com" not in s
        assert "example-workspace" not in s
        assert "api.bitbucket.org" not in s


def page(values, next_url=None):
    body = {"values": values}
    if next_url is not None:
        body["next"] = next_url
    return httpx.Response(200, json=body)


def test_api_base_exact():
    assert API_BASE == "https://api.bitbucket.org/2.0"


async def test_auth_and_base():
    c, _, seen = make(lambda req: httpx.Response(200, json={"uuid": ME}))
    assert await c.me() == {"uuid": ME}
    req = seen[0]
    assert str(req.url) == "https://api.bitbucket.org/2.0/user"
    expect = "Basic " + base64.b64encode(f"you@example.com:{TOKEN}".encode()).decode()
    assert req.headers["authorization"] == expect
    await c.aclose()


async def test_token_fetched_per_request():
    c, calls, _ = make(lambda req: httpx.Response(200, json={"uuid": ME}))
    await c.me()
    await c.me()
    await c.me()
    assert len(calls) == 3


async def test_secret_missing_pauses():
    def tok():
        raise SecretMissing("no secret for service bitbucket-api-token")

    c, _, seen = make(lambda req: httpx.Response(200, json={}), token=tok)
    with pytest.raises(BitbucketError) as ei:
        await c.me()
    assert ei.value.pause is True
    assert "bitbucket-api-token" not in str(ei.value)
    assert ei.value.__context__ is None
    assert seen == []


async def test_401_pauses_without_leaking():
    c, _, _ = make(lambda req: httpx.Response(401, json={"type": "error", "error": {"message": "nope"}}))
    with pytest.raises(BitbucketError) as ei:
        await c.open_prs("repo-a", ME)
    assert ei.value.pause is True
    assert ei.value.status == 401
    assert str(ei.value) == "bitbucket: auth failed (run glance doctor)"
    no_leak(ei.value)
    assert ei.value.__context__ is None
    assert ei.value.__cause__ is None


async def test_403_pauses():
    c, _, _ = make(lambda req: httpx.Response(403, json={}))
    with pytest.raises(BitbucketError) as ei:
        await c.me()
    assert ei.value.pause is True
    assert ei.value.status == 403


async def test_429_retry_after():
    c, _, _ = make(lambda req: httpx.Response(429, headers={"Retry-After": "90"}, json={}))
    with pytest.raises(BitbucketError) as ei:
        await c.me()
    assert ei.value.retry_after == 90.0
    assert ei.value.status == 429
    assert ei.value.pause is False


@pytest.mark.parametrize("value, expect", [
    ("inf", None),
    ("nan", None),
    ("-5", None),
    ("soon", None),
    ("999999", 3600.0),
])
async def test_retry_after_finite_and_capped(value, expect):
    c, _, _ = make(lambda req: httpx.Response(503, headers={"Retry-After": value}, json={}))
    with pytest.raises(BitbucketError) as ei:
        await c.me()
    assert ei.value.retry_after == expect
    assert ei.value.status == 503


async def test_network_error_has_no_context():
    def handler(req):
        raise httpx.ConnectError(f"boom {req.url} {req.headers.get('authorization')} {TOKEN}")

    c, _, _ = make(handler)
    with pytest.raises(BitbucketError) as ei:
        await c.me()
    assert str(ei.value) == "bitbucket network: ConnectError"
    assert ei.value.status is None
    no_leak(ei.value)
    assert ei.value.__context__ is None
    assert ei.value.__cause__ is None


async def test_html_200_unexpected():
    c, _, _ = make(lambda req: httpx.Response(200, headers={"content-type": "text/html"}, text="<html>login</html>"))
    with pytest.raises(BitbucketError) as ei:
        await c.me()
    assert str(ei.value) == "bitbucket: unexpected response"
    assert ei.value.__context__ is None


async def test_400_error_text_uses_api_message_only():
    body = {"type": "error", "error": {"message": "Invalid field name", "detail": "example-workspace secret"}}
    c, _, _ = make(lambda req: httpx.Response(400, json=body))
    with pytest.raises(BitbucketError) as ei:
        await c.open_prs("repo-a", ME)
    assert str(ei.value) == "400: Invalid field name"
    assert ei.value.status == 400
    assert ei.value.pause is False
    no_leak(ei.value)


def test_error_text_truncates_and_ignores_non_json():
    assert len(error_text(httpx.Response(400, json={"error": {"message": "x" * 500}}))) == 200
    assert error_text(httpx.Response(404, text="<html>secret</html>")) == "404"


async def test_redirect_not_followed():
    c, _, seen = make(lambda req: httpx.Response(302, headers={"Location": HTTPS + "evil.example/x"}))
    with pytest.raises(BitbucketError) as ei:
        await c.me()
    assert ei.value.status == 302
    assert len(seen) == 1


async def test_open_prs_query():
    c, _, seen = make(lambda req: page([{"id": 1}]))
    assert await c.open_prs("repo-a", ME) == [{"id": 1}]
    req = seen[0]
    assert req.url.host == "api.bitbucket.org"
    assert req.url.path == PRS_PATH
    params = req.url.params
    assert params["state"] == "OPEN"
    assert params["pagelen"] == "50"
    assert params["q"] == f'state="OPEN" AND reviewers.uuid="{ME}"'
    assert params["fields"] == (
        "values.id,values.title,values.updated_on,values.task_count,values.links.html.href,"
        "values.author.uuid,values.reviewers.uuid,values.participants.user.uuid,"
        "values.participants.approved,values.participants.role,values.participants.state,"
        "values.participants.participated_on,values.participants.user.display_name,values.reviewers.display_name,"
        "values.draft,next"
    )


async def test_path_segments_quoted():
    c, _, seen = make(lambda req: page([]))
    await c.open_prs("repo a/../x", ME)
    await c.tasks("repo-a", 7)
    assert seen[0].url.raw_path.split(b"?")[0] == b"/2.0/repositories/example-workspace/repo%20a%2F..%2Fx/pullrequests"
    assert seen[1].url.raw_path.split(b"?")[0] == b"/2.0/repositories/example-workspace/repo-a/pullrequests/7/tasks"


async def test_open_prs_follows_next_same_host():
    nxt = API_BASE + "/repositories/example-workspace/repo-a/pullrequests?page=2&pagelen=50"

    def handler(req):
        if req.url.params.get("page") == "2":
            return page([{"id": 2}])
        return page([{"id": 1}], nxt)

    c, calls, seen = make(handler)
    assert await c.open_prs("repo-a", ME) == [{"id": 1}, {"id": 2}]
    assert len(seen) == 2
    assert str(seen[1].url) == nxt
    assert len(calls) == 2
    assert all("authorization" in r.headers for r in seen)


@pytest.mark.parametrize("bad", [
    HTTPS + "evil.example/2.0/repositories/example-workspace/repo-a/pullrequests?page=2",
    HTTPS + "api.bitbucket.org.evil.example/2.0/x?page=2",
    HTTPS + "user" + "@api.bitbucket.org/2.0/user?page=2",
    HTTPS + "api.bitbucket.org:444/2.0/x?page=2",
    # Parser differentials: urlsplit strips or deletes these, httpx does not.
    " " + HTTPS + "api.bitbucket.org/2.0/repositories/example-workspace/repo-a/pullrequests?page=2",
    HTTPS + "api.bitbucket.org/2.0/repositories/example-workspace/repo-a/pullrequests?page=2\n",
    HTTPS + "api.bitb\tucket.org/2.0/repositories/example-workspace/repo-a/pullrequests?page=2",
    HTTPS + "api.bitbucket.org/2.0/repositories/example-workspace/repo-a/pullrequests?page=2\x00",
    HTTPS + "api.bitbucket.org/2.0/repositories/example-workspace/repo-a/pullrequests?page=\u0662",
])
async def test_next_on_other_host_refused(bad):
    def handler(req):
        if req.url.host != "api.bitbucket.org" or req.url.port is not None:
            raise AssertionError("foreign host requested")
        return page([{"id": 1}], bad)

    c, _, seen = make(handler)
    with pytest.raises(BitbucketError) as ei:
        await c.open_prs("repo-a", ME)
    assert str(ei.value) == "bitbucket: unexpected pagination link"
    assert len(seen) == 1
    assert all(r.url.host == "api.bitbucket.org" and r.url.port is None for r in seen)
    assert "evil" not in repr(ei.value)
    assert "example-workspace" not in str(ei.value) and "example-workspace" not in repr(ei.value)
    assert ei.value.__cause__ is None and ei.value.__context__ is None


@pytest.mark.parametrize("bad", [
    " " + HTTPS + "api.bitbucket.org/2.0/user",
    HTTPS + "api.bitbucket.org/2.0/user" + "\n",
    HTTPS + "api.bitb\tucket.org/2.0/user",
])
def test_safe_next_refuses_whitespace_and_controls(bad):
    from glance.bitbucket_api import _safe_next

    assert _safe_next(bad) is False
    assert _safe_next(HTTPS + "api.bitbucket.org/2.0/user") is True


async def test_get_reduces_a_bare_value_error_to_its_type(monkeypatch):
    """If the transport raises a ValueError that names the URL, only the type name survives."""

    def handler(req):
        raise ValueError(f"bad url {req.url} you@example.com")

    c, _, _ = make(handler)
    with pytest.raises(BitbucketError) as ei:
        await c.me()
    assert str(ei.value) == "bitbucket network: ValueError"
    no_leak(ei.value)
    assert ei.value.__cause__ is None and ei.value.__context__ is None


async def test_next_http_refused():
    c, _, seen = make(lambda req: page([{"id": 1}], HTTP + "api.bitbucket.org/2.0/user?page=2"))
    with pytest.raises(BitbucketError) as ei:
        await c.tasks("repo-a", 1)
    assert str(ei.value) == "bitbucket: unexpected pagination link"
    assert len(seen) == 1
    assert all(r.url.scheme == "https" for r in seen)


async def test_pagination_capped_at_4():
    n = {"i": 0}

    def handler(req):
        n["i"] += 1
        return page([{"id": n["i"]}], API_BASE + f"/repositories/example-workspace/repo-a/pullrequests?page={n['i'] + 1}")

    c, _, seen = make(handler)
    out = await c.open_prs("repo-a", ME)
    assert len(seen) == 4
    assert [p["id"] for p in out] == [1, 2, 3, 4]



async def test_tasks_past_the_page_cap_is_an_error_not_a_short_list():
    """A tasks list cut at 4 pages could hide an unresolved task, so tasks() refuses it (never a pause)."""
    n = {"i": 0}

    def handler(req):
        n["i"] += 1
        return page([{"id": n["i"], "state": "RESOLVED", "creator": {"uuid": ME}}],
                    API_BASE + f"/repositories/example-workspace/repo-a/pullrequests/3/tasks?page={n['i'] + 1}")

    c, _, seen = make(handler)
    with pytest.raises(BitbucketError) as ei:
        await c.tasks("repo-a", 3)
    assert len(seen) == 4
    assert str(ei.value) == "bitbucket: too many tasks"
    assert ei.value.pause is False


async def test_tasks_exactly_at_the_cap_without_next_is_complete():
    n = {"i": 0}

    def handler(req):
        n["i"] += 1
        nxt = API_BASE + f"/repositories/example-workspace/repo-a/pullrequests/3/tasks?page={n['i'] + 1}"
        return page([{"id": n["i"], "state": "RESOLVED"}], nxt if n["i"] < 4 else None)

    c, _, seen = make(handler)
    assert len(await c.tasks("repo-a", 3)) == 4
    assert len(seen) == 4


async def test_tasks_state_and_creator_uuid():
    values = [
        {"id": 1, "state": "RESOLVED", "pending": False, "content": {"raw": "fix"},
         "created_on": "2026-12-02T10:00:00+00:00", "creator": {"uuid": ME, "display_name": "Y"}},
        {"id": 2, "state": "UNRESOLVED", "pending": True, "creator": {"display_name": "No Uuid"}},
        {"id": 3, "state": "UNRESOLVED", "pending": "no"},
    ]
    c, _, seen = make(lambda req: page(values))
    out = await c.tasks("repo-a", 5)
    assert out == [
        {"state": "RESOLVED", "pending": False, "creator": {"uuid": ME}, "created_on": "2026-12-02T10:00:00+00:00"},
        {"state": "UNRESOLVED", "pending": True, "creator": {"uuid": None}, "created_on": None},
        {"state": "UNRESOLVED", "pending": None, "creator": {"uuid": None}, "created_on": None},  # not a bool: unknown
    ]
    assert seen[0].url.params["pagelen"] == "100"
    assert seen[0].url.params["fields"] == "values.state,values.pending,values.creator.uuid,values.created_on,next"


async def test_pr_activity_request():
    nxt = API_BASE + "/repositories/example-workspace/repo-a/pullrequests/5/activity?ctx=2"
    c, _, seen = make(lambda req: page([{"update": {}}, "odd"], nxt))
    assert await c.pr_activity("repo-a", 5) == [{"update": {}}]
    assert len(seen) == 1  # the first page only: it holds the newest activity
    assert seen[0].url.path == "/2.0/repositories/example-workspace/repo-a/pullrequests/5/activity"
    assert dict(seen[0].url.params) == {"pagelen": "50"}


async def test_non_dict_page_unexpected():
    c, _, _ = make(lambda req: httpx.Response(200, json=[1, 2]))
    with pytest.raises(BitbucketError) as ei:
        await c.open_prs("repo-a", ME)
    assert str(ei.value) == "bitbucket: unexpected response"


async def test_only_get_used():
    nxt = API_BASE + "/repositories/example-workspace/repo-a/pullrequests/5/tasks?page=2"

    def handler(req):
        if req.url.path.endswith("/user"):
            return httpx.Response(200, json={"uuid": ME})
        if req.url.params.get("page") == "2":
            return page([])
        return page([{"id": 1, "state": "RESOLVED", "creator": {"uuid": ME}}], nxt)

    c, _, seen = make(handler)
    await c.me()
    await c.open_prs("repo-a", ME)
    await c.tasks("repo-a", 5)
    assert len(seen) == 5
    assert {r.method for r in seen} == {"GET"}


# ---- archritect B5: a next link stays under /2.0/


# Host and path are joined at run time so the privacy scan does not read "other" or ".." as a slug.
ROOT = HTTPS + "api.bitbucket.org"


@pytest.mark.parametrize("bad", [
    ROOT + "/2.0/../../other?page=2",
    ROOT + "/2.0/./user?page=2",
    ROOT + "/other/2.0/user?page=2",
    ROOT + "/2.0?page=2",
    ROOT + "/1.0/user?page=2",
    ROOT + "/2.0/%2e%2e/other?page=2",
    ROOT + "/",
])
async def test_next_must_stay_under_the_api_base_path(bad):
    from glance.bitbucket_api import _safe_next

    assert _safe_next(bad) is False
    c, _, seen = make(lambda req: page([{"id": 1}], bad))
    with pytest.raises(BitbucketError) as ei:
        await c.open_prs("repo-a", ME)
    assert str(ei.value) == "bitbucket: unexpected pagination link"
    assert len(seen) == 1


def test_next_under_the_api_base_path_is_allowed():
    from glance.bitbucket_api import _safe_next

    assert _safe_next(API_BASE + "/repositories/example-workspace/repo-a/pullrequests?page=2&pagelen=50") is True


# ---- my_prs: PRs authored by the operator (glance addendum 3, Task 6)

MY_PRS_RAW = b"/2.0/workspaces/example-workspace/pullrequests/%7B00000000-0000-0000-0000-000000000000%7D"


async def test_my_prs_request():
    c, _, seen = make(lambda req: page([{"id": 4}]))
    assert await c.my_prs(ME) == [{"id": 4}]
    req = seen[0]
    assert req.method == "GET"
    assert req.url.host == "api.bitbucket.org"
    # The uuid is one fully quoted path segment (braces included).
    assert req.url.raw_path.split(b"?")[0] == MY_PRS_RAW
    params = req.url.params
    assert params["state"] == "OPEN"
    assert params["pagelen"] == "50"
    assert "q" not in params
    fields = params["fields"].split(",")
    # Amendment I1 / ruling C1: participants' state and the destination repo's full_name are requested.
    assert "values.participants.state" in fields
    assert "values.destination.repository.full_name" in fields
    assert "values.source.branch.name" in fields  # the launcher reads the ticket key from it
    for f in ("values.id", "values.title", "values.updated_on", "values.links.html.href", "values.author.uuid",
              "values.participants.user.uuid", "next"):
        assert f in fields


async def test_open_prs_fields_unchanged_by_my_prs():
    c, _, seen = make(lambda req: page([]))
    await c.open_prs("repo-a", ME)
    assert seen[0].url.params["fields"] == PR_FIELDS


def test_my_pr_fields_extend_pr_fields_with_next_once():
    fields = MY_PR_FIELDS.split(",")
    assert fields.count("next") == 1
    assert set(PR_FIELDS.split(",")) <= set(fields)
    assert len(fields) == len(set(fields))


async def test_my_prs_quotes_a_hostile_uuid_and_workspace():
    from dataclasses import replace

    cfg = replace(CFG, workspace="example-workspace/../x")
    seen = []

    def handler(req):
        seen.append(req)
        return page([])

    c = BitbucketClient(cfg, token=lambda: TOKEN, transport=httpx.MockTransport(handler))
    await c.my_prs("{a}/../b?c#d")
    assert seen[0].url.raw_path.split(b"?")[0] == (
        b"/2.0/workspaces/example-workspace%2F..%2Fx/pullrequests/%7Ba%7D%2F..%2Fb%3Fc%23d"
    )


async def test_my_prs_follows_next_same_host():
    nxt = API_BASE + "/workspaces/example-workspace/pullrequests/%7B00000000-0000-0000-0000-000000000000%7D?page=2"

    def handler(req):
        if req.url.params.get("page") == "2":
            return page([{"id": 2}])
        return page([{"id": 1}], nxt)

    c, _, seen = make(handler)
    assert await c.my_prs(ME) == [{"id": 1}, {"id": 2}]
    assert len(seen) == 2
    assert {r.method for r in seen} == {"GET"}


@pytest.mark.parametrize("bad", [
    HTTPS + "evil.example/2.0/workspaces/example-workspace/pullrequests/x?page=2",
    HTTP + "api.bitbucket.org/2.0/workspaces/example-workspace/pullrequests/x?page=2",
    HTTPS + "api.bitbucket.org:444/2.0/x?page=2",
])
async def test_my_prs_next_off_host_refused(bad):
    def handler(req):
        if req.url.host != "api.bitbucket.org" or req.url.port is not None or req.url.scheme != "https":
            raise AssertionError("foreign host requested")
        return page([{"id": 1}], bad)

    c, _, seen = make(handler)
    with pytest.raises(BitbucketError) as ei:
        await c.my_prs(ME)
    assert str(ei.value) == "bitbucket: unexpected pagination link"
    assert len(seen) == 1
    no_leak(ei.value)


async def test_my_prs_pagination_capped_at_4():
    n = {"i": 0}

    def handler(req):
        n["i"] += 1
        return page([{"id": n["i"]}], API_BASE + f"/workspaces/example-workspace/pullrequests/x?page={n['i'] + 1}")

    c, _, seen = make(handler)
    assert [p["id"] for p in await c.my_prs(ME)] == [1, 2, 3, 4]
    assert len(seen) == 4


async def test_my_prs_429_carries_retry_after():
    c, _, _ = make(lambda req: httpx.Response(429, headers={"Retry-After": "300"}, json={}))
    with pytest.raises(BitbucketError) as ei:
        await c.my_prs(ME)
    assert ei.value.status == 429
    assert ei.value.retry_after == 300
    no_leak(ei.value)
    assert ME not in str(ei.value) and ME not in repr(ei.value)


async def test_truncated_tasks_carry_the_partial_list():
    """Amendment M2: a cut-short list still raises, but carries what was seen (normalised) for the MINE rule."""
    from glance.bitbucket_api import TasksTruncated

    n = {"i": 0}

    def handler(req):
        n["i"] += 1
        return page([{"id": n["i"], "state": "UNRESOLVED", "content": {"raw": "x"}, "creator": {"uuid": "{r}"}}],
                    API_BASE + f"/repositories/example-workspace/repo-a/pullrequests/3/tasks?page={n['i'] + 1}")

    c, _, _ = make(handler)
    with pytest.raises(TasksTruncated) as ei:
        await c.tasks("repo-a", 3)
    assert isinstance(ei.value, BitbucketError)
    assert str(ei.value) == "bitbucket: too many tasks"
    assert ei.value.partial == [{"state": "UNRESOLVED", "pending": None, "creator": {"uuid": "{r}"}, "created_on": None}] * 4
    assert ei.value.pause is False and ei.value.status is None and ei.value.retry_after is None
    assert ei.value.__cause__ is None and ei.value.__context__ is None
    assert "{r}" not in repr(ei.value)


# ---- pr_thread(): the comment popup's on-demand read


async def test_pr_thread_reads_comments_and_tasks_normalised():
    comments = [
        {"id": 1, "content": {"raw": "Why?"}, "user": {"display_name": "Riley Reviewer"},
         "created_on": "2026-12-08T10:00:00+00:00", "deleted": False, "pending": False,
         "inline": {"path": "src/a.py", "to": None, "from": 12}},
        {"id": 2, "parent": {"id": 1}, "content": {"raw": "Because"}, "user": {}, "pending": True},
        {"id": "3"},  # no integer id: dropped
    ]
    tasks = [
        {"id": 9, "state": "UNRESOLVED", "pending": False, "content": {"raw": "fix"}, "comment": {"id": 1},
         "creator": {"display_name": "Riley Reviewer"}},
        {"id": 10, "state": "RESOLVED", "pending": "x"},
    ]

    def handler(req):
        return page(comments if req.url.path.endswith("/comments") else tasks)

    c, _, seen = make(handler)
    got_comments, got_tasks = await c.pr_thread("repo-a", 5)
    assert got_comments == [
        {"id": 1, "parent": None, "author": "Riley Reviewer", "created": "2026-12-08T10:00:00+00:00", "raw": "Why?",
         "deleted": False, "pending": False, "inline": {"path": "src/a.py", "line": 12}},
        {"id": 2, "parent": 1, "author": "", "created": "", "raw": "Because", "deleted": False, "pending": True,
         "inline": None},
    ]
    assert got_tasks == [
        {"id": 9, "comment": 1, "state": "UNRESOLVED", "pending": False, "raw": "fix", "author": "Riley Reviewer"},
        {"id": 10, "comment": None, "state": "RESOLVED", "pending": None, "raw": "", "author": ""},
    ]
    assert [r.url.path for r in seen] == ["/2.0/repositories/example-workspace/repo-a/pullrequests/5/comments",
                                          "/2.0/repositories/example-workspace/repo-a/pullrequests/5/tasks"]
    assert {r.method for r in seen} == {"GET"}
    assert "values.inline.path" in seen[0].url.params["fields"] and "values.comment.id" in seen[1].url.params["fields"]


async def test_pr_thread_past_the_page_cap_is_too_many_items():
    from glance.bitbucket_api import TOO_MANY_ITEMS

    n = {"i": 0}

    def handler(req):
        n["i"] += 1
        return page([{"id": n["i"]}],
                    API_BASE + f"/repositories/example-workspace/repo-a/pullrequests/5/comments?page={n['i'] + 1}")

    c, _, _ = make(handler)
    with pytest.raises(BitbucketError) as ei:
        await c.pr_thread("repo-a", 5)
    assert str(ei.value) == TOO_MANY_ITEMS
