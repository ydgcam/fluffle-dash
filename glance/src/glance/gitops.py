"""Git operations on a repo's main checkout: pull, push, checkout, stash, gitclean and the reset behind a dirty
checkout.

Every call runs with GIT_TERMINAL_PROMPT=0 in a new session, so a needed credential becomes a git error rather than
a hang. Ref names always follow `--`, and no argv here forces anything or cleans untracked files.
"""

import os
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from glance.run import Completed
from glance.snapshot import SourceError
from glance.sources.worktrees import RepoTrees, parse_worktree_list
from glance.ticketclean import WorktreeStatus, parse_status

NETWORK_TIMEOUT = 60.0
LOCAL_TIMEOUT = 10.0
MID_OPERATION = (
    "git timed out; the repo may be mid-operation. Check git status (and remove .git/index.lock if git says "
    "another process is running)."
)

GitRunner = Callable[..., Awaitable[Completed]]


class GitFailed(Exception):
    """A git call failed; text is the full failure text (stderr, else stdout, else the exit code)."""

    def __init__(self, text: str, rc: int | None = None):
        super().__init__(text)
        self.text = text
        self.rc = rc  # None when git never exited (timeout, not installed)

    @property
    def silent_exit_1(self) -> bool:
        """Exit 1 with no output: `config --get` on an unset key, `symbolic-ref --quiet` on a detached HEAD."""
        return self.rc == 1 and self.text == "git exited 1"


def _failure_text(done: Completed) -> str:
    return done.stderr.strip() or done.stdout.strip() or f"git exited {done.rc}"


def _lines(text: str) -> list[str]:
    """Non-empty lines split on LF only: str.splitlines() also splits on U+2028, U+2029 and U+0085, which a ref
    name or path may contain."""
    return [line for line in text.split("\n") if line]


def _last_line(text: str) -> str:
    lines = [line.strip() for line in _lines(text) if line.strip()]
    return lines[-1] if lines else ""


async def git(
    runner: GitRunner,
    path: str,
    *args: str,
    network: bool = False,
    slow: bool = False,
    mutates: bool = False,
) -> Completed:
    """Run one git call. `network` (fetch, pull, push) and `slow` (local calls that rewrite the working tree) get
    NETWORK_TIMEOUT, the rest LOCAL_TIMEOUT. A timed-out `mutates` call may have left the repo mid-operation, and its
    error text says so."""
    argv = ["git", "-C", path, *args]
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0"}
    timeout = NETWORK_TIMEOUT if network or slow else LOCAL_TIMEOUT
    try:
        done = await runner(argv, timeout, env=env, new_session=True)
    except SourceError as e:
        timed_out = str(e) == "git timed out"
        raise GitFailed(MID_OPERATION if timed_out and mutates else str(e)) from e
    if done.rc != 0:
        raise GitFailed(_failure_text(done), done.rc)
    return done


def main_checkout(repo: RepoTrees) -> str:
    """The main worktree's path, matched by resolved path against the repo root."""
    name = os.path.basename(os.path.normpath(repo.repo))
    if repo.error:
        raise GitFailed(f"{name}: {repo.error}")
    root = os.path.realpath(repo.repo)
    for row in repo.rows:
        if os.path.realpath(row.tree.path) != root:
            continue
        if row.tree.bare:
            raise GitFailed(f"{name}: bare repo")
        if row.error:
            raise GitFailed(f"{name}: {row.error}")
        return row.tree.path
    raise GitFailed(f"{name}: no main checkout")


async def pull(runner: GitRunner, path: str) -> str:
    done = await git(runner, path, "pull", "--ff-only", network=True, mutates=True)
    return _last_line(done.stdout)


@dataclass(frozen=True)
class PushPlan:
    branch: str
    remote: str
    remote_branch: str
    set_upstream: bool
    commits: int | None

    def describe(self) -> str:
        if self.set_upstream:
            detail = "new branch"
        elif self.commits is None:
            detail = "? commits"
        else:
            detail = f"{self.commits} commit{'' if self.commits == 1 else 's'}"
        return f"push {self.branch} → {self.remote}/{self.remote_branch} ({detail})"

    def command(self) -> list[str]:
        """The push argv after `git -C <path>`: what push() runs and what the confirm modal shows."""
        upstream = ["-u"] if self.set_upstream else []
        return ["push", *upstream, self.remote, "--", f"{self.branch}:{self.remote_branch}"]


