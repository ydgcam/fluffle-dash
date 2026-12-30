"""fluffle.compat: the Claude Code internals fluffle and glance rely on, checked against scrubbed real samples.

When a Claude Code release changes one of these shapes, refresh the fixture from a real (scrubbed) sample, adjust
fluffle.compat, and bump compat.TESTED_WITH.
"""
import json
import subprocess
from datetime import UTC, datetime
from pathlib import Path

import pytest

from fluffle import compat

FIX = Path(__file__).parent / "fixtures" / "compat"


def fixture(name: str):
    return (FIX / name).read_text()


def test_module_doc_names_the_touchpoints_without_a_real_sample():
    fixtures = next(" ".join(p.split()) for p in compat.__doc__.split("\n\n") if "fixture test" in p)
    assert not fixtures.startswith("Each touchpoint")
    for name in ("claude-transcript-orphan.jsonl", "read_tail", "Notification payload"):
        assert name in fixtures, name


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


# --- transcripts: the live tail and tk breadcrumbs ----------------------------------------------------------------


def _at(second: int) -> str:
    return f"2026-01-01T10:00:{second:02d}.000Z"


def _epoch(second: int) -> float:
    return datetime(2026, 1, 1, 10, 0, second, tzinfo=UTC).timestamp()


def _user(second: int, content, **extra) -> dict:
    return {"type": "user", "timestamp": _at(second), "message": {"role": "user", "content": content}, **extra}


def _say(second: int, *blocks, **extra) -> dict:
    content = [{"type": "text", "text": b} if isinstance(b, str) else b for b in blocks]
    return {"type": "assistant", "timestamp": _at(second), "message": {"role": "assistant", "content": content},
            **extra}


def _use(tool_id: str, name: str = "Bash", **args) -> dict:
    return {"type": "tool_use", "id": tool_id, "name": name, "input": args}


def _result(second: int, tool_id: str) -> dict:
    return _user(second, [{"type": "tool_result", "tool_use_id": tool_id, "content": "ok"}])


def _jsonl(tmp_path, *entries, tail: str = "") -> Path:
    path = tmp_path / "session.jsonl"
    path.write_text("".join(json.dumps(e) + "\n" for e in entries) + tail)
    return path


def test_breadcrumb_forms():
    got = compat.breadcrumbs(
        "▸ tk start-ticket · 7 plan\nhi\n▸ tk start-ticket · held · approve the plan\n▸ tk pr-assist · done")
    assert got == [compat.Breadcrumb("start-ticket", "7", "plan", False, False),
                   compat.Breadcrumb("start-ticket", "", "approve the plan", True, False),
                   compat.Breadcrumb("pr-assist", "", "", False, True)]


def test_breadcrumb_ids_with_letters_and_dots():
    assert compat.breadcrumbs("▸ tk start-ticket · 6b bugfix")[0].step == "6b"
    assert compat.breadcrumbs("▸ tk pr-assist · 1b workspace")[0].step == "1b"
    assert compat.breadcrumbs("▸ tk start-ticket · 4.5 check  ")[0][1:3] == ("4.5", "check")


@pytest.mark.parametrize("text", [
    "```\n▸ tk start-ticket · 7 plan\n```",
    "  ```text\n▸ tk start-ticket · 7 plan\n  ```",
    "````md\n```\n▸ tk start-ticket · 7 plan\n```\n````",
    "```\n▸ tk start-ticket · 7 plan",  # never closed
])
def test_breadcrumb_in_code_fence_ignored(text):
    assert compat.breadcrumbs(text) == []


def test_breadcrumb_after_a_closed_fence_counts():
    assert [b.step for b in compat.breadcrumbs("```\ncode\n```\n▸ tk start-ticket · 7 plan")] == ["7"]


def test_breadcrumb_not_at_line_start_ignored():
    assert compat.breadcrumbs("say `▸ tk start-ticket · 7 plan` here") == []
    assert compat.breadcrumbs("  ▸ tk start-ticket · 7 plan") == []


@pytest.mark.parametrize("line", ["`▸ tk start-ticket · 7 plan`", "**▸ tk start-ticket · 7 plan**  "])
def test_breadcrumb_wrapped_in_one_pair_of_backticks_or_bold_counts(line):
    assert compat.breadcrumbs(line) == [compat.Breadcrumb("start-ticket", "7", "plan", False, False)]


def test_wrapped_hold_counts():
    got = compat.breadcrumbs("Approve it?\n**▸ tk start-ticket · held · approve the plan**")
    assert got == [compat.Breadcrumb("start-ticket", "", "approve the plan", True, False)]


