import dataclasses

from fluffle.worksite import Worksite
from glance import dockerops, ticketlink
from glance.sources.containers import Container
from glance.sources.sessions import Session
from glance.sources.worktrees import RepoTrees, TreeRow, Worktree
from glance.sprint_flags import PullRequest, TicketPrs
from fluffle.state import HELD, WAITING, SessionState
from glance.ticketclean import (
    WorktreeStatus,
    candidates,
    ordered_ignored,
    parse_status,
    plan,
)

MAIN = "/r/shop"
WT = "/r/shop-wt/demo-1"
CLEAN = WorktreeStatus(0, 0, ())


def tree(path, branch, locked=None):
    return TreeRow(Worktree(path, "abc", branch, False, False, locked, None), None, None)


def repo(*rows, main_branch="main", root=MAIN):
    return RepoTrees(root, [tree(MAIN, main_branch), *rows], None)


def pr(branch, state, id=1, draft=False):
    return PullRequest("ws/shop", id, branch, "t", state, draft)


def prs(*items, keys=("DEMO-1",)):
    return TicketPrs(frozenset(keys), tuple(items))


def session(cwd=WT, kind="interactive", activity="idle", sid="s1", pid=42):
    return Session(sid, "shop-demo-1", kind, activity, cwd, None, pid)


def container(wt=WT, cid="c1"):
    return Container("web", "img", "running", "Up", (), None, None, None, engine="docker", id=cid,
                     wt_service="shop", wt_worktree=wt)


def setup(sessions=(), containers=(), locked=None, branch="DEMO-1-cart", status=CLEAN, statuses=None):
    repos = [repo(tree(WT, branch, locked))]
    index = ticketlink.build(repos, list(sessions), list(containers), None, None)
    cands = {"DEMO-1": [(MAIN, WT)]}
    return plan(cands, statuses if statuses is not None else {WT: status}, index, list(sessions), list(containers),
                prs(), repos)


def test_candidate_needs_exact_branch_merged_and_none_open():
    repos = [repo(tree(WT, "DEMO-1-cart"))]
    index = ticketlink.build(repos, [], [], None, None)
    merged = pr("DEMO-1-cart", "MERGED", 1)
    assert candidates(index, prs(merged), repos) == {"DEMO-1": [(MAIN, WT)]}
    assert candidates(index, prs(merged, pr("DEMO-1-cart", "OPEN", 2)), repos) == {}
    assert candidates(index, prs(merged, pr("DEMO-1-cart", "OPEN", 2, draft=True)), repos) == {}
    assert candidates(index, prs(pr("DEMO-1-cart", "DECLINED")), repos) == {}


def test_plan_skips_followup_branch_without_its_own_merged_pr():
    merged = pr("DEMO-1-cart", "MERGED")
    repos = [repo(tree(WT, "bugfix/DEMO-1-followup"))]
    index = ticketlink.build(repos, [], [], None, None)
    assert candidates(index, prs(merged), repos) == {}
    assert candidates(index, prs(merged, pr("bugfix/DEMO-1-followup", "OPEN", 2)), repos) == {}


def test_candidate_requires_key_in_prs_keys():
    repos = [repo(tree(WT, "DEMO-1-cart"))]
    index = ticketlink.build(repos, [], [], None, None)
    assert candidates(index, prs(pr("DEMO-1-cart", "MERGED"), keys=()), repos) == {}


def test_main_checkout_never_candidate():
    repos = [repo(main_branch="DEMO-1-cart")]
    index = ticketlink.build(repos, [], [], None, None)
    assert candidates(index, prs(pr("DEMO-1-cart", "MERGED")), repos) == {}


def test_main_checkout_matched_by_realpath(tmp_path):
    real = tmp_path / "real"
    real.mkdir()
    link = tmp_path / "link"
    link.symlink_to(real)
    repos = [RepoTrees(str(link), [tree(str(real), "DEMO-1-cart")], None)]
    index = ticketlink.build(repos, [], [], None, None)
    assert candidates(index, prs(pr("DEMO-1-cart", "MERGED")), repos) == {}


