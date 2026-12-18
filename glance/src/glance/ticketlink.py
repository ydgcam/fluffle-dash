"""Join worktrees, sessions, containers and review PRs to tickets by the key in a branch name."""

import os
import re
from dataclasses import dataclass, field

from glance.sources.containers import Container
from glance.sources.reviews import ReviewItem
from glance.sources.sessions import Session
from glance.sources.worktrees import RepoTrees, session_tree, worktree_for
from glance.sprint_flags import TicketPrs, title_names_key

__all__ = ["EMPTY", "TicketIndex", "build", "key_in_branch", "worktree_for"]

_KEY = re.compile(r"(?<![A-Za-z0-9])([A-Za-z][A-Za-z0-9]*-\d+)(?![0-9])")


def key_in_branch(branch: str | None) -> str | None:
    """The first ticket-shaped token in a branch name, upper-cased, or None.

    A version-like name ("v1-2") reads as a key too; that is harmless, since no PR or review matches it.
    """
    if not branch:
        return None
    match = _KEY.search(branch)
    return match.group(1).upper() if match else None


@dataclass(frozen=True)
class TicketIndex:
    worktrees: dict[str, tuple[str, ...]] = field(default_factory=dict)  # key -> worktree paths
    sessions: dict[str, tuple[str, ...]] = field(default_factory=dict)  # key -> session ids
    containers: dict[str, tuple[tuple[str, str], ...]] = field(default_factory=dict)  # key -> (engine, id)
    reviews: dict[str, tuple[tuple[str, int], ...]] = field(default_factory=dict)  # key -> (repo, PR id)
    of_worktree: dict[str, str] = field(default_factory=dict)
    of_session: dict[str, str] = field(default_factory=dict)
    of_container: dict[tuple[str, str], str] = field(default_factory=dict)


EMPTY = TicketIndex()


def _group(pairs: list[tuple[str, object]]) -> dict:
    grouped: dict[str, list] = {}
    for key, value in pairs:
        if value not in grouped.setdefault(key, []):
            grouped[key].append(value)
    return {key: tuple(values) for key, values in grouped.items()}


def build(
    repos: list[RepoTrees] | None,
    sessions: list[Session] | None,
    containers: list[Container] | None,
    reviews: list[ReviewItem] | None,
    prs: TicketPrs | None,
) -> TicketIndex:
    """Link everything that names a ticket; a source that is None (not loaded) contributes nothing."""
    tree_key: dict[str, str] = {}  # normalized worktree path -> key
    tree_path: dict[str, str] = {}  # normalized worktree path -> path as listed
    for repo in repos or []:
        for row in repo.rows:
            norm = os.path.normpath(row.tree.path)
            tree_path[norm] = row.tree.path
            key = key_in_branch(row.tree.branch)
            if key:
                tree_key[norm] = key

    def key_at(path: str | None) -> str | None:
        norm = worktree_for(path, tree_path) if path else None  # deepest over every worktree, keyed or not
        return tree_key.get(norm) if norm else None

    wt_pairs = [(key, tree_path[norm]) for norm, key in tree_key.items()]
    session_pairs = [(key, s.session_id) for s in sessions or []
                     if (norm := session_tree(s, tree_path)) and (key := tree_key.get(norm))]
    container_pairs = [(key, (c.engine, c.id)) for c in containers or [] if (key := key_at(c.wt_worktree))]

    pr_key = {(pr.repo, pr.id): key for pr in (prs.prs if prs else ()) if (key := key_in_branch(pr.branch))}
    known = {key for key, _ in wt_pairs + session_pairs + container_pairs} | set(pr_key.values())
    known |= set(prs.keys) if prs else set()
    review_pairs = []
    for item in reviews or []:
        key = pr_key.get((item.repo, item.pr_id))
        if key is None:
            key = next((k for k in sorted(known) if title_names_key(k, item.title)), None)
        if key:
            review_pairs.append((key, (item.repo, item.pr_id)))

    return TicketIndex(
        worktrees=_group(wt_pairs),
        sessions=_group(session_pairs),
        containers=_group(container_pairs),
        reviews=_group(review_pairs),
        of_worktree={path: key for key, path in wt_pairs},
        of_session={sid: key for key, sid in session_pairs},
        of_container={cid: key for key, cid in container_pairs},
    )
