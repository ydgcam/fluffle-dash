"""fluffle.compat: the Claude Code internals fluffle and glance rely on, checked against scrubbed real samples.

When a Claude Code release changes one of these shapes, refresh the fixture from a real (scrubbed) sample, adjust
fluffle.compat, and bump compat.TESTED_WITH.
"""
import json
import subprocess
from pathlib import Path

import pytest

from fluffle import compat

FIX = Path(__file__).parent / "fixtures" / "compat"


def fixture(name: str):
    return (FIX / name).read_text()


# --- claude agents --json -----------------------------------------------------------------------------------------


def test_agents_sample_parses_both_shapes():
    rows = compat.parse_agents(fixture("claude-agents.json"))
    assert [r["sessionId"][:2] for r in rows] == ["11", "22", "33"]
    shop, home, bg = rows
    assert shop == {"sessionId": "11111111-1111-4111-8111-111111111111", "pid": 4242, "cwd": "/home/u/repos/shop",
                    "name": "shop", "kind": "interactive", "status": "busy", "state": "", "activity": "busy",
                    "startedAt": 1765400000000.0, "id": ""}
    assert home["activity"] == "idle" and home["name"] == ""
    assert bg["kind"] == "background" and bg["activity"] == "running" and bg["id"] == "bg-7f3a"


def test_agents_rows_are_typed_and_bad_rows_dropped():
    text = json.dumps([
        {"sessionId": "a", "pid": True, "cwd": 3, "startedAt": "x", "status": None},
        {"pid": 1},  # no sessionId
        {"sessionId": ""},
        "not a row",
        {"sessionId": "b", "kind": "background", "status": "idle"},  # background without state falls back
    ])
    a, b = compat.parse_agents(text)
    assert (a["pid"], a["cwd"], a["startedAt"], a["activity"]) == (None, "", None, "")
    assert b["activity"] == "idle"


@pytest.mark.parametrize("text", ["", "not json", "{}", '"x"'])
def test_agents_bad_output_raises(text):
    with pytest.raises(compat.AgentsError):
        compat.parse_agents(text)


def test_list_agents_runs_the_documented_argv():
    calls = []

    def run(argv, **kw):
        calls.append((argv, kw))
        return subprocess.CompletedProcess(argv, 0, fixture("claude-agents.json"), "")

    assert len(compat.list_agents(run)) == 3
    assert calls[0][0] == ["claude", "agents", "--json"] and calls[0][1]["check"] is True


def test_daemon_lists_through_compat(monkeypatch):
    from fluffle import daemon
    monkeypatch.setattr(compat, "list_agents", lambda: [{"sessionId": "x"}])
    assert daemon.claude_agents() == [{"sessionId": "x"}]


# --- ~/.claude.json -----------------------------------------------------------------------------------------------


def test_claude_json_sample_shape():
    projects = compat.projects_of(json.loads(fixture("claude.json")))
    assert projects["/home/u/repos/shop"][compat.TRUST_FLAG] is True
    assert projects["/home/u/repos/api"][compat.TRUST_FLAG] is False
    assert compat.TRUST_FLAG not in projects["/home/u/repos/new"]
    for bad in ({}, [], {"projects": []}, None):
        assert compat.projects_of(bad) is None


def test_trust_reads_the_sample_through_compat(tmp_path, monkeypatch):
    from fluffle import trust
    cj = tmp_path / ".claude.json"
    cj.write_text(fixture("claude.json"))
    assert trust.FLAG == compat.TRUST_FLAG
    data = trust._read(cj)
    assert data is not None and trust._flag(data, "/home/u/repos/api") is False
    cj.write_text('{"projects": []}')
    assert trust._read(cj) is None


# --- session id, transcripts --------------------------------------------------------------------------------------


def test_session_id_env():
    assert compat.session_id_from_env({"CLAUDE_CODE_SESSION_ID": " abc \n"}) == "abc"
    assert compat.session_id_from_env({}) == ""