def test_errored_repo_has_no_candidates():
    repos = [RepoTrees(MAIN, [tree(WT, "DEMO-1-cart")], "boom")]
    index = ticketlink.build(repos, [], [], None, None)
    assert candidates(index, prs(pr("DEMO-1-cart", "MERGED")), repos) == {}


def test_plan_order_container_session_worktree():
    [p] = setup(sessions=[session()], containers=[container()])
    assert [s.kind for s in p.steps] == ["container", "session", "worktree"]
    assert all(s.blocked is None for s in p.steps)
    assert p.skipped is None
    container_step, session_step, wt_step = p.steps
    assert container_step.argv_text == "wt-serve down shop /r/shop-wt/demo-1"
    assert session_step.argv_text == "kill session shop-demo-1 (pid 42)"
    assert wt_step.argv_text == "git -C /r/shop worktree remove -- /r/shop-wt/demo-1"
    assert wt_step.ref == (MAIN, WT)
    assert session_step.ref == session()


def test_plan_pr_text_from_merged_prs():
    repos = [repo(tree(WT, "DEMO-1-cart"))]
    index = ticketlink.build(repos, [], [], None, None)
    merged = pr("DEMO-1-cart", "MERGED", 412)
    [p] = plan({"DEMO-1": [(MAIN, WT)]}, {WT: CLEAN}, index, [], [], prs(merged), repos)
    assert p.pr == "PR #412 merged"
    other_branch = pr("DEMO-1-old", "MERGED", 9)
    [p] = plan({"DEMO-1": [(MAIN, WT)]}, {WT: CLEAN}, index, [], [], prs(merged, other_branch), repos)
    assert p.pr == "PR #412 merged"


def test_plan_dirty_or_untracked_skips_whole_ticket():
    [p] = setup(sessions=[session()], status=WorktreeStatus(2, 1, ()))
    assert p.steps == ()
    assert "2 changed" in p.skipped and "1 untracked" in p.skipped
    [p] = setup(status=WorktreeStatus(0, 3, ()))
    assert p.steps == () and "3 untracked" in p.skipped


def test_plan_status_error_skips_whole_ticket():
    [p] = setup(status=WorktreeStatus(0, 0, (), error="fatal: bad"))
    assert p.steps == ()
    assert "fatal: bad" in p.skipped


def test_plan_missing_status_counts_as_unknown():
    [p] = setup(statuses={})
    assert p.steps == ()
    assert "unknown" in p.skipped


def test_plan_busy_session_blocks_session_and_worktree():
    [p] = setup(sessions=[session(activity="busy")], containers=[container()])
    container_step, session_step, wt_step = p.steps
    assert container_step.blocked is None
    assert "busy" in session_step.blocked
    assert wt_step.blocked


def test_plan_held_idle_session_blocks_session_and_worktree():
    held = dataclasses.replace(session(), state=SessionState(HELD, "(held) start·7 plan", 1.0))
    [p] = setup(sessions=[held], containers=[container()])
    container_step, session_step, wt_step = p.steps
    assert container_step.blocked is None
    assert session_step.blocked == "session held"
    assert wt_step.blocked


def test_plan_waiting_idle_session_still_eligible():
    waiting = dataclasses.replace(session(), state=SessionState(WAITING, "(waiting)", 1.0))
    [p] = setup(sessions=[waiting])
    [session_step, wt_step] = p.steps
    assert session_step.blocked is None
    assert wt_step.blocked is None


def test_plan_session_launched_elsewhere_but_working_in_the_worktree_blocks_it():
    # start-ticket: launched in the main clone, working in the ticket's worktree.
    moved = dataclasses.replace(session(cwd=MAIN, activity="busy"),
                                worksite=Worksite(WT, MAIN, "DEMO-1-cart", "DEMO-1", "work"))
    [p] = setup(sessions=[moved])
    session_step, wt_step = p.steps
    assert "busy" in session_step.blocked
    assert wt_step.blocked


def test_plan_session_launched_in_the_worktree_still_counts_after_it_moves_away():
    moved = dataclasses.replace(session(activity="busy"),
                                worksite=Worksite("/r/other", "/r/other", "main", None, "work"))
    [p] = setup(sessions=[moved])
    assert p.steps[-1].blocked


