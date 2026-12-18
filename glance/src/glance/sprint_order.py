"""Display order for the sprint panel: sorted by a column (status by default), optionally grouped by repo."""

import re
from dataclasses import dataclass
from datetime import datetime

from glance.priority import LABEL as PRIORITY_LABEL, rank as priority_rank
from glance.sorting import Column, Columns, Sort
from glance.sources.jira_sprint import Issue, SprintGroup, SprintView
from glance.sources.ticket_repos import TicketRepo, repo_of

Repos = dict[str, TicketRepo]  # issue key -> its resolved repo (ticket_repos.resolve)
_RANK = {"new": 0, "indeterminate": 1, "done": 2}


@dataclass(frozen=True)
class Section:
    title: str | None  # None: the ungrouped section
    issues: list[Issue]


def repo_sort_key(key: str, repos: Repos) -> str | None:
    """The repo column's sort key: the group repo; None (sorted last either way) for an unmapped ticket."""
    found = repo_of(key, repos)
    return None if found.unmapped else found.group


def _status_key(issue: Issue, now: datetime) -> tuple:
    # Longest in status first; an unknown `since` sorts after the known ones within its status.
    age = (now - issue.since).total_seconds() if issue.since else 0.0
    return _RANK.get(issue.category, len(_RANK)), issue.status, issue.since is None, -age, issue.key


_KEY = re.compile(r"^(.*?)-(\d+)$")


def key_order(issue: Issue) -> tuple:
    """DEMO-9 before DEMO-10: the project, then the number."""
    m = _KEY.match(issue.key)
    return (m[1].casefold(), int(m[2]), issue.key) if m else (issue.key.casefold(), -1, issue.key)


def columns(repos: Repos, now: datetime) -> Columns:
    """The sprint's sortable columns, left to right. Status, the default, is today's order: category (to do, in
    progress, done), status name, longest in status first."""
    return Columns((
        Column("key", "key", key=key_order),
        Column("priority", PRIORITY_LABEL, desc=True, key=lambda i: priority_rank(i.priority)),
        Column("status", "status"),
        Column("age", "age", desc=True,
               key=lambda i: (now - i.since).total_seconds() if i.since else None),
        Column("repo", "repo", key=lambda i: repo_sort_key(i.key, repos)),
        Column("summary", "summary", key=lambda i: i.summary.casefold()),
    ), "status")


DEFAULT = Sort("status")


def _sorted(issues: list[Issue], repos: Repos, sort: Sort, now: datetime) -> list[Issue]:
    base = sorted(issues, key=lambda i: _status_key(i, now))
    return columns(repos, now).sort_rows(base, sort)


def arrange(group: SprintGroup, repos: Repos, sort: Sort, by_repo: bool, now: datetime) -> list[Section]:
    """One sprint group's issues in display order, as sections (one per repo when grouped, the "unmapped: PROJECT"
    ones last)."""
    ordered = _sorted(group.issues, repos, sort, now)
    if not by_repo:
        return [Section(None, ordered)]
    buckets: dict[tuple[bool, str], list[Issue]] = {}
    for i in ordered:
        found = repo_of(i.key, repos)
        buckets.setdefault((found.unmapped, found.group), []).append(i)
    return [Section(name, buckets[(last, name)]) for last, name in sorted(buckets)]


def ordered_keys(view: SprintView | None, repos: Repos, sort: Sort, by_repo: bool,
                 now: datetime) -> list[str]:
    """Issue keys in the order the panel shows them, each once (an issue in two sprints keeps its first place)."""
    if view is None:
        return []
    keys = (i.key for g in view.groups for s in arrange(g, repos, sort, by_repo, now) for i in s.issues)
    return list(dict.fromkeys(keys))