def test_transcript_lookup(tmp_path):
    env = {"CLAUDE_CONFIG_DIR": str(tmp_path)}
    sid = "11111111-1111-4111-8111-111111111111"
    assert not compat.has_transcript(sid, env)
    d = tmp_path / "projects" / "-home-u-repos-shop"
    d.mkdir(parents=True)
    (d / f"{sid}.jsonl").write_text("{}\n")
    assert compat.has_transcript(sid, env)
    for bad in ("", "../x", ".hidden", "a/b"):
        assert not compat.has_transcript(bad, env)


def _transcript(tmp_path, text: str, sid: str = "11111111-1111-4111-8111-111111111111"):
    d = tmp_path / "projects" / "-home-u-repos-shop"
    d.mkdir(parents=True, exist_ok=True)
    (d / f"{sid}.jsonl").write_text(text)
    return {"CLAUDE_CONFIG_DIR": str(tmp_path)}, sid


def test_transcript_cwd_is_the_latest_main_line_with_one(tmp_path):
    # The launch dir is the first cwd; the session later works in a worktree. Trailing lines (title, last-prompt,
    # mode) carry no cwd, and a subagent's sidechain line is not where the session is.
    env, sid = _transcript(tmp_path, fixture("claude-transcript.jsonl"))
    assert compat.transcript_cwd(sid, env) == "/home/u/repos/shop-SHOP-12/src"


def test_transcript_cwd_reads_back_past_long_lines(tmp_path):
    line = json.dumps({"type": "user", "cwd": "/home/u/w", "isSidechain": False, "message": {}})
    big = json.dumps({"type": "api-request-blob", "message": "x" * 300_000})
    env, sid = _transcript(tmp_path, line + "\n" + big + "\n")
    assert compat.transcript_cwd(sid, env) == "/home/u/w"


def test_transcript_cwd_none_when_absent_or_unusable(tmp_path):
    env = {"CLAUDE_CONFIG_DIR": str(tmp_path)}
    assert compat.transcript_cwd("11111111-1111-4111-8111-111111111111", env) is None
    env, sid = _transcript(tmp_path, '{"type":"mode"}\nnot json\n{"type":"user","cwd":"relative/x"}\n')
    assert compat.transcript_cwd(sid, env) is None
    for bad in ("", "../x", ".hidden", "a/b"):
        assert compat.transcript_cwd(bad, env) is None


MAIN, WT = "/home/u/repos/shop", "/home/u/repos/shop-SHOP-12"


def test_work_trail_lists_tool_targets_newest_first(tmp_path):
    # start-ticket's shell never leaves the main clone (the worktree sits outside the session's working directories,
    # so `cd` doesn't stick); its tool calls aim at the worktree by absolute path, `git -C` and `cd X && ...`.
    # A sidechain's paths aren't the session's, and `"$main"` (no absolute path) says nothing.
    env, sid = _transcript(tmp_path, fixture("claude-transcript-sibling-worktree.jsonl"))
    trail = compat.work_trail(compat.transcript_path(sid, env))
    assert trail.cwd == MAIN
    assert trail.paths == (WT, f"{MAIN}/.claude/docs/SHOP-12-spec.md", f"{WT}/src", f"{WT}/src/cart.py", MAIN)


def _line(kind="user", cwd="/a", tools=(), side=False):
    content = [{"type": "tool_use", "id": "t", "name": name, "input": args} for name, args in tools]
    return json.dumps({"type": kind, "cwd": cwd, "isSidechain": side, "message": {"content": content}})


def test_work_trail_counts_a_shell_move_where_it_happened(tmp_path):
    text = "\n".join([
        _line(cwd="/a"),
        _line("assistant", "/a", [("Bash", {"command": "git -C /p log && cd ~/w"})]),
        _line(cwd="/b"),
        _line("assistant", "/b", [("Edit", {"file_path": "relative.py"}), ("NotebookEdit", {"notebook_path": "/n.ipynb"})]),
    ]) + "\n"
    env, sid = _transcript(tmp_path, text)
    home = str(tmp_path / "home")
    trail = compat.work_trail(compat.transcript_path(sid, env), home=home)
    # Newest first: the notebook, the move to /b (on the line after the call that made it), then that call's
    # targets in reverse. A relative path isn't a target.
    assert trail.cwd == "/b"
    assert trail.paths == ("/n.ipynb", "/b", home + "/w", "/p")
    assert compat.work_trail(compat.transcript_path(sid, env), limit=2, home=home).paths == ("/n.ipynb", "/b")


