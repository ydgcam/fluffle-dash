import json
import subprocess
from pathlib import Path

import pytest

from fluffle import orphans

FIX = Path(__file__).parent / "fixtures" / "compat"
SID = "11111111-1111-4111-8111-111111111111"


def _row(sid, pid=1, started=1.0, cwd="/work/app", **over):
    return {"sessionId": sid, "pid": pid, "cwd": cwd, "name": f"n-{sid}", "kind": "interactive", "status": "idle",
            "state": "", "activity": "idle", "startedAt": started, "id": "", **over}


def _payloads():
    rows = [_row("s1"), _row("s2"), _row("b0"), _row("s9", started=5.0), _row("s8", started=3.0),
            _row("bg", pid=None, kind="background")]
    removed = [{"fluffle_id": 1, "session_id": "s9"}]
    state = {"fluffles": [{"id": 1, "name": "web", "created": 1.0, "ended": None}],
             "members": [{"fluffle_id": 1, "session_id": s, "name": f"m-{s}", "cwd": "/work/app", "left": None,
                          "away": None} for s in ("s1", "s2")],
             "sessions": rows, "bigbun": "b0", "removed": removed}
    overview = {"fluffles": [{"id": 1, "name": "web",
                              "members": [{"name": f"m-{s}", "status": "idle", "session_id": s, "cwd": "/work/app"}
                                          for s in ("s1", "s2")]}],
                "sessions": [r for r in rows if r["pid"]], "bigbun": "b0", "removed": removed}
    return state, overview


def _transcript(tmp_path, text):
    path = tmp_path / "config" / "projects" / "-work-app" / f"{SID}.jsonl"
    path.parent.mkdir(parents=True)
    path.write_text(text)
    return {"CLAUDE_CONFIG_DIR": str(tmp_path / "config")}


def _reads(*paths):
    content = [{"type": "tool_use", "id": str(i), "name": "Read", "input": {"file_path": str(p)}}
               for i, p in enumerate(paths)]
    return json.dumps({"type": "assistant", "cwd": "/work/app", "message": {"content": content}}) + "\n"


def _digest(**over):
    fields = {"sid": SID, "name": "n", "cwd": "/work/app", "status": "idle", "repo": None, "branch": None,
              "prompts": (), "actions": (), "paths": (), "tickets": ()}
    return orphans.Digest(**{**fields, **over})


def test_orphan_sessions_excludes_members_bigbun_and_pidless():
    state, _ = _payloads()
    view = orphans.view_from_state(state)
    assert [r["sessionId"] for r in orphans.orphan_sessions(view)] == ["s8", "s9"]


def test_view_from_overview_matches_view_from_state():
    state, overview = _payloads()
    view = orphans.view_from_overview(overview)
    assert view == orphans.view_from_state(state)
    assert view.fluffles == [{"id": 1, "name": "web"}]
    assert view.members[0] == {"fluffle_id": 1, "session_id": "s1", "name": "m-s1", "cwd": "/work/app"}
    assert view.removed == frozenset({(1, "s9")})
    assert view.bigbun == "b0"


def test_view_tolerates_a_payload_with_missing_keys():
    assert orphans.view_from_state({}) == orphans.view_from_overview({}) == orphans.View([], [], [], frozenset(), None)


def test_digest_reads_transcript_and_git(tmp_path):
    env = _transcript(tmp_path, (FIX / "claude-transcript-orphan.jsonl").read_text())
    d = orphans.digest(_row(SID), git_root=lambda cwd: "/work/app", branch=lambda cwd: "feat/ABC-12-x", env=env)
    assert (d.sid, d.name, d.cwd, d.status) == (SID, f"n-{SID}", "/work/app", "idle")
    assert (d.repo, d.branch) == ("app", "feat/ABC-12-x")
    assert d.tickets == ("ABC-12",)
    assert d.prompts[0] == "Fix the cart total for ABC-12"
    assert d.actions[0] == "Edit /work/app/src/a.py"
    assert d.paths == ("src",)


