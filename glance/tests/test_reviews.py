import asyncio
import copy
import json
import re
from datetime import datetime, timezone
from pathlib import Path

import httpx
import pytest

from glance.bitbucket_api import API_BASE, BitbucketClient, BitbucketError
from glance.config import ReviewsConfig
from glance.sources.reviews import (
    ACTIVE,
    APPROVAL,
    APPROVED,
    CHANGES,
    COMMENT,
    DRAFT,
    DRAFT_REVIEW,
    IDLE,
    MINE,
    ON_AUTHOR,
    QUIET,
    REREVIEW,
    REVIEW,
    TASK,
    UNKNOWN,
    UNSURE,
    UPDATE,
    WAITING,
    YOU_APPROVED,
    PrEvent,
    ReviewItem,
    Reviewer,
    ReviewsSource,
    ReviewsView,
    classify,
    classify_mine,
    my_pending,
    open_tasks,
    others_events,
    reviewers_of,
)

ME = "{00000000-0000-0000-0000-000000000000}"


def loud(view):
    """(kind, repo, id) of the rows that need the operator: the quiet ones (waiting, drafts, approved, on the author)
    are left out. Before every open PR was listed, these were the only rows shown."""
    return [(i.kind, i.repo, i.pr_id) for i in view.items if i.kind not in QUIET]


def quiet(view):
    return [(i.kind, i.repo, i.pr_id) for i in view.items if i.kind in QUIET]
OTHER = "{someone-else}"
AUTHOR = "{author-one}"
FIXTURE = json.loads((Path(__file__).parent / "fixtures" / "bb_prs.json").read_text())
CFG = ReviewsConfig(workspace="example-workspace", repos=("repo-a", "repo-b"), email="you@example.com", me_uuid=ME)
PRS_RE = re.compile(r"^/2\.0/repositories/example-workspace/([^/]+)/pullrequests$")
TASKS_RE = re.compile(r"^/2\.0/repositories/example-workspace/([^/]+)/pullrequests/(\d+)/tasks$")
ACTIVITY_RE = re.compile(r"^/2\.0/repositories/example-workspace/([^/]+)/pullrequests/(\d+)/activity$")
MINE_RE = re.compile(r"^/2\.0/workspaces/example-workspace/pullrequests/([^/]+)$")


class FakeBitbucket:
    """MockTransport handler serving the fixture; records every request path and method."""

    def __init__(self, data=None):
        self.data = copy.deepcopy(data or FIXTURE)
        self.requests: list[tuple[str, str]] = []
        self.status: dict[str, int] = {}
        self.headers: dict[str, str] = {}  # sent with every self.status response

    def activity_calls(self) -> list[str]:
        return [p for _, p in self.requests if p.endswith("/activity")]

    def task_calls(self) -> list[str]:
        return [p for _, p in self.requests if p.endswith("/tasks")]

    def __call__(self, req: httpx.Request) -> httpx.Response:
        path = req.url.path
        self.requests.append((req.method, path))
        for prefix, code in self.status.items():
            if path.startswith(prefix):
                return httpx.Response(code, json={"error": {"message": "nope"}}, headers=self.headers)
        if path == "/2.0/user":
            return httpx.Response(200, json={"uuid": ME})
        m = PRS_RE.match(path)
        if m:
            return httpx.Response(200, json={"values": self.data["prs"].get(m.group(1), [])})
        m = TASKS_RE.match(path)
        if m:
            return httpx.Response(200, json={"values": self.data["tasks"].get(f"{m.group(1)}/{m.group(2)}", [])})
        m = ACTIVITY_RE.match(path)
        if m:
            key = f"{m.group(1)}/{m.group(2)}"
            return httpx.Response(200, json={"values": self.data.get("activity", {}).get(key, [])})
        m = MINE_RE.match(path)
        if m and m.group(1) == ME:
            return httpx.Response(200, json={"values": self.data.get("mine", [])})
        return httpx.Response(404, json={"error": {"message": "not found"}})


def make(fake=None, cfg=CFG):
    fake = fake or FakeBitbucket()
    client = BitbucketClient(cfg, token=lambda: "tok", transport=httpx.MockTransport(fake))
    return ReviewsSource(client, cfg), fake


def pr(*, author=AUTHOR, reviewer=True, approved=None, task_count=0):
    participants = []
    if approved is not None:
        participants.append({"user": {"uuid": ME}, "approved": approved, "role": "REVIEWER"})
    return {
        "id": 1,
        "title": "t",
        "updated_on": "2026-12-01T00:00:00+00:00",
        "task_count": task_count,
        "author": {"uuid": author},
        "reviewers": [{"uuid": ME}] if reviewer else [{"uuid": OTHER}],
        "participants": participants,
    }


def task(state, uuid=ME, pending=False):
    return {"state": state, "pending": pending, "creator": {"uuid": uuid}}


RESOLVED = "RESOLVED"
UNRESOLVED = "UNRESOLVED"


@pytest.mark.parametrize(("case", "pr_kwargs", "tasks", "expected"), [
    ("authored by me", {"author": ME}, [], None),
    ("authored by me, my tasks resolved", {"author": ME}, [task(RESOLVED)], None),
    ("approved", {"approved": True}, [], None),
    ("approved, my tasks resolved", {"approved": True}, [task(RESOLVED)], None),
    ("participant not approved", {"approved": False}, [], REVIEW),
    ("requested only", {}, [], REVIEW),
    ("my tasks all resolved", {}, [task(RESOLVED), task(RESOLVED)], REREVIEW),
    ("my tasks all resolved, not requested", {"reviewer": False}, [task(RESOLVED)], REREVIEW),
    ("my tasks mixed", {}, [task(RESOLVED), task(UNRESOLVED)], None),
    ("my tasks mixed, other order", {}, [task(UNRESOLVED), task(RESOLVED)], None),
    ("my task unresolved", {}, [task(UNRESOLVED)], None),
    ("my tasks mixed, plus others' resolved", {}, [task(RESOLVED), task(UNRESOLVED), task(RESOLVED, OTHER)], None),
    ("others' resolved only, requested", {}, [task(RESOLVED, OTHER)], REVIEW),
    ("others' resolved only, not requested", {"reviewer": False}, [task(RESOLVED, OTHER)], None),
    ("others' unresolved only, requested", {}, [task(UNRESOLVED, OTHER)], REVIEW),
    ("mine resolved, others' unresolved", {}, [task(RESOLVED), task(UNRESOLVED, OTHER)], REREVIEW),
    ("creator uuid None never counts as mine", {}, [task(RESOLVED, None)], REVIEW),
    ("creator uuid None, not requested", {"reviewer": False}, [task(RESOLVED, None)], None),
    ("tasks failed, requested", {}, None, "unknown"),
    ("tasks failed, not requested", {"reviewer": False}, None, None),
    ("tasks failed, authored by me", {"author": ME}, None, None),
    ("tasks failed, approved", {"approved": True}, None, None),
    ("not requested, no tasks", {"reviewer": False}, [], None),
    ("requested and all mine resolved", {}, [task(RESOLVED)], REREVIEW),
])
def test_classify_table(case, pr_kwargs, tasks, expected):
    assert classify(pr(**pr_kwargs), tasks, ME) == expected, case


@pytest.mark.parametrize("tasks", [[], [task(RESOLVED, OTHER)], [task(RESOLVED, None)], [task(UNRESOLVED, OTHER)]])
def test_no_tasks_of_mine_is_never_rereview(tasks):
    # Review Focus 2: the operator created no tasks, so (b) is impossible whatever else is on the PR.
    for reviewer in (True, False):
        assert classify(pr(reviewer=reviewer), tasks, ME) != REREVIEW


async def test_fetch_lists_fixture():
    src, fake = make()
    view = await src.fetch()
    assert isinstance(view, ReviewsView)
    assert view.repo_errors == {}
    assert loud(view) == [
        (REREVIEW, "repo-a", 1),
        (REVIEW, "repo-a", 2),
        (REVIEW, "repo-b", 9),
    ]
    # Every PR the operator reviews is listed: 8 waits on its author (my task is open), I approved 7.
    assert quiet(view) == [(ON_AUTHOR, "repo-b", 8), (YOU_APPROVED, "repo-b", 7)]
    first = view.items[0]
    assert first == ReviewItem(
        kind=REREVIEW,
        repo="repo-a",
        pr_id=1,
        title="Fix the login redirect",
        url="https://bitbucket.org/example-workspace/repo-a/pull-requests/1",
        updated=datetime(2026, 12, 2, 9, 0, tzinfo=timezone.utc),
    )
    assert all(i.updated.tzinfo is not None for i in view.items)
    # Read-only: every request is a GET.
    assert {m for m, _ in fake.requests} == {"GET"}
    # Every listed PR not authored by the operator gets one tasks call, whatever its task_count (an approved one's
    # tasks colour its other reviewers).
    assert sorted(fake.task_calls()) == [
        "/2.0/repositories/example-workspace/repo-a/pullrequests/1/tasks",
        "/2.0/repositories/example-workspace/repo-a/pullrequests/2/tasks",
        "/2.0/repositories/example-workspace/repo-b/pullrequests/7/tasks",
        "/2.0/repositories/example-workspace/repo-b/pullrequests/8/tasks",
        "/2.0/repositories/example-workspace/repo-b/pullrequests/9/tasks",
    ]


