import inspect
import os

import pytest

from glance import gitops
from glance.gitops import BranchChoice, GitFailed, PushPlan
from glance.run import Completed
from glance.snapshot import SourceError
from glance.sources.worktrees import RepoTrees, TreeRow, Worktree
from glance.ticketclean import WorktreeStatus

PATH = "/repos/shop"


def assert_safe(fake):
    for argv, _, kw in fake.calls:
        assert kw["env"]["GIT_TERMINAL_PROMPT"] == "0" and kw["new_session"] is True
        assert not {"--force", "-f", "--force-with-lease", "--discard-changes", "clean"} & set(argv)


def ok(stdout: str = "", stderr: str = "") -> Completed:
    return Completed(0, stdout, stderr)


def fail(stderr: str = "", stdout: str = "", rc: int = 1) -> Completed:
    return Completed(rc, stdout, stderr)


class FakeGit:
    """Maps an argv tail (after `git -C <path>`) to a Completed or an exception; records every call."""

    def __init__(self, responses: dict[tuple[str, ...], Completed | Exception] | None = None, path: str = PATH):
        self.responses = dict(responses or {})
        self.path = path
        self.calls: list[tuple[list[str], float, dict]] = []

    def tails(self) -> list[list[str]]:
        return [argv[3:] for argv, _, _ in self.calls]

    async def __call__(self, argv: list[str], timeout: float, **kwargs) -> Completed:
        self.calls.append((list(argv), timeout, kwargs))
        assert argv[:3] == ["git", "-C", self.path], argv
        tail = tuple(argv[3:])
        if tail not in self.responses:
            pytest.fail(f"unexpected git call: {list(tail)}")
        result = self.responses[tail]
        if isinstance(result, Exception):
            raise result
        return result


# --- git() ---


async def test_git_failed_text_falls_back():
    fake = FakeGit({
        ("a",): fail(stderr="fatal: one\nfatal: two\n", stdout="out"),
        ("b",): fail(stdout="only stdout\n"),
        ("c",): fail(),
    })
    with pytest.raises(GitFailed) as e:
        await gitops.git(fake, PATH, "a")
    assert e.value.text == "fatal: one\nfatal: two"
    with pytest.raises(GitFailed) as e:
        await gitops.git(fake, PATH, "b")
    assert e.value.text == "only stdout"
    with pytest.raises(GitFailed) as e:
        await gitops.git(fake, PATH, "c")
    assert e.value.text == "git exited 1"
    assert_safe(fake)


async def test_git_timeout_becomes_git_failed():
    fake = FakeGit({("status",): SourceError("git timed out")})
    with pytest.raises(GitFailed) as e:
        await gitops.git(fake, PATH, "status")
    assert e.value.text == "git timed out"
    assert_safe(fake)


async def test_git_env_keeps_environment_and_disables_prompt(monkeypatch):
    monkeypatch.setenv("GLANCE_TEST_MARKER", "kept")
    fake = FakeGit({("status",): ok()})
    await gitops.git(fake, PATH, "status")
    _, timeout, kw = fake.calls[0]
    assert timeout == gitops.LOCAL_TIMEOUT == 10.0
    assert kw["env"]["GLANCE_TEST_MARKER"] == "kept"
    assert kw["env"]["PATH"] == os.environ["PATH"]
    assert_safe(fake)


# --- main_checkout ---


def tree(path: str, bare: bool = False) -> Worktree:
    return Worktree(path, "abc123", None if bare else "main", False, bare, None, None)


def test_main_checkout_matches_realpath(tmp_path):
    real = tmp_path / "shop"
    real.mkdir()
    link = tmp_path / "shop-link"
    link.symlink_to(real)
    other = tmp_path / "shop-feature"
    repo = RepoTrees(str(link), [
        TreeRow(tree(str(other)), None, None),
        TreeRow(tree(str(real)), None, None),
    ], None)
    assert gitops.main_checkout(repo) == str(real)