def test_digest_degrades_without_transcript_or_repo(tmp_path):
    env = {"CLAUDE_CONFIG_DIR": str(tmp_path)}
    d = orphans.digest(_row(SID), git_root=lambda cwd: None, branch=lambda cwd: None, env=env)
    assert (d.repo, d.branch) == (None, None)
    assert d.prompts == d.actions == d.paths == d.tickets == ()


def test_digest_never_raises(tmp_path):
    def boom(cwd):
        raise RuntimeError("boom")

    d = orphans.digest({"sessionId": SID}, git_root=boom, branch=boom, env={"CLAUDE_CONFIG_DIR": str(tmp_path)})
    assert (d.sid, d.name, d.cwd, d.status, d.repo, d.branch) == (SID, "", "", "", None, None)


def test_structural_tags_weights_and_generic_dirs():
    d = _digest(repo="app", branch="feat/ABC-12-x", tickets=("ABC-12",), paths=("src",))
    assert orphans.structural_tags(d, home="/home/u") == {
        "repo:app": 3.0, "ticket:abc-12": 3.0, "branch:feat-abc-12-x": 2.0, "dir:app": 1.0, "path:src": 1.0}
    assert orphans.structural_tags(_digest(cwd="/home/u"), home="/home/u") == {}
    assert orphans.structural_tags(_digest(cwd="/home/u/code/"), home="/home/u") == {}
    assert orphans.structural_tags(_digest(cwd="/home/u/code/My App"), home="/home/u") == {"dir:my-app": 1.0}
    assert orphans.structural_tags(_digest(cwd="/work/!!!", repo="***"), home="/home/u") == {}
    assert orphans.structural_tags(_digest(cwd=str(Path.home()))) == {}


def test_path_tags_use_top_level_dir_under_repo(tmp_path):
    env = _transcript(tmp_path, _reads("/work/app/src/a.py", "/work/app/tests/b.py", "/work/other/lib/c.py",
                                       "/work/app-old/docs/d.md", "/work/app/README.md", "/work/app/../x/y.py"))
    d = orphans.digest(_row(SID), git_root=lambda cwd: "/work/app", branch=lambda cwd: None, env=env)
    tags = orphans.structural_tags(d, home="/home/u")
    assert {k: v for k, v in tags.items() if k.startswith("path:")} == {"path:src": 1.0, "path:tests": 1.0}


def test_paths_keep_the_most_frequent_eight_dirs(tmp_path):
    files = [f"/work/app/d{i}/f.py" for i in range(10)] + ["/work/app/d9/g.py"]
    env = _transcript(tmp_path, _reads(*files))
    d = orphans.digest(_row(SID), git_root=lambda cwd: "/work/app", branch=lambda cwd: None, env=env)
    assert len(d.paths) == 8 and d.paths[0] == "d9"


def test_repo_root_and_paths_follow_worktrees(tmp_path):
    main = tmp_path.resolve() / "app"
    sibling, nested = tmp_path.resolve() / "app-wt", main / ".claude" / "worktrees" / "w"

    def git(*args):
        subprocess.run(["git", "-C", str(main), "-c", "user.name=t", "-c", "user.email=t@example.com",
                        "-c", "commit.gpgsign=false", *args],
                       check=True, capture_output=True)

    main.mkdir()
    git("init", "-q")
    git("commit", "-q", "--allow-empty", "-m", "init")
    git("worktree", "add", "-q", "-b", "one", str(sibling))
    git("worktree", "add", "-q", "-b", "two", str(nested))
    (sibling / "docs").mkdir()
    assert orphans.repo_root(str(main)) == orphans.repo_root(str(sibling)) == str(main)

    env = _transcript(tmp_path, _reads(sibling / "src" / "a.py", nested / "tests" / "b.py", sibling / "docs"))
    d = orphans.digest(_row(SID, cwd=str(sibling)), env=env)
    assert (d.repo, d.branch) == ("app", "one")
    assert sorted(d.paths) == ["docs", "src", "tests"]