def test_work_trail_survives_unparsable_commands_and_missing_files(tmp_path):
    text = _line("assistant", "/a", [("Bash", {"command": "echo 'unterminated && cd /x"}), ("Bash", {"command": 7})])
    env, sid = _transcript(tmp_path, text + "\n")
    assert compat.work_trail(compat.transcript_path(sid, env)) == compat.Trail("/a", ())
    assert compat.work_trail(tmp_path / "gone.jsonl") == compat.Trail(None, ())


def test_work_trail_ignores_paths_in_other_tools_arguments(tmp_path):
    # An MCP tool's `path` is its own business (an API path, say), not a file the session works on.
    text = _line("assistant", "/a", [("mcp__host__get", {"path": "/repositories/ws/shop/pullrequests"}),
                                     ("Glob", {"pattern": "*.py", "path": "/w/src"})])
    env, sid = _transcript(tmp_path, text + "\n")
    assert compat.work_trail(compat.transcript_path(sid, env)).paths == ("/w/src",)


def test_transcript_cwd_gives_up_past_the_read_cap(tmp_path):
    line = json.dumps({"type": "user", "cwd": "/home/u/w", "message": {}})
    env, sid = _transcript(tmp_path, line + "\n" + "x" * 2_000 + "\n")
    assert compat.transcript_cwd(sid, env, cap=1_000) is None
    assert compat.transcript_cwd(sid, env) == "/home/u/w"


# --- first prompts and recent actions -----------------------------------------------------------------------------

ORPHAN = FIX / "claude-transcript-orphan.jsonl"
PROMPTS = ["Fix the cart total for ABC-12", "Now add a test for the empty cart", "Also check the discount path"]
ACTIONS = ["Edit /work/app/src/a.py", "Bash git status", "Bash npm test", "Skill tdd", "Grep /work/app/src",
           "Read /work/app/src/cart.py"]


def _prompts(tmp_path, *texts):
    path = tmp_path / "t.jsonl"
    path.write_text("".join(json.dumps({"type": "user", "message": {"content": t}}) + "\n" for t in texts))
    return path


def test_first_prompts_reads_human_turns_in_order():
    assert "[Request interrupted by user]" in ORPHAN.read_text()
    assert compat.first_prompts(ORPHAN, n=10) == PROMPTS
    assert compat.first_prompts(ORPHAN) == PROMPTS
    assert compat.first_prompts(ORPHAN, n=2) == PROMPTS[:2]
    assert compat.first_prompts(ORPHAN, n=0) == []


def test_first_prompts_stops_at_the_read_cap(tmp_path):
    path = _prompts(tmp_path, "one", "x" * 2_000, "three")
    assert compat.first_prompts(path, cap=1_000) == ["one"]


def test_first_prompts_scrubs_pastes_and_clips(tmp_path):
    path = _prompts(
        tmp_path,
        "see [Pasted text #1 +40 lines] and\n\n<pasted_content id=\"a\">private</pasted_content id=\"a\"> please",
        "a" * 500,
        "use password=hunter2 with Bearer abc.def",
    )
    pasted, long, secret = compat.first_prompts(path)
    assert pasted == "see [pasted] and [pasted] please"
    assert long == "a" * 299 + "…"
    assert secret == "use password=[redacted] with Bearer [redacted]"
    assert compat.first_prompts(path, clip_at=10)[1] == "a" * 9 + "…"


def test_recent_actions_newest_first():
    assert compat.recent_actions(ORPHAN) == ACTIONS
    assert compat.recent_actions(ORPHAN, n=2) == ACTIONS[:2]
    assert compat.recent_actions(ORPHAN, n=0) == []


def test_recent_actions_shortens_and_scrubs_targets(tmp_path):
    path = tmp_path / "t.jsonl"
    path.write_text(_line("assistant", tools=[("TaskList", {}),
                                              ("Bash", {"command": "export TOKEN=abc123\n" + "y" * 200})]) + "\n")
    bash, bare = compat.recent_actions(path)
    assert bare == "TaskList"
    assert bash.startswith("Bash export TOKEN=[redacted] y") and bash.endswith("…")
    assert len(bash) == len("Bash ") + 80


