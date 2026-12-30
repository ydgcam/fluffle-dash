"""Git repos under configured roots, their worktrees and status."""

import asyncio
import fnmatch
import os
from collections.abc import Iterable
from dataclasses import dataclass, replace
from pathlib import Path

from glance.run import Runner, run
from glance.snapshot import SourceError
from glance.sources.sessions import Session

TIMEOUT = 5
ERROR_MAX = 80


@dataclass(frozen=True)
class Worktree:
    path: str
    head: str | None
    branch: str | None
    detached: bool
    bare: bool
    locked: str | None
    prunable: str | None


@dataclass(frozen=True)
class TreeStatus:
    changed: int
    ahead: int | None
    behind: int | None
    untracked: int | None = None  # None when the scan ran with -uno


@dataclass(frozen=True)
class TreeRow:
    tree: Worktree
    status: TreeStatus | None
    error: str | None


@dataclass(frozen=True)
class RepoTrees:
    repo: str
    rows: list[TreeRow]
    error: str | None
    local_branches: int | None = None
    remote_branches: int | None = None


def _parse_block(lines: list[str]) -> Worktree:
    path = ""
    head = branch = locked = prunable = None
    detached = bare = False
    for line in lines:
        key, _, value = line.partition(" ")
        if key == "worktree":
            path = value
        elif key == "HEAD":
            head = value
        elif key == "branch":
            branch = value.removeprefix("refs/heads/")
        elif key == "detached":
            detached = True
        elif key == "bare":
            bare = True
        elif key == "locked":
            locked = value
        elif key == "prunable":
            prunable = value
    return Worktree(path, head, branch, detached, bare, locked, prunable)


def parse_worktree_list(text: str) -> list[Worktree]:
    """Parse `git worktree list --porcelain` (blocks separated by blank lines)."""
    trees: list[Worktree] = []
    block: list[str] = []
    for line in [*text.split("\n"), ""]:  # LF only: splitlines() also splits on U+2028/U+2029/U+0085
        if line.strip():
            block.append(line)
        elif block:
            trees.append(_parse_block(block))
            block = []
    return trees


def parse_status_v2(text: str) -> TreeStatus:
    """Count tracked changes and untracked files; read ahead/behind from `status --porcelain=v2 --branch`."""
    changed = untracked = 0
    ahead = behind = None
    for line in text.split("\n"):
        if line.startswith(("1 ", "2 ", "u ")):
            changed += 1
        elif line.startswith("? "):
            untracked += 1
        elif line.startswith("# branch.ab "):
            parts = line.split()
            try:
                ahead, behind = int(parts[2]), abs(int(parts[3]))
            except (IndexError, ValueError):
                pass
    return TreeStatus(changed, ahead, behind, untracked)


def parse_branch_counts(text: str) -> tuple[int, int]:
    """Count local and remote branches from `git for-each-ref --format=%(refname) refs/heads refs/remotes`."""
    local = remote = 0
    for line in text.split("\n"):
        ref = line.strip()
        if ref.startswith("refs/heads/"):
            local += 1
        elif ref.startswith("refs/remotes/") and ref.count("/") >= 3 and not ref.endswith("/HEAD"):
            remote += 1
    return local, remote


def _tilde(path: Path) -> str:
    home = os.path.expanduser("~")
    s = str(path)
    if s == home:
        return "~"
    if s.startswith(home + os.sep):
        return "~" + s[len(home):]
    return s


def discover_repos(roots: list[Path], exclude: list[str]) -> list[Path]:
    """Each root with a .git directory, plus its direct children that have one."""
    found: set[Path] = set()
    for root in roots:
        if not root.is_dir():
            continue
        candidates = [root]
        try:
            candidates += [p for p in root.iterdir() if p.is_dir()]
        except OSError:
            pass
        for p in candidates:
            if (p / ".git").is_dir():
                found.add(p)
    return sorted(
        p for p in found
        if not any(fnmatch.fnmatch(_tilde(p), pattern) for pattern in exclude)
    )


async def default_roots(runner: Runner = run) -> list[Path]:
    """Union of repo_roots across ticket profiles; [] on any failure."""
    try:
        listed = await runner(["ticket-profile", "list"], TIMEOUT)
        if listed.rc != 0:
            return []
        roots: list[Path] = []
        for name in listed.stdout.split():
            got = await runner(["ticket-profile", "get", name, "repo_roots"], TIMEOUT)
            if got.rc != 0:
                continue
            for token in got.stdout.split():
                path = Path(os.path.expanduser(token))
                if path not in roots:
                    roots.append(path)
        return roots
    except SourceError:
        return []


def _first_line(text: str) -> str:
    lines = text.strip().splitlines()
    return (lines[0] if lines else "")[:ERROR_MAX]