def test_repo_root_is_none_outside_a_repo(tmp_path, monkeypatch):
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path.parent))
    assert orphans.repo_root(str(tmp_path)) is None
    assert orphans.repo_root(str(tmp_path / "gone")) is None
    assert orphans.repo_root("") is None


def test_path_tags_skip_dot_claude_including_removed_worktrees(tmp_path):
    env = _transcript(tmp_path, _reads("/work/app/.claude/worktrees/gone/src/a.py", "/work/app/.claude/docs/d.md",
                                       "/work/app/src/b.py"))
    d = orphans.digest(_row(SID), git_root=lambda cwd: "/work/app", branch=lambda cwd: None, env=env)
    assert d.paths == ("src",)


def test_one_bad_path_keeps_the_good_ones(tmp_path, monkeypatch):
    repo = tmp_path.resolve() / "app"
    locked = repo / "locked" / ".git"
    locked.parent.mkdir(parents=True)
    locked.write_text("gitdir: elsewhere\n")
    real_read = Path.read_text

    def read_text(self, *args, **kwargs):
        if self == locked:
            raise PermissionError(str(self))
        return real_read(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", read_text)
    env = _transcript(tmp_path, _reads(repo / "src" / "a.py", f"{repo}/bad\0dir/x.py", repo / "locked" / "b.py",
                                       repo / "tests" / "c.py"))
    d = orphans.digest(_row(SID), git_root=lambda cwd: str(repo), branch=lambda cwd: None, env=env)
    assert sorted(d.paths) == ["locked", "src", "tests"]


@pytest.mark.parametrize("error", [ValueError("embedded null byte"),
                                   UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid start byte")])
def test_repo_root_is_none_when_git_output_or_cwd_is_unusable(monkeypatch, error):
    def run(*args, **kwargs):
        raise error

    monkeypatch.setattr(orphans.subprocess, "run", run)
    assert orphans.repo_root("/work/app") is None


def test_repo_root_is_none_for_a_nul_cwd():
    assert orphans.repo_root("/work/\0app") is None


def test_tickets_come_from_paths_too_in_first_seen_order(tmp_path):
    prompt = json.dumps({"type": "user", "message": {"content": "Carry ABC-2 over from ABC-1"}}) + "\n"
    env = _transcript(tmp_path, prompt + _reads("/work/app/.claude/worktrees/ABC-3-fix/a.py", "/work/app/src/ABC-1/b.md"))
    d = orphans.digest(_row(SID, name="ABC-1"), git_root=lambda cwd: "/work/app", branch=lambda cwd: None, env=env)
    assert d.tickets == ("ABC-1", "ABC-2", "ABC-3")
    assert d.paths == ("src",)


def test_digest_survives_a_garbled_transcript(tmp_path):
    good = json.dumps({"type": "user", "message": {"content": "Fix the cart"}}) + "\n"
    env = _transcript(tmp_path, "not json\n[1]\n" + good + _reads("/work/app/src/a.py") + '{"type": "assi')
    d = orphans.digest(_row(SID), git_root=lambda cwd: "/work/app", branch=lambda cwd: None, env=env)
    assert d.prompts == ("Fix the cart",)
    assert d.actions == ("Read /work/app/src/a.py",)
    assert d.paths == ("src",)

    path = Path(env["CLAUDE_CONFIG_DIR"]) / "projects" / "-work-app" / f"{SID}.jsonl"
    path.write_bytes(b"\xff\xfe\nnot json\n{\"type\": \"us")
    d = orphans.digest(_row(SID), git_root=lambda cwd: "/work/app", branch=lambda cwd: None, env=env)
    assert d.prompts == d.actions == d.paths == ()


def test_standard_names_are_not_tickets(tmp_path):
    env = _transcript(tmp_path, json.dumps(
        {"type": "user", "message": {"content": "convert to UTF-8 per RFC-2119, fixes ABC-12"}}) + "\n")
    d = orphans.digest(_row(SID), git_root=lambda cwd: None, branch=lambda cwd: None, env=env)
    assert d.tickets == ("ABC-12",)
