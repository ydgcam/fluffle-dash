import httpx
import pytest

from glance.bitbucket_api import TICKET_PR_FIELDS, TOO_MANY_PRS, BitbucketClient, BitbucketError
from glance.config import ReviewsConfig, SprintFlagsConfig, load
from glance.sources.ticket_prs import KEY_CHUNK, TicketPrsSource, parse_prs
from glance.sprint_flags import PullRequest, TicketPrs

ME = "{00000000-0000-0000-0000-000000000000}"
CFG = ReviewsConfig(workspace="example-workspace", repos=("repo-a", "repo-b"), email="you@example.com", me_uuid=ME)
AUTHORED = "/2.0/workspaces/example-workspace/pullrequests/" + ME
REPO_A = "/2.0/repositories/example-workspace/repo-a/pullrequests"
REPO_B = "/2.0/repositories/example-workspace/repo-b/pullrequests"
STATES = '(state="OPEN" OR state="MERGED" OR state="DECLINED" OR state="SUPERSEDED")'


def row(pr_id, branch, state="OPEN", draft=False, title="t", repo="repo-a"):
    return {"id": pr_id, "title": title, "state": state, "draft": draft, "source": {"branch": {"name": branch}},
            "destination": {"repository": {"full_name": f"example-workspace/{repo}"}}}


def client(routes: dict, seen: list | None = None):
    """routes: URL path -> a JSON body, or an int status for an error."""

    def handler(req):
        if seen is not None:
            seen.append(req)
        got = routes.get(req.url.path)
        if got is None:
            return httpx.Response(404, json={"error": {"message": "not found"}})
        if isinstance(got, int):
            return httpx.Response(got, json={"error": {"message": "boom"}})
        return httpx.Response(200, json=got)

    return BitbucketClient(CFG, token=lambda: "t0k", transport=httpx.MockTransport(handler))


async def test_ticket_prs_query_carries_states_and_keys():
    seen = []
    c = client({AUTHORED: {"values": [row(1, "DEMO-1/a")]}}, seen)
    assert await c.ticket_prs(["DEMO-1", "DEMO-2"], author=ME) == [row(1, "DEMO-1/a")]
    params = seen[0].url.params
    assert seen[0].url.path == AUTHORED
    assert "state" not in params  # with q set, the state parameter would not filter
    assert params["q"] == (
        f'{STATES} AND (source.branch.name ~ "DEMO-1" OR title ~ "DEMO-1" OR '
        'source.branch.name ~ "DEMO-2" OR title ~ "DEMO-2")'
    )
    assert params["fields"] == TICKET_PR_FIELDS
    assert "values.draft" in TICKET_PR_FIELDS and "values.state" in TICKET_PR_FIELDS


async def test_ticket_prs_by_repo_and_argument_rules():
    seen = []
    c = client({REPO_A: {"values": []}}, seen)
    assert await c.ticket_prs(["DEMO-1"], repo="repo-a") == []
    assert seen[0].url.path == REPO_A
    assert await c.ticket_prs([], repo="repo-a") == [] and len(seen) == 1
    with pytest.raises(ValueError):
        await c.ticket_prs(["DEMO-1"])
    with pytest.raises(ValueError):
        await c.ticket_prs(["DEMO-1"], author=ME, repo="repo-a")


async def test_ticket_prs_quotes_keys_for_bbql():
    seen = []
    c = client({REPO_A: {"values": []}}, seen)
    await c.ticket_prs(['DEMO-1" OR title ~ "x'], repo="repo-a")
    assert 'source.branch.name ~ "DEMO-1\\" OR title ~ \\"x"' in seen[0].url.params["q"]


async def test_ticket_prs_cut_short_is_an_error():
    def handler(req):
        nxt = "https://api.bitbucket.org/2.0/repositories/example-workspace/repo-a/pullrequests?page=2"
        return httpx.Response(200, json={"values": [row(1, "DEMO-1/a")], "next": nxt})

    c = BitbucketClient(CFG, token=lambda: "t0k", transport=httpx.MockTransport(handler))
    with pytest.raises(BitbucketError) as ei:
        await c.ticket_prs(["DEMO-1"], repo="repo-a")
    assert str(ei.value) == TOO_MANY_PRS
    assert ei.value.__cause__ is None


def test_parse_prs_keeps_only_complete_rows():
    rows = [row(1, "DEMO-1/a", draft=True), {"id": "2"}, {"id": True, "state": "OPEN"},
            {"id": 3, "state": "OPEN"}, {**row(4, "DEMO-4/a"), "draft": "yes"}]
    assert parse_prs(rows) == [
        PullRequest("example-workspace/repo-a", 1, "DEMO-1/a", "t", "OPEN", True),
        PullRequest("example-workspace/repo-a", 4, "DEMO-4/a", "t", "OPEN", False),
    ]


