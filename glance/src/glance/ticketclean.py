"""Plan the cleanup of merged tickets: which containers, idle sessions and worktrees may be removed.

Pure and conservative: anything unknown, dirty, busy, locked or unmatched is skipped or blocked, never acted on.
"""

import os
import shlex
from dataclasses import dataclass

from fluffle.state import HELD

from glance import dockerops
from glance.sources.containers import Container
from glance.sources.sessions import Session
from glance.sources.worktrees import RepoTrees, real_worktrees, session_tree
from glance.sprint_flags import PullRequest, TicketPrs
from glance.ticketlink import TicketIndex, worktree_for

__all__ = ["Step", "TicketPlan", "WorktreeStatus", "candidates", "ordered_ignored", "parse_status", "plan"]


@dataclass(frozen=True)
class WorktreeStatus:
    changed: int
    untracked: int
    ignored: tuple[str, ...]
    error: str | None = None


@dataclass(frozen=True)
class Step:
    kind: str  # "container" | "session" | "worktree"
    label: str
    argv_text: str
    ref: object  # the Container, the Session, or (repo main path, worktree path)
    blocked: str | None


@dataclass(frozen=True)
class TicketPlan:
    key: str
    pr: str  # e.g. "PR #412 merged"
    steps: tuple[Step, ...]
    skipped: str | None  # why the whole ticket is skipped
    ignored: dict[str, tuple[str, ...]]  # worktree path -> gitignored paths its removal also deletes


def parse_status(text: str) -> WorktreeStatus:
    """Parse `git status --porcelain --ignored --untracked-files=normal` output."""
    changed = untracked = 0
    ignored: list[str] = []
    for line in text.split("\n"):
        if len(line) < 4:
            continue
        if line.startswith("?? "):
            untracked += 1
        elif line.startswith("!! "):
            ignored.append(line[3:])
        else:
            changed += 1
    return WorktreeStatus(changed, untracked, tuple(ignored))


def ordered_ignored(paths: tuple[str, ...]) -> list[str]:
    """`.claude/…` and `.env*` paths first, since losing them hurts most; each group sorted."""

    def precious(path: str) -> bool:
        return any(part == ".claude" or part.startswith(".env") for part in path.split("/"))

    return sorted(paths, key=lambda p: (not precious(p), p))


def _is_main(repo: RepoTrees, path: str) -> bool:
    return os.path.realpath(path) == os.path.realpath(repo.repo)


def candidates(index: TicketIndex, prs: TicketPrs, repos: list[RepoTrees]) -> dict[str, list[tuple[str, str]]]:
    """Ticket key -> [(main checkout, worktree)] for worktrees whose own branch's PRs are merged, none open.

    Only PRs of this repo (slug equals the repo directory name, any case) whose source branch equals the
    worktree's branch count. A key the PR poll did not cover is unknown.
    """
    found: dict[str, list[tuple[str, str]]] = {}
    for repo in repos:
        if repo.error:
            continue
        main = next((row.tree.path for row in repo.rows if _is_main(repo, row.tree.path)), None)
        if main is None:
            continue
        for row in repo.rows:
            tree = row.tree
            key = index.of_worktree.get(tree.path)
            if key is None or key not in prs.keys or not tree.branch or tree.bare or _is_main(repo, tree.path):
                continue
            own = _own_prs(prs, repo, tree.branch)
            if any(p.state == "OPEN" for p in own) or not any(p.state == "MERGED" for p in own):
                continue
            found.setdefault(key, []).append((main, tree.path))
    return found


def _own_prs(prs: TicketPrs, repo: RepoTrees, branch: str | None) -> list[PullRequest]:
    """The PRs whose source is exactly this branch in this repo; a repo that does not match fails closed."""
    slug = os.path.basename(os.path.normpath(repo.repo)).lower()
    return [p for p in prs.prs if p.branch == branch and p.repo.rpartition("/")[2].lower() == slug]


def _pr_text(worktrees: list[tuple[str, str]], prs: TicketPrs, repos: list[RepoTrees]) -> str:
    ids = sorted({
        p.id
        for repo in repos
        for row in repo.rows
        if any(row.tree.path == path for _, path in worktrees)
        for p in _own_prs(prs, repo, row.tree.branch)
        if p.state == "MERGED"
    })
    if not ids:
        return ""
    return f"PR #{ids[0]} merged" if len(ids) == 1 else "PRs " + ", ".join(f"#{i}" for i in ids) + " merged"