async def test_fetch_caches_tasks_by_updated_on():
    src, fake = make()
    await src.fetch()
    await src.fetch()
    calls = fake.task_calls()
    assert len(calls) == 5
    assert len(set(calls)) == 5

    # The author resolves the last task, which bumps updated_on: only that PR's tasks are fetched again.
    fake.data["prs"]["repo-b"][1]["updated_on"] = "2026-12-03T09:00:00.000000+00:00"
    fake.data["tasks"]["repo-b/8"] = [task(RESOLVED), task(RESOLVED)]
    view = await src.fetch()
    calls = fake.task_calls()
    assert len(calls) == 6
    assert calls[-1] == "/2.0/repositories/example-workspace/repo-b/pullrequests/8/tasks"
    assert (REREVIEW, "repo-b", 8) in [(i.kind, i.repo, i.pr_id) for i in view.items]


async def test_cache_dropped_for_closed_prs():
    src, fake = make()
    await src.fetch()
    pr1 = fake.data["prs"]["repo-a"].pop(0)
    await src.fetch()
    assert len(fake.task_calls()) == 5
    # It reopens with the same updated_on: the dropped entry means its tasks are fetched afresh.
    fake.data["prs"]["repo-a"].insert(0, pr1)
    await src.fetch()
    calls = fake.task_calls()
    assert len(calls) == 6
    assert calls[-1] == "/2.0/repositories/example-workspace/repo-a/pullrequests/1/tasks"


async def test_fetch_repo_error_isolated():
    fake = FakeBitbucket()
    fake.status["/2.0/repositories/example-workspace/repo-a/"] = 404
    src, _ = make(fake)
    view = await src.fetch()
    assert set(view.repo_errors) == {"repo-a"}
    assert view.repo_errors["repo-a"].startswith("404")
    assert [(r, n) for _, r, n in loud(view)] == [("repo-b", 9)]


async def test_repo_error_keeps_that_repos_cache():
    fake = FakeBitbucket()
    src, _ = make(fake)
    await src.fetch()
    fake.status["/2.0/repositories/example-workspace/repo-a/"] = 500
    await src.fetch()
    del fake.status["/2.0/repositories/example-workspace/repo-a/"]
    await src.fetch()
    # repo-a's unchanged PRs are not refetched after their repo had a transient error.
    assert len(fake.task_calls()) == 5


async def test_task_count_zero_still_fetched_once():
    # task_count may count only open tasks, so an all-resolved PR can report 0 and must still be fetched.
    fake = FakeBitbucket()
    fake.data["prs"]["repo-a"][0]["task_count"] = 0
    src, _ = make(fake)
    view = await src.fetch()
    assert view.items[0] == ReviewItem(
        kind=REREVIEW,
        repo="repo-a",
        pr_id=1,
        title="Fix the login redirect",
        url="https://bitbucket.org/example-workspace/repo-a/pull-requests/1",
        updated=datetime(2026, 12, 2, 9, 0, tzinfo=timezone.utc),
    )
    await src.fetch()
    pr1 = "/2.0/repositories/example-workspace/repo-a/pullrequests/1/tasks"
    assert fake.task_calls().count(pr1) == 1


@pytest.mark.parametrize("code", [401, 403])
async def test_fetch_auth_pause_propagates(code):
    fake = FakeBitbucket()
    fake.status["/2.0/repositories/example-workspace/repo-b/"] = code
    src, _ = make(fake)
    with pytest.raises(BitbucketError) as ei:
        await src.fetch()
    assert ei.value.pause is True


async def test_tasks_auth_pause_propagates():
    fake = FakeBitbucket()
    fake.status["/2.0/repositories/example-workspace/repo-a/pullrequests/1/tasks"] = 401
    src, _ = make(fake)
    with pytest.raises(BitbucketError) as ei:
        await src.fetch()
    assert ei.value.pause is True


async def test_tasks_error_gives_unknown_and_retries():
    fake = FakeBitbucket()
    fake.status["/2.0/repositories/example-workspace/repo-a/pullrequests/1/tasks"] = 500
    src, _ = make(fake)
    view = await src.fetch()
    assert view.repo_errors == {}
    assert loud(view) == [
        (REVIEW, "repo-a", 2),
        (REVIEW, "repo-b", 9),
        ("unknown", "repo-a", 1),
    ]
    del fake.status["/2.0/repositories/example-workspace/repo-a/pullrequests/1/tasks"]
    view = await src.fetch()
    # A failed tasks call is not cached, so the next fetch tries again.
    assert view.items[0].kind == REREVIEW


async def test_me_discovered_once():
    cfg = ReviewsConfig(workspace="example-workspace", repos=("repo-a", "repo-b"), email="you@example.com")
    src, fake = make(cfg=cfg)
    await src.fetch()
    view = await src.fetch()
    assert [p for _, p in fake.requests].count("/2.0/user") == 1
    assert [(k, n) for k, _, n in loud(view)] == [(REREVIEW, 1), (REVIEW, 2), (REVIEW, 9)]


async def test_me_from_config_skips_discovery():
    src, fake = make()
    await src.fetch()
    assert "/2.0/user" not in [p for _, p in fake.requests]


async def test_sort_order():
    data = {
        "prs": {
            "repo-a": [
                {**pr(), "id": 10, "updated_on": "2026-11-30T00:00:00+00:00", "task_count": 0},
                {**pr(), "id": 11, "updated_on": "2026-11-29T00:00:00+00:00", "task_count": 1},
                {**pr(), "id": 12, "updated_on": "2026-11-25T00:00:00+00:00", "task_count": 1},
            ],
            "repo-b": [
                {**pr(), "id": 20, "updated_on": "2026-11-20T00:00:00+00:00", "task_count": 0},
                {**pr(), "id": 21, "updated_on": "2026-12-01T00:00:00+00:00", "task_count": 1},
                {**pr(), "id": 22, "updated_on": "2026-11-01T00:00:00+00:00", "task_count": 1},
            ],
        },
        "tasks": {
            "repo-a/11": [task(RESOLVED)],
            "repo-a/12": [task(RESOLVED)],
            "repo-b/21": [task(RESOLVED)],
        },
    }
    fake = FakeBitbucket(data)
    fake.status["/2.0/repositories/example-workspace/repo-b/pullrequests/22/tasks"] = 500
    src, _ = make(fake)
    view = await src.fetch()
    assert [(i.kind, i.repo, i.pr_id) for i in view.items] == [
        (REREVIEW, "repo-a", 12),
        (REREVIEW, "repo-a", 11),
        (REREVIEW, "repo-b", 21),
        (REVIEW, "repo-b", 20),
        (REVIEW, "repo-a", 10),
        ("unknown", "repo-b", 22),
    ]


class PagedTasks(FakeBitbucket):
    """Serves repo-a #1's tasks as `pages` pages: all resolved, except an unresolved one of mine on the last."""

    def __init__(self, pages: int):
        super().__init__()
        self.pages = pages

    def __call__(self, req: httpx.Request) -> httpx.Response:
        path = req.url.path
        if path != "/2.0/repositories/example-workspace/repo-a/pullrequests/1/tasks":
            return super().__call__(req)
        self.requests.append((req.method, path))
        n = int(req.url.params.get("page", "1"))
        values = [task(UNRESOLVED)] if n == self.pages else [task(RESOLVED)]
        body = {"values": values}
        if n < self.pages:
            body["next"] = "https://api.bitbucket.org" + path + f"?page={n + 1}"
        return httpx.Response(200, json=body)


async def test_truncated_tasks_list_is_unknown_never_rereview():
    src, fake = make(PagedTasks(5))
    view = await src.fetch()
    kinds = {(i.repo, i.pr_id): i.kind for i in view.items}
    assert kinds[("repo-a", 1)] == "unknown"
    assert view.repo_errors == {}
    await src.fetch()
    # Never cached: the next fetch tries again.
    pr1 = "/2.0/repositories/example-workspace/repo-a/pullrequests/1/tasks"
    assert fake.task_calls().count(pr1) == 8


async def test_four_full_pages_of_tasks_are_classified():
    src, _ = make(PagedTasks(4))
    view = await src.fetch()
    # The unresolved task on page 4 is seen, so the PR waits on its author (dim, not a review).
    assert (ON_AUTHOR, "repo-a", 1) in quiet(view)


@pytest.mark.parametrize("updated", [None, "", 0])
async def test_missing_updated_on_is_never_cached(updated):
    fake = FakeBitbucket()
    fake.data["prs"]["repo-a"][0]["updated_on"] = updated
    if updated is None:
        del fake.data["prs"]["repo-a"][0]["updated_on"]
    src, _ = make(fake)
    await src.fetch()
    await src.fetch()
    pr1 = "/2.0/repositories/example-workspace/repo-a/pullrequests/1/tasks"
    assert fake.task_calls().count(pr1) == 2


async def test_same_pr_twice_in_one_listing_gives_one_row():
    """The list can shift while it is paged, so the same PR can come back on two pages."""
    fake = FakeBitbucket()
    fake.data["prs"]["repo-a"].append(copy.deepcopy(fake.data["prs"]["repo-a"][0]))
    src, _ = make(fake)
    view = await src.fetch()
    keys = [(i.repo, i.pr_id) for i in view.items]
    assert len(keys) == len(set(keys))
    assert ("repo-a", 1) in keys
    pr1 = "/2.0/repositories/example-workspace/repo-a/pullrequests/1/tasks"
    assert fake.task_calls().count(pr1) == 1


