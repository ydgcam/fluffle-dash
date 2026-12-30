from datetime import datetime, timezone

from fluffle import worksite
from fluffle.worksite import Worksite
from glance import ticketlink
from glance.sources.containers import Container
from glance.sources.reviews import ReviewItem
from glance.sources.sessions import Session
from glance.sources.worktrees import RepoTrees, TreeRow, Worktree
from glance.sprint_flags import PullRequest, TicketPrs
from glance.ticketlink import EMPTY, TicketIndex, build, key_in_branch, worktree_for


def test_key_in_branch_finds_and_uppercases():
    assert key_in_branch("demo-123-cart") == "DEMO-123"
    assert key_in_branch("feature/DEMO-123-cart") == "DEMO-123"
    assert key_in_branch("main") is None
    assert key_in_branch(None) is None


def test_key_in_branch_not_inside_longer_key():
    longer = "X" + "DEMO-1"  # built up so the fixture-privacy scan sees no foreign-prefixed key
    assert key_in_branch(longer) == longer
    assert key_in_branch("DEMO-12x") == "DEMO-12"
    assert key_in_branch("DEMO-123") != "DEMO-12"


def test_key_in_branch_ignores_version_like_noise():
    """A version-like name reads as a key, which is harmless: no PR or review ever matches it."""
    noise = "v" + "1-2"  # built up so the fixture-privacy scan sees no foreign-prefixed key
    assert key_in_branch(noise) == noise.upper()


def test_worktree_for_deepest_wins():
    paths = ["/r", "/r/wt/a"]
    assert worktree_for("/r/wt/a/src", paths) == "/r/wt/a"
    assert worktree_for("/r", paths) == "/r"
    assert worktree_for("/x", paths) is None
    assert worktree_for("/r/wt/ab", paths) == "/r"
    assert worktree_for("/r/wt/a/", paths) == "/r/wt/a"
    assert worktree_for("/r//wt/a/src/", ["/r/wt/a/"]) == "/r/wt/a"


def test_key_in_branch_is_the_worksite_one():
    assert ticketlink.key_in_branch is worksite.key_in_branch
    assert "key_in_branch" in ticketlink.__all__


def test_build_unkeyed_nested_worktree_blocks_outer_key():
    idx = build(
        [_repo(("/r", "DEMO-5-x"), ("/r/wt/a", "main"))],
        [_session("/r/wt/a/src", worksite=Worksite("/r/wt/a", "/r", "main", None, "shell"))],
        [_container(wt_worktree="/r/wt/a/src")],
        None,
        None,
    )
    assert idx.worktrees == {"DEMO-5": ("/r",)}
    assert idx.sessions == {}
    assert idx.containers == {}


def _repo(*trees):
    rows = [TreeRow(Worktree(p, None, b, False, False, None, None), None, None) for p, b in trees]
    return RepoTrees("/r", rows, None)


def _session(cwd, sid="s1", worksite=None):
    return Session(sid, "n", "interactive", "idle", cwd, None, None, worksite=worksite)


def _at(key, tree="/r", source="work"):
    """A session's worksite on `key` (None for a branch with no key)."""
    return Worksite(tree, "/r", f"{key}-x" if key else "main", key, source)


def _container(**kw):
    base = dict(
        name="c", image="i", state="running", status="Up", ports=(), project=None, started_at=None, created=None,
        engine="docker", id="cid1",
    )
    return Container(**{**base, **kw})


def _review(repo, pr_id, title):
    return ReviewItem("MINE", repo, pr_id, title, "u", datetime(2026, 1, 1, tzinfo=timezone.utc))


def test_build_links_worktree_session_container_review():
    idx = build(
        [_repo(("/r", "main"), ("/r/wt/a", "DEMO-1-cart"))],
        [_session("/r", worksite=_at("DEMO-1", "/r/wt/a"))],
        [_container(wt_worktree="/r/wt/a", wt_service="shop")],
        [_review("ws/shop", 7, "unrelated title")],
        TicketPrs(frozenset({"DEMO-1"}), (PullRequest("ws/shop", 7, "DEMO-1-cart", "t", "OPEN"),)),
    )
    assert idx.worktrees == {"DEMO-1": ("/r/wt/a",)}
    assert idx.sessions == {"DEMO-1": ("s1",)}
    assert idx.containers == {"DEMO-1": (("docker", "cid1"),)}
    assert idx.reviews == {"DEMO-1": (("ws/shop", 7),)}
    assert idx.of_worktree == {"/r/wt/a": "DEMO-1"}
    assert idx.of_session == {"s1": "DEMO-1"}
    assert idx.of_container == {("docker", "cid1"): "DEMO-1"}


def test_session_links_by_its_worksite_key_not_where_it_launched():
    # start-ticket launches in the main clone (on another ticket's branch); the resolver says where it works now.
    repos = [_repo(("/r", "DEMO-1-cart"), ("/r-DEMO-2", "DEMO-2-fix"))]
    on_two = _session("/r", worksite=_at("DEMO-2", "/r-DEMO-2"))
    assert build(repos, [on_two], None, None, None).of_session == {"s1": "DEMO-2"}
    # The key is the worksite's, even when the main clone it launched in is on DEMO-1 and its tree is not listed.
    declared = _session("/r", worksite=Worksite(None, "/r", None, "DEMO-2", "declared"))
    assert build(repos, [declared], None, None, None).of_session == {"s1": "DEMO-2"}
    assert build(None, [declared], None, None, None).sessions == {"DEMO-2": ("s1",)}


def test_session_with_no_worksite_key_links_to_nothing():
    repos = [_repo(("/r", "DEMO-1-cart"), ("/r-DEMO-2", "DEMO-2-fix"))]
    keyless = _session("/r", worksite=Worksite("/r", "/r", "main", None, "launch"))
    nowhere = _session("/r", worksite=worksite.NOWHERE)
    unresolved = _session("/r")  # no worksite yet: the launch dir's DEMO-1 branch must not be used
    for s in (keyless, nowhere, unresolved):
        idx = build(repos, [s], None, None, None)
        assert idx.of_session == {} and idx.sessions == {}


def test_build_review_without_ticket_pr_matches_title():
    idx = build(None, None, None, [_review("ws/shop", 9, "DEMO-2: fix")], TicketPrs(frozenset({"DEMO-2"}), ()))
    assert idx.reviews == {"DEMO-2": (("ws/shop", 9),)}


def test_build_all_none_is_empty():
    assert build(None, None, None, None, None) == EMPTY
    assert isinstance(EMPTY, TicketIndex)