async def _config(runner: GitRunner, path: str, key: str) -> str | None:
    try:
        done = await git(runner, path, "config", "--get", key)
    except GitFailed as e:
        if e.silent_exit_1:
            return None
        raise
    return done.stdout.strip() or None


async def plan_push(runner: GitRunner, path: str) -> PushPlan:
    try:
        branch = (await git(runner, path, "symbolic-ref", "--quiet", "--short", "HEAD")).stdout.strip()
    except GitFailed as e:
        if e.silent_exit_1:
            raise GitFailed("detached HEAD: nothing to push") from None
        raise
    if not branch:
        raise GitFailed("detached HEAD: nothing to push")
    remote = await _config(runner, path, f"branch.{branch}.remote")
    merge = await _config(runner, path, f"branch.{branch}.merge")
    if remote == ".":
        raise GitFailed("upstream is a local branch; not pushing")
    if bool(remote) != bool(merge):
        raise GitFailed(f"incomplete upstream config for {branch}")
    if not remote:
        remotes = _lines((await git(runner, path, "remote")).stdout)
        if "origin" not in remotes:
            raise GitFailed("no upstream and no origin remote")
        return PushPlan(branch, "origin", branch, True, None)
    try:
        commits: int | None = int((await git(runner, path, "rev-list", "--count", "@{u}..HEAD")).stdout.strip())
    except (GitFailed, ValueError):
        commits = None
    return PushPlan(branch, remote, merge.removeprefix("refs/heads/"), False, commits)


async def push(runner: GitRunner, path: str, plan: PushPlan) -> str:
    done = await git(runner, path, *plan.command(), network=True, mutates=True)
    return _last_line(done.stderr) or _last_line(done.stdout)


@dataclass(frozen=True)
class BranchChoice:
    name: str  # "origin/foo" when remote
    remote: bool


async def branch_choices(runner: GitRunner, path: str) -> list[BranchChoice]:
    """Local branches, then remote branches with no local branch of the same short name (no */HEAD)."""
    done = await git(runner, path, "for-each-ref", "--format=%(refname)", "refs/heads", "refs/remotes")
    local: list[str] = []
    remote: list[str] = []
    for ref in _lines(done.stdout):
        if ref.startswith("refs/heads/"):
            local.append(ref.removeprefix("refs/heads/"))
        elif ref.startswith("refs/remotes/"):
            name = ref.removeprefix("refs/remotes/")
            if "/" in name and not name.endswith("/HEAD"):
                remote.append(name)
    known = set(local)
    choices = [BranchChoice(name, False) for name in local]
    choices += [BranchChoice(name, True) for name in remote if name.partition("/")[2] not in known]
    return choices


async def dirty_files(runner: GitRunner, path: str) -> list[str]:
    """Paths with tracked changes; for a rename, the new path."""
    done = await git(runner, path, "status", "--porcelain=v2", "-uno")
    files: list[str] = []
    for line in _lines(done.stdout):
        if line.startswith("1 "):
            files.append(line.split(" ", 8)[8])
        elif line.startswith("2 "):
            files.append(line.split(" ", 9)[9].partition("\t")[0])
        elif line.startswith("u "):
            files.append(line.split(" ", 10)[10])
    return files


async def stash(runner: GitRunner, path: str, branch: str) -> str:
    message = f"glance: before switching to {branch}"
    await git(runner, path, "stash", "push", "-m", message, slow=True, mutates=True)
    return message


async def reset_hard(runner: GitRunner, path: str) -> None:
    """Discard tracked changes in the checkout. Reached only through the double-confirmed dirty checkout."""
    await git(runner, path, "reset", "--hard", slow=True, mutates=True)


async def checkout(runner: GitRunner, path: str, choice: BranchChoice) -> str:
    track = ["--track"] if choice.remote else []
    done = await git(runner, path, "switch", *track, "--", choice.name, slow=True, mutates=True)
    return _last_line(done.stderr) or _last_line(done.stdout)