# ---- rate limits and outages back off (archritect A1)

REPO_A = "/2.0/repositories/example-workspace/repo-a/"
REPO_B = "/2.0/repositories/example-workspace/repo-b/"


async def test_429_on_a_repo_stops_the_fetch_and_carries_retry_after():
    from glance.poller import Poller

    fake = FakeBitbucket()
    fake.status[REPO_A] = 429
    fake.headers["Retry-After"] = "900"
    src, _ = make(fake)
    with pytest.raises(BitbucketError) as ei:
        await src.fetch()
    assert ei.value.retry_after == 900 and ei.value.pause is False
    assert not any(p.startswith(REPO_B) for _, p in fake.requests)  # repo-b is never called

    snaps = []
    poller = Poller("reviews", src.fetch, 180, snaps.append, backoff=True)
    await poller._poll_once()
    assert snaps[-1].error is not None
    assert poller.interval_for_next() >= 900


async def test_5xx_with_retry_after_also_stops_the_fetch():
    fake = FakeBitbucket()
    fake.status[REPO_A] = 503
    fake.headers["Retry-After"] = "120"
    src, _ = make(fake)
    with pytest.raises(BitbucketError) as ei:
        await src.fetch()
    assert ei.value.retry_after == 120
    assert not any(p.startswith(REPO_B) for _, p in fake.requests)


async def test_429_on_a_tasks_call_propagates():
    fake = FakeBitbucket()
    fake.status[REPO_A + "pullrequests/1/tasks"] = 429
    fake.headers["Retry-After"] = "60"
    src, _ = make(fake)
    with pytest.raises(BitbucketError) as ei:
        await src.fetch()
    assert ei.value.retry_after == 60
    assert not any(p.startswith(REPO_B) for _, p in fake.requests)


async def test_429_without_retry_after_still_propagates():
    fake = FakeBitbucket()
    fake.status[REPO_A] = 429
    src, _ = make(fake)
    with pytest.raises(BitbucketError) as ei:
        await src.fetch()
    assert ei.value.status == 429


@pytest.mark.parametrize("code", [500, 502])
async def test_every_repo_5xx_raises_one_error(code):
    from glance.poller import Poller

    fake = FakeBitbucket()
    fake.status[REPO_A] = code
    fake.status[REPO_B] = code
    src, _ = make(fake)
    with pytest.raises(BitbucketError) as ei:
        await src.fetch()
    assert str(ei.value).startswith(str(code))
    poller = Poller("reviews", src.fetch, 180, lambda snap: None, backoff=True)
    await poller._poll_once()
    await poller._poll_once()
    assert poller.interval_for_next() > 180  # backoff applies


async def test_every_repo_network_error_raises_one_error():
    def handler(req):
        if req.url.path == "/2.0/user":
            return httpx.Response(200, json={"uuid": ME})
        raise httpx.ConnectError("down")

    client = BitbucketClient(CFG, token=lambda: "tok", transport=httpx.MockTransport(handler))
    src = ReviewsSource(client, CFG)
    with pytest.raises(BitbucketError) as ei:
        await src.fetch()
    assert "ConnectError" in str(ei.value)


async def test_one_repo_5xx_and_one_404_stay_per_repo():
    fake = FakeBitbucket()
    fake.status[REPO_A] = 500
    fake.status[REPO_B] = 404
    src, _ = make(fake)
    view = await src.fetch()  # a 404 is not an outage: per-repo lines, no raise
    assert set(view.repo_errors) == {"repo-a", "repo-b"}


async def test_discovered_uuid_is_added_to_debuglog_redaction(monkeypatch):
    from glance import debuglog

    added: list[str] = []
    monkeypatch.setattr(debuglog, "add_literal", added.append)
    cfg = ReviewsConfig(workspace="example-workspace", repos=("repo-a",), email="you@example.com")
    src, _ = make(cfg=cfg)
    await src.fetch()
    await src.fetch()
    assert added == [ME]


# ---- task_ttl: targeted refetch of PRs hidden by the operator's own unresolved tasks (operator decision #650)

PR8 = "/2.0/repositories/example-workspace/repo-b/pullrequests/8/tasks"
PR2 = "/2.0/repositories/example-workspace/repo-a/pullrequests/2/tasks"


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def make_clocked(fake=None, cfg=CFG):
    fake = fake or FakeBitbucket()
    clock = Clock()
    client = BitbucketClient(cfg, token=lambda: "tok", transport=httpx.MockTransport(fake))
    return ReviewsSource(client, cfg, clock=clock), fake, clock


async def test_ttl_refetches_hidden_by_my_tasks():
    src, fake, clock = make_clocked()
    view = await src.fetch()
    assert (ON_AUTHOR, "repo-b", 8) in quiet(view)  # on the author: my task is unresolved
    assert fake.task_calls().count(PR8) == 1

    clock.now += 899  # before the interval: updated_on unchanged, so the cache holds
    await src.fetch()
    assert fake.task_calls().count(PR8) == 1

    # The author resolves my task without touching the PR (updated_on unchanged).
    fake.data["tasks"]["repo-b/8"] = [task(RESOLVED), task(RESOLVED)]
    clock.now += 1  # 900 s since the fetch
    view = await src.fetch()
    assert fake.task_calls().count(PR8) == 2
    assert (REREVIEW, "repo-b", 8) in [(i.kind, i.repo, i.pr_id) for i in view.items]


async def test_ttl_not_before_expiry():
    src, fake, clock = make_clocked()
    await src.fetch()
    clock.now += 900
    await src.fetch()
    assert fake.task_calls().count(PR8) == 2  # still hidden (tasks unchanged)
    clock.now += 600
    await src.fetch()
    assert fake.task_calls().count(PR8) == 2
    clock.now += 300
    await src.fetch()
    assert fake.task_calls().count(PR8) == 3


async def test_ttl_ignores_other_prs():
    src, fake, clock = make_clocked()
    await src.fetch()
    for _ in range(3):
        clock.now += 5000
        await src.fetch()
    assert fake.task_calls().count(PR2) == 1  # a visible (a) PR keeps the updated_on-only rule


async def test_ttl_entry_dropped_when_the_pr_leaves_the_list():
    src, fake, clock = make_clocked()
    await src.fetch()
    pr8 = fake.data["prs"]["repo-b"].pop(1)
    await src.fetch()
    assert ("repo-b", 8) not in src._tasks
    fake.data["prs"]["repo-b"].insert(1, pr8)
    await src.fetch()  # back, fetched afresh (cache was dropped)
    assert fake.task_calls().count(PR8) == 2


async def test_ttl_respects_the_configured_value():
    from dataclasses import replace

    cfg = replace(CFG, task_ttl=300.0)
    src, fake, clock = make_clocked(cfg=cfg)
    await src.fetch()
    clock.now += 300
    await src.fetch()
    assert fake.task_calls().count(PR8) == 2


async def test_429_on_a_ttl_refetch_propagates():
    src, fake, clock = make_clocked()
    await src.fetch()
    fake.status[PR8] = 429
    fake.headers["Retry-After"] = "600"
    clock.now += 900
    with pytest.raises(BitbucketError) as ei:
        await src.fetch()
    assert ei.value.retry_after == 600


# ---- MINE: the operator's own open PRs that need a response (addendum 3, Task 6)


REVIEWER = "{reviewer-one}"
MINE_PATH = "/2.0/workspaces/example-workspace/pullrequests/" + ME
MY_ERRORS = "my PRs"


def part(uuid, state=None, approved=False):
    return {"user": {"uuid": uuid}, "approved": approved, "role": "REVIEWER", "state": state}


def mpr(pr_id=40, *, repo="repo-a", updated="2026-11-26T09:00:00+00:00", participants=(), dest=True,
        full_name=None):
    out = {
        "id": pr_id,
        "title": f"My change {pr_id}",
        "updated_on": updated,
        "task_count": 0,
        "links": {"html": {"href": f"https://bitbucket.org/example-workspace/{repo}/pull-requests/{pr_id}"}},
        "author": {"uuid": ME},
        "reviewers": [{"uuid": REVIEWER, "display_name": "Riley Reviewer"}],
        "participants": list(participants),
        "source": {"branch": {"name": f"DEMO-{pr_id}-my-change"}},
    }
    if dest:
        out["destination"] = {"repository": {"full_name": full_name or f"example-workspace/{repo}",
                                             "name": f"Display {repo}"}}
    return out


CR_THEM = [part(REVIEWER, "changes_requested")]
CR_ME = [part(ME, "changes_requested")]


