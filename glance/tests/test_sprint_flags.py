import pytest

from glance.config import SprintFlagsConfig
from glance.sources.jira_sprint import Issue
from glance.sprint_flags import (
    DECLINED,
    DONE,
    DRAFT,
    HOLD,
    MERGED,
    NONE,
    OPEN,
    PROGRESS,
    REVIEW,
    RULES,
    TODO,
    UNSURE,
    Flag,
    PullRequest,
    TicketPrs,
    branch_names_key,
    flag_for,
    flags,
    pr_state,
    role,
    title_names_key,
)

CFG = SprintFlagsConfig()
REPO = "example-workspace/repo-a"
# (status, Jira category) for each role on the board.
COLUMNS = {
    TODO: ("Backlog", "new"),
    PROGRESS: ("In Progress", "indeterminate"),
    HOLD: ("Blocked", "indeterminate"),
    REVIEW: ("Ready", "indeterminate"),
    DONE: ("Done", "done"),
}


def issue(key="DEMO-1", column=PROGRESS, status=None, category=None):
    name, cat = COLUMNS[column]
    return Issue(key, "summary", status or name, category or cat, "Story", None, None, ())


def pr(branch="DEMO-1/fix-login", state="OPEN", draft=False, title="Fix login", pr_id=1, repo=REPO):
    return PullRequest(repo, pr_id, branch, title, state, draft)


# --- the approved table, row by row: (role, PR state, local branch) -> (status cell target, reason)

APPROVED = [
    (REVIEW, NONE, False, "In Progress", "Ready but no PR: open one or move back"),
    (REVIEW, DRAFT, False, "In Progress", "PR is a draft: mark it ready or move back"),
    (REVIEW, MERGED, False, "Done", "PR merged"),
    (REVIEW, DECLINED, False, "In Progress", "PR declined"),
    (PROGRESS, OPEN, False, "Ready", "PR open for review"),
    (PROGRESS, MERGED, False, "Done", "PR merged"),
    (TODO, OPEN, False, "Ready", "PR open for review"),
    (TODO, DRAFT, False, "In Progress", "draft PR open"),
    (TODO, MERGED, False, "Done", "PR merged"),
    (TODO, NONE, True, "In Progress", "branch exists"),
    (TODO, DECLINED, True, "In Progress", "branch exists"),
    (DONE, OPEN, False, UNSURE, "Done but a PR is still open"),
    (DONE, DRAFT, False, UNSURE, "Done but a draft PR is still open"),
]


@pytest.mark.parametrize("column, state, branch, target, reason", APPROVED)
def test_approved_rule(column, state, branch, target, reason):
    assert flag_for(issue(column=column), state, branch, CFG) == Flag(target, reason)


NOT_FLAGGED = [
    *((HOLD, s, b) for s in (OPEN, DRAFT, MERGED, DECLINED, NONE) for b in (False, True)),
    *((PROGRESS, s, b) for s in (DRAFT, NONE, DECLINED) for b in (False, True)),
    (REVIEW, OPEN, False),
    (REVIEW, OPEN, True),
    *((DONE, s, b) for s in (MERGED, DECLINED, NONE) for b in (False, True)),
    (TODO, NONE, False),
    (TODO, DECLINED, False),
]


@pytest.mark.parametrize("column, state, branch", NOT_FLAGGED)
def test_not_flagged(column, state, branch):
    assert flag_for(issue(column=column), state, branch, CFG) is None


def test_the_table_covers_every_role_and_state_exactly_once():
    # Every (role, state, branch) is either an approved row or a not-flagged one, never both.
    flagged = {(c, s, b) for c, s, b, _, _ in APPROVED}
    flagged |= {(c, s, True) for c, s, b, _, _ in APPROVED if not b}  # a branch never removes a flag
    quiet = set(NOT_FLAGGED)
    every = {(c, s, b) for c in COLUMNS for s in (OPEN, DRAFT, MERGED, DECLINED, NONE) for b in (False, True)}
    assert flagged | quiet == every and not flagged & quiet
    assert len(RULES) == 12


def test_targets_and_reasons_follow_the_configured_names():
    cfg = SprintFlagsConfig(progress_status="Doing", review_status="Code Review", done_status="Shipped")
    review = Issue("DEMO-1", "s", "Code Review", "indeterminate", "Story", None, None, ())
    assert flag_for(review, NONE, False, cfg) == Flag("Doing", "Code Review but no PR: open one or move back")
    assert flag_for(review, MERGED, False, cfg) == Flag("Shipped", "PR merged")
    done = Issue("DEMO-1", "s", "Shipped", "done", "Story", None, None, ())
    assert flag_for(done, OPEN, False, cfg) == Flag(UNSURE, "Shipped but a PR is still open")
    # "Ready" is no longer the review column: it is an In Progress-category status like any other.
    ready = Issue("DEMO-1", "s", "Ready", "indeterminate", "Story", None, None, ())
    assert flag_for(ready, OPEN, False, cfg) == Flag("Code Review", "PR open for review")