@dataclass(frozen=True)
class GoneBranch:
    name: str
    unpushed: int | None  # commits on no remote; None when the count failed
    last: str | None  # last commit date (YYYY-MM-DD); None when unknown

    def describe(self) -> str:
        if self.unpushed is None:
            commits = "? commits on no remote"
        elif self.unpushed == 0:
            commits = "no unpushed commits"
        else:
            commits = f"{self.unpushed} commit{'' if self.unpushed == 1 else 's'} on no remote"
        return f"{self.name}  {commits} · last commit {self.last or 'unknown'}"


@dataclass(frozen=True)
class CleanPlan:
    delete: list[GoneBranch]
    skipped: list[tuple[str, str]]  # (name, "checked out in <path>")


async def _risk(runner: GitRunner, repo: str, name: str) -> GoneBranch:
    # Full ref so a tag of the same name can't win; trailing "--" so a same-named file can't make it ambiguous.
    ref = f"refs/heads/{name}"
    try:
        unpushed: int | None = int(
            (await git(runner, repo, "rev-list", "--count", ref, "--not", "--remotes", "--")).stdout.strip()
        )
    except (GitFailed, ValueError):
        unpushed = None
    try:
        last = (await git(runner, repo, "log", "-1", "--format=%cs", ref, "--")).stdout.strip() or None
    except GitFailed:
        last = None
    return GoneBranch(name, unpushed, last)


async def plan_clean(runner: GitRunner, repo: str) -> CleanPlan:
    """Local branches whose remote upstream is gone after `fetch --prune`; branches checked out in a worktree are
    skipped.

    Branches with no upstream are never candidates, and neither are branches tracking a local branch: git marks
    those `[gone]` too once the local branch is deleted, but nothing was ever pushed or merged.

    The risk line (unpushed count, last commit date) is only shown; a failed risk call gives None rather than dropping
    the branch.
    """
    await git(runner, repo, "fetch", "--prune", network=True, mutates=True)
    done = await git(
        runner, repo, "for-each-ref", "--format=%(refname)%00%(upstream)%00%(upstream:track)", "refs/heads",
    )
    candidates: list[str] = []
    for line in _lines(done.stdout):
        ref, sep, rest = line.partition("\0")
        upstream, sep2, track = rest.partition("\0")
        name = ref.removeprefix("refs/heads/")
        if (sep and sep2 and ref.startswith("refs/heads/") and name and upstream.startswith("refs/remotes/")
                and track == "[gone]"):
            candidates.append(name)
    trees = parse_worktree_list((await git(runner, repo, "worktree", "list", "--porcelain")).stdout)
    checked_out = {tree.branch: tree.path for tree in trees if tree.branch}
    delete: list[GoneBranch] = []
    skipped: list[tuple[str, str]] = []
    for name in candidates:
        if name in checked_out:
            skipped.append((name, f"checked out in {checked_out[name]}"))
        else:
            delete.append(await _risk(runner, repo, name))
    return CleanPlan(delete, skipped)


async def clean(runner: GitRunner, repo: str, branches: list[GoneBranch]) -> list[str]:
    """Delete each planned branch with `branch -D` in order; return "<name>: <failure text>" for each that failed.

    Takes GoneBranch rather than names so only branches that passed plan_clean's `[gone]` filter can get here.
    """
    failures: list[str] = []
    for branch in branches:
        try:
            await git(runner, repo, "branch", "-D", "--", branch.name, mutates=True)
        except GitFailed as e:
            failures.append(f"{branch.name}: {e.text}")
    return failures


async def worktree_status(runner: GitRunner, path: str) -> WorktreeStatus:
    """Changed, untracked and ignored entries of a worktree. Never raises: a failure lands in `error`."""
    try:
        done = await git(runner, path, "status", "--porcelain", "--ignored", "--untracked-files=normal")
    except GitFailed as e:
        return WorktreeStatus(0, 0, (), error=_last_line(e.text))
    return parse_status(done.stdout)


async def worktree_remove(runner: GitRunner, main: str, path: str) -> str:
    """Remove a worktree. Never forced: git refuses a dirty or locked one and that refusal is the safety net."""
    try:
        done = await git(runner, main, "worktree", "remove", "--", path, slow=True, mutates=True)
    except GitFailed as e:
        raise GitFailed(_last_line(e.text), e.rc) from e
    return _last_line(done.stderr) or _last_line(done.stdout)