@pytest.mark.parametrize(("case", "participants", "tasks", "truncated", "expected"), [
    # Review Focus 4.
    ("no tasks, nothing requested", [], [], False, None),
    ("only my own unresolved tasks", [], [task(UNRESOLVED), task(UNRESOLVED)], False, None),
    ("my own task resolved", [], [task(RESOLVED)], False, None),
    ("reviewer task unresolved", [], [task(UNRESOLVED, REVIEWER)], False, MINE),
    ("reviewer task unresolved among mine", [], [task(UNRESOLVED), task(UNRESOLVED, REVIEWER)], False, MINE),
    ("reviewer tasks all resolved", [], [task(RESOLVED, REVIEWER)], False, None),
    ("creator uuid missing is nobody's", [], [task(UNRESOLVED, None)], False, None),
    ("changes requested by a reviewer", CR_THEM, [], False, MINE),
    ("changes requested by me", CR_ME, [], False, None),
    ("changes requested, participant without uuid", [part(None, "changes_requested")], [], False, None),
    ("reviewer approved only", [part(REVIEWER, "approved", approved=True)], [], False, None),
    ("changes requested by a reviewer, tasks failed", CR_THEM, None, False, MINE),
    ("tasks failed, nothing requested", [], None, False, UNKNOWN),
    ("tasks failed, changes requested by me", CR_ME, None, False, UNKNOWN),
    # Amendment M2: a cut-short list that already shows a reviewer task is MINE; otherwise unknown, never cleared.
    ("truncated, reviewer task unresolved seen", [], [task(RESOLVED), task(UNRESOLVED, REVIEWER)], True, MINE),
    ("truncated, only my own tasks seen", [], [task(UNRESOLVED), task(RESOLVED)], True, UNKNOWN),
    ("truncated, reviewer tasks resolved", [], [task(RESOLVED, REVIEWER)], True, UNKNOWN),
    ("truncated, nothing seen", [], [], True, UNKNOWN),
    ("truncated, changes requested by a reviewer", CR_THEM, [task(RESOLVED)], True, MINE),
])
def test_classify_mine_table(case, participants, tasks, truncated, expected):
    assert classify_mine(mpr(participants=participants), tasks, ME, truncated=truncated) == expected, case


def test_classify_mine_tolerates_garbage_participants():
    for bad in ("changes_requested", [None, 1, "x", {"user": "x", "state": "changes_requested"}], None):
        p = mpr()
        p["participants"] = bad
        assert classify_mine(p, [], ME) is None


async def test_mine_branch_is_empty_when_missing_or_garbage():
    prs = []
    for pr_id, source in ((60, None), (61, "x"), (62, {"branch": None}), (63, {"branch": {"name": 7}})):
        p = mpr(pr_id, participants=CR_THEM)
        if source is None:
            del p["source"]
        else:
            p["source"] = source
        prs.append(p)
    src, _ = make(FakeBitbucket(mine_data(*prs)))
    view = await src.fetch()
    assert {i.pr_id: i.branch for i in view.items if i.authored} == {60: "", 61: "", 62: "", 63: ""}


def mine_data(*prs, tasks=None):
    data = copy.deepcopy(FIXTURE)
    data["mine"] = list(prs)
    data["tasks"].update(tasks or {})
    return data


def mine_keys(view):
    """The operator's own PRs that need a response; every other one of theirs is listed quiet (WAITING)."""
    return [(i.kind, i.repo, i.pr_id) for i in view.items if i.title.startswith("My change") and i.kind not in QUIET]


async def test_fixture_fetch_calls_my_prs_once_get_only():
    src, fake = make()
    view = await src.fetch()
    assert view.repo_errors == {}
    assert [p for _, p in fake.requests].count(MINE_PATH) == 1
    assert {m for m, _ in fake.requests} == {"GET"}
    assert all(i.others_open == 0 and i.changes_requested is False and i.authored is False for i in view.items)


async def test_mine_listed_with_counts_and_order():
    data = mine_data(
        mpr(40, updated="2026-11-26T09:00:00+00:00"),
        mpr(41, repo="repo-b", updated="2026-11-25T09:00:00+00:00", participants=CR_THEM),
        mpr(42),  # nothing to respond to
        mpr(43, participants=CR_ME),  # my own "changes requested" never lists it
        tasks={
            "repo-a/40": [task(UNRESOLVED, REVIEWER), task(UNRESOLVED, REVIEWER), task(RESOLVED, REVIEWER),
                          task(UNRESOLVED), task(UNRESOLVED, None)],
            "repo-a/42": [task(UNRESOLVED)],
        },
    )
    fake = FakeBitbucket(data)
    fake.status["/2.0/repositories/example-workspace/repo-b/pullrequests/9/tasks"] = 500  # one reviewer unknown
    src, _ = make(fake)
    view = await src.fetch()
    assert quiet(view) == [(WAITING, "repo-a", 42), (WAITING, "repo-a", 43), (ON_AUTHOR, "repo-b", 8),
                           (YOU_APPROVED, "repo-b", 7)]
    assert loud(view) == [
        (REREVIEW, "repo-a", 1),
        (REVIEW, "repo-a", 2),
        (MINE, "repo-b", 41),  # oldest first within a kind
        (MINE, "repo-a", 40),
        (UNKNOWN, "repo-b", 9),
    ]
    by_id = {i.pr_id: i for i in view.items}
    assert by_id[40] == ReviewItem(
        kind=MINE,
        repo="repo-a",
        pr_id=40,
        title="My change 40",
        url="https://bitbucket.org/example-workspace/repo-a/pull-requests/40",
        updated=datetime(2026, 11, 26, 9, 0, tzinfo=timezone.utc),
        others_open=2,
        changes_requested=False,
        authored=True,
        branch="DEMO-40-my-change",
        reviewers=(Reviewer("Riley Reviewer", ACTIVE),),  # the reviewer has open tasks on it
        open_tasks=4,  # every author's unresolved tasks, the operator's and a creatorless one included
    )
    assert by_id[41].others_open == 0 and by_id[41].changes_requested is True
    assert {m for m, _ in fake.requests} == {"GET"}


async def test_mine_filtered_to_configured_repos_by_destination():
    data = mine_data(
        mpr(50, repo="repo-c"),  # not configured
        mpr(51, dest=False),  # no destination: dropped, never guessed from links.html.href
        mpr(52, repo="repo-b"),  # display name "Display repo-b" differs from the slug: kept via full_name
        mpr(54, full_name="EXAMPLE-Workspace/repo-a"),  # the workspace part compares case-insensitively
        tasks={"repo-c/50": [task(UNRESOLVED, REVIEWER)], "repo-a/51": [task(UNRESOLVED, REVIEWER)],
               "repo-b/52": [task(UNRESOLVED, REVIEWER)], "repo-a/54": [task(UNRESOLVED, REVIEWER)]},
    )
    bads = [
        {"repository": {}},
        {"repository": {"name": "repo-a"}},  # a name alone is never used
        {"repository": {"full_name": None}},
        {"repository": {"full_name": ""}},
        {"repository": {"full_name": "repo-a"}},
        {"repository": {"full_name": "/repo-a"}},
        {"repository": {"full_name": "example-workspace/"}},
        {"repository": {"full_name": "example-workspace/repo-a/x"}},
        {"repository": {"full_name": "other-workspace/repo-a"}},  # another workspace
        {"repository": {"full_name": "example-workspace/REPO-A"}},  # slugs match exactly
        {"repository": "example-workspace/repo-a"},
        "example-workspace/repo-a",
    ]
    for n, bad in enumerate(bads):
        p = mpr(100 + n)
        p["destination"] = bad
        data["mine"].append(p)
        data["tasks"][f"repo-a/{100 + n}"] = [task(UNRESOLVED, REVIEWER)]
    fake = FakeBitbucket(data)
    src, _ = make(fake)
    view = await src.fetch()
    assert sorted(mine_keys(view)) == [(MINE, "repo-a", 54), (MINE, "repo-b", 52)]
    assert all(i.authored for i in view.items if i.title.startswith("My change"))
    assert view.repo_errors == {}
    calls = fake.task_calls()
    assert not any("/repo-c/" in c for c in calls)
    assert not any(c.endswith("/51/tasks") or re.search(r"/1\d\d/tasks$", c) for c in calls)


async def test_mine_bad_ids_and_duplicates():
    dup = mpr(60, participants=CR_THEM)
    bad_id = mpr(61)
    bad_id["id"] = "61"
    flag = mpr(62)
    flag["id"] = True
    fake = FakeBitbucket(mine_data(dup, copy.deepcopy(dup), bad_id, flag))
    src, _ = make(fake)
    view = await src.fetch()
    assert mine_keys(view) == [(MINE, "repo-a", 60)]
    assert fake.task_calls().count("/2.0/repositories/example-workspace/repo-a/pullrequests/60/tasks") == 1


async def test_mine_tasks_cached_by_updated_on():
    fake = FakeBitbucket(mine_data(mpr(40), tasks={"repo-a/40": [task(UNRESOLVED, REVIEWER)]}))
    src, _ = make(fake)
    await src.fetch()
    await src.fetch()
    pr40 = "/2.0/repositories/example-workspace/repo-a/pullrequests/40/tasks"
    assert fake.task_calls().count(pr40) == 1
    # I resolve the reviewer's task and push: updated_on moves, so the tasks are fetched again and the row goes.
    fake.data["mine"][0]["updated_on"] = "2026-11-27T09:00:00+00:00"
    fake.data["tasks"]["repo-a/40"] = [task(RESOLVED, REVIEWER)]
    view = await src.fetch()
    assert fake.task_calls().count(pr40) == 2
    assert mine_keys(view) == []


async def test_mine_tasks_failed_is_unknown_unless_changes_requested():
    fake = FakeBitbucket(mine_data(mpr(40), mpr(41, participants=CR_THEM)))
    fake.status["/2.0/repositories/example-workspace/repo-a/pullrequests/40/tasks"] = 500
    fake.status["/2.0/repositories/example-workspace/repo-a/pullrequests/41/tasks"] = 404
    src, _ = make(fake)
    view = await src.fetch()
    assert sorted(mine_keys(view)) == [(MINE, "repo-a", 41), (UNKNOWN, "repo-a", 40)]
    assert view.repo_errors == {}
    assert all(i.authored for i in view.items if i.title.startswith("My change"))
    del fake.status["/2.0/repositories/example-workspace/repo-a/pullrequests/40/tasks"]
    await src.fetch()  # not cached: tried again
    assert fake.task_calls().count("/2.0/repositories/example-workspace/repo-a/pullrequests/40/tasks") == 2


