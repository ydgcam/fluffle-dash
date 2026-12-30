import asyncio
import dataclasses
import os
from pathlib import Path

from fluffle.worksite import NOWHERE, Worksite
from glance.run import Completed
from glance.snapshot import SourceError
from glance.sources.sessions import Session
from glance.sources.worktrees import (
    RepoTrees,
    TreeRow,
    TreeStatus,
    Worktree,
    default_roots,
    discover_repos,
    fetch_worktrees,
    parse_branch_counts,
    parse_status_v2,
    parse_worktree_list,
    session_counts,
)

LIST = """worktree /r/main
HEAD aaaa111
branch refs/heads/main

worktree /r/det
HEAD bbbb222
detached

worktree /r/lock
HEAD cccc333
branch refs/heads/feat/x
locked reason x

worktree /r/gone
HEAD dddd444
branch refs/heads/old
prunable gitdir file points to non-existent location

worktree /r/bare.git
bare

worktree /r/lock2
HEAD eeee555
detached
locked
prunable
"""


def test_parse_list_all_flags():
    trees = parse_worktree_list(LIST)
    assert [t.path for t in trees] == [
        "/r/main", "/r/det", "/r/lock", "/r/gone", "/r/bare.git", "/r/lock2",
    ]
    main, det, lock, gone, bare, lock2 = trees
    assert main == Worktree("/r/main", "aaaa111", "main", False, False, None, None)
    assert det.detached and det.branch is None and det.head == "bbbb222"
    assert lock.locked == "reason x" and lock.branch == "feat/x" and lock.prunable is None
    assert gone.prunable == "gitdir file points to non-existent location" and gone.locked is None
    assert bare.bare and bare.head is None and bare.branch is None and not bare.detached
    assert lock2.locked == "" and lock2.prunable == ""


def test_parse_list_keeps_unicode_line_separator_in_branch():
    text = "worktree /r/main\nHEAD aaaa111\nbranch refs/heads/x\u2028refs/heads/release\n\n"
    trees = parse_worktree_list(text)
    assert [t.branch for t in trees] == ["x\u2028refs/heads/release"]


def test_parse_branch_counts_unicode_line_separator():
    assert parse_branch_counts("refs/heads/x\u2028refs/remotes/origin/y\n") == (1, 0)


def test_parse_status_unicode_line_separator():
    status = parse_status_v2("1 .M N... 100644 100644 100644 aaa bbb a\u2028? b\n")
    assert (status.changed, status.untracked) == (1, 0)


def test_parse_status_counts():
    text = "# branch.oid abc\n# branch.head main\n# branch.ab +2 -1\n1 .M N... a b c d e f x\n1 A. N... a b c d e f y\n? z\n"
    assert parse_status_v2(text) == TreeStatus(2, 2, 1, 1)
    assert parse_status_v2("? a\n? b\n").untracked == 2 and parse_status_v2("? a\n").changed == 0
    assert parse_status_v2("# branch.head main\n").ahead is None
    assert parse_status_v2("2 R. x\nu UU x\n").changed == 2


