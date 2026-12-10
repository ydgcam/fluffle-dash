import json
import multiprocessing
import os
import stat
import subprocess
from io import StringIO
from pathlib import Path

import pytest

from fluffle import trust


@pytest.fixture
def home(tmp_path, monkeypatch):
    h = (tmp_path / "home").resolve()
    for d in ("build", "personal", "elsewhere"):
        (h / d).mkdir(parents=True)
    monkeypatch.setenv("HOME", str(h))
    modes = tmp_path / "modes.toml"
    modes.write_text('[modes.a]\nroot = "~/build"\n\n[modes.b]\nroot = "~/personal"\n\n'
                     '[modes.c]\nroot = "~/elsewhere"\ntrust = false\n')
    monkeypatch.setenv("FLUFFLE_MODES", str(modes))
    cj = h / ".claude.json"
    cj.write_text(json.dumps({"numStartups": 7, "projects": {}}, indent=2))
    cj.chmod(0o600)
    return h


def cj_data(home: Path) -> dict:
    return json.loads((home / ".claude.json").read_text())


def set_projects(home: Path, projects: dict) -> None:
    data = cj_data(home)
    data["projects"] = projects
    (home / ".claude.json").write_text(json.dumps(data, indent=2))


def git_init(d: Path) -> Path:
    d.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q", str(d)], check=True)
    subprocess.run(["git", "-C", str(d), "-c", "user.email=t@t", "-c", "user.name=t",
                    "commit", "-q", "--allow-empty", "-m", "init"], check=True)
    return d


def test_default_roots_are_the_trusting_mode_roots(home):
    assert trust.default_roots() == (home / "build", home / "personal")


def test_no_modes_file_means_no_roots(home, tmp_path, monkeypatch):
    monkeypatch.setenv("FLUFFLE_MODES", str(tmp_path / "none.toml"))
    assert trust.default_roots() == ()
    repo = git_init(home / "personal" / "proj")
    assert trust.pretrust(repo, settle=0).status == trust.OUTSIDE_ROOTS
    assert str(repo) not in cj_data(home)["projects"]


def test_a_mode_with_trust_off_is_not_a_root(home):
    repo = git_init(home / "elsewhere" / "proj")
    assert trust.pretrust(repo, settle=0).status == trust.OUTSIDE_ROOTS


def test_empty_roots_means_none(home):
    repo = git_init(home / "personal" / "proj")
    assert trust.pretrust(repo, roots=(), settle=0).status == trust.OUTSIDE_ROOTS


def test_adds_flag_for_repo_under_root(home):
    repo = git_init(home / "personal" / "proj")
    r = trust.pretrust(repo, settle=0)
    assert (r.status, r.key) == (trust.ADDED, str(repo))
    assert cj_data(home)["projects"][str(repo)] == {"hasTrustDialogAccepted": True}
    assert cj_data(home)["numStartups"] == 7


def test_subdir_of_repo_keys_on_repo_root(home):
    repo = git_init(home / "build" / "svc")
    (repo / "src" / "deep").mkdir(parents=True)
    r = trust.pretrust(repo / "src" / "deep", settle=0)
    assert r.key == str(repo)


def test_worktree_keys_on_main_checkout(home):
    repo = git_init(home / "build" / "svc")
    wt = home / "build" / "svc-wt"
    subprocess.run(["git", "-C", str(repo), "worktree", "add", "-q", str(wt)], check=True)
    r = trust.pretrust(wt, settle=0)
    assert (r.status, r.key) == (trust.ADDED, str(repo))


def test_nested_clone_is_not_covered_by_trusted_parent_repo(home):
    outer = git_init(home / "build" / "outer")
    inner = git_init(outer / "vendor" / "inner")
    set_projects(home, {str(outer): {"hasTrustDialogAccepted": True}})
    r = trust.pretrust(inner, settle=0)
    assert (r.status, r.key) == (trust.ADDED, str(inner))