class PagedMineTasks(FakeBitbucket):
    """Serves repo-a #40's tasks as 5 pages (past the cap); `last` is the task on every page."""

    def __init__(self, data, last):
        super().__init__(data)
        self.last = last

    def __call__(self, req: httpx.Request) -> httpx.Response:
        path = req.url.path
        if path != "/2.0/repositories/example-workspace/repo-a/pullrequests/40/tasks":
            return super().__call__(req)
        self.requests.append((req.method, path))
        n = int(req.url.params.get("page", "1"))
        body = {"values": [self.last if n == 2 else task(RESOLVED)]}
        if n < 5:
            body["next"] = "https://api.bitbucket.org" + path + f"?page={n + 1}"
        return httpx.Response(200, json=body)


@pytest.mark.parametrize(("last", "expected"), [
    (task(UNRESOLVED, REVIEWER), MINE),  # amendment M2
    (task(UNRESOLVED), UNKNOWN),
    (task(UNRESOLVED, None), UNKNOWN),
])
async def test_mine_truncated_tasks(last, expected):
    fake = PagedMineTasks(mine_data(mpr(40)), last)
    src, _ = make(fake)
    view = await src.fetch()
    assert mine_keys(view) == [(expected, "repo-a", 40)]
    item = [i for i in view.items if i.pr_id == 40][0]
    assert item.others_open == (1 if expected == MINE else 0)
    assert view.repo_errors == {}
    await src.fetch()  # a truncated list is never cached
    assert fake.task_calls().count("/2.0/repositories/example-workspace/repo-a/pullrequests/40/tasks") == 8


async def test_429_on_my_prs_backs_off():
    from glance.poller import Poller

    fake = FakeBitbucket(mine_data(mpr(40, participants=CR_THEM)))
    fake.status[MINE_PATH] = 429
    fake.headers["Retry-After"] = "900"
    src, _ = make(fake)
    with pytest.raises(BitbucketError) as ei:
        await src.fetch()
    assert ei.value.retry_after == 900 and ei.value.pause is False
    snaps = []
    poller = Poller("reviews", src.fetch, 180, snaps.append, backoff=True)
    await poller._poll_once()
    assert snaps[-1].error is not None
    assert poller.interval_for_next() >= 900


@pytest.mark.parametrize("code", [401, 403])
async def test_auth_on_my_prs_pauses(code):
    fake = FakeBitbucket()
    fake.status[MINE_PATH] = code
    src, _ = make(fake)
    with pytest.raises(BitbucketError) as ei:
        await src.fetch()
    assert ei.value.pause is True


async def test_429_on_a_mine_tasks_call_propagates():
    fake = FakeBitbucket(mine_data(mpr(40)))
    fake.status["/2.0/repositories/example-workspace/repo-a/pullrequests/40/tasks"] = 429
    fake.headers["Retry-After"] = "60"
    src, _ = make(fake)
    with pytest.raises(BitbucketError) as ei:
        await src.fetch()
    assert ei.value.retry_after == 60


@pytest.mark.parametrize("code", [500, 404])
async def test_my_prs_error_is_one_line_and_keeps_the_rest(code):
    fake = FakeBitbucket(mine_data(mpr(40, participants=CR_THEM)))
    src, _ = make(fake)
    await src.fetch()
    fake.status[MINE_PATH] = code
    view = await src.fetch()
    assert view.repo_errors == {MY_ERRORS: f"{code}: nope"}
    assert [(k, n) for k, _, n in loud(view)] == [(REREVIEW, 1), (REVIEW, 2), (REVIEW, 9)]
    # The authored PR's cached tasks survive the failed listing.
    assert ("repo-a", 40) in src._tasks
    del fake.status[MINE_PATH]
    await src.fetch()
    assert fake.task_calls().count("/2.0/repositories/example-workspace/repo-a/pullrequests/40/tasks") == 1


async def test_every_repo_5xx_still_raises_before_my_prs():
    fake = FakeBitbucket()
    fake.status[REPO_A] = 500
    fake.status[REPO_B] = 500
    src, _ = make(fake)
    with pytest.raises(BitbucketError):
        await src.fetch()
    assert MINE_PATH not in [p for _, p in fake.requests]


async def test_mine_cache_dropped_when_the_pr_closes():
    fake = FakeBitbucket(mine_data(mpr(40, participants=CR_THEM)))
    src, _ = make(fake)
    await src.fetch()
    assert ("repo-a", 40) in src._tasks
    fake.data["mine"] = []
    await src.fetch()
    assert ("repo-a", 40) not in src._tasks


# ---- amendment I3: task_ttl also rechecks authored PRs that are not listed

PR40 = "/2.0/repositories/example-workspace/repo-a/pullrequests/40/tasks"


async def test_ttl_refetches_an_unlisted_authored_pr():
    src, fake, clock = make_clocked(FakeBitbucket(mine_data(mpr(40))))
    view = await src.fetch()
    assert mine_keys(view) == []
    # A reviewer adds a task without bumping updated_on.
    fake.data["tasks"]["repo-a/40"] = [task(UNRESOLVED, REVIEWER)]
    clock.now += 899
    view = await src.fetch()
    assert fake.task_calls().count(PR40) == 1
    assert mine_keys(view) == []
    clock.now += 1
    view = await src.fetch()
    assert fake.task_calls().count(PR40) == 2
    assert mine_keys(view) == [(MINE, "repo-a", 40)]


async def test_ttl_not_before_expiry_for_unlisted_authored():
    src, fake, clock = make_clocked(FakeBitbucket(mine_data(mpr(40))))
    await src.fetch()
    clock.now += 900
    await src.fetch()
    assert fake.task_calls().count(PR40) == 2
    clock.now += 899
    await src.fetch()
    assert fake.task_calls().count(PR40) == 2
    clock.now += 1
    await src.fetch()
    assert fake.task_calls().count(PR40) == 3


@pytest.mark.parametrize("tasks", [[], [task(RESOLVED, REVIEWER)]])
async def test_ttl_does_not_recheck_a_row_held_by_changes_requested(tasks):
    """A row held only by changes_requested comes from the PR listing itself; its cached tasks are not rechecked."""
    src, fake, clock = make_clocked(FakeBitbucket(mine_data(mpr(40, participants=CR_THEM),
                                                            tasks={"repo-a/40": tasks})))
    view = await src.fetch()
    assert mine_keys(view) == [(MINE, "repo-a", 40)]
    fake.data["tasks"]["repo-a/40"] = []
    for _ in range(3):
        clock.now += 5000
        view = await src.fetch()
        assert mine_keys(view) == [(MINE, "repo-a", 40)]
    assert fake.task_calls().count(PR40) == 1


async def test_ttl_rechecks_a_changes_requested_row_that_also_counts_reviewer_tasks():
    """Final review, finding 7: the "N tasks" count on a changes_requested row must not go stale."""
    src, fake, clock = make_clocked(FakeBitbucket(mine_data(mpr(40, participants=CR_THEM),
                                                            tasks={"repo-a/40": [task(UNRESOLVED, REVIEWER)]})))
    view = await src.fetch()
    row = next(i for i in view.items if i.pr_id == 40)
    assert (row.kind, row.others_open, row.changes_requested) == (MINE, 1, True)
    fake.data["tasks"]["repo-a/40"] = [task(RESOLVED, REVIEWER)]
    clock.now += 899
    view = await src.fetch()
    assert fake.task_calls().count(PR40) == 1
    clock.now += 1
    view = await src.fetch()
    assert fake.task_calls().count(PR40) == 2
    row = next(i for i in view.items if i.pr_id == 40)
    assert (row.kind, row.others_open, row.changes_requested) == (MINE, 0, True)
    # Now held only by changes_requested: no further rechecks.
    for _ in range(3):
        clock.now += 5000
        view = await src.fetch()
        assert mine_keys(view) == [(MINE, "repo-a", 40)]
    assert fake.task_calls().count(PR40) == 2


async def test_pr_authored_and_with_a_reviewer_task_is_listed_once():
    """Final review, finding 13(a): open_prs and my_prs both return it; it is one MINE row and one tasks call."""
    shared = mpr(40)
    data = mine_data(shared, tasks={"repo-a/40": [task(UNRESOLVED, REVIEWER)]})
    assert not any(p.get("id") == 40 for p in data["prs"].get("repo-a", []))
    data["prs"]["repo-a"] = [*data["prs"].get("repo-a", []), copy.deepcopy(shared)]
    src, fake = make(FakeBitbucket(data))
    view = await src.fetch()
    assert [(i.kind, i.repo, i.pr_id) for i in view.items if (i.repo, i.pr_id) == ("repo-a", 40)] == [
        (MINE, "repo-a", 40),
    ]
    assert fake.task_calls().count(PR40) == 1


