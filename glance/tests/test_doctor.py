import io
import json
from pathlib import Path

import httpx
import pytest

from glance.config import Config, JiraConfig, Refresh
from glance.doctor import doctor
from glance.jira_api import JiraClient
from glance.secret import SecretMissing

BASE = "https://api.atlassian.com/ex/jira/00000000-0000-0000-0000-000000000000"
TOKEN = "t0k-SECRET"
JIRA = JiraConfig(
    api_base=BASE,
    browse_base="https://example.atlassian.net/browse/",
    email="you@example.com",
    token_account="me",
    default_project="DEMO",
)


def make_cfg(jira=JIRA, found=True) -> Config:
    return Config(Refresh(), None, [], jira, [], Path("~/.config/claude-env/glance.toml"), found)


def good_handler(requests=None):
    def handler(req):
        if requests is not None:
            requests.append(req)
        path = req.url.path
        if path.endswith("/myself"):
            return httpx.Response(200, json={"accountId": "abc"})
        if path.endswith("/search/jql"):
            return httpx.Response(200, json={"issues": [], "isLast": True})
        if path.endswith("/rest/api/3/field"):
            return httpx.Response(200, json=[
                {"id": "customfield_10020", "clauseNames": ["Sprint"], "schema": {"custom": "x:gh-sprint"}},
            ])
        if path.endswith("/DEMO/issuetypes"):
            return httpx.Response(200, json={"issueTypes": [{"id": "1", "name": "Story"}], "isLast": True})
        if path.endswith("/DEMO/issuetypes/1"):
            return httpx.Response(200, json={"fields": [{"fieldId": "customfield_10020"}], "isLast": True})
        return httpx.Response(404, json={"errorMessages": ["nope"]})

    return handler


def client_for(handler, token=None):
    return JiraClient(JIRA, token=token or (lambda: TOKEN), transport=httpx.MockTransport(handler))


async def run(cfg, client):
    out = io.StringIO()
    try:
        code = await doctor(cfg, client, out)
    finally:
        if client:
            await client.aclose()
    return code, out.getvalue()


async def test_doctor_all_ok():
    code, text = await run(make_cfg(), client_for(good_handler()))
    assert code == 0
    for name in ("config", "token", "myself", "search", "sprint field", "createmeta", "scopes"):
        assert name in text
    assert "FAIL" not in text
    assert "token: found" in text
    assert "customfield_10020" in text
    assert "sprint field on create screen: yes" in text
    assert "read:jira-work" in text and "write:jira-work" in text
    assert "write:sprint" not in text
    assert TOKEN not in text
    assert "you@example.com" not in text and "atlassian" not in text


async def test_doctor_token_missing():
    def missing():
        raise SecretMissing("no secret")

    code, text = await run(make_cfg(), client_for(good_handler(), token=missing))
    assert code == 1
    assert "token: missing (kc-save jira-api-token)" in text
    assert TOKEN not in text
    assert "skip" in text


async def test_doctor_401():
    requests = []

    def handler(req):
        requests.append(req)
        return httpx.Response(401, json={"errorMessages": ["bad creds"]})

    code, text = await run(make_cfg(), client_for(handler))
    assert code == 1
    assert "auth failed" in text
    assert "skip" in text
    assert len(requests) == 1
    assert TOKEN not in text and "bad creds" not in text.replace("auth failed", "")


async def test_doctor_no_config():
    code, text = await run(make_cfg(jira=None, found=False), None)
    assert code == 1
    assert "glance.example.toml" in text
    assert "~/.config/glance/glance.toml" in text


async def test_doctor_makes_no_writes():
    requests = []
    code, _ = await run(make_cfg(), client_for(good_handler(requests)))
    assert code == 0
    assert requests
    for req in requests:
        assert req.method == "GET" or (req.method == "POST" and req.url.path.endswith("/search/jql"))
    search = next(r for r in requests if r.method == "POST")
    assert json.loads(search.content)["maxResults"] == 1


async def test_doctor_sprint_field_missing_from_create_screen():
    base = good_handler()

    def handler(req):
        if req.url.path.endswith("/DEMO/issuetypes/1"):
            return httpx.Response(200, json={"fields": [{"fieldId": "summary"}], "isLast": True})
        return base(req)

    code, text = await run(make_cfg(), client_for(handler))
    assert code == 0
    assert "sprint field on create screen: no" in text
    assert "write:sprint:jira-software" in text


async def test_doctor_unexpected_exception_prints_type_only():
    def handler(req):
        raise RuntimeError(f"boom {TOKEN}")

    code, text = await run(make_cfg(), client_for(handler))
    assert code == 1
    assert TOKEN not in text and "boom" not in text