def _unsafe(worktrees: list[tuple[str, str]], statuses: dict[str, WorktreeStatus]) -> str | None:
    for _, path in worktrees:
        name = os.path.basename(path)
        status = statuses.get(path)
        if status is None:
            return f"status unknown: {name}"
        if status.error:
            return f"status unknown: {name}: {status.error}"
        if status.changed or status.untracked:
            return f"{name}: {status.changed} changed, {status.untracked} untracked"
    return None


def _owner(cwd: str | None, all_trees: list[str], mine: dict[str, str]) -> str | None:
    """The candidate worktree a path belongs to, or None when it sits in another (or no) worktree.

    `all_trees` is every worktree of every repo, so a nested worktree that is not a candidate wins by depth.
    """
    deepest = worktree_for(cwd, all_trees) if cwd else None
    return mine.get(os.path.normpath(deepest)) if deepest else None


def _container_step(container: Container) -> Step:
    try:
        argv_text = shlex.join(dockerops.container_command("rm", container).argv)
        blocked = None
    except dockerops.OpError as e:
        argv_text, blocked = "", str(e)
    return Step("container", container.name, argv_text, container, blocked)


def _session_block(session: Session) -> str | None:
    if session.kind == "background":
        return "background agent"
    if session.kind != "interactive":
        return f"{session.kind} session"
    if session.state is not None and session.state.kind == HELD:
        return "session held"
    return None if session.activity == "idle" else f"session {session.activity}"


def plan(
    cands: dict[str, list[tuple[str, str]]],
    statuses: dict[str, WorktreeStatus],
    index: TicketIndex,
    sessions: list[Session],
    containers: list[Container],
    prs: TicketPrs,
    repos: list[RepoTrees],
) -> list[TicketPlan]:
    """One TicketPlan per candidate ticket: containers, then sessions, then worktrees, each blocked or runnable.

    `prs` words the "PR #n merged" line; `repos` supplies the locked worktrees and the full worktree list.
    """
    locked = {row.tree.path for repo in repos for row in repo.rows if row.tree.locked is not None}
    all_trees = [row.tree.path for repo in repos for row in repo.rows]
    real = real_worktrees(all_trees)
    plans = []
    for key in sorted(cands):
        worktrees = cands[key]
        pr = _pr_text(worktrees, prs, repos)
        skipped = _unsafe(worktrees, statuses)
        if skipped:
            plans.append(TicketPlan(key, pr, (), skipped, {}))
            continue
        mine = {os.path.normpath(path): path for _, path in worktrees}

        container_steps = []
        session_steps: list[Step] = []
        blocked_trees: dict[str, str] = {}
        for container in containers:
            tree = _owner(container.wt_worktree, all_trees, mine)
            if tree is None:
                continue
            step = _container_step(container)
            if step.blocked:
                blocked_trees.setdefault(tree, f"container can't be removed: {step.blocked}")
            container_steps.append(step)
        for session in sessions:
            # Where it works now or where it launched: start-ticket sessions launch in the main clone.
            working = session_tree(session, all_trees, real)
            tree = (mine.get(working) if working else None) or _owner(session.cwd, all_trees, mine)
            if tree is None:
                continue
            blocked = _session_block(session)
            if blocked:
                blocked_trees.setdefault(tree, f"{blocked} in worktree")
            label = session.name or session.session_id[:8]
            session_steps.append(Step("session", label, f"kill session {label} (pid {session.pid})", session, blocked))
        tree_steps = []
        for main, path in worktrees:
            blocked = "locked" if path in locked else blocked_trees.get(path)
            argv_text = shlex.join(["git", "-C", main, "worktree", "remove", "--", path])
            tree_steps.append(Step("worktree", os.path.basename(path), argv_text, (main, path), blocked))
        ignored = {path: statuses[path].ignored for _, path in worktrees if statuses[path].ignored}
        plans.append(TicketPlan(key, pr, (*container_steps, *session_steps, *tree_steps), None, ignored))
    return plans