def test_main_checkout_errors():
    missing = RepoTrees("/repos/repo-a", [TreeRow(tree("/repos/repo-a-wt"), None, None)], None)
    with pytest.raises(GitFailed) as e:
        gitops.main_checkout(missing)
    assert e.value.text == "repo-a: no main checkout"

    bare = RepoTrees("/repos/repo-a", [TreeRow(tree("/repos/repo-a", bare=True), None, None)], None)
    with pytest.raises(GitFailed) as e:
        gitops.main_checkout(bare)
    assert e.value.text == "repo-a: bare repo"

    errored = RepoTrees("/repos/repo-a", [TreeRow(tree("/repos/repo-a"), None, "git timed out")], None)
    with pytest.raises(GitFailed) as e:
        gitops.main_checkout(errored)
    assert e.value.text == "repo-a: git timed out"

    listing = RepoTrees("/repos/repo-a", [], "not a git repository")
    with pytest.raises(GitFailed) as e:
        gitops.main_checkout(listing)
    assert e.value.text == "repo-a: not a git repository"


# --- pull ---


async def test_pull_is_ff_only_and_network():
    fake = FakeGit({("pull", "--ff-only"): ok("Updating a1..b2\nFast-forward\n 1 file changed, 2 insertions(+)\n")})
    assert await gitops.pull(fake, PATH) == "1 file changed, 2 insertions(+)"
    argv, timeout, _ = fake.calls[0]
    assert argv[3:] == ["pull", "--ff-only"]
    assert timeout == gitops.NETWORK_TIMEOUT == 60.0
    assert_safe(fake)


async def test_pull_refusal_raises():
    fake = FakeGit({("pull", "--ff-only"): fail("fatal: Not possible to fast-forward, aborting.\n")})
    with pytest.raises(GitFailed) as e:
        await gitops.pull(fake, PATH)
    assert e.value.text == "fatal: Not possible to fast-forward, aborting."
    assert_safe(fake)


# --- push ---


def push_responses(branch="feature-x", remote: Completed | None = None, merge: Completed | None = None,
                   remotes="origin\n", count: Completed | None = None) -> dict:
    return {
        ("symbolic-ref", "--quiet", "--short", "HEAD"): ok(f"{branch}\n"),
        ("config", "--get", f"branch.{branch}.remote"): remote or ok("origin\n"),
        ("config", "--get", f"branch.{branch}.merge"): merge or ok(f"refs/heads/{branch}\n"),
        ("remote",): ok(remotes),
        ("rev-list", "--count", "@{u}..HEAD"): count or ok("3\n"),
    }


def test_push_plan_command_is_the_pinned_argv():
    assert PushPlan("feature-x", "origin", "feature-x", False, 2).command() == [
        "push", "origin", "--", "feature-x:feature-x",
    ]
    assert PushPlan("feat-y", "upstream", "main-y", True, None).command() == [
        "push", "-u", "upstream", "--", "feat-y:main-y",
    ]


async def test_push_plan_with_upstream():
    fake = FakeGit(push_responses())
    plan = await gitops.plan_push(fake, PATH)
    assert plan == PushPlan("feature-x", "origin", "feature-x", False, 3)
    assert plan.describe() == "push feature-x → origin/feature-x (3 commits)"
    assert_safe(fake)


async def test_push_plan_unknown_count():
    fake = FakeGit(push_responses(count=fail("fatal: no upstream")))
    plan = await gitops.plan_push(fake, PATH)
    assert plan.commits is None
    assert plan.describe() == "push feature-x → origin/feature-x (? commits)"
    assert_safe(fake)


async def test_push_plan_uses_configured_remote():
    fake = FakeGit(push_responses(remote=ok("upstream\n"), merge=ok("refs/heads/main-x\n")))
    plan = await gitops.plan_push(fake, PATH)
    assert (plan.remote, plan.remote_branch, plan.set_upstream) == ("upstream", "main-x", False)
    assert_safe(fake)