async def test_doctor_default_type_is_case_insensitive():
    from dataclasses import replace

    jira = replace(JIRA, default_type="story")
    client = JiraClient(jira, token=lambda: TOKEN, transport=httpx.MockTransport(good_handler()))
    code, text = await run(make_cfg(jira), client)
    assert "not in project" not in text
    assert code == 0


async def test_doctor_strips_control_characters_from_details():
    def handler(req):
        if req.url.path.endswith("/myself"):
            return httpx.Response(400, json={"errorMessages": ["bad \x1b[31mred\x1b[0m thing"]})
        return good_handler()(req)

    warning = "unknown key jira.\x1b[2Jx"
    cfg = Config(Refresh(), None, [], JIRA, [warning], Path("~/.config/claude-env/glance.toml"), True)
    code, text = await run(cfg, client_for(handler))
    assert code == 1
    assert "\x1b" not in text
    assert "unknown key jira." in text
    # Jira's error text is not printed at all any more (status only), so its control characters can't reach out.
    assert "status 400" in text and "red" not in text


# ---- Bitbucket checks ----

from glance.bitbucket_api import BitbucketClient  # noqa: E402
from glance.config import ReviewsConfig  # noqa: E402

BB_TOKEN = "bb-fake-token-value"
ZERO = "{00000000-0000-0000-0000-000000000000}"
REVIEWS = ReviewsConfig(workspace="example-workspace", repos=("repo-a", "repo-b"), email="you@example.com",
                        token_service="bitbucket-api-token", token_account="me")


def bb_cfg(reviews=REVIEWS, jira=None) -> Config:
    return Config(Refresh(), None, [], jira, [], Path("~/.config/claude-env/glance.toml"), True, reviews)


def link(path, pr_id, href):
    """The row's own PR link (taken from the request path) unless a specific href is given; href=None omits it."""
    if href:
        return href
    repo = path.split("/repositories/")[1].split("/")[1]
    return f"https://bitbucket.org/example-workspace/{repo}/pull-requests/{pr_id}"


def bb_handler(requests=None, creators=(ZERO, ZERO, None), prs=(1,), fail=None, href=""):
    def handler(req):
        if requests is not None:
            requests.append(req)
        path = req.url.path
        if fail and fail(path):
            return fail(path)
        if path.endswith("/2.0/user"):
            return httpx.Response(200, json={"uuid": ZERO})
        if path.endswith("/tasks"):
            return httpx.Response(200, json={"values": [
                {"state": "UNRESOLVED", "creator": {"uuid": c} if c else {}} for c in creators
            ]})
        if "/2.0/workspaces/" in path:  # the operator's own PRs
            return httpx.Response(200, json={"values": []})
        if path.endswith("/pullrequests"):
            return httpx.Response(200, json={"values": [
                {"id": i} if href is None else {"id": i, "links": {"html": {"href": link(path, i, href)}}}
                for i in prs
            ]})
        return httpx.Response(404, json={"error": {"message": "nope"}})

    return handler


def bb_client(handler, token=None, reviews=REVIEWS):
    return BitbucketClient(reviews, token=token or (lambda: BB_TOKEN), transport=httpx.MockTransport(handler))


async def run_bb(cfg, bb):
    out = io.StringIO()
    try:
        code = await doctor(cfg, None, out, bitbucket=bb)
    finally:
        if bb:
            await bb.aclose()
    return code, out.getvalue()


async def test_doctor_bitbucket_ok():
    code, text = await run_bb(bb_cfg(), bb_client(bb_handler()))
    assert code == 0
    assert "bitbucket token: found" in text
    assert "bitbucket user: ok" in text
    assert "bitbucket repos: 2 ok, 0 failed" in text
    assert "read:pullrequest:bitbucket" in text and "read:repository:bitbucket" in text
    assert "account read" in text and "verify in your Atlassian account settings" in text
    assert "FAIL" not in text


async def test_doctor_bitbucket_account_scope_omitted_when_me_uuid_set():
    import dataclasses

    reviews = dataclasses.replace(REVIEWS, me_uuid=ZERO)
    code, text = await run_bb(bb_cfg(reviews), bb_client(bb_handler(), reviews=reviews))
    assert code == 0
    assert "account read" not in text
    assert "me_uuid configured" in text


async def test_doctor_bitbucket_token_missing():
    def missing():
        raise SecretMissing("no secret")

    reqs = []
    code, text = await run_bb(bb_cfg(), bb_client(bb_handler(reqs), token=missing))
    assert code == 1
    assert "bitbucket token: missing (kc-save bitbucket-api-token)" in text
    assert "skip bitbucket user" in text and "skip bitbucket repos" in text
    assert reqs == []