# --- roles

def test_role_by_name_then_category():
    assert [role(issue(column=c), CFG) for c in COLUMNS] == [TODO, PROGRESS, HOLD, REVIEW, DONE]
    assert role(issue(status="ready"), CFG) == REVIEW  # names match in any case
    assert role(issue(status="BLOCKED"), CFG) == HOLD
    assert role(issue(status="Selected", category="new"), CFG) == TODO
    assert role(issue(status="QA", category="indeterminate"), CFG) == PROGRESS
    assert role(issue(status="Won't Do", category="done"), CFG) == DONE


# --- matching a ticket to its PRs

def test_branch_names_key():
    assert branch_names_key("DEMO-1", "DEMO-1/fix")
    assert branch_names_key("DEMO-1", "demo-1-fix")
    assert branch_names_key("DEMO-1", "DEMO-1")
    assert not branch_names_key("DEMO-1", "DEMO-12/fix")
    assert not branch_names_key("DEMO-1", "feature/DEMO-1-fix")  # must start with the key
    assert not branch_names_key("DEMO-1", "0DEMO-1/fix")


def test_title_names_key():
    assert title_names_key("DEMO-1", "DEMO-1: fix login")
    assert title_names_key("DEMO-1", "Fix login (demo-1)")
    assert not title_names_key("DEMO-1", "DEMO-12: other")
    assert not title_names_key("DEMO-1", "0DEMO-1 other")


def test_branch_matches_win_over_title_matches():
    by_title = pr(branch="hotfix/login", title="DEMO-1 hotfix", state="OPEN", pr_id=2)
    by_branch = pr(branch="DEMO-1/fix", state="MERGED", pr_id=1)
    assert pr_state("DEMO-1", (by_title, by_branch)) == MERGED
    assert pr_state("DEMO-1", (by_title,)) == OPEN


def test_longer_key_never_matches():
    assert pr_state("DEMO-1", (pr(branch="DEMO-12/x", title="DEMO-12 x"),)) == NONE


@pytest.mark.parametrize("states, want", [
    ([("OPEN", False), ("MERGED", False)], OPEN),
    ([("OPEN", True), ("OPEN", False)], OPEN),
    ([("OPEN", True), ("MERGED", False)], DRAFT),
    ([("MERGED", False), ("DECLINED", False)], MERGED),
    ([("SUPERSEDED", False)], DECLINED),
    ([("DECLINED", False), ("SUPERSEDED", False)], DECLINED),
    ([], NONE),
    ([("SOMETHING_NEW", False)], NONE),
])
def test_several_prs_the_most_alive_wins(states, want):
    prs = tuple(pr(state=s, draft=d, pr_id=n, repo=f"example-workspace/repo-{n}")
                for n, (s, d) in enumerate(states))
    assert pr_state("DEMO-1", prs) == want


# --- flags over a sprint

def test_flags_none_means_unknown_and_flags_nothing():
    assert flags([issue(column=REVIEW)], None, set(), CFG) == {}


def test_flags_skip_keys_the_pr_fetch_did_not_cover():
    found = TicketPrs(frozenset({"DEMO-1"}), ())
    got = flags([issue("DEMO-1", REVIEW), issue("DEMO-2", REVIEW)], found, set(), CFG)
    assert got == {"DEMO-1": Flag("In Progress", "Ready but no PR: open one or move back")}


def test_flags_over_a_board():
    found = TicketPrs(frozenset({"DEMO-1", "DEMO-2", "DEMO-3", "DEMO-4", "DEMO-5"}), (
        pr(branch="DEMO-2/a", state="OPEN", pr_id=2),
        pr(branch="DEMO-3/b", state="OPEN", draft=True, pr_id=3),
        pr(branch="DEMO-5/c", state="MERGED", pr_id=5),
    ))
    board = [issue("DEMO-1", TODO), issue("DEMO-2", PROGRESS), issue("DEMO-3", PROGRESS), issue("DEMO-4", HOLD),
             issue("DEMO-5", REVIEW)]
    assert flags(board, found, {"DEMO-1"}, CFG) == {
        "DEMO-1": Flag("In Progress", "branch exists"),
        "DEMO-2": Flag("Ready", "PR open for review"),
        "DEMO-5": Flag("Done", "PR merged"),
    }


def test_flags_are_deterministic():
    found = TicketPrs(frozenset({"DEMO-1"}), (pr(state="OPEN", pr_id=1), pr(state="MERGED", pr_id=2)))
    board = [issue("DEMO-1", PROGRESS)]
    first = flags(board, found, set(), CFG)
    reversed_prs = TicketPrs(found.keys, tuple(reversed(found.prs)))
    assert all(flags(board, f, set(), CFG) == first for f in (found, reversed_prs, found))