def test_discover_skips_worktree_dotgit_files(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    (tmp_path / "a" / ".git").mkdir(parents=True)
    (tmp_path / "b").mkdir()
    (tmp_path / "b" / ".git").write_text("gitdir: /elsewhere")
    (tmp_path / "c").mkdir()
    (tmp_path / "x" / ".git").mkdir(parents=True)
    assert discover_repos([tmp_path], ["~/x"]) == [tmp_path / "a"]
    assert discover_repos([tmp_path, tmp_path / "missing"], []) == [tmp_path / "a", tmp_path / "x"]


def test_discover_root_itself_deduped(tmp_path):
    (tmp_path / ".git").mkdir()
    (tmp_path / "k" / ".git").mkdir(parents=True)
    assert discover_repos([tmp_path, tmp_path], []) == [tmp_path, tmp_path / "k"]


def _runner(trees, calls, status_out="# branch.ab +0 -0\n", on_status=None):
    body = "".join(f"worktree {t}\nHEAD abc\nbranch refs/heads/b\n\n" for t in trees)

    async def runner(argv, timeout):
        calls.append(argv)
        assert timeout == 5
        if "list" in argv:
            return Completed(0, body, "")
        if on_status:
            return await on_status(argv)
        return Completed(0, status_out, "")

    return runner


async def test_fetch_runs_status_with_uno(tmp_path):
    for flag in (False, True):
        calls = []
        out = await fetch_worktrees([tmp_path], untracked=flag, runner=_runner(["/r/a", "/r/b"], calls))
        st = [c for c in calls if "status" in c]
        assert len(st) == 2
        assert all(("-uno" in c) is (not flag) for c in st)
        assert st[0][:3] == ["git", "-C", st[0][2]]
        assert out[0].repo == str(tmp_path) and out[0].error is None


async def test_fetch_untracked_only_from_full_scan(tmp_path):
    status_out = "# branch.ab +0 -0\n1 .M N... a b c d e f x\n? new\n"

    async def runner(argv, timeout):
        if "list" in argv:
            return Completed(0, "worktree /r/a\nHEAD x\nbranch refs/heads/m\n\n", "")
        return Completed(0, status_out, "")

    (full,) = await fetch_worktrees([tmp_path], untracked=True, runner=runner)
    assert full.rows[0].status == TreeStatus(1, 0, 0, 1)
    (fast,) = await fetch_worktrees([tmp_path], untracked=False, runner=runner)
    assert fast.rows[0].status == TreeStatus(1, 0, 0, None)


async def test_fetch_skips_prunable(tmp_path):
    calls = []
    text = "worktree /r/a\nHEAD x\nbranch refs/heads/m\n\nworktree /r/gone\nHEAD y\nprunable\n\n"

    async def runner(argv, timeout):
        calls.append(argv)
        if "list" in argv:
            return Completed(0, text, "")
        return Completed(0, "", "")

    (rt,) = await fetch_worktrees([tmp_path], untracked=False, runner=runner)
    assert not any("/r/gone" in c for c in calls if "status" in c)
    gone = rt.rows[1]
    assert gone.status is None and gone.error is None
    assert rt.rows[0].status == TreeStatus(0, None, None)


async def test_fetch_status_timeout_is_per_tree(tmp_path):
    async def on_status(argv):
        if argv[2] == "/r/b":
            raise SourceError("git timed out")
        return Completed(0, "# branch.ab +1 -0\n", "")

    (rt,) = await fetch_worktrees([tmp_path], untracked=False,
                                  runner=_runner(["/r/a", "/r/b"], [], on_status=on_status))
    a, b = rt.rows
    assert b.error == "timed out" and b.status is None
    assert a.error is None and a.status == TreeStatus(0, 1, 0)


async def test_fetch_status_failure_first_stderr_line_truncated(tmp_path):
    async def on_status(argv):
        return Completed(128, "", "fatal: " + "x" * 200 + "\nsecond\n")

    (rt,) = await fetch_worktrees([tmp_path], untracked=False, runner=_runner(["/r/a"], [], on_status=on_status))
    assert rt.rows[0].error == ("fatal: " + "x" * 200)[:80]


async def test_fetch_list_failure(tmp_path):
    async def runner(argv, timeout):
        return Completed(128, "", "fatal: not a repo\nmore\n")

    (rt,) = await fetch_worktrees([tmp_path], untracked=False, runner=runner)
    assert rt.error == "fatal: not a repo" and rt.rows == []


async def test_fetch_bounded_concurrency(tmp_path):
    state = {"cur": 0, "max": 0}

    async def on_status(argv):
        state["cur"] += 1
        state["max"] = max(state["max"], state["cur"])
        await asyncio.sleep(0.01)
        state["cur"] -= 1
        return Completed(0, "", "")

    trees = [f"/r/t{i}" for i in range(20)]
    (rt,) = await fetch_worktrees([tmp_path], untracked=False, runner=_runner(trees, [], on_status=on_status))
    assert len(rt.rows) == 20
    assert 1 < state["max"] <= 8


REFS = (
    "refs/heads/main\nrefs/heads/feat/x\nrefs/remotes/origin/HEAD\nrefs/remotes/origin/main\n"
    "refs/remotes/upstream/main\n"
)


def test_parse_branch_counts_skips_remote_head():
    assert parse_branch_counts(REFS) == (2, 2)


def _refs_runner(refs_result):
    async def runner(argv, timeout):
        if "worktree" in argv:
            return Completed(0, "worktree /repos/repo-a\nHEAD x\nbranch refs/heads/main\n\n", "")
        if "for-each-ref" in argv:
            return refs_result
        return Completed(0, "# branch.ab +0 -0\n", "")

    return runner


async def test_repo_counts_branches():
    (got,) = await fetch_worktrees([Path("/repos/repo-a")], untracked=False, runner=_refs_runner(Completed(0, REFS, "")))
    assert (got.local_branches, got.remote_branches) == (2, 2)
    assert got.error is None and len(got.rows) == 1


async def test_repo_count_failure_leaves_none():
    runner = _refs_runner(Completed(128, "", "fatal: bad\n"))
    (got,) = await fetch_worktrees([Path("/repos/repo-a")], untracked=False, runner=runner)
    assert got.local_branches is None and got.remote_branches is None and got.error is None
    assert len(got.rows) == 1 and got.rows[0].status == TreeStatus(0, 0, 0)


async def test_repo_count_source_error_leaves_none():
    async def runner(argv, timeout):
        if "for-each-ref" in argv:
            raise SourceError("git timed out")
        return await _refs_runner(None)(argv, timeout)

    (got,) = await fetch_worktrees([Path("/repos/repo-a")], untracked=False, runner=runner)
    assert got.local_branches is None and got.remote_branches is None and got.error is None


def _s(cwd):
    return Session("id", "n", "interactive", "idle", cwd, None, None)


def _rt(*paths):
    rows = [TreeRow(Worktree(p, None, None, False, False, None, None), None, None) for p in paths]
    return RepoTrees("/r", rows, None)


def test_session_counts_nested_tree_deepest_wins():
    repos = [_rt("/r", "/r/.claude/worktrees/x")]
    sessions = [_s("/r/sub"), _s("/r/.claude/worktrees/x/y"), _s("/rx"), _s("/elsewhere")]
    assert session_counts(repos, sessions) == {"/r": 1, "/r/.claude/worktrees/x": 1}


def _at(tree, source="work"):
    return Worksite(tree, "/r", "b", None, source)


def test_session_counts_go_by_where_a_session_works_now():
    repos = [_rt("/r", "/r-DEMO-2", "/r/.claude/worktrees/x")]
    moved = dataclasses.replace(_s("/r"), worksite=_at("/r-DEMO-2"))
    claude_wt = dataclasses.replace(_s("/r"), worksite=_at("/r/.claude/worktrees/x"))
    assert session_counts(repos, [moved, claude_wt]) == {"/r-DEMO-2": 1, "/r/.claude/worktrees/x": 1}


def test_session_counts_fall_back_to_the_launch_dir_only_with_nothing_resolved():
    repos = [_rt("/r", "/r-DEMO-2")]
    # A declared ticket with no checkout on it yet: it works nowhere listed, so it counts nowhere.
    declared = dataclasses.replace(_s("/r"), worksite=Worksite(None, "/r", None, "DEMO-2", "declared"))
    nowhere = dataclasses.replace(_s("/r-DEMO-2/src"), worksite=NOWHERE)  # no transcript, say
    unlisted = dataclasses.replace(_s("/r"), worksite=_at("/elsewhere"))
    assert session_counts(repos, [declared, nowhere, unlisted]) == {"/r-DEMO-2": 1}


def test_session_tree_matches_a_worktree_listed_through_a_symlinked_parent(tmp_path):
    from glance.sources.worktrees import session_tree
    real = tmp_path / "real"
    (real / "shop-DEMO-2" / "src").mkdir(parents=True)
    (real / "shop").mkdir()
    link = tmp_path / "link"
    link.symlink_to(real)
    listed = [str(link / "shop"), str(link / "shop-DEMO-2")]
    s = dataclasses.replace(_s(str(link / "shop")), worksite=_at(os.path.realpath(real / "shop-DEMO-2")))
    assert session_tree(s, listed) == str(link / "shop-DEMO-2")  # the path as listed
    assert session_counts([_rt(*listed)], [s]) == {str(link / "shop-DEMO-2"): 1}
    deeper = dataclasses.replace(s, worksite=_at(os.path.realpath(real / "shop-DEMO-2" / "src")))
    assert session_tree(deeper, [*listed, str(real)]) == str(link / "shop-DEMO-2")  # deepest wins


def test_session_counts_resolve_each_listed_worktree_once_not_once_per_session(monkeypatch):
    real = os.path.realpath
    asked = []
    monkeypatch.setattr(os.path, "realpath", lambda p, *a, **k: asked.append(p) or real(p, *a, **k))
    listed = ["/r", "/r-DEMO-2", "/r-DEMO-3"]
    sessions = [dataclasses.replace(_s("/r"), worksite=_at(f"/r-DEMO-{n}")) for n in (2, 3, 2, 3)]
    assert session_counts([_rt(*listed)], sessions) == {"/r-DEMO-2": 2, "/r-DEMO-3": 2}
    assert len(asked) == len(listed) + len(sessions)  # each listed worktree once, plus each session's tree


def test_session_tree_takes_a_precomputed_real_path_map():
    from glance.sources.worktrees import real_worktrees, session_tree
    listed = ["/r", "/r-DEMO-2"]
    s = dataclasses.replace(_s("/r"), worksite=_at("/r-DEMO-2/src"))
    assert session_tree(s, listed, real_worktrees(listed)) == session_tree(s, listed) == "/r-DEMO-2"


def test_session_counts_normalizes_and_exact():
    repos = [_rt("/r/")]
    assert session_counts(repos, [_s("/r"), _s("/r/a/../b/")]) == {"/r/": 2}
    assert session_counts([_rt("/r")], []) == {}


async def test_default_roots(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    calls = []

    async def runner(argv, timeout):
        calls.append(argv)
        if argv[1] == "list":
            return Completed(0, "alpha\nbeta\n", "")
        if argv[2] == "alpha":
            return Completed(0, "~/code ~/other\n", "")
        return Completed(0, "~/code\n", "")

    roots = await default_roots(runner)
    assert roots == [tmp_path / "code", tmp_path / "other"]
    assert all(c[0].endswith("ticket-profile") for c in calls)


async def test_default_roots_failure_is_empty():
    async def runner(argv, timeout):
        raise SourceError("nope", stop=True)

    assert await default_roots(runner) == []

    async def bad(argv, timeout):
        return Completed(1, "", "err")

    assert await default_roots(bad) == []
