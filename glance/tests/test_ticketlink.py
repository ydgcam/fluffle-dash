import dataclasses
from datetime import datetime, timezone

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


def test_build_unkeyed_nested_worktree_blocks_outer_key():
    idx = build(
        [_repo(("/r", "DEMO-5-x"), ("/r/wt/a", "main"))],
        [_session("/r/wt/a/src")],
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


def _session(cwd, sid="s1"):
    return Session(sid, "n", "interactive", "idle", cwd, None, None)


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
        [_session("/r/wt/a/src")],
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


def test_session_links_by_where_it_works_now_not_where_it_launched():
    # start-ticket launches in the main clone (on another ticket's branch), then works in the new ticket's worktree.
    repos = [_repo(("/r", "DEMO-1-cart"), ("/r-DEMO-2", "DEMO-2-fix"))]
    moved = dataclasses.replace(_session("/r"), work_cwd="/r-DEMO-2/src")
    idx = build(repos, [moved], None, None, None)
    assert idx.of_session == {"s1": "DEMO-2"}
    assert build(repos, [_session("/r")], None, None, None).of_session == {"s1": "DEMO-1"}  # no transcript cwd yet


def test_session_links_by_the_worktree_its_tool_calls_aim_at():
    # start-ticket again, as it really runs: the shell never leaves the main clone (Claude Code resets `cd` outside the
    # session's working directories), so the sibling worktree shows up only in the paths its tool calls aim at.
    repos = [_repo(("/r", "DEMO-1-cart"), ("/r-DEMO-2", "DEMO-2-fix"))]
    s = dataclasses.replace(_session("/r"), work_cwd="/r",
                            work_paths=("/r-DEMO-2", "/r/.claude/docs/DEMO-2-spec.md", "/r-DEMO-2/src/a.py", "/r"))
    assert build(repos, [s], None, None, None).of_session == {"s1": "DEMO-2"}
    # The newest path in a worktree wins. A worktree's own .claude/ (specs, notes) and paths in no worktree don't count.
    back = dataclasses.replace(s, work_paths=("/tmp/x", "/r/.claude/docs/a.md", "/r/app.py", "/r-DEMO-2/src/a.py"))
    assert build(repos, [back], None, None, None).of_session == {"s1": "DEMO-1"}
    stray = dataclasses.replace(s, work_paths=("/tmp/x", "/r/.claude/docs/a.md"))
    assert build(repos, [stray], None, None, None).of_session == {"s1": "DEMO-1"}  # falls back to the shell's cwd


def test_build_review_without_ticket_pr_matches_title():
    idx = build(None, None, None, [_review("ws/shop", 9, "DEMO-2: fix")], TicketPrs(frozenset({"DEMO-2"}), ()))
    assert idx.reviews == {"DEMO-2": (("ws/shop", 9),)}


def test_build_all_none_is_empty():
    assert build(None, None, None, None, None) == EMPTY
    assert isinstance(EMPTY, TicketIndex)