async def test_push_plan_local_upstream_is_error():
    fake = FakeGit(push_responses(remote=ok(".\n"), merge=ok("refs/heads/main\n")))
    with pytest.raises(GitFailed) as e:
        await gitops.plan_push(fake, PATH)
    assert e.value.text == "upstream is a local branch; not pushing"
    assert_safe(fake)


async def test_push_plan_no_upstream_uses_origin():
    fake = FakeGit({
        **push_responses(remote=fail(), merge=fail(), remotes="origin\nfork\n"),
        ("push", "-u", "origin", "--", "feature-x:feature-x"): ok(stderr="To example.com:shop.git\n * [new branch]\n"),
    })
    plan = await gitops.plan_push(fake, PATH)
    assert plan == PushPlan("feature-x", "origin", "feature-x", True, None)
    assert plan.describe() == "push feature-x → origin/feature-x (new branch)"
    assert await gitops.push(fake, PATH, plan) == "* [new branch]"
    assert fake.tails()[-1] == ["push", "-u", "origin", "--", "feature-x:feature-x"]
    assert_safe(fake)


async def test_push_plan_no_upstream_no_origin_is_error():
    fake = FakeGit(push_responses(remote=fail(), merge=fail(), remotes="fork\n"))
    with pytest.raises(GitFailed) as e:
        await gitops.plan_push(fake, PATH)
    assert e.value.text == "no upstream and no origin remote"
    assert_safe(fake)


async def test_push_plan_detached_is_error():
    fake = FakeGit({("symbolic-ref", "--quiet", "--short", "HEAD"): fail()})
    with pytest.raises(GitFailed) as e:
        await gitops.plan_push(fake, PATH)
    assert e.value.text == "detached HEAD: nothing to push"
    assert_safe(fake)


async def test_push_plan_config_timeout_propagates():
    fake = FakeGit(push_responses(remote=SourceError("git timed out")))
    with pytest.raises(GitFailed) as e:
        await gitops.plan_push(fake, PATH)
    assert e.value.text == "git timed out"
    assert ["remote"] not in fake.tails()
    assert_safe(fake)


async def test_push_plan_config_error_propagates():
    fake = FakeGit(push_responses(merge=fail("fatal: bad config line 3 in file .git/config", rc=128)))
    with pytest.raises(GitFailed) as e:
        await gitops.plan_push(fake, PATH)
    assert e.value.text == "fatal: bad config line 3 in file .git/config"
    assert_safe(fake)


async def test_push_plan_symbolic_ref_failure_propagates():
    fake = FakeGit({("symbolic-ref", "--quiet", "--short", "HEAD"): fail("fatal: not a git repository", rc=128)})
    with pytest.raises(GitFailed) as e:
        await gitops.plan_push(fake, PATH)
    assert e.value.text == "fatal: not a git repository"
    assert_safe(fake)


async def test_push_plan_remote_without_merge_is_error():
    fake = FakeGit(push_responses(merge=fail()))
    with pytest.raises(GitFailed) as e:
        await gitops.plan_push(fake, PATH)
    assert e.value.text == "incomplete upstream config for feature-x"
    assert ["remote"] not in fake.tails()
    assert_safe(fake)


async def test_push_pins_refspec():
    fake = FakeGit({("push", "origin", "--", "feature-x:main-x"): ok(stderr="To example.com:shop.git\n   a1..b2\n")})
    result = await gitops.push(fake, PATH, PushPlan("feature-x", "origin", "main-x", False, 1))
    assert result == "a1..b2"
    argv, timeout, _ = fake.calls[0]
    assert argv[3:] == ["push", "origin", "--", "feature-x:main-x"]
    assert timeout == 60.0
    assert_safe(fake)


# --- branches and status ---