def test_nested_repo_under_trusted_plain_root_still_gets_its_own_entry(home):
    set_projects(home, {str(home / "personal"): {"hasTrustDialogAccepted": True}})
    repo = git_init(home / "personal" / "new")
    assert trust.pretrust(repo, settle=0).status == trust.ADDED


def test_plain_dir_under_trusted_parent_is_already_trusted(home):
    set_projects(home, {str(home / "personal"): {"hasTrustDialogAccepted": True}})
    d = home / "personal" / "notes" / "x"
    d.mkdir(parents=True)
    before = (home / ".claude.json").read_bytes()
    r = trust.pretrust(d, settle=0)
    assert r.status == trust.ALREADY
    assert (home / ".claude.json").read_bytes() == before


def test_home_trust_does_not_count_as_parent(home):
    set_projects(home, {str(home): {"hasTrustDialogAccepted": True}})
    d = home / "personal" / "plain"
    d.mkdir()
    assert trust.pretrust(d, settle=0).status == trust.ADDED


def test_already_trusted_repo_is_not_rewritten(home):
    repo = git_init(home / "build" / "svc")
    set_projects(home, {str(repo): {"hasTrustDialogAccepted": True}})
    before = (home / ".claude.json").read_bytes()
    assert trust.pretrust(repo, settle=0).status == trust.ALREADY
    assert (home / ".claude.json").read_bytes() == before


def test_declined_entry_is_left_alone(home):
    repo = git_init(home / "build" / "svc")
    set_projects(home, {str(repo): {"hasTrustDialogAccepted": False, "allowedTools": []}})
    before = (home / ".claude.json").read_bytes()
    r = trust.pretrust(repo, settle=0)
    assert r.status == trust.DECLINED and not r.ok
    assert (home / ".claude.json").read_bytes() == before


def test_other_keys_in_entry_are_kept(home):
    repo = git_init(home / "build" / "svc")
    set_projects(home, {str(repo): {"allowedTools": ["Bash(ls)"], "lastCost": 1.5}})
    trust.pretrust(repo, settle=0)
    assert cj_data(home)["projects"][str(repo)] == {
        "allowedTools": ["Bash(ls)"], "lastCost": 1.5, "hasTrustDialogAccepted": True,
    }


def test_home_is_refused(home):
    r = trust.pretrust(home, roots=[home], settle=0)
    assert r.status == trust.HOME
    assert cj_data(home)["projects"] == {}


def test_outside_roots_is_refused(home):
    r = trust.pretrust(home / "elsewhere", settle=0)
    assert r.status == trust.OUTSIDE_ROOTS
    assert cj_data(home)["projects"] == {}


def test_symlink_cannot_escape_roots(home):
    (home / "personal" / "link").symlink_to(home / "elsewhere")
    r = trust.pretrust(home / "personal" / "link", settle=0)
    assert (r.status, r.key) == (trust.OUTSIDE_ROOTS, str(home / "elsewhere"))


def test_sibling_with_root_prefix_is_outside(home):
    (home / "personal-old").mkdir()
    assert trust.pretrust(home / "personal-old", settle=0).status == trust.OUTSIDE_ROOTS


def test_missing_dir_is_an_error(home):
    assert trust.pretrust(home / "personal" / "nope", settle=0).status == trust.ERROR


@pytest.mark.parametrize("content", ["not json", "[]", '{"projects": []}', '{"other": 1}'])
def test_unexpected_shape_writes_nothing(home, content):
    (home / ".claude.json").write_text(content)
    r = trust.pretrust(git_init(home / "build" / "svc"), settle=0)
    assert r.status == trust.UNEXPECTED_SHAPE
    assert (home / ".claude.json").read_text() == content


def test_non_object_entry_is_unexpected_shape(home):
    repo = git_init(home / "build" / "svc")
    set_projects(home, {str(repo): True})
    assert trust.pretrust(repo, settle=0).status == trust.UNEXPECTED_SHAPE