async def test_doctor_bitbucket_401():
    reqs = []
    code, text = await run_bb(bb_cfg(), bb_client(bb_handler(reqs, fail=lambda p: httpx.Response(401, json={}))))
    assert code == 1
    assert "FAIL bitbucket user: status 401" in text
    assert "skip bitbucket repos: auth failed" in text
    assert "skip task creator uuid: auth failed" in text
    assert len(reqs) == 1


async def test_doctor_bitbucket_repo_failure_named_by_status_only():
    def fail(path):
        if "repo-b" in path:
            return httpx.Response(404, json={"error": {"message": "repo-b example-workspace missing"}})

    code, text = await run_bb(bb_cfg(), bb_client(bb_handler(fail=fail)))
    assert code == 1
    assert "bitbucket repos: 1 ok, 1 failed (status 404)" in text
    assert "repo-b" not in text and "example-workspace" not in text


async def test_doctor_bitbucket_only_get():
    reqs = []
    await run_bb(bb_cfg(), bb_client(bb_handler(reqs)))
    assert reqs and {r.method for r in reqs} == {"GET"}


async def test_doctor_bitbucket_creator_uuid_sample():
    reqs = []
    code, text = await run_bb(bb_cfg(), bb_client(bb_handler(reqs)))
    assert "task creator uuid: present on 2/3 sample tasks" in text
    assert code == 0
    assert sum(1 for r in reqs if r.url.path.endswith("/tasks")) == 1


async def test_doctor_bitbucket_no_pr_skips_sample():
    code, text = await run_bb(bb_cfg(), bb_client(bb_handler(prs=())))
    assert code == 0
    assert "skip task creator uuid: no open PR" in text


async def test_doctor_bitbucket_no_tasks_skips_sample():
    code, text = await run_bb(bb_cfg(), bb_client(bb_handler(creators=())))
    assert "skip task creator uuid: no tasks" in text


async def test_doctor_never_prints_token_or_workspace():
    code, text = await run_bb(bb_cfg(), bb_client(bb_handler()))
    for secret in (BB_TOKEN, "example-workspace", "repo-a", "repo-b", "you@example.com", ZERO, "bitbucket.org"):
        assert secret not in text


async def test_doctor_available_jql_checked_with_one_search():
    reqs = []
    code, text = await run_bb_jira(reqs)
    assert "available: jql works" in text
    assert sum(1 for r in reqs if r.url.path.endswith("/search/jql")) == 2  # main jql + available


async def run_bb_jira(reqs):
    out = io.StringIO()
    client = client_for(good_handler(reqs))
    try:
        code = await doctor(make_cfg(), client, out)
    finally:
        await client.aclose()
    return code, out.getvalue()


async def test_doctor_available_failure_prints_status_only():
    """Jira's 400 text can echo the JQL or the project key, so the available line prints the status code only."""
    good = good_handler()

    def handler(req):
        if req.url.path.endswith("/search/jql") and b"assignee is EMPTY" in (req.content + str(req.url).encode()):
            return httpx.Response(400, json={"errorMessages": ["Field 'project' DEMO does not exist"]})
        return good(req)

    code, text = await run(make_cfg(), client_for(handler))
    line = next(x for x in text.splitlines() if "available:" in x)
    assert "FAIL" in line and "status 400" in line
    assert "DEMO" not in line and "project" not in line


async def test_doctor_available_unexpected_error_prints_type_only():
    good = good_handler()

    def handler(req):
        if req.url.path.endswith("/search/jql") and b"assignee is EMPTY" in (req.content + str(req.url).encode()):
            return httpx.Response(200, content=b"<html>DEMO</html>")
        return good(req)

    code, text = await run(make_cfg(), client_for(handler))
    line = next(x for x in text.splitlines() if "available:" in x)
    assert "FAIL" in line and "DEMO" not in line


# ---- archritect B2: no Jira error text on any doctor line


def _echoing(fail_when):
    good = good_handler()

    def handler(req):
        if fail_when(req):
            return httpx.Response(400, json={"errorMessages": ["The value 'DEMO' does not exist for the field 'project'"]})
        return good(req)

    return handler


@pytest.mark.parametrize("name,fail_when", [
    ("myself", lambda req: req.url.path.endswith("/myself")),
    ("search", lambda req: req.url.path.endswith("/search/jql")),
    ("sprint field", lambda req: req.url.path.endswith("/rest/api/3/field")),
    ("createmeta", lambda req: "/DEMO/issuetypes" in req.url.path),
])
async def test_doctor_failure_lines_print_status_only(name, fail_when):
    code, text = await run(make_cfg(), client_for(_echoing(fail_when)))
    assert code == 1
    line = next(x for x in text.splitlines() if x.startswith("FAIL") and f"{name}:" in x)
    assert "status 400" in line
    assert "DEMO" not in line and "does not exist" not in line
    assert "does not exist" not in text