async def test_branch_choices_local_then_remote_only():
    refs = "\n".join([
        "refs/heads/feat/x",
        "refs/heads/main",
        "refs/remotes/origin/HEAD",
        "refs/remotes/origin/foo",
        "refs/remotes/origin/main",
        "refs/remotes/origin/feat/y",
    ]) + "\n"
    fake = FakeGit({("for-each-ref", "--format=%(refname)", "refs/heads", "refs/remotes"): ok(refs)})
    assert await gitops.branch_choices(fake, PATH) == [
        BranchChoice("feat/x", False),
        BranchChoice("main", False),
        BranchChoice("origin/foo", True),
        BranchChoice("origin/feat/y", True),
    ]
    assert_safe(fake)


async def test_dirty_files_tracked_only_with_rename():
    status = "\n".join([
        "1 .M N... 100644 100644 100644 abc123 abc123 a.py",
        "2 R. N... 100644 100644 100644 abc123 def456 R100 new.py\told.py",
        "u UU N... 100644 100644 100644 100644 a1 b2 c3 both.py",
        "1 M. N... 100644 100644 100644 abc123 def456 dir/with space.py",
        "? untracked.py",
    ]) + "\n"
    fake = FakeGit({("status", "--porcelain=v2", "-uno"): ok(status)})
    assert await gitops.dirty_files(fake, PATH) == ["a.py", "new.py", "both.py", "dir/with space.py"]
    assert_safe(fake)


# --- stash, reset, checkout ---


async def test_stash_message_names_branch():
    tail = ("stash", "push", "-m", "glance: before switching to feat/x")
    fake = FakeGit({tail: ok("Saved working directory\n")})
    assert await gitops.stash(fake, PATH, "feat/x") == "glance: before switching to feat/x"
    assert fake.tails() == [list(tail)]
    assert_safe(fake)


async def test_reset_hard_argv():
    fake = FakeGit({("reset", "--hard"): ok("HEAD is now at a1 msg\n")})
    assert await gitops.reset_hard(fake, PATH) is None
    argv, timeout, _ = fake.calls[0]
    assert argv[3:] == ["reset", "--hard"]
    assert timeout == 60.0
    assert_safe(fake)


async def test_working_tree_rewrites_get_the_long_timeout():
    """switch, stash and reset --hard rewrite files; a 10s kill could leave a half-done checkout."""
    fake = FakeGit({
        ("switch", "--", "main"): ok(),
        ("stash", "push", "-m", "glance: before switching to main"): ok(),
        ("reset", "--hard"): ok(),
        ("status", "--porcelain=v2", "-uno"): ok(),
        ("for-each-ref", "--format=%(refname)", "refs/heads", "refs/remotes"): ok(),
    })
    await gitops.checkout(fake, PATH, BranchChoice("main", False))
    await gitops.stash(fake, PATH, "main")
    await gitops.reset_hard(fake, PATH)
    await gitops.dirty_files(fake, PATH)
    await gitops.branch_choices(fake, PATH)
    assert [t for _, t, _ in fake.calls] == [60.0, 60.0, 60.0, 10.0, 10.0]
    assert_safe(fake)


MID_OPERATION = (
    "git timed out; the repo may be mid-operation. Check git status (and remove .git/index.lock if git says "
    "another process is running)."
)


async def test_mutating_timeout_says_repo_may_be_mid_operation():
    timeout = SourceError("git timed out")
    plan = PushPlan("main", "origin", "main", False, 1)
    fake = FakeGit({
        ("switch", "--", "main"): timeout,
        ("stash", "push", "-m", "glance: before switching to main"): timeout,
        ("reset", "--hard"): timeout,
        ("pull", "--ff-only"): timeout,
        tuple(plan.command()): timeout,
        ("branch", "-D", "--", "old"): timeout,
        ("fetch", "--prune"): timeout,
    })
    calls = [
        gitops.checkout(fake, PATH, BranchChoice("main", False)),
        gitops.stash(fake, PATH, "main"),
        gitops.reset_hard(fake, PATH),
        gitops.pull(fake, PATH),
        gitops.push(fake, PATH, plan),
        gitops.plan_clean(fake, PATH),
    ]
    for call in calls:
        with pytest.raises(GitFailed) as e:
            await call
        assert e.value.text == MID_OPERATION
    assert await gitops.clean(fake, PATH, [gitops.GoneBranch("old", 0, None)]) == [f"old: {MID_OPERATION}"]
    assert_safe(fake)