def test_file_mode_is_kept(home):
    trust.pretrust(git_init(home / "build" / "svc"), settle=0)
    assert stat.S_IMODE((home / ".claude.json").stat().st_mode) == 0o600
    assert not [p for p in home.iterdir() if ".fluffle-" in p.name]


def test_dry_run_writes_nothing(home):
    before = (home / ".claude.json").read_bytes()
    r = trust.pretrust(git_init(home / "build" / "svc"), dry_run=True, settle=0)
    assert r.status == trust.WOULD_ADD and r.ok
    assert (home / ".claude.json").read_bytes() == before


def test_clobbered_write_is_retried(home, monkeypatch):
    repo = git_init(home / "build" / "svc")
    path = home / ".claude.json"
    real = trust._replace_if_unchanged
    calls = []

    def replace_then_clobber(p, data, stamp):
        calls.append(1)
        ok = real(p, data, stamp)
        if len(calls) == 1:  # a session saves its stale in-memory copy right after us
            path.write_text(json.dumps({"numStartups": 8, "projects": {}}, indent=2))
        return ok

    monkeypatch.setattr(trust, "_replace_if_unchanged", replace_then_clobber)
    r = trust.pretrust(repo, settle=0)
    assert r.status == trust.ADDED and len(calls) == 2
    assert cj_data(home)["numStartups"] == 8


def test_change_between_read_and_write_is_not_clobbered(home, monkeypatch):
    repo = git_init(home / "build" / "svc")
    path = home / ".claude.json"
    real = trust._replace_if_unchanged
    calls = []

    def concurrent_writer(p, data, stamp):
        calls.append(1)
        if len(calls) == 1:  # a session writes after we read, before we rename
            path.write_text(json.dumps({"numStartups": 9, "projects": {}, "x": 1}, indent=2))
        return real(p, data, stamp)

    monkeypatch.setattr(trust, "_replace_if_unchanged", concurrent_writer)
    assert trust.pretrust(repo, settle=0).status == trust.ADDED
    data = cj_data(home)
    assert data["x"] == 1 and data["numStartups"] == 9
    assert data["projects"][str(repo)]["hasTrustDialogAccepted"] is True


def test_gives_up_when_always_clobbered(home, monkeypatch):
    repo = git_init(home / "build" / "svc")
    path = home / ".claude.json"
    real = trust._replace_if_unchanged

    def always_clobbered(p, data, stamp):
        ok = real(p, data, stamp)
        path.write_text(json.dumps({"projects": {}}))
        return ok

    monkeypatch.setattr(trust, "_replace_if_unchanged", always_clobbered)
    assert trust.pretrust(repo, settle=0).status == trust.ERROR


def _worker(home: str, repo: str, q) -> None:
    os.environ["HOME"] = home
    q.put(trust.pretrust(repo, settle=0).status)


def test_concurrent_writers_both_survive(home):
    repos = [git_init(home / "build" / f"svc{i}") for i in range(4)]
    ctx = multiprocessing.get_context("spawn")
    q = ctx.Queue()
    procs = [ctx.Process(target=_worker, args=(str(home), str(r), q)) for r in repos]
    for p in procs:
        p.start()
    for p in procs:
        p.join(30)
    assert sorted(q.get(timeout=5) for _ in procs) == [trust.ADDED] * 4
    projects = cj_data(home)["projects"]
    assert all(projects[str(r)]["hasTrustDialogAccepted"] is True for r in repos)


def test_cli_exit_codes(home):
    repo = git_init(home / "build" / "svc")
    out = StringIO()
    assert trust.main([str(repo)], stdout=out) == 0
    assert out.getvalue() == f"added {repo}\n"
    out = StringIO()
    assert trust.main([str(home / "elsewhere")], stdout=out) == 1
    assert out.getvalue().startswith("outside_roots ")
