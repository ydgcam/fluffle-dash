from pathlib import Path

from glance.run import Completed
from glance.snapshot import SourceError
from glance.sources.ticket_repos import fetch_branches, repos_for


def test_repos_for_matches_key_with_boundaries_and_case():
    branches = {
        "/src/zeta": ["feature/demo-12-login", "main"],
        "/src/alpha": ["DEMO-12", "DEMO-123-other"],
        "/src/beta": ["demo-123", "xdemo-12", "demo-120"],
    }
    assert repos_for("DEMO-12", branches) == ("alpha", "zeta")
    assert repos_for("DEMO-123", branches) == ("alpha", "beta")
    assert repos_for("DEMO-9", branches) == ()


def test_repos_for_dedupes_repo_with_several_branches():
    assert repos_for("DEMO-1", {"/src/app": ["DEMO-1-a", "DEMO-1-b"]}) == ("app",)


async def test_fetch_branches_lists_heads_and_skips_failures():
    calls = []

    async def runner(argv, timeout):
        calls.append(argv)
        repo = argv[2]
        if repo == "/src/broken":
            return Completed(128, "", "fatal: not a git repository")
        if repo == "/src/gone":
            raise SourceError("git timed out")
        return Completed(0, "main\nDEMO-1-x\n\n", "")

    out = await fetch_branches([Path("/src/app"), Path("/src/broken"), Path("/src/gone")], runner=runner)
    assert out == {"/src/app": ["main", "DEMO-1-x"]}
    assert calls[0] == ["git", "-C", "/src/app", "for-each-ref", "--format=%(refname:short)", "refs/heads"]