async def test_read_only_timeout_stays_short():
    timeout = SourceError("git timed out")
    fake = FakeGit({
        ("status", "--porcelain=v2", "-uno"): timeout,
        ("for-each-ref", "--format=%(refname)", "refs/heads", "refs/remotes"): timeout,
        ("symbolic-ref", "--quiet", "--short", "HEAD"): timeout,
    })
    for call in (gitops.dirty_files(fake, PATH), gitops.branch_choices(fake, PATH), gitops.plan_push(fake, PATH)):
        with pytest.raises(GitFailed) as e:
            await call
        assert e.value.text == "git timed out"
    assert_safe(fake)


async def test_mutating_not_installed_keeps_its_text():
    fake = FakeGit({("pull", "--ff-only"): SourceError("git not installed", stop=True)})
    with pytest.raises(GitFailed) as e:
        await gitops.pull(fake, PATH)
    assert e.value.text == "git not installed"


def test_reset_only_in_reset_hard():
    assert inspect.getsource(gitops).count('"reset"') == 1


async def test_checkout_local_and_remote():
    fake = FakeGit({
        ("switch", "--", "main"): ok(),
        ("switch", "--track", "--", "origin/foo"): ok(),
    })
    await gitops.checkout(fake, PATH, BranchChoice("main", False))
    await gitops.checkout(fake, PATH, BranchChoice("origin/foo", True))
    assert fake.tails() == [["switch", "--", "main"], ["switch", "--track", "--", "origin/foo"]]
    assert_safe(fake)


async def test_checkout_passes_branch_after_dashdash():
    fake = FakeGit({("switch", "--", "-weird"): ok()})
    await gitops.checkout(fake, PATH, BranchChoice("-weird", False))
    tail = fake.tails()[0]
    assert tail.index("-weird") > tail.index("--")
    assert_safe(fake)


async def test_checkout_refusal_raises_with_stderr():
    stderr = "fatal: 'main' is already used by worktree at '/repos/shop-wt'\n"
    fake = FakeGit({("switch", "--", "main"): fail(stderr)})
    with pytest.raises(GitFailed) as e:
        await gitops.checkout(fake, PATH, BranchChoice("main", False))
    assert e.value.text == stderr.strip()
    assert_safe(fake)


# --- gitclean ---

FETCH = ("fetch", "--prune")
REFS = ("for-each-ref", "--format=%(refname)%00%(upstream)%00%(upstream:track)", "refs/heads")
TREES = ("worktree", "list", "--porcelain")


def porcelain(*trees: tuple[str, str]) -> str:
    return "".join(f"worktree {path}\nHEAD abc123\nbranch refs/heads/{branch}\n\n" for path, branch in trees)


def refs(*rows: tuple[str, ...]) -> str:
    """(name, track) rows, or (name, track, upstream); a tracked branch's upstream defaults to origin/<name>."""
    out = ""
    for name, track, *upstream in rows:
        up = upstream[0] if upstream else (f"refs/remotes/origin/{name}" if track else "")
        out += f"refs/heads/{name}\0{up}\0{track}\n"
    return out


def risk(name: str, count: Completed | Exception = None, last: Completed | Exception = None) -> dict:
    ref = f"refs/heads/{name}"
    return {
        ("rev-list", "--count", ref, "--not", "--remotes", "--"): count if count is not None else ok("0\n"),
        ("log", "-1", "--format=%cs", ref, "--"): last if last is not None else ok("2026-12-05\n"),
    }