@pytest.mark.parametrize("text", [
    "`▸ tk start-ticket · 7 plan",  # unbalanced
    "`▸ tk start-ticket · 7 plan**",
    "``▸ tk start-ticket · 7 plan``",
    "`▸ tk start-ticket · 7 plan` and `more`",
    "see **▸ tk start-ticket · 7 plan** here",
    "```\n`▸ tk start-ticket · 7 plan`\n```",
])
def test_breadcrumb_wrapping_only_around_the_whole_line(text):
    assert compat.breadcrumbs(text) == []


def test_breadcrumb_re_matches_lines_within_a_text():
    assert compat.BREADCRUMB_RE.search("hi\n▸ tk start-ticket · 7 plan\nbye")["label"] == "plan"


def test_tail_busy_turn_with_pending_bash(tmp_path):
    tail = compat.read_tail(_jsonl(
        tmp_path,
        _user(0, "go"),
        _say(1, "▸ tk start-ticket · 8 execute\nrunning tests"),
        _say(2, _use("t1", command="pytest -q")),
    ))
    assert tail.turn_start == tail.oldest == _epoch(0)
    assert tail.pending == compat.PendingTool("Bash", "pytest -q", _epoch(2))
    assert tail.step.step == "8"
    assert tail.turn_has_text
    assert (tail.final_at, tail.final_text) == (_epoch(1), "▸ tk start-ticket · 8 execute\nrunning tests")


def test_tail_pending_head_is_clipped_and_redacted(tmp_path):
    command = "curl -H 'Authorization: Bearer abc123' " + "x" * 200
    pending = compat.read_tail(_jsonl(tmp_path, _user(0, "go"), _say(1, _use("t1", command=command)))).pending
    assert "abc123" not in pending.head
    assert len(pending.head) == compat.ACTION_TARGET_CLIP


def test_tail_answered_tool_is_not_pending(tmp_path):
    tail = compat.read_tail(_jsonl(tmp_path, _user(0, "go"), _say(1, _use("t1", command="ls")), _result(2, "t1")))
    assert tail.pending is None


def test_tail_pending_is_the_newest_unanswered_call(tmp_path):
    tail = compat.read_tail(_jsonl(
        tmp_path,
        _user(0, "go"),
        _say(1, _use("t1", "Read", file_path="/repo/a.py")),
        _say(2, _use("t2", command="ls")),
        _result(3, "t2"),
    ))
    assert tail.pending == compat.PendingTool("Read", "/repo/a.py", _epoch(1))


def _started(second: int, tool_id: str, **extra) -> dict:
    return {"type": "call-started", "timestamp": _at(second), "toolUseId": tool_id, "name": "Bash", **extra}


def test_tail_call_started_sample_marks_the_pending_call_started():
    tail = compat.read_tail(FIX / "claude-transcript-call-started.jsonl")
    assert tail.pending.name == "Bash"
    assert tail.pending.at == datetime(2026, 12, 15, 20, 0, 2, tzinfo=UTC).timestamp()
    assert tail.pending.started_at == datetime(2026, 12, 15, 20, 0, 9, tzinfo=UTC).timestamp()


def test_tail_pending_without_call_started_has_no_start(tmp_path):
    tail = compat.read_tail(_jsonl(
        tmp_path,
        _user(0, "go"),
        _say(1, _use("t1", command="ls")),
        _started(2, "other"),
        _started(3, "t1", isSidechain=True),
    ))
    assert tail.pending == compat.PendingTool("Bash", "ls", _epoch(1))
    assert tail.pending.started_at is None


def test_tail_call_started_records_when_the_pending_call_began(tmp_path):
    tail = compat.read_tail(_jsonl(tmp_path, _user(0, "go"), _say(1, _use("t1", command="ls")), _started(4, "t1")))
    assert tail.pending == compat.PendingTool("Bash", "ls", _epoch(1), _epoch(4))
    assert tail.oldest == _epoch(0)


def _untimed(entry: dict) -> dict:
    return {k: v for k, v in entry.items() if k != "timestamp"}


def test_tail_pending_without_a_timestamp_takes_the_final_texts(tmp_path):
    tail = compat.read_tail(_jsonl(
        tmp_path, _user(0, "go"), _say(1, "running tests"), _untimed(_say(2, _use("t1", command="pytest"))),
    ))
    assert tail.pending == compat.PendingTool("Bash", "pytest", _epoch(1))


def test_tail_pending_without_any_time_is_skipped(tmp_path):
    tail = compat.read_tail(_jsonl(tmp_path, _user(0, "go"), _untimed(_say(2, _use("t1", command="pytest")))))
    assert tail.pending is None