async def test_ttl_drops_a_yours_row_whose_reviewer_task_was_resolved():
    """Fix round 1 (I1): I resolve the reviewer's task without an updated_on bump; the row goes after the TTL."""
    fake = FakeBitbucket(mine_data(mpr(40), tasks={"repo-a/40": [task(UNRESOLVED, REVIEWER)]}))
    src, fake, clock = make_clocked(fake)
    view = await src.fetch()
    assert mine_keys(view) == [(MINE, "repo-a", 40)]
    fake.data["tasks"]["repo-a/40"] = [task(RESOLVED, REVIEWER)]
    clock.now += 899
    view = await src.fetch()
    assert fake.task_calls().count(PR40) == 1  # no refetch before the TTL
    assert mine_keys(view) == [(MINE, "repo-a", 40)]
    clock.now += 1
    view = await src.fetch()
    assert fake.task_calls().count(PR40) == 2
    assert mine_keys(view) == []


async def test_ttl_listed_yours_row_rechecks_once_per_ttl():
    fake = FakeBitbucket(mine_data(mpr(40), tasks={"repo-a/40": [task(UNRESOLVED, REVIEWER)]}))
    src, fake, clock = make_clocked(fake)
    await src.fetch()
    clock.now += 900
    await src.fetch()
    assert fake.task_calls().count(PR40) == 2
    clock.now += 899
    await src.fetch()
    assert fake.task_calls().count(PR40) == 2
    clock.now += 1
    await src.fetch()
    assert fake.task_calls().count(PR40) == 3


async def test_ttl_follows_the_current_listing_state():
    """A reviewer clears "changes requested" without a new updated_on: the PR is now unlisted, so the TTL applies."""
    src, fake, clock = make_clocked(FakeBitbucket(mine_data(mpr(40, participants=CR_THEM))))
    await src.fetch()
    fake.data["mine"][0]["participants"] = []
    clock.now += 900
    await src.fetch()
    assert fake.task_calls().count(PR40) == 2


async def test_unknown_authored_vs_unknown_reviewer():
    """Ruling C3: an unreadable authored PR is UNKNOWN with authored=True; a reviewer unknown has authored=False."""
    fake = FakeBitbucket(mine_data(mpr(40)))
    fake.status[PR40] = 500
    fake.status["/2.0/repositories/example-workspace/repo-b/pullrequests/9/tasks"] = 500
    src, _ = make(fake)
    view = await src.fetch()
    unknown = {(i.repo, i.pr_id): i.authored for i in view.items if i.kind == UNKNOWN}
    assert unknown == {("repo-a", 40): True, ("repo-b", 9): False}


# ---- reviewers and their activity (all of the operator's open PRs, and every PR they review)

ALEX, SAM, KIM = "{alex}", "{sam}", "{kim}"


def rpr(*reviewers, participants=()):
    return {"reviewers": [{"uuid": u, "display_name": n} for u, n in reviewers], "participants": list(participants)}


def act(uuid, *, approved=False, state=None, participated_on=None):
    return {"user": {"uuid": uuid}, "approved": approved, "state": state, "participated_on": participated_on}


@pytest.mark.parametrize(("case", "participant", "tasks", "complete", "expected"), [
    ("approved", act(ALEX, approved=True), [], True, APPROVED),
    ("approved wins over changes", act(ALEX, approved=True, state="changes_requested"), [], True, APPROVED),
    ("changes requested", act(ALEX, state="changes_requested"), [], True, ACTIVE),
    ("commented", act(ALEX, participated_on="2026-12-01T10:00:00+00:00"), [], True, ACTIVE),
    ("created a task, resolved or not", None, [task(RESOLVED, ALEX)], True, ACTIVE),
    ("nothing, tasks complete", act(ALEX), [], True, IDLE),
    ("nothing, not a participant", None, [], True, IDLE),
    ("nothing, tasks unknown: never idle", act(ALEX), [], False, UNSURE),
    ("comment seen, tasks unknown", act(ALEX, participated_on="2026-12-01T10:00:00+00:00"), [], False, ACTIVE),
    ("someone else's task", None, [task(UNRESOLVED, SAM)], True, IDLE),
])
def test_reviewer_activity_table(case, participant, tasks, complete, expected):
    pr = rpr((ALEX, "Alex Example"), participants=[participant] if participant else [])
    assert reviewers_of(pr, tasks, complete, ME) == (Reviewer("Alex Example", expected),), case


def test_reviewers_keep_order_skip_me_and_duplicates_and_tolerate_garbage():
    pr = rpr((ALEX, "Alex Example"), (ME, "Me Myself"), (ALEX, "Alex Again"), (SAM, None),
             participants=[act(SAM, approved=True), "junk", {"user": None}])
    pr["reviewers"] += [None, {"display_name": "No Uuid"}]
    assert reviewers_of(pr, [None, {"creator": None}], True, ME) == (
        Reviewer("Alex Example", IDLE), Reviewer("?", APPROVED), Reviewer("No Uuid", UNSURE),
    )
    assert reviewers_of({"reviewers": "x", "participants": None}, [], True, ME) == ()


async def test_mine_all_open_prs_listed_quiet_with_drafts_and_reviewers():
    no_reviewers = mpr(70)
    no_reviewers["reviewers"] = []
    draft = mpr(71)
    draft["draft"] = True
    approved = mpr(72, participants=[part(REVIEWER, "approved", approved=True)])
    fake = FakeBitbucket(mine_data(no_reviewers, draft, approved))
    src, _ = make(fake)
    view = await src.fetch()
    by_id = {i.pr_id: i for i in view.items if i.authored}
    assert {n: (i.kind, i.draft, i.reviewers) for n, i in by_id.items()} == {
        70: (WAITING, False, ()),
        71: (DRAFT, True, (Reviewer("Riley Reviewer", IDLE),)),
        72: (WAITING, False, (Reviewer("Riley Reviewer", APPROVED),)),
    }


async def test_mine_failed_tasks_make_idle_reviewers_unsure():
    fake = FakeBitbucket(mine_data(mpr(40), mpr(41, participants=[part(REVIEWER, "approved", approved=True)])))
    for n in (40, 41):
        fake.status[f"/2.0/repositories/example-workspace/repo-a/pullrequests/{n}/tasks"] = 500
    src, _ = make(fake)
    view = await src.fetch()
    by_id = {i.pr_id: i.reviewers for i in view.items if i.authored}
    assert by_id == {40: (Reviewer("Riley Reviewer", UNSURE),), 41: (Reviewer("Riley Reviewer", APPROVED),)}


async def test_assigned_rows_carry_the_other_reviewers_and_drafts():
    data = copy.deepcopy(FIXTURE)
    pr7 = next(p for p in data["prs"]["repo-b"] if p["id"] == 7)  # I approved it
    pr7["reviewers"].append({"uuid": KIM, "display_name": "Kim Example"})
    pr7["participants"].append(act(KIM, state="changes_requested"))
    pr7["draft"] = True
    src, _ = make(FakeBitbucket(data))
    view = await src.fetch()
    item = next(i for i in view.items if i.pr_id == 7)
    assert item.kind == YOU_APPROVED and item.draft  # my approval decides the kind; a draft stays a draft
    assert Reviewer("Kim Example", ACTIVE) in item.reviewers
    assert all(r.name != "Me Myself" for r in item.reviewers)


async def test_assigned_draft_waiting_on_nothing_is_draft():
    data = copy.deepcopy(FIXTURE)
    pr8 = next(p for p in data["prs"]["repo-b"] if p["id"] == 8)  # waits on its author (my task is open)
    pr8["draft"] = True
    src, _ = make(FakeBitbucket(data))
    view = await src.fetch()
    assert (DRAFT, "repo-b", 8) in quiet(view)


# --- the open-task count --------------------------------------------------------------------------------------


@pytest.mark.parametrize(("tasks", "expected"), [
    (None, None),  # the call failed or was cut short
    ([], 0),
    ([task(RESOLVED), task(RESOLVED, OTHER)], 0),
    ([task(UNRESOLVED), task(UNRESOLVED, OTHER), task(UNRESOLVED, None), task(RESOLVED)], 3),  # every author
    ([task(UNRESOLVED, OTHER), task(UNRESOLVED, pending=True)], 1),  # an unsubmitted review's task is not counted
    ([task(UNRESOLVED, OTHER), task(UNRESOLVED, pending=None)], None),  # unreadable flag: unknown, never 1
    ([task(RESOLVED, pending=None)], 0),  # a resolved task never counts, so its flag doesn't matter
    ([task(None)], None),
    ([task("WONTFIX")], None),
    (["x"], None),
])
def test_open_tasks(tasks, expected):
    assert open_tasks(tasks) == expected


async def test_every_row_carries_its_open_task_count():
    data = mine_data(mpr(40), tasks={
        "repo-a/40": [task(UNRESOLVED, REVIEWER)],
        "repo-b/7": [task(UNRESOLVED, OTHER), task(UNRESOLVED, OTHER), task(UNRESOLVED, pending=True)],
    })
    src, fake = make(FakeBitbucket(data))
    view = await src.fetch()
    counts = {(i.repo, i.pr_id): i.open_tasks for i in view.items}
    assert counts[("repo-b", 7)] == 2  # approved by me, still counted
    assert counts[("repo-b", 8)] == 1
    assert counts[("repo-a", 1)] == 0
    assert counts[("repo-a", 40)] == 1  # one of mine
    # No new calls: the count reads the same tasks call every row already made.
    assert len(fake.task_calls()) == len(view.items)