def test_plan_resolves_each_listed_worktree_once(monkeypatch):
    import os
    real = os.path.realpath
    asked = []
    monkeypatch.setattr(os.path, "realpath", lambda p, *a, **k: asked.append(p) or real(p, *a, **k))
    sessions = [dataclasses.replace(session(cwd=MAIN, sid=f"s{n}"),
                                    worksite=Worksite(WT, MAIN, "DEMO-1-cart", "DEMO-1", "work")) for n in range(3)]
    setup(sessions=sessions)
    assert len(asked) == 2 + len(sessions)  # each listed worktree (MAIN, WT) once, plus each session's tree


def test_plan_background_session_never_stopped():
    [p] = setup(sessions=[session(kind="background", activity="running")])
    session_step, wt_step = p.steps
    assert session_step.blocked == "background agent"
    assert wt_step.blocked


def test_plan_locked_worktree_blocked():
    [p] = setup(locked="")
    [wt_step] = p.steps
    assert wt_step.blocked == "locked"


def test_plan_unmatched_session_and_container_are_not_planned():
    other = "/r/shop-wt/demo-1-followup"
    repos = [repo(tree(WT, "DEMO-1-cart"), tree(other, "DEMO-1-followup"))]
    sessions = [session(cwd=other, sid="s2")]
    containers = [container(wt=other, cid="c2")]
    index = ticketlink.build(repos, sessions, containers, None, None)
    [p] = plan({"DEMO-1": [(MAIN, WT)]}, {WT: CLEAN}, index, sessions, containers, prs(), repos)
    assert [s.kind for s in p.steps] == ["worktree"]


def test_plan_compose_container_is_blocked_not_run():
    c = Container("web", "img", "running", "Up", (), "stack", None, None, engine="docker", id="c1",
                  wt_service="shop", wt_worktree=WT)
    [p] = setup(containers=[c])
    assert p.steps[0].kind == "container"
    assert p.steps[0].blocked == dockerops.COMPOSE_ROW
    assert p.steps[0].argv_text == ""
    assert "container can't be removed" in p.steps[1].blocked


def test_plan_unkeyed_nested_worktree_owns_its_session():
    nested = WT + "/sub"
    repos = [repo(tree(WT, "DEMO-1-cart"), tree(nested, "scratch"))]
    sessions = [session(cwd=nested + "/src")]
    index = ticketlink.build(repos, sessions, [], None, None)
    [p] = plan({"DEMO-1": [(MAIN, WT)]}, {WT: CLEAN}, index, sessions, [], prs(), repos)
    assert [s.kind for s in p.steps] == ["worktree"]


def test_candidate_pr_must_be_from_this_repo():
    repos = [repo(tree(WT, "DEMO-1-cart"))]
    index = ticketlink.build(repos, [], [], None, None)
    other = PullRequest("ws/other", 1, "DEMO-1-cart", "t", "MERGED")
    assert candidates(index, prs(other), repos) == {}
    assert candidates(index, prs(PullRequest("WS/SHOP", 1, "DEMO-1-cart", "t", "MERGED")), repos) == {
        "DEMO-1": [(MAIN, WT)]
    }


def test_plan_ignored_paths_listed_per_worktree():
    [p] = setup(status=WorktreeStatus(0, 0, ("node_modules/", ".claude/")))
    assert p.skipped is None
    assert p.ignored == {WT: ("node_modules/", ".claude/")}


def test_plan_skipped_ticket_lists_no_ignored():
    [p] = setup(status=WorktreeStatus(1, 0, (".claude/",)))
    assert p.ignored == {}


def test_ordered_ignored_puts_claude_and_env_first():
    got = ordered_ignored(("node_modules/", ".env.local", "vendor/", ".claude/"))
    assert got == [".claude/", ".env.local", "node_modules/", "vendor/"]


def test_parse_status_counts():
    text = " M a\n?? b\n!! .claude/\n!! node_modules/\n"
    assert parse_status(text) == WorktreeStatus(1, 1, (".claude/", "node_modules/"))
    assert parse_status("") == WorktreeStatus(0, 0, ())
    assert parse_status("A  x\nMM y\n").changed == 2