def test_tail_tool_result_and_meta_do_not_start_a_turn(tmp_path):
    tail = compat.read_tail(_jsonl(
        tmp_path,
        _user(0, "go"),
        _say(1, _use("t1", command="ls")),
        _result(3, "t1"),
        _user(4, "injected", isMeta=True),
        _user(5, "<system-reminder>be kind</system-reminder>"),
        _user(6, [{"type": "text", "text": "[Request interrupted by user]"}]),
        _user(7, "   "),
    ))
    assert tail.turn_start == _epoch(0)


@pytest.mark.parametrize("content", [
    "Another Claude session sent a message: hello",
    "<task-notification><task-id>1</task-id></task-notification>",
    "<command-message>ping</command-message>\n<command-name>/ping</command-name>",  # a skill or prompt command
    [{"type": "text", "text": "a plain prompt"}],
])
def test_tail_fluffle_wake_and_task_notification_start_a_turn(tmp_path, content):
    tail = compat.read_tail(_jsonl(tmp_path, _user(0, "go"), _say(1, "done"), _user(2, content)))
    assert tail.turn_start == _epoch(2)


@pytest.mark.parametrize("content", [
    "<command-name>/mcp</command-name>\n<command-message>mcp</command-message>\n<command-args></command-args>",
    [{"type": "text", "text": "<command-name>/clear</command-name>"}],
])
def test_tail_local_slash_command_does_not_start_a_turn(tmp_path, content):
    held = "Approve it?\n▸ tk start-ticket · held · approve the spec"
    tail = compat.read_tail(_jsonl(
        tmp_path,
        _user(0, "go"),
        _say(1, held),
        _user(2, content),
        _user(3, "<local-command-stdout>Reconnected</local-command-stdout>"),
    ))
    assert tail.turn_start == _epoch(0)
    assert tail.held.label == "approve the spec"


def test_tail_held_only_when_in_final_text(tmp_path):
    held = "▸ tk start-ticket · held · approve the spec"
    moved_on = compat.read_tail(_jsonl(tmp_path, _user(0, "go"), _say(1, held), _say(2, "carrying on")))
    assert moved_on.held is None
    still = compat.read_tail(_jsonl(tmp_path, _user(0, "go"), _say(1, "writing"), _say(2, held)))
    assert still.held.label == "approve the spec"
    assert still.step is None


def test_tail_held_only_when_it_is_the_newest_breadcrumb(tmp_path):
    text = "▸ tk start-ticket · held · approve the plan\napproved, carrying on\n▸ tk start-ticket · done"
    tail = compat.read_tail(_jsonl(tmp_path, _user(0, "go"), _say(1, text)))
    assert tail.held is None
    assert tail.step.done


def test_tail_whitespace_only_text_is_not_the_final_text(tmp_path):
    tail = compat.read_tail(_jsonl(tmp_path, _user(0, "go"), _say(1, "Should I push it?"), _say(2, "\n\n")))
    assert (tail.final_text, tail.final_at) == ("Should I push it?", _epoch(1))
    blank = compat.read_tail(_jsonl(tmp_path, _user(0, "go"), _say(1, " \n")))
    assert (blank.final_text, blank.final_at, blank.turn_has_text) == ("", None, False)


def test_tail_step_is_the_newest_non_held_breadcrumb(tmp_path):
    tail = compat.read_tail(_jsonl(
        tmp_path,
        _user(0, "go"),
        _say(1, "▸ tk start-ticket · 6 spec"),
        _say(2, "▸ tk start-ticket · 7 plan\n▸ tk start-ticket · done\n▸ tk start-ticket · held · merge"),
    ))
    assert tail.step.done
    assert tail.held.label == "merge"


def test_tail_prev_step_from_turn_before(tmp_path):
    tail = compat.read_tail(_jsonl(
        tmp_path,
        _user(0, "start"),
        _say(1, "▸ tk start-ticket · 1 fetch"),
        _user(2, "next"),
        _say(3, "▸ tk start-ticket · 6 spec"),
        _say(4, _use("t0", command="ls")),
        _user(5, "looks good"),
    ))
    assert tail.step is None
    assert tail.prev_step.step == "6"
    assert not tail.turn_has_text
    assert (tail.final_at, tail.final_text, tail.pending) == (None, "", None)
    assert tail.turn_start == _epoch(5)


def test_tail_looks_back_no_further_than_the_turn_before(tmp_path):
    tail = compat.read_tail(_jsonl(
        tmp_path,
        _user(0, "start"),
        _say(1, "▸ tk start-ticket · 1 fetch"),
        _user(2, "next"),
        _say(3, "ok"),
        _user(4, "again"),
    ))
    assert tail.prev_step is None
    assert tail.oldest == _epoch(2)