async def _status(tree: Worktree, untracked: bool, runner: Runner, sem: asyncio.Semaphore) -> TreeRow:
    if tree.prunable is not None or tree.bare:
        return TreeRow(tree, None, None)
    argv = ["git", "-C", tree.path, "status", "--porcelain=v2", "--branch"]
    if not untracked:
        argv.append("-uno")
    async with sem:
        try:
            done = await runner(argv, TIMEOUT)
        except SourceError as e:
            msg = str(e)
            return TreeRow(tree, None, "timed out" if msg.endswith("timed out") else msg[:ERROR_MAX])
    if done.rc != 0:
        return TreeRow(tree, None, _first_line(done.stderr) or f"git exited {done.rc}")
    status = parse_status_v2(done.stdout)
    if not untracked:
        status = replace(status, untracked=None)  # -uno: git did not look, so the count is unknown
    return TreeRow(tree, status, None)


async def _branch_counts(repo: Path, runner: Runner, sem: asyncio.Semaphore) -> tuple[int, int] | None:
    argv = ["git", "-C", str(repo), "for-each-ref", "--format=%(refname)", "refs/heads", "refs/remotes"]
    async with sem:
        try:
            done = await runner(argv, TIMEOUT)
        except SourceError:
            return None
    if done.rc != 0:
        return None
    return parse_branch_counts(done.stdout)


async def _repo(repo: Path, untracked: bool, runner: Runner, sem: asyncio.Semaphore) -> RepoTrees:
    try:
        listed = await runner(["git", "-C", str(repo), "worktree", "list", "--porcelain"], TIMEOUT)
    except SourceError as e:
        return RepoTrees(str(repo), [], str(e)[:ERROR_MAX])
    if listed.rc != 0:
        return RepoTrees(str(repo), [], _first_line(listed.stderr) or f"git exited {listed.rc}")
    trees = parse_worktree_list(listed.stdout)
    rows, counts = await asyncio.gather(
        asyncio.gather(*(_status(t, untracked, runner, sem) for t in trees)),
        _branch_counts(repo, runner, sem),
    )
    local, remote = counts if counts else (None, None)
    return RepoTrees(str(repo), list(rows), None, local, remote)


async def fetch_worktrees(
    repos: list[Path],
    *,
    untracked: bool,
    runner: Runner = run,
    concurrency: int = 8,
) -> list[RepoTrees]:
    """List worktrees and status for each repo; status calls share a bounded pool."""
    sem = asyncio.Semaphore(concurrency)
    return list(await asyncio.gather(*(_repo(r, untracked, runner, sem) for r in repos)))


def worktree_for(path: str, worktree_paths: Iterable[str]) -> str | None:
    """The deepest worktree path (normalized) at or above `path`, or None."""
    target = os.path.normpath(path)
    best = None
    for tree in worktree_paths:
        norm = os.path.normpath(tree)
        if target == norm or target.startswith(norm.rstrip(os.sep) + os.sep):
            if best is None or len(norm) > len(best):
                best = norm
    return best


def real_worktrees(worktree_paths: Iterable[str]) -> dict[str, str]:
    """Each listed worktree path, normalized, mapped to its real path. Build it once per refresh and pass it to
    session_tree for every session, rather than resolving symlinks per session."""
    return {os.path.normpath(tree): os.path.realpath(tree) for tree in worktree_paths}


def _real_worktree_for(path: str, real: dict[str, str]) -> str | None:
    """worktree_for, comparing real paths on both sides (a worksite's tree is a real path; a worktree may be listed
    through a symlink); the deepest match is returned normalized as listed. `real` is from real_worktrees."""
    target = os.path.realpath(path)
    best = None
    for norm, tree in real.items():
        if target == tree or target.startswith(tree.rstrip(os.sep) + os.sep):
            if best is None or len(tree) > len(real[best]):
                best = norm
    return best


def session_tree(session: Session, worktree_paths: Iterable[str], real: dict[str, str] | None = None) -> str | None:
    """The worktree (normalized as listed, deepest) holding the checkout a session works in now (its worksite's tree,
    compared by real path), or None.

    A session with nothing resolved (no worksite yet, or one from no evidence at all) falls back to its launch
    directory. A session with a worksite but no tree (a declared ticket with no checkout on it yet) is in none: its
    launch directory is the main clone, which sits on some other ticket's branch. `real` is real_worktrees of
    `worktree_paths`, when the caller has built it already.
    """
    trees = list(worktree_paths)
    site = session.worksite
    if site is not None and site.tree:
        return _real_worktree_for(site.tree, real if real is not None else real_worktrees(trees))
    if site is None or site.source == "none":
        return worktree_for(session.cwd, trees) if session.cwd else None
    return None


def session_counts(repos: list[RepoTrees], sessions: list[Session]) -> dict[str, int]:
    """Worktree path -> live sessions at or below it; the deepest worktree wins."""
    trees = {
        os.path.normpath(row.tree.path): row.tree.path
        for repo in repos
        for row in repo.rows
    }
    real = real_worktrees(trees)
    counts: dict[str, int] = {}
    for s in sessions:
        best = session_tree(s, trees, real)
        if best is not None:
            key = trees[best]
            counts[key] = counts.get(key, 0) + 1
    return counts