async def test_open_task_count_is_unknown_when_the_tasks_call_fails_or_is_cut_short():
    fake = FakeBitbucket(mine_data(mpr(40), mpr(41)))
    fake.status["/2.0/repositories/example-workspace/repo-a/pullrequests/40/tasks"] = 500
    pages = {"n": 0}
    inner = fake.__call__

    def handler(req):
        if req.url.path.endswith("/pullrequests/41/tasks"):
            pages["n"] += 1
            nxt = "https://api.bitbucket.org/2.0/repositories/example-workspace/repo-a/pullrequests/41/tasks?page=" + \
                str(pages["n"] + 1)
            return httpx.Response(200, json={"values": [task(UNRESOLVED, REVIEWER)], "next": nxt})
        return inner(req)

    client = BitbucketClient(CFG, token=lambda: "tok", transport=httpx.MockTransport(handler))
    view = await ReviewsSource(client, CFG).fetch()
    counts = {i.pr_id: i.open_tasks for i in view.items if i.authored}
    assert counts == {40: None, 41: None}  # the cut-short list's 4 tasks are a lower bound, never shown as 4
    pr41 = next(i for i in view.items if i.pr_id == 41)
    assert pr41.kind == MINE and pr41.others_open == 4  # the partial list was read (the lower-bound tail uses it)


async def test_ttl_rechecks_an_approved_pr_only_while_it_has_open_tasks():
    data = copy.deepcopy(FIXTURE)
    data["tasks"]["repo-b/7"] = [task(UNRESOLVED, OTHER)]
    src, fake, clock = make_clocked(FakeBitbucket(data))
    pr7 = "/2.0/repositories/example-workspace/repo-b/pullrequests/7/tasks"
    await src.fetch()
    clock.now += 899
    await src.fetch()
    assert fake.task_calls().count(pr7) == 1
    # The author resolves it without touching the PR (updated_on unchanged).
    fake.data["tasks"]["repo-b/7"] = [task(RESOLVED, OTHER)]
    clock.now += 1
    view = await src.fetch()
    assert fake.task_calls().count(pr7) == 2
    assert next(i for i in view.items if i.pr_id == 7).open_tasks == 0
    clock.now += 5000  # none open now: back to the updated_on-only rule
    await src.fetch()
    assert fake.task_calls().count(pr7) == 2


# --- the operator's unsent review (DRAFT_REVIEW) --------------------------------------------------------------

PR7 = "/2.0/repositories/example-workspace/repo-b/pullrequests/7/tasks"


@pytest.mark.parametrize(("tasks", "expected"), [
    (None, None),
    ([], 0),
    ([task(UNRESOLVED, pending=True), task(UNRESOLVED, pending=True), task(UNRESOLVED)], 2),
    ([task(UNRESOLVED, OTHER, pending=True)], 0),  # someone else's (never visible to me anyway)
    ([task(UNRESOLVED, OTHER, pending=None), task(UNRESOLVED)], 0),  # only my own flags matter
    ([task(UNRESOLVED, pending=True), task(UNRESOLVED, pending=None)], None),  # one of mine is unreadable
])
def test_my_pending(tasks, expected):
    assert my_pending(tasks, ME) == expected


def test_classify_ignores_my_pending_tasks():
    """A task in my unsubmitted review is not the author's to resolve: it neither hides the PR nor makes it RE-REVIEW."""
    assert classify(pr(), [task(UNRESOLVED, pending=True)], ME) == REVIEW
    assert classify(pr(), [task(RESOLVED), task(UNRESOLVED, pending=True)], ME) == REREVIEW
    assert classify(pr(), [task(UNRESOLVED)], ME) is None  # a submitted one still hides it


def kinds(view):
    return {(i.repo, i.pr_id): i.kind for i in view.items}


async def test_draft_review_wins_over_every_assigned_kind_and_sorts_first():
    data = copy.deepcopy(FIXTURE)
    data["tasks"]["repo-b/7"] = [task(UNRESOLVED, pending=True), task(UNRESOLVED, pending=True)]  # approved by me
    data["tasks"]["repo-b/8"].append(task(UNRESOLVED, pending=True))  # on the author (my submitted task is open)
    data["tasks"]["repo-a/1"].append(task(UNRESOLVED, pending=True))  # a re-review
    src, _ = make(FakeBitbucket(data))
    view = await src.fetch()
    by_id = {(i.repo, i.pr_id): i for i in view.items}
    for key in (("repo-b", 7), ("repo-b", 8), ("repo-a", 1)):
        assert by_id[key].kind == DRAFT_REVIEW
    assert by_id[("repo-b", 7)].my_pending == 2 and by_id[("repo-b", 8)].my_pending == 1
    assert by_id[("repo-b", 7)].open_tasks == 0  # pending tasks never count as unresolved
    assert {i.kind for i in view.items[:3]} == {DRAFT_REVIEW}  # needs-your-action, first
    assert DRAFT_REVIEW not in QUIET


async def test_draft_review_on_my_own_pr():
    data = mine_data(mpr(40), tasks={"repo-a/40": [task(UNRESOLVED, pending=True)]})
    src, _ = make(FakeBitbucket(data))
    item = next(i for i in (await src.fetch()).items if i.pr_id == 40)
    assert item.kind == DRAFT_REVIEW and item.authored and item.my_pending == 1 and item.open_tasks == 0


async def test_unreadable_pending_never_claims_draft_review():
    data = mine_data(mpr(40), tasks={
        "repo-a/40": [task(UNRESOLVED, pending=None)],  # WAITING otherwise
        "repo-b/7": [task(UNRESOLVED, pending=None)],  # approved
        "repo-a/2": [task(UNRESOLVED, pending=None)],  # requested; the task counts as submitted, so: on the author
        "repo-a/1": [task(RESOLVED), task(RESOLVED, pending=None)],  # RE-REVIEW
    })
    src, _ = make(FakeBitbucket(data))
    got = kinds(await src.fetch())
    # A quiet kind can't claim "nothing for you" when my flag is unreadable; a kind that already asks for me stays.
    assert got[("repo-a", 40)] == UNKNOWN and got[("repo-b", 7)] == UNKNOWN
    assert got[("repo-a", 2)] == UNKNOWN
    assert got[("repo-a", 1)] == REREVIEW


async def test_a_failed_tasks_call_keeps_the_existing_kind():
    data = copy.deepcopy(FIXTURE)
    data["tasks"]["repo-b/7"] = [task(UNRESOLVED, pending=True)]
    fake = FakeBitbucket(data)
    fake.status[PR7] = 500
    src, _ = make(fake)
    item = next(i for i in (await src.fetch()).items if i.pr_id == 7)
    assert item.kind == YOU_APPROVED and item.my_pending == 0


async def test_ttl_notices_a_review_sent_without_a_new_updated_on():
    data = copy.deepcopy(FIXTURE)
    data["tasks"]["repo-b/7"] = [task(UNRESOLVED, pending=True)]
    src, fake, clock = make_clocked(FakeBitbucket(data))
    assert kinds(await src.fetch())[("repo-b", 7)] == DRAFT_REVIEW
    fake.data["tasks"]["repo-b/7"] = [task(UNRESOLVED, pending=False)]  # I submit the review
    clock.now += 899
    assert kinds(await src.fetch())[("repo-b", 7)] == DRAFT_REVIEW
    clock.now += 1
    view = await src.fetch()
    assert kinds(view)[("repo-b", 7)] == YOU_APPROVED
    assert next(i for i in view.items if i.pr_id == 7).open_tasks == 1
    assert fake.task_calls().count(PR7) == 2


# ---- other people's activity

AT = "2026-12-02T10:00:00.000000+00:00"
WHEN = datetime(2026, 12, 2, 10, 0, tzinfo=timezone.utc)
PR1 = REPO_A + "pullrequests/1/"


def comment(uuid, at=AT):
    return {"comment": {"user": {"uuid": uuid}, "created_on": at}}


def item_of(view, repo, pr_id):
    return next(i for i in view.items if (i.repo, i.pr_id) == (repo, pr_id))


def test_others_events_filters_me_and_unknown():
    activity = [
        comment(OTHER), comment(ME),
        {"approval": {"user": {"uuid": AUTHOR}, "date": AT}}, {"approval": {"user": {"uuid": ME}, "date": AT}},
        {"changes_requested": {"user": {"uuid": OTHER}, "date": AT}},
        {"changes_requested": {"user": {"uuid": ME}, "date": AT}},
        {"update": {"author": {"uuid": AUTHOR}, "date": "2026-12-02T10:00:00Z"}},
        {"update": {"author": {"uuid": ME}, "date": AT}},
        {"comment": {"user": {"display_name": "No Uuid"}, "created_on": AT}},
        comment(OTHER, "not a time"), comment(OTHER, None),
        {"comment": "odd"}, {"something_else": {}}, "odd",
    ]
    tasks = [
        {"creator": {"uuid": OTHER}, "created_on": AT},
        {"creator": {"uuid": ME}, "created_on": AT},
        {"creator": {"uuid": None}, "created_on": AT},
        {"creator": {"uuid": OTHER}, "created_on": None},
    ]
    assert others_events(activity, tasks, ME) == tuple(
        PrEvent(kind, WHEN) for kind in (COMMENT, APPROVAL, CHANGES, UPDATE, TASK)
    )
    assert others_events(activity[:1], None, ME) == (PrEvent(COMMENT, WHEN),)