async def test_clean_plan_only_gone_branches():
    fake = FakeGit({
        FETCH: ok(),
        REFS: ok(refs(("main", ""), ("ahead", "[ahead 1]"), ("behind", "[behind 2]"), ("old", "[gone]"))),
        TREES: ok(porcelain((PATH, "main"))),
        **risk("old"),
    })
    plan = await gitops.plan_clean(fake, PATH)
    assert plan == gitops.CleanPlan([gitops.GoneBranch("old", 0, "2026-12-05")], [])
    argv, timeout, _ = fake.calls[0]
    assert argv[3:] == list(FETCH) and timeout == 60.0
    assert all(t == 10.0 for _, t, _ in fake.calls[1:])
    assert fake.tails()[:3] == [list(FETCH), list(REFS), list(TREES)]
    assert_safe(fake)


async def test_clean_plan_skips_checked_out():
    fake = FakeGit({
        FETCH: ok(),
        REFS: ok(refs(("main", "[gone]"), ("feature-x", "[gone]"), ("old", "[gone]"))),
        TREES: ok(porcelain((PATH, "main"), ("/repos/shop-wt", "feature-x"))),
        **risk("old"),
    })
    plan = await gitops.plan_clean(fake, PATH)
    assert [b.name for b in plan.delete] == ["old"]
    assert plan.skipped == [
        ("main", f"checked out in {PATH}"),
        ("feature-x", "checked out in /repos/shop-wt"),
    ]
    assert fake.tails()[3:] == [
        ["rev-list", "--count", "refs/heads/old", "--not", "--remotes", "--"],
        ["log", "-1", "--format=%cs", "refs/heads/old", "--"],
    ]
    assert_safe(fake)


async def test_clean_plan_risk_line():
    fake = FakeGit({
        FETCH: ok(),
        REFS: ok(refs(("feature-x", "[gone]"))),
        TREES: ok(porcelain((PATH, "main"))),
        **risk("feature-x", ok("3\n"), ok("2026-12-05\n")),
    })
    plan = await gitops.plan_clean(fake, PATH)
    assert plan.delete == [gitops.GoneBranch("feature-x", 3, "2026-12-05")]
    assert plan.delete[0].describe() == "feature-x  3 commits on no remote · last commit 2026-12-05"
    assert gitops.GoneBranch("feature-x", 1, "2026-12-05").describe() == (
        "feature-x  1 commit on no remote · last commit 2026-12-05"
    )
    assert gitops.GoneBranch("feature-x", 0, "2026-12-05").describe() == (
        "feature-x  no unpushed commits · last commit 2026-12-05"
    )
    assert gitops.GoneBranch("feature-x", None, None).describe() == (
        "feature-x  ? commits on no remote · last commit unknown"
    )
    assert_safe(fake)


async def test_clean_plan_risk_failure_keeps_branch():
    fake = FakeGit({
        FETCH: ok(),
        REFS: ok(refs(("feature-x", "[gone]"), ("old", "[gone]"))),
        TREES: ok(porcelain((PATH, "main"))),
        **risk("feature-x", fail("fatal: bad revision"), SourceError("git timed out")),
        **risk("old", ok("not a number\n"), ok("\n")),
    })
    plan = await gitops.plan_clean(fake, PATH)
    assert plan.delete == [gitops.GoneBranch("feature-x", None, None), gitops.GoneBranch("old", None, None)]
    assert_safe(fake)


async def test_clean_plan_handles_slashes():
    fake = FakeGit({
        FETCH: ok(),
        REFS: ok(refs(("feat/x", "[gone]"))),
        TREES: ok(porcelain((PATH, "main"))),
        **risk("feat/x", ok("2\n")),
        ("branch", "-D", "--", "feat/x"): ok("Deleted branch feat/x (was abc123).\n"),
    })
    plan = await gitops.plan_clean(fake, PATH)
    assert plan.delete == [gitops.GoneBranch("feat/x", 2, "2026-12-05")]
    assert fake.tails()[3:] == [
        ["rev-list", "--count", "refs/heads/feat/x", "--not", "--remotes", "--"],
        ["log", "-1", "--format=%cs", "refs/heads/feat/x", "--"],
    ]
    assert await gitops.clean(fake, PATH, plan.delete) == []
    assert fake.tails()[-1] == ["branch", "-D", "--", "feat/x"]
    assert_safe(fake)


