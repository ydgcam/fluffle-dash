"""Which repo a ticket belongs to: local repos holding a branch for its key (local branch names only, no API calls),
and resolve(), which combines those with the [project_repos] map."""

import asyncio
import re
from dataclasses import dataclass
from pathlib import Path

from glance.run import Runner, run
from glance.snapshot import SourceError

TIMEOUT = 5
CONCURRENCY = 8


async def _heads(repo: Path, runner: Runner, sem: asyncio.Semaphore) -> tuple[str, list[str]] | None:
    """The repo's local branch names (worktree branches included); None when git fails, since this is best-effort."""
    argv = ["git", "-C", str(repo), "for-each-ref", "--format=%(refname:short)", "refs/heads"]
    async with sem:
        try:
            done = await runner(argv, TIMEOUT)
        except SourceError:
            return None
    if done.rc != 0:
        return None
    return str(repo), [line.strip() for line in done.stdout.splitlines() if line.strip()]


async def fetch_branches(repos: list[Path], *, runner: Runner = run,
                         concurrency: int = CONCURRENCY) -> dict[str, list[str]]:
    """Repo path -> its local branch names; repos where git fails are left out."""
    sem = asyncio.Semaphore(concurrency)
    found = await asyncio.gather(*(_heads(r, runner, sem) for r in repos))
    return dict(f for f in found if f is not None)


def repo_paths_for(key: str, branches: dict[str, list[str]]) -> tuple[str, ...]:
    """Sorted paths of the repos with a branch naming `key` (any case, not inside a longer key)."""
    pattern = re.compile(rf"(?<![A-Za-z0-9]){re.escape(key)}(?![0-9])", re.IGNORECASE)
    return tuple(sorted(repo for repo, names in branches.items() if any(pattern.search(n) for n in names)))


def repos_for(key: str, branches: dict[str, list[str]]) -> tuple[str, ...]:
    """Sorted basenames of the repos with a branch naming `key` (any case, not inside a longer key)."""
    return tuple(sorted({Path(repo).name for repo in repo_paths_for(key, branches)}))


UNMAPPED = "unmapped"


def project_of(key: str) -> str:
    """DEMO-12 -> DEMO: the issue key's project, upper-cased."""
    return key.rsplit("-", 1)[0].upper()


@dataclass(frozen=True)
class TicketRepo:
    """Where a ticket belongs. `group` is what the sprint panel groups and sorts it under: the project's mapped repo
    ([project_repos]) when there is one, else its branch repo, else "unmapped: PROJECT". `branches` are the repos
    with a local branch for it, which may differ from the mapped repo."""

    group: str
    mapped: str | None
    branches: tuple[str, ...]

    @property
    def unmapped(self) -> bool:
        """Neither the map nor a branch says where it goes."""
        return self.mapped is None and not self.branches

    @property
    def elsewhere(self) -> tuple[str, ...]:
        """Branch repos other than the group's: the work is (also) somewhere else."""
        return tuple(r for r in self.branches if r != self.group)

    def cell(self) -> str:
        """The repo column: the group repo, then any other branch repo after an arrow (`repo-a ↗repo-c +1`)."""
        if self.unmapped:
            return "—"
        others = self.elsewhere
        if not others:
            return self.group
        return f"{self.group} ↗{others[0]}" + (f" +{len(others) - 1}" if len(others) > 1 else "")


def resolve(key: str, project_repos: dict[str, str], branch_repos: tuple[str, ...]) -> TicketRepo:
    """The one rule for a ticket's repo: the project map wins, then a branch (the first by name), then unmapped."""
    mapped = project_repos.get(project_of(key))
    branches = tuple(sorted(set(branch_repos)))
    group = mapped or (branches[0] if branches else f"{UNMAPPED}: {project_of(key)}")
    return TicketRepo(group, mapped, branches)


def repo_of(key: str, repos: dict[str, TicketRepo]) -> TicketRepo:
    """`repos[key]`, or the unmapped answer for a key it does not cover."""
    return repos.get(key) or resolve(key, {}, ())