def test_recent_actions_shows_a_notebooks_path(tmp_path):
    path = tmp_path / "t.jsonl"
    path.write_text(_line("assistant", tools=[("NotebookEdit", {"notebook_path": "/work/app/n.ipynb"})]) + "\n")
    assert compat.recent_actions(path) == ["NotebookEdit /work/app/n.ipynb"]


def test_readers_degrade_on_missing_and_garbage(tmp_path):
    empty, garbage = tmp_path / "empty.jsonl", tmp_path / "garbage.jsonl"
    empty.write_text("")
    garbage.write_bytes(b"not json\n\xff\xfe\n[1]\n\"x\"\n{\"type\": \"user\", \"message\": 3}\n"
                        b"{\"type\": \"assistant\", \"message\": {\"content\": [1]}}\n{\"type\": \"assi")
    for path in (tmp_path / "gone.jsonl", tmp_path, empty, garbage):
        assert compat.first_prompts(path) == []
        assert compat.recent_actions(path) == []


# --- hooks --------------------------------------------------------------------------------------------------------


def test_hook_payload_samples():
    stop = json.loads(fixture("hook-stop.json"))
    post = json.loads(fixture("hook-post-tool-use.json"))
    assert compat.hook_session_id(stop) == "11111111-1111-4111-8111-111111111111"
    assert compat.hook_session_id({"session_id": 3}) is None and compat.hook_session_id([]) is None
    out = json.loads(compat.hook_context_output(post, "two messages"))
    assert out == {"hookSpecificOutput": {"hookEventName": "PostToolUse", "additionalContext": "two messages"}}
    assert json.loads(compat.hook_context_output({}, "x"))["hookSpecificOutput"]["hookEventName"] == "PostToolUse"
    assert compat.STOP_WAKE_EXIT == 2


def test_hook_module_uses_the_contract():
    from fluffle import hook
    src = Path(hook.__file__).read_text()
    assert "compat.hook_context_output" in src and "compat.STOP_WAKE_EXIT" in src


# --- version ------------------------------------------------------------------------------------------------------


def test_version_parsing_and_note():
    assert compat.parse_version("2.1.341 (Claude Code)\n") == (2, 1, 341)
    assert compat.parse_version("nope") is None
    assert compat.version_note(compat.TESTED_WITH)[0] == "ok"
    major, minor, _ = compat.parse_version(compat.TESTED_WITH)
    assert compat.version_note(f"{major}.{minor}.0")[0] == "ok"  # same minor line
    status, detail = compat.version_note(f"{major}.{minor + 1}.0")
    assert status == "warn" and compat.TESTED_WITH in detail
    assert compat.version_note(None)[0] == "skip"


def test_claude_version_reads_the_cli():
    ok = lambda argv, **kw: subprocess.CompletedProcess(argv, 0, "2.1.341 (Claude Code)\n", "")  # noqa: E731
    assert compat.claude_version(ok) == "2.1.341"

    def boom(argv, **kw):
        raise FileNotFoundError("claude")

    assert compat.claude_version(boom) is None


def test_claude_json_path_follows_config_dir(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    assert compat.claude_json_path() == tmp_path / ".claude.json"
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "cfg"))
    assert compat.claude_json_path() == tmp_path / "cfg" / ".claude.json"


# --- claude -p --output-format json -------------------------------------------------------------------------------


def test_print_result_text_reads_a_real_envelope():
    stdout = "Warning: your sign-in expires soon\n" + fixture("claude-print-json.json")
    assert compat.print_result_text(stdout) == '{"s1": {"topic:release": 2}}'


def test_print_result_text_of_an_error_envelope_is_none():
    envelope = json.loads(fixture("claude-print-json.json")) | {"is_error": True}
    assert compat.print_result_text(json.dumps(envelope)) is None


@pytest.mark.parametrize("stdout", ["", "prose", "{truncated", "[1]", '{"type": "result"}', '{"result": null}'])
def test_print_result_text_without_a_result_is_none(stdout):
    assert compat.print_result_text(stdout) is None
