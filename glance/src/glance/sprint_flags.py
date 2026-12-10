"""Swimlane check: a fixed rule table from a sprint issue's status, its PRs and its local branch to a suggested move.

No scoring: the first rule whose role, PR state and branch condition all hold gives the flag, so the same inputs
always give the same flag. Without the PR state for an issue (the PR fetch failed, or has not covered that key yet)
nothing is flagged: a flag is never a guess.
"""

import re
from dataclasses import dataclass

from glance.config import SprintFlagsConfig
from glance.sources.jira_sprint import Issue

# Roles: where the issue sits on the board.
TODO = "todo"
PROGRESS = "progress"
REVIEW = "review"
HOLD = "hold"
DONE = "done"

# A ticket's PR state, from all the PRs matched to it.
OPEN = "open"  # open and not a draft
DRAFT = "draft"
MERGED = "merged"
DECLINED = "declined"  # declined or superseded
NONE = "none"
# Several PRs: the most alive one wins.
_RANK = {OPEN: 0, DRAFT: 1, MERGED: 2, DECLINED: 3}

UNSURE = "?"  # a suggested move with no single target column


@dataclass(frozen=True)
class PullRequest:
    repo: str  # "<workspace>/<slug>"
    id: int
    branch: str
    title: str
    state: str  # Bitbucket's: OPEN, MERGED, DECLINED or SUPERSEDED
    draft: bool = False


@dataclass(frozen=True)
class TicketPrs:
    """The PRs found for exactly the keys queried; a key outside `keys` has no known PR state."""

    keys: frozenset[str]
    prs: tuple[PullRequest, ...]


@dataclass(frozen=True)
class Flag:
    target: str  # the suggested status name, or UNSURE
    reason: str


# (role, PR states, needs a local branch, target role or UNSURE, reason). Order matters: the first match wins.
RULES: tuple[tuple[str, frozenset[str], bool, str, str], ...] = (
    (REVIEW, frozenset({NONE}), False, PROGRESS, "{review} but no PR: open one or move back"),
    (REVIEW, frozenset({DRAFT}), False, PROGRESS, "PR is a draft: mark it ready or move back"),
    (REVIEW, frozenset({MERGED}), False, DONE, "PR merged"),
    (REVIEW, frozenset({DECLINED}), False, PROGRESS, "PR declined"),
    (PROGRESS, frozenset({OPEN}), False, REVIEW, "PR open for review"),
    (PROGRESS, frozenset({MERGED}), False, DONE, "PR merged"),
    (TODO, frozenset({OPEN}), False, REVIEW, "PR open for review"),
    (TODO, frozenset({DRAFT}), False, PROGRESS, "draft PR open"),
    (TODO, frozenset({MERGED}), False, DONE, "PR merged"),
    (TODO, frozenset({NONE, DECLINED}), True, PROGRESS, "branch exists"),
    (DONE, frozenset({OPEN}), False, UNSURE, "{done} but a PR is still open"),
    (DONE, frozenset({DRAFT}), False, UNSURE, "{done} but a draft PR is still open"),
)


def role(issue: Issue, cfg: SprintFlagsConfig) -> str:
    """The issue's role: the configured review and hold names first, then its Jira status category."""
    name = issue.status.casefold()
    if name == cfg.review_status.casefold():
        return REVIEW
    if name in {h.casefold() for h in cfg.hold_statuses}:
        return HOLD
    if issue.category == "new":
        return TODO
    if issue.category == "done":
        return DONE
    return PROGRESS


def branch_names_key(key: str, branch: str) -> bool:
    """The branch name starts with the key, not followed by a digit (KEY-12 never matches KEY-123)."""
    return re.match(rf"{re.escape(key)}(?![0-9])", branch, re.IGNORECASE) is not None


def title_names_key(key: str, title: str) -> bool:
    """The title holds the key on its own: not inside a longer key."""
    return re.search(rf"(?<![A-Za-z0-9]){re.escape(key)}(?![0-9])", title, re.IGNORECASE) is not None


def _state(pr: PullRequest) -> str | None:
    if pr.state == "OPEN":
        return DRAFT if pr.draft else OPEN
    if pr.state == "MERGED":
        return MERGED
    if pr.state in ("DECLINED", "SUPERSEDED"):
        return DECLINED
    return None


def pr_state(key: str, prs: tuple[PullRequest, ...]) -> str:
    """The ticket's PR state: PRs whose branch names the key; only when there are none, PRs whose title does."""
    matched = [p for p in prs if branch_names_key(key, p.branch)] or [p for p in prs if title_names_key(key, p.title)]
    states = [s for s in (_state(p) for p in matched) if s is not None]
    return min(states, key=_RANK.__getitem__) if states else NONE


def flag_for(issue: Issue, state: str, has_branch: bool, cfg: SprintFlagsConfig) -> Flag | None:
    """The first rule matching the issue's role, PR state and branch; None when no rule does."""
    names = {PROGRESS: cfg.progress_status, REVIEW: cfg.review_status, DONE: cfg.done_status, UNSURE: UNSURE}
    issue_role = role(issue, cfg)
    for rule_role, states, needs_branch, target, reason in RULES:
        if rule_role == issue_role and state in states and (has_branch or not needs_branch):
            return Flag(names[target], reason.format(review=cfg.review_status, done=cfg.done_status))
    return None


def flags(issues: list[Issue], found: TicketPrs | None, with_branch: set[str],
          cfg: SprintFlagsConfig) -> dict[str, Flag]:
    """Issue key -> flag for every issue a rule flags. `found` None (PR state unknown) flags nothing; so does a key
    the PR fetch didn't cover."""
    if found is None:
        return {}
    out: dict[str, Flag] = {}
    for issue in issues:
        if issue.key in out or issue.key not in found.keys:
            continue
        flag = flag_for(issue, pr_state(issue.key, found.prs), issue.key in with_branch, cfg)
        if flag is not None:
            out[issue.key] = flag
    return out