async def test_source_queries_authored_then_each_repo_and_dedupes():
    seen = []
    c = client({
        AUTHORED: {"values": [row(7, "DEMO-1/a", repo="repo-z"), row(1, "DEMO-2/b")]},
        REPO_A: {"values": [row(1, "DEMO-2/b")]},
        REPO_B: {"values": [row(2, "DEMO-1/x", state="MERGED", repo="repo-b")]},
    }, seen)
    got = await TicketPrsSource(c, CFG).fetch(["DEMO-2", "DEMO-1", "DEMO-1"])
    assert [r.url.path for r in seen] == [AUTHORED, REPO_A, REPO_B]
    assert got == TicketPrs(frozenset({"DEMO-1", "DEMO-2"}), (
        PullRequest("example-workspace/repo-a", 1, "DEMO-2/b", "t", "OPEN"),
        PullRequest("example-workspace/repo-b", 2, "DEMO-1/x", "t", "MERGED"),
        PullRequest("example-workspace/repo-z", 7, "DEMO-1/a", "t", "OPEN"),
    ))


class ChunkClient:
    """A stand-in client recording each ticket_prs call's keys; call number `fail_on` (1-based) raises."""

    def __init__(self, fail_on: int | None = None):
        self.calls: list[tuple[list[str], str | None, str | None]] = []
        self.fail_on = fail_on

    async def ticket_prs(self, keys, author=None, repo=None):
        self.calls.append((list(keys), author, repo))
        if len(self.calls) == self.fail_on:
            raise BitbucketError("boom")
        return [row(1, "DEMO-1/a")]


async def test_fetch_chunks_keys():
    keys = [f"DEMO-{n}" for n in range(1, 46)]
    fake = ChunkClient()
    got = await TicketPrsSource(fake, CFG).fetch(keys)
    assert KEY_CHUNK == 20
    for query in ((ME, None), (None, "repo-a"), (None, "repo-b")):  # the author query and each repo
        chunks = [k for k, a, r in fake.calls if (a, r) == query]
        assert [len(c) for c in chunks] == [20, 20, 5]
        assert sorted(k for c in chunks for k in c) == sorted(keys)
    assert got.keys == frozenset(keys)
    assert len(got.prs) == 1  # the same PR from every call, kept once


async def test_fetch_chunk_failure_fails_whole_fetch():
    fake = ChunkClient(fail_on=2)
    with pytest.raises(BitbucketError):
        await TicketPrsSource(fake, CFG).fetch([f"DEMO-{n}" for n in range(1, 46)])


async def test_source_with_no_keys_calls_nothing():
    seen = []
    assert await TicketPrsSource(client({}, seen), CFG).fetch([]) == TicketPrs(frozenset(), ())
    assert seen == []


@pytest.mark.parametrize("failing", [AUTHORED, REPO_B])
async def test_source_any_failed_call_fails_the_fetch(failing):
    routes = {AUTHORED: {"values": []}, REPO_A: {"values": []}, REPO_B: {"values": []}, failing: 500}
    with pytest.raises(BitbucketError):
        await TicketPrsSource(client(routes), CFG).fetch(["DEMO-1"])


async def test_source_discovers_me_once():
    seen = []
    cfg = ReviewsConfig(workspace="example-workspace", repos=("repo-a",), email="you@example.com")
    routes = {"/2.0/user": {"uuid": ME}, AUTHORED: {"values": []}, REPO_A: {"values": []}}
    source = TicketPrsSource(BitbucketClient(cfg, token=lambda: "t0k", transport=httpx.MockTransport(
        lambda req: (seen.append(req), httpx.Response(200, json=routes[req.url.path]))[1])), cfg)
    await source.fetch(["DEMO-1"])
    await source.fetch(["DEMO-1"])
    assert [r.url.path for r in seen].count("/2.0/user") == 1


# --- config

def test_config_sprint_flags_off_without_the_table(tmp_path):
    path = tmp_path / "glance.toml"
    path.write_text("")
    assert load(path).sprint_flags is None


def test_config_sprint_flags_defaults_and_overrides(tmp_path):
    path = tmp_path / "glance.toml"
    path.write_text("[sprint_flags]\n")
    assert load(path).sprint_flags == SprintFlagsConfig()
    path.write_text('[sprint_flags]\nreview_status = "Code Review"\nhold_statuses = ["On Hold", " "]\nnope = 1\n')
    cfg = load(path)
    assert cfg.sprint_flags == SprintFlagsConfig(review_status="Code Review", hold_statuses=("On Hold",))
    assert "unknown key sprint_flags.nope" in cfg.warnings
    path.write_text("[sprint_flags]\nenabled = false\n")
    assert load(path).sprint_flags is None


def test_config_sprint_flags_rejects_bad_values(tmp_path):
    from glance.config import ConfigError

    path = tmp_path / "glance.toml"
    for body in ('review_status = ""', "done_status = 3", 'hold_statuses = "Blocked"', 'enabled = "yes"'):
        path.write_text(f"[sprint_flags]\n{body}\n")
        with pytest.raises(ConfigError):
            load(path)


def test_example_config_turns_the_check_on():
    from pathlib import Path

    import glance

    example = Path(glance.__file__).parent / "glance.example.toml"
    assert load(example).sprint_flags == SprintFlagsConfig()