async def test_events_on_reviewer_and_authored_items():
    fake = FakeBitbucket()
    fake.data["activity"] = {"repo-a/1": [comment(OTHER), comment(ME)], "repo-a/40": [comment(AUTHOR)]}
    fake.data["tasks"]["repo-a/40"] = [{**task(UNRESOLVED, OTHER), "created_on": AT}]
    fake.data["mine"] = [{
        "id": 40, "title": "mine", "updated_on": AT, "author": {"uuid": ME},
        "destination": {"repository": {"full_name": "example-workspace/repo-a"}},
    }]
    src, _ = make(fake)
    view = await src.fetch()
    assert item_of(view, "repo-a", 1).events == (PrEvent(COMMENT, WHEN),)
    assert item_of(view, "repo-a", 40).events == (PrEvent(COMMENT, WHEN), PrEvent(TASK, WHEN))
    assert item_of(view, "repo-a", 2).events == ()


async def test_activity_fetched_only_when_updated_on_moves():
    fake = FakeBitbucket()
    fake.data["activity"] = {"repo-a/1": [comment(OTHER)]}
    src, _ = make(fake)
    await src.fetch()
    view = await src.fetch()
    assert fake.activity_calls().count(PR1 + "activity") == 1
    assert item_of(view, "repo-a", 1).events == (PrEvent(COMMENT, WHEN),)

    fake.data["prs"]["repo-a"][0]["updated_on"] = "2026-12-03T09:00:00.000000+00:00"
    fake.data["activity"]["repo-a/1"] = [comment(OTHER), comment(AUTHOR)]
    view = await src.fetch()
    assert fake.activity_calls().count(PR1 + "activity") == 2
    assert len(item_of(view, "repo-a", 1).events) == 2


async def test_a_task_found_by_a_ttl_refetch_becomes_an_event():
    src, fake, clock = make_clocked()
    await src.fetch()
    fake.data["tasks"]["repo-b/8"] = [{**task(UNRESOLVED, OTHER), "created_on": AT}, task(UNRESOLVED)]
    clock.now += 900  # updated_on unchanged: the tasks are refetched, the activity is not
    view = await src.fetch()
    assert item_of(view, "repo-b", 8).events == (PrEvent(TASK, WHEN),)
    assert fake.activity_calls().count(REPO_B + "pullrequests/8/activity") == 1


async def test_activity_cache_dropped_for_closed_prs():
    src, fake = make()
    await src.fetch()
    pr1 = fake.data["prs"]["repo-a"].pop(0)
    await src.fetch()
    fake.data["prs"]["repo-a"].insert(0, pr1)
    await src.fetch()
    assert fake.activity_calls().count(PR1 + "activity") == 2


@pytest.mark.parametrize("code", [500, 404])
async def test_activity_failure_gives_none_and_retries_next_poll(code):
    fake = FakeBitbucket()
    fake.status[PR1 + "activity"] = code
    src, _ = make(fake)
    view = await src.fetch()
    assert item_of(view, "repo-a", 1).events is None
    assert item_of(view, "repo-a", 2).events == ()
    assert view.repo_errors == {}
    fake.status.clear()
    view = await src.fetch()
    assert item_of(view, "repo-a", 1).events == ()
    assert fake.activity_calls().count(PR1 + "activity") == 2


@pytest.mark.parametrize("body", [[], {}, {"values": "odd"}])
async def test_malformed_activity_gives_none(body):
    fake = FakeBitbucket()

    def handler(req):
        if req.url.path == PR1 + "activity":
            return httpx.Response(200, json=body)
        return fake(req)

    client = BitbucketClient(CFG, token=lambda: "tok", transport=httpx.MockTransport(handler))
    view = await ReviewsSource(client, CFG).fetch()
    assert item_of(view, "repo-a", 1).events is None


async def test_activity_429_backs_off_whole_poll():
    fake = FakeBitbucket()
    fake.status[PR1 + "activity"] = 429
    fake.headers["Retry-After"] = "60"
    src, _ = make(fake)
    with pytest.raises(BitbucketError) as ei:
        await src.fetch()
    assert ei.value.retry_after == 60
    assert not any(p.startswith(REPO_B) for _, p in fake.requests)


def many_prs(fake, ids):
    fake.data["prs"] = {"repo-a": [{**pr(), "id": n} for n in ids], "repo-b": []}
    fake.data["tasks"] = {}
    fake.data["activity"] = {f"repo-a/{n}": [comment(OTHER)] for n in ids}


def watch_activity(src, fail=None):
    """Wrap the client's activity call: records each PR fetched and the most calls in flight at once."""
    seen = {"calls": [], "inflight": 0, "peak": 0}
    real = src._client.pr_activity

    async def slow(repo, pr_id):
        seen["calls"].append(pr_id)
        seen["inflight"] += 1
        seen["peak"] = max(seen["peak"], seen["inflight"])
        try:
            await asyncio.sleep(0.01)
            if fail and pr_id in fail:
                raise fail[pr_id]
            return await real(repo, pr_id)
        finally:
            seen["inflight"] -= 1

    src._client.pr_activity = slow
    return seen


async def test_activity_misses_are_fetched_concurrently_up_to_four():
    fake = FakeBitbucket()
    many_prs(fake, range(1, 8))
    src, _ = make(fake)
    seen = watch_activity(src)
    view = await src.fetch()
    assert sorted(seen["calls"]) == list(range(1, 8))
    assert seen["peak"] == 4
    assert all(item_of(view, "repo-a", n).events == (PrEvent(COMMENT, WHEN),) for n in range(1, 8))
    await src.fetch()  # all cached: nothing refetched
    assert len(seen["calls"]) == 7


async def test_concurrent_activity_failure_gives_none_and_is_not_cached():
    fake = FakeBitbucket()
    many_prs(fake, range(1, 6))
    src, _ = make(fake)
    seen = watch_activity(src, fail={3: BitbucketError("nope", status=500)})
    view = await src.fetch()
    assert item_of(view, "repo-a", 3).events is None
    assert item_of(view, "repo-a", 4).events == (PrEvent(COMMENT, WHEN),)
    await src.fetch()
    assert seen["calls"].count(3) == 2 and seen["calls"].count(4) == 1


async def test_concurrent_activity_429_still_stops_the_poll():
    fake = FakeBitbucket()
    many_prs(fake, range(1, 6))
    fake.data["prs"]["repo-b"] = [{**pr(), "id": 9}]
    src, _ = make(fake)
    seen = watch_activity(src, fail={2: BitbucketError("slow down", status=429, retry_after=60)})
    with pytest.raises(BitbucketError) as ei:
        await src.fetch()
    assert ei.value.status == 429
    assert 9 not in seen["calls"]
    assert not any(p.startswith(REPO_B) for _, p in fake.requests)


MINE_40 = {
    "id": 40, "title": "mine", "updated_on": AT, "author": {"uuid": ME},
    "destination": {"repository": {"full_name": "example-workspace/repo-a"}},
}


def with_mine(fake=None):
    fake = fake or FakeBitbucket()
    fake.data["mine"] = [dict(MINE_40)]
    return fake


@pytest.mark.parametrize("number", [1, 40])  # a reviewed PR and an authored one
async def test_failed_tasks_call_gives_unknown_events(number):
    fake = with_mine()
    fake.data["activity"] = {f"repo-a/{number}": [comment(OTHER)]}
    fake.status[REPO_A + f"pullrequests/{number}/tasks"] = 500
    src, _ = make(fake)
    assert item_of(await src.fetch(), "repo-a", number).events is None
    fake.status.clear()
    assert item_of(await src.fetch(), "repo-a", number).events == (PrEvent(COMMENT, WHEN),)


@pytest.mark.parametrize("number", [1, 40])
async def test_cut_short_tasks_list_gives_unknown_events(number):
    fake = with_mine()
    path = REPO_A + f"pullrequests/{number}/tasks"

    def handler(req):
        if req.url.path == path:
            nxt = f"{API_BASE}/{path.removeprefix('/2.0/')}?page=2"
            return httpx.Response(200, json={"values": [{**task(UNRESOLVED, OTHER), "created_on": AT}], "next": nxt})
        return fake(req)

    client = BitbucketClient(CFG, token=lambda: "tok", transport=httpx.MockTransport(handler))
    view = await ReviewsSource(client, CFG).fetch()
    assert item_of(view, "repo-a", number).events is None


@pytest.mark.parametrize("values", [["odd", 3], [{"something_else": {}}], [{"comment": "odd"}, {}]])
async def test_unrecognisable_activity_gives_none_and_retries(values):
    fake = FakeBitbucket()
    fake.data["activity"] = {"repo-a/1": values}
    src, _ = make(fake)
    assert item_of(await src.fetch(), "repo-a", 1).events is None
    fake.data["activity"] = {"repo-a/1": []}
    assert item_of(await src.fetch(), "repo-a", 1).events == ()


async def test_bad_entries_among_good_ones_are_skipped():
    fake = FakeBitbucket()
    fake.data["activity"] = {"repo-a/1": ["odd", {"something_else": {}}, comment(OTHER)]}
    src, _ = make(fake)
    assert item_of(await src.fetch(), "repo-a", 1).events == (PrEvent(COMMENT, WHEN),)


async def test_activity_failure_on_an_authored_pr_gives_none():
    fake = with_mine()
    fake.status[REPO_A + "pullrequests/40/activity"] = 500
    src, _ = make(fake)
    view = await src.fetch()
    assert item_of(view, "repo-a", 40).events is None
    assert view.repo_errors == {}