async def test_clean_plan_branch_sharing_tag_name():
    fake = FakeGit({
        FETCH: ok(),
        REFS: ok(refs(("v1", "[gone]"))),
        TREES: ok(porcelain((PATH, "main"))),
        **risk("v1", ok("1\n")),
        ("branch", "-D", "--", "v1"): ok("Deleted branch v1 (was abc123).\n"),
    })
    plan = await gitops.plan_clean(fake, PATH)
    assert plan.delete == [gitops.GoneBranch("v1", 1, "2026-12-05")]
    assert fake.tails()[3:] == [
        ["rev-list", "--count", "refs/heads/v1", "--not", "--remotes", "--"],
        ["log", "-1", "--format=%cs", "refs/heads/v1", "--"],
    ]
    assert await gitops.clean(fake, PATH, plan.delete) == []
    assert fake.tails()[-1] == ["branch", "-D", "--", "v1"]
    assert_safe(fake)


async def test_clean_plan_fetch_failure_raises():
    fake = FakeGit({FETCH: fail("fatal: could not read from remote repository")})
    with pytest.raises(GitFailed) as e:
        await gitops.plan_clean(fake, PATH)
    assert e.value.text == "fatal: could not read from remote repository"
    assert fake.tails() == [list(FETCH)]
    assert_safe(fake)


async def test_clean_deletes_with_dashdash_and_collects_failures():
    fake = FakeGit({
        ("branch", "-D", "--", "a"): ok("Deleted branch a (was abc123).\n"),
        ("branch", "-D", "--", "b"): fail("error: branch 'b' not found.\n"),
        ("branch", "-D", "--", "c"): ok("Deleted branch c (was def456).\n"),
    })
    failures = await gitops.clean(fake, PATH, [gitops.GoneBranch(name, 0, None) for name in ("a", "b", "c")])
    assert failures == ["b: error: branch 'b' not found."]
    assert fake.tails() == [["branch", "-D", "--", name] for name in ("a", "b", "c")]
    assert all(t == 10.0 for _, t, _ in fake.calls)
    assert_safe(fake)


async def test_clean_plan_ignores_non_gone_lines():
    stdout = (
        "refs/heads/both\0refs/remotes/origin/both\0[ahead 1, behind 2]\n"
        "refs/heads/nonul refs/remotes/origin/nonul [gone]\n"
        "refs/heads/onenul\0[gone]\n"
        "refs/remotes/origin/x\0refs/remotes/origin/x\0[gone]\n"
        "refs/tags/v1\0refs/remotes/origin/v1\0[gone]\n"
        "\n"
        "refs/heads/old\0refs/remotes/origin/old\0[gone]\n"
    )
    fake = FakeGit({FETCH: ok(), REFS: ok(stdout), TREES: ok(porcelain((PATH, "main"))), **risk("old")})
    plan = await gitops.plan_clean(fake, PATH)
    assert plan == gitops.CleanPlan([gitops.GoneBranch("old", 0, "2026-12-05")], [])
    assert_safe(fake)


async def test_clean_plan_local_upstream_is_never_gone():
    """`[gone]` also marks a branch tracking a deleted local branch (branch.<b>.remote=.); that one is kept."""
    fake = FakeGit({
        FETCH: ok(),
        REFS: ok(refs(("child", "[gone]", "refs/heads/base"), ("odd", "[gone]", "refs/tags/v1"), ("old", "[gone]"))),
        TREES: ok(porcelain((PATH, "main"))),
        **risk("old"),
    })
    plan = await gitops.plan_clean(fake, PATH)
    assert plan == gitops.CleanPlan([gitops.GoneBranch("old", 0, "2026-12-05")], [])
    assert ["rev-list", "--count", "refs/heads/child", "--not", "--remotes", "--"] not in fake.tails()
    assert_safe(fake)