async def test_doctor_network_failure_still_names_the_error_type():
    def handler(req):
        raise httpx.ConnectError("down")

    code, text = await run(make_cfg(), client_for(handler))
    line = next(x for x in text.splitlines() if "myself:" in x)
    assert "ConnectError" in line


# ---- PR link check ----

GOOD_HREF = "https://bitbucket.org/example-workspace/repo-a/pull-requests/12"


async def test_doctor_pr_link_check_accepted():
    code, text = await run_bb(bb_cfg(), bb_client(bb_handler(prs=(12,), href=GOOD_HREF)))
    assert code == 0
    assert "ok   pr link check: accepted" in text


async def test_doctor_pr_link_check_refused_fails():
    reqs = []
    code, text = await run_bb(bb_cfg(), bb_client(bb_handler(reqs, prs=(12,), href=GOOD_HREF + "/")))
    assert code == 1
    assert "FAIL pr link check: refused (glance would not open this PR)" in text
    assert "accepted" not in text
    assert {r.method for r in reqs} == {"GET"}


async def test_doctor_pr_link_check_missing_href_fails():
    code, text = await run_bb(bb_cfg(), bb_client(bb_handler(prs=(12,), href=None)))
    assert code == 1
    assert "FAIL pr link check: refused" in text


async def test_doctor_pr_link_check_skips_without_pr():
    code, text = await run_bb(bb_cfg(), bb_client(bb_handler(prs=())))
    assert code == 0
    assert "skip pr link check" in text


@pytest.mark.parametrize("href", [GOOD_HREF, GOOD_HREF + "/", GOOD_HREF.replace("repo-a", "repo-b")])
async def test_doctor_pr_link_check_never_prints_href_or_ids(href):
    code, text = await run_bb(bb_cfg(), bb_client(bb_handler(prs=(12,), href=href)))
    for secret in (href, "bitbucket.org", "pull-requests", "example-workspace", "repo-a"):
        assert secret not in text
    assert "12" not in text.replace("pr link check", "")


# ---- my PRs listing ----


def _my_prs(req) -> bool:
    return "/2.0/workspaces/" in req.url.path


async def test_doctor_my_prs_listing_ok():
    reqs = []
    code, text = await run_bb(bb_cfg(), bb_client(bb_handler(reqs)))
    assert code == 0
    assert "ok   bitbucket my PRs listing\n" in text
    mine = [r for r in reqs if _my_prs(r)]
    assert len(mine) == 1 and mine[0].method == "GET"
    assert mine[0].url.params["state"] == "OPEN"
    # It comes after the repos line and before the task sample.
    assert text.index("bitbucket repos") < text.index("bitbucket my PRs listing") < text.index("task creator uuid")


@pytest.mark.parametrize("status", [400, 404, 500])
async def test_doctor_my_prs_listing_fails_by_status_only(status):
    def fail(path):
        if "/2.0/workspaces/" in path:
            return httpx.Response(status, json={"error": {"message": f"example-workspace user {ZERO} repo-a nope"}})

    code, text = await run_bb(bb_cfg(), bb_client(bb_handler(fail=fail)))
    assert code == 1
    assert f"FAIL bitbucket my PRs listing: status {status}\n" in text
    for leak in ("example-workspace", ZERO, "repo-a", "nope", BB_TOKEN, "you@example.com"):
        assert leak not in text
    # The other checks still run.
    assert "bitbucket repos: 2 ok, 0 failed" in text and "pr link check" in text


async def test_doctor_my_prs_listing_network_failure():
    def handler(req):
        if _my_prs(req):
            raise httpx.ConnectError(f"example-workspace {ZERO}")
        return bb_handler()(req)

    code, text = await run_bb(bb_cfg(), bb_client(handler))
    assert code == 1
    assert "FAIL bitbucket my PRs listing: no response" in text
    assert "example-workspace" not in text and ZERO not in text


async def test_doctor_my_prs_listing_skipped_when_auth_fails():
    reqs = []
    code, text = await run_bb(bb_cfg(), bb_client(bb_handler(reqs, fail=lambda p: httpx.Response(401, json={}))))
    assert code == 1
    assert "skip bitbucket my PRs listing: auth failed" in text
    assert not any(_my_prs(r) for r in reqs)