def test_tail_sidechain_ignored(tmp_path):
    tail = compat.read_tail(_jsonl(
        tmp_path,
        _user(0, "go"),
        _say(1, "▸ tk start-ticket · 8 execute", _use("t1", command="ls"), isSidechain=True),
        _user(2, "subagent prompt", isSidechain=True),
    ))
    assert tail == compat.Tail(_epoch(0), _epoch(0), None, "", None, None, None, None, False)


def test_tail_partial_last_line(tmp_path):
    entries = (_user(0, "go"), _say(1, "▸ tk start-ticket · 8 execute", _use("t1", command="ls")))
    whole = compat.read_tail(_jsonl(tmp_path, *entries))
    assert compat.read_tail(_jsonl(tmp_path, *entries, tail='{"type":"assi')) == whole


def test_tail_skips_malformed_entries(tmp_path):
    tail = compat.read_tail(_jsonl(
        tmp_path,
        _user(0, "go"),
        {"type": "assistant", "timestamp": 5, "message": "nope"},
        {"type": "user", "timestamp": "not a time", "message": {"content": [{"type": "tool_result",
                                                                            "tool_use_id": ["x"]}]}},
        _say(1, {"type": "tool_use", "id": ["x"], "name": "Bash", "input": None}, {"type": "text", "text": 3}),
    ))
    assert (tail.turn_start, tail.oldest, tail.final_text) == (_epoch(0), _epoch(0), "")


def test_tail_turn_start_beyond_cap(tmp_path):
    entries = (_user(0, "go"), _say(1, "x" * 4000), _say(2, "near the end"))
    cap = len(json.dumps(entries[2])) + 100
    tail = compat.read_tail(_jsonl(tmp_path, *entries), cap=cap)
    assert tail.turn_start is None
    assert tail.oldest == _epoch(2)
    assert tail.final_text == "near the end"


def test_tail_timestamp_offset_and_z_agree(tmp_path):
    zulu = compat.read_tail(_jsonl(tmp_path, _user(0, "go") | {"timestamp": "2026-01-01T10:00:00Z"}))
    offset = compat.read_tail(_jsonl(tmp_path, _user(0, "go") | {"timestamp": "2026-01-01T12:00:00+02:00"}))
    assert zulu.turn_start == offset.turn_start == _epoch(0)


def test_read_tail_missing_file(tmp_path):
    assert compat.read_tail(tmp_path / "gone.jsonl") == compat.EMPTY_TAIL


@pytest.mark.parametrize("flag", ["isCompactSummary", "isVisibleInTranscriptOnly"])
def test_tail_compaction_entries_do_not_start_a_turn(tmp_path, flag):
    tail = compat.read_tail(_jsonl(
        tmp_path,
        _user(0, "go"),
        _say(1, "▸ tk start-ticket · 8 execute"),
        _user(5, "This session is being continued from a previous conversation.", **{flag: True}),
        _say(6, _use("t1", command="ls")),
    ))
    assert tail.turn_start == _epoch(0)
    assert tail.step.step == "8"


# --- held records (written by bin/fluffle-hook) -------------------------------------------------------------------


def test_held_dir_default_and_override(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    assert compat.held_dir({}) == tmp_path / ".local" / "state" / "fluffle" / "held"
    assert compat.held_dir({"FLUFFLE_HELD_DIR": str(tmp_path / "h")}) == tmp_path / "h"
    assert not (tmp_path / "h").exists()


def test_read_held(tmp_path):
    env = {"FLUFFLE_HELD_DIR": str(tmp_path / "held")}
    (tmp_path / "held").mkdir()
    (tmp_path / "held" / "s-1").write_text("1765400000\nClaude needs your permission\n")
    assert compat.read_held("s-1", env) == 1765400000.0
    assert compat.read_held("s-2", env) is None


@pytest.mark.parametrize("content", [b"soon\nmsg\n", b"", b"\xff\xfe\n"])
def test_read_held_unreadable_first_line(tmp_path, content):
    (tmp_path / "s-1").write_bytes(content)
    assert compat.read_held("s-1", {"FLUFFLE_HELD_DIR": str(tmp_path)}) is None


@pytest.mark.parametrize("sid", ["a/b", "../s-1", "s-1\n", ""])
def test_read_held_rejects_other_ids(tmp_path, sid):
    held = tmp_path / "held"
    (held / "a").mkdir(parents=True)
    for path in (held / "a" / "b", tmp_path / "s-1", held / "s-1\n"):
        path.write_text("1\n")
    assert compat.read_held(sid, {"FLUFFLE_HELD_DIR": str(held)}) is None