async def test_clean_plan_unicode_line_separator_stays_in_name():
    odd = "x\u2028refs/heads/release"
    fake = FakeGit({
        FETCH: ok(),
        REFS: ok(refs((odd, "[gone]"), ("release", "[behind 1]"))),
        TREES: ok(porcelain((PATH, "main"))),
        **risk(odd),
    })
    plan = await gitops.plan_clean(fake, PATH)
    assert [b.name for b in plan.delete] == [odd]
    assert "release" not in [b.name for b in plan.delete]
    assert ["branch", "-D", "--", "release"] not in fake.tails()
    assert_safe(fake)


async def test_branch_choices_unicode_line_separator_stays_in_name():
    odd = "a\u2028refs/heads/b"
    fake = FakeGit({
        ("for-each-ref", "--format=%(refname)", "refs/heads", "refs/remotes"): ok(f"refs/heads/{odd}\n"),
    })
    assert await gitops.branch_choices(fake, PATH) == [BranchChoice(odd, False)]
    assert_safe(fake)


async def test_dirty_files_unicode_line_separator_stays_in_path():
    line = "1 .M N... 100644 100644 100644 aaa bbb dir/a\u2028b.txt"
    fake = FakeGit({("status", "--porcelain=v2", "-uno"): ok(f"{line}\n")})
    assert await gitops.dirty_files(fake, PATH) == ["dir/a\u2028b.txt"]
    assert_safe(fake)


# --- worktree_status / worktree_remove ---

WT = "/Users/example/trees/DEMO-1"
MAIN = "/Users/example/repos/shop"
STATUS_ARGS = ("status", "--porcelain", "--ignored", "--untracked-files=normal")


async def test_worktree_status_argv_and_parse():
    fake = FakeGit({STATUS_ARGS: ok(" M a.py\n?? b.txt\n!! node_modules/\n")}, path=WT)
    status = await gitops.worktree_status(fake, WT)
    assert fake.calls[0][0] == ["git", "-C", WT, *STATUS_ARGS]
    assert (status.changed, status.untracked, status.ignored, status.error) == (1, 1, ("node_modules/",), None)
    assert_safe(fake)


async def test_worktree_status_failure_is_captured_not_raised():
    fake = FakeGit({STATUS_ARGS: fail(stderr="fatal: not a git repository\nfatal: last line\n", rc=128)}, path=WT)
    assert await gitops.worktree_status(fake, WT) == WorktreeStatus(0, 0, (), error="fatal: last line")


async def test_worktree_status_timeout_is_captured():
    fake = FakeGit({STATUS_ARGS: SourceError("git timed out")}, path=WT)
    status = await gitops.worktree_status(fake, WT)
    assert status == WorktreeStatus(0, 0, (), error="git timed out")


async def test_worktree_remove_argv_and_never_forces():
    fake = FakeGit({("worktree", "remove", "--", WT): ok()}, path=MAIN)
    await gitops.worktree_remove(fake, MAIN, WT)
    argv, timeout, _ = fake.calls[0]
    assert argv == ["git", "-C", MAIN, "worktree", "remove", "--", WT]
    assert timeout == 60.0
    assert_safe(fake)


async def test_worktree_remove_never_forces():
    source = inspect.getsource(gitops.worktree_remove)
    assert "--force" not in source and '"-f"' not in source


async def test_worktree_remove_failure_raises_with_last_line():
    stderr = "error: x\nfatal: contains modified files\n"
    fake = FakeGit({("worktree", "remove", "--", WT): fail(stderr=stderr, rc=128)}, path=MAIN)
    with pytest.raises(GitFailed) as e:
        await gitops.worktree_remove(fake, MAIN, WT)
    assert e.value.text == "fatal: contains modified files" and e.value.rc == 128


async def test_worktree_remove_timeout_says_mid_operation():
    fake = FakeGit({("worktree", "remove", "--", WT): SourceError("git timed out")}, path=MAIN)
    with pytest.raises(GitFailed) as e:
        await gitops.worktree_remove(fake, MAIN, WT)
    assert e.value.text == MID_OPERATION
