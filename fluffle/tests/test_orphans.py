import json
import math
import subprocess
from pathlib import Path

import pytest

from fluffle import naming, orphans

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


def _view(fluffles=(), members=(), removed=()):
    """A View from (id, name) fluffles, (fluffle_id, sid) members and (fluffle_id, sid) removals."""
    return orphans.View(
        fluffles=[{"id": i, "name": n} for i, n in fluffles],
        members=[{"fluffle_id": f, "session_id": s, "name": s, "cwd": "/work/app"} for f, s in members],
        sessions=[], removed=frozenset(removed), bigbun=None,
    )


def test_proposes_fluffle_sharing_repo_and_topic():
    tags = {"o": {"repo:app": 3.0, "topic:release": 2.0}, "m": {"repo:app": 3.0, "topic:release": 2.0},
            "x": {"repo:other": 3.0}}
    [p] = orphans.score(tags, _view([(1, "web"), (2, "ops")], [(1, "m"), (2, "x")]), ["o"])
    assert (p.sid, p.kind, p.fluffle_id, p.new_name, p.group) == ("o", "existing", 1, None, ("o",))
    assert p.shared == ("repo:app", "topic:release")
    assert p.score == pytest.approx(5.0 * math.log(1 + 3 / 2))


def test_shared_tags_are_capped_at_five_strongest_first():
    mine = {f"topic:t{i}": float(i) for i in range(1, 8)}
    [p] = orphans.score({"o": mine, "m": dict(mine)}, _view([(1, "web")], [(1, "m")]), ["o"])
    assert p.shared == ("topic:t7", "topic:t6", "topic:t5", "topic:t4", "topic:t3")


def test_universal_tag_counts_for_little():
    tags = {s: {"topic:code": 3.0} for s in ("o", "m", "n")}
    [p] = orphans.score(tags, _view([(1, "web")], [(1, "m")]), ["o"])
    assert (p.kind, p.fluffle_id, p.shared) == ("none", None, ())
    assert p.score == pytest.approx(3.0 * math.log(2))


def test_tie_between_fluffles_gives_none():
    tags = {s: {"repo:app": 3.0} for s in ("o", "m", "n")} | {f"x{i}": {} for i in range(6)}
    [p] = orphans.score(tags, _view([(1, "web"), (2, "ops")], [(1, "m"), (2, "n")]), ["o"])
    assert (p.kind, p.fluffle_id, p.shared) == ("none", None, ())
    assert p.score > orphans.MIN_SCORE


@pytest.mark.parametrize("runner_up, kind, fluffle_id", [
    ({"repo:app": 3.0}, "existing", 2),
    ({"topic:docs": 1.0}, "none", None),
])
def test_removed_member_never_proposed_back(runner_up, kind, fluffle_id):
    tags = {"o": {"repo:app": 3.0, "topic:docs": 3.0}, "m": {"repo:app": 3.0, "topic:docs": 3.0}, "n": runner_up}
    tags |= {f"x{i}": {} for i in range(6)}  # filler, so shared tags are rare enough to count
    view = _view([(1, "web"), (2, "ops")], [(1, "m"), (2, "n")], removed=[(1, "o")])
    [p] = orphans.score(tags, view, ["o"])
    assert (p.kind, p.fluffle_id) == (kind, fluffle_id)


def _cluster_tags():
    shared = {"repo:tools": 3.0, "topic:docs": 2.0}
    return {"o1": dict(shared), "o2": dict(shared), "o3": {}, "m": {"repo:app": 3.0}}


def test_unplaced_orphans_cluster_into_new_fluffle():
    first, loner, second = orphans.score(_cluster_tags(), _view([(1, "web")], [(1, "m")]), ["o2", "o3", "o1"])
    assert (first.sid, loner.sid, second.sid) == ("o2", "o3", "o1")
    assert first.kind == second.kind == "new"
    assert first.group == second.group == ("o2", "o1")
    assert first.new_name == second.new_name == "tools"
    assert first.fluffle_id is None
    assert first.shared == ("repo:tools", "topic:docs")
    assert first.score == second.score == pytest.approx(5.0 * math.log(1 + 4 / 2))
    assert (loner.kind, loner.group, loner.new_name) == ("none", ("o3",), None)


def test_cluster_links_through_a_shared_neighbour():
    tags = {"a": {"repo:one": 3.0}, "b": {"repo:one": 3.0, "repo:two": 3.0}, "c": {"repo:two": 3.0}}
    tags |= {f"x{i}": {} for i in range(3)}
    proposals = orphans.score(tags, _view(), ["a", "b", "c"])
    assert [p.group for p in proposals] == [("a", "b", "c")] * 3
    assert [p.new_name for p in proposals] == ["one"] * 3  # equal totals: alphabetical
    assert proposals[0].shared == ("repo:one",)


def test_new_name_avoids_existing_fluffle_names():
    view = _view([(1, "Tools")], [(1, "m")])
    assert [p.new_name for p in orphans.score(_cluster_tags(), view, ["o1", "o2"])] == ["tools-2", "tools-2"]


def test_new_names_differ_between_groups_and_fit_the_limit():
    long = "n" * naming.NAME_MAX
    tags = {s: {f"repo:{long}": 3.0} for s in ("a", "b")} | {s: {f"branch:{long}": 3.0} for s in ("c", "d")}
    names = [p.new_name for p in orphans.score(tags, _view(), ["a", "b", "c", "d"])]
    assert names == [long, long, long[:-2] + "-2", long[:-2] + "-2"]


def test_new_name_falls_back_to_unassigned():
    tags = {s: {"topic:???": 3.0} for s in ("a", "b")} | {f"x{i}": {} for i in range(3)}
    assert [p.new_name for p in orphans.score(tags, _view(), ["a", "b"])] == ["unassigned", "unassigned"]


def test_no_tags_gives_none():
    view = _view([(1, "web")], [(1, "m")])
    [p] = orphans.score({"o": {}, "m": {"repo:app": 3.0}}, view, ["o"])
    assert p == orphans.Proposal("o", "none", None, None, ("o",), (), 0.0)
