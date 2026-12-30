import io
import json
import time

import pytest

from fluffle import compat, daemon, hook, paths


def run_hook(event, payload, monkeypatch, capsys, **kw):
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(payload)))
    code = hook.main([event], **kw)
    out = capsys.readouterr()
    return code, out.out, out.err


@pytest.fixture(autouse=True)
def _no_tmux(monkeypatch):
    """The suite may run inside the operator's tmux: never let a hook test mark a real window."""
    monkeypatch.delenv("TMUX", raising=False)
    monkeypatch.delenv("TMUX_PANE", raising=False)


@pytest.fixture(autouse=True)
def _sock(request, monkeypatch):
    if "h" in request.fixturenames:
        monkeypatch.setattr(paths, "socket_path", lambda: request.getfixturevalue("h").sock)


async def _fluffle(h):
    r = await h.call({"op": "new_fluffle", "name": "tooling"})
    for sid, name in (("s1", "one"), ("s2", "two")):
        await h.call({"op": "invite", "fluffle_id": r["fluffle_id"], "sid": sid, "name": name})
    for sid in ("s1", "s2"):
        await h.call({"op": "drain", "sid": sid})


async def _pend(h, sid):
    await _fluffle(h)
    r = await h.call({"op": "send", "sid": "s1", "to": "two", "kind": "status", "body": "hello"})
    assert r["ok"], r


async def test_stop_exits_2_with_framed_text(h, monkeypatch, capsys):
    import asyncio
    await _pend(h, "s2")
    code, out, err = await asyncio.to_thread(
        run_hook, "stop", {"session_id": "s2", "hook_event_name": "Stop"}, monkeypatch, capsys)
    assert code == 2
    assert "hello" in err
    assert out == ""


async def test_stop_exits_0_when_waiter_exists(h, monkeypatch, capsys):
    import asyncio
    await _fluffle(h)
    first = asyncio.create_task(h.call({"op": "wait", "sid": "s2"}))
    await asyncio.sleep(0.2)
    code, out, err = await asyncio.to_thread(
        run_hook, "stop", {"session_id": "s2"}, monkeypatch, capsys)
    assert code == 0 and err == ""
    first.cancel()


def test_stop_exits_0_when_daemon_down(shortdir, monkeypatch, capsys):
    t = time.time()
    code, out, err = run_hook("stop", {"session_id": "s2"}, monkeypatch, capsys)
    assert code == 0 and out == "" and err == ""
    assert time.time() - t < 1


async def test_drain_outputs_additional_context_json(h, monkeypatch, capsys):
    import asyncio
    await _pend(h, "s2")
    code, out, err = await asyncio.to_thread(
        run_hook, "drain",
        {"session_id": "s2", "hook_event_name": "PostToolUse", "permission_mode": "default"},
        monkeypatch, capsys)
    assert code == 0
    data = json.loads(out)["hookSpecificOutput"]
    assert data["hookEventName"] == "PostToolUse"
    assert "hello" in data["additionalContext"]


def _wake_prompt(n=1):
    return ('Another Claude session sent a message:\n<cross-session-message from="uds:/tmp/x.sock" from-name="fluffle-1">\n'
            f"{daemon.wake_text(n)}\n</cross-session-message>")


async def test_drain_in_a_wake_turn_says_this_is_the_mail(h, monkeypatch, capsys):
    import asyncio
    await _pend(h, "s2")
    code, out, err = await asyncio.to_thread(
        run_hook, "drain",
        {"session_id": "s2", "hook_event_name": "UserPromptSubmit", "prompt": _wake_prompt()},
        monkeypatch, capsys)
    assert code == 0
    ctx = json.loads(out)["hookSpecificOutput"]["additionalContext"]
    assert "hello" in ctx
    assert hook.WAKE_DELIVERED in ctx


async def test_drain_after_an_ordinary_prompt_adds_no_wake_note(h, monkeypatch, capsys):
    import asyncio
    await _pend(h, "s2")
    code, out, err = await asyncio.to_thread(
        run_hook, "drain",
        {"session_id": "s2", "hook_event_name": "UserPromptSubmit", "prompt": "fix the failing test"},
        monkeypatch, capsys)
    ctx = json.loads(out)["hookSpecificOutput"]["additionalContext"]
    assert "hello" in ctx and hook.WAKE_DELIVERED not in ctx


def test_is_wake_matches_only_the_wake_line():
    assert compat.is_wake(_wake_prompt(1)) and compat.is_wake(_wake_prompt(4))
    assert not compat.is_wake("[fluffle] something else")
    assert not compat.is_wake(None)


async def test_drain_silent_when_empty(h, monkeypatch, capsys):
    import asyncio
    code, out, err = await asyncio.to_thread(
        run_hook, "drain", {"session_id": "s2", "hook_event_name": "UserPromptSubmit"},
        monkeypatch, capsys)
    assert code == 0 and out == "" and err == ""


def test_drain_silent_when_daemon_down(shortdir, monkeypatch, capsys):
    code, out, err = run_hook("drain", {"session_id": "s2"}, monkeypatch, capsys)
    assert code == 0 and out == ""


def test_stop_uses_7000s_timeout_and_mode(monkeypatch, capsys):
    seen = {}

    def fake(op, *, timeout=5.0):
        seen["op"], seen["timeout"] = op, timeout
        return {"ok": True, "text": ""}
    monkeypatch.setattr(hook.client, "call", fake)
    code, *_ = run_hook("stop", {"session_id": "s", "permission_mode": "plan"}, monkeypatch, capsys)
    assert code == 0
    assert seen["timeout"] == 7000
    assert seen["op"] == {"op": "wait", "sid": "s", "mode": "plan"}


def test_unknown_event_exits_0(monkeypatch, capsys):
    code, out, err = run_hook("session-start", {"session_id": "s"}, monkeypatch, capsys)
    assert code == 0 and out == "" and err == ""


def test_drain_budget_is_one_second(monkeypatch, capsys):
    seen = {}

    def fake(op, *, timeout=5.0):
        seen["timeout"] = timeout
        return {"ok": True, "text": ""}
    monkeypatch.setattr(hook.client, "call", fake)
    code, *_ = run_hook("drain", {"session_id": "s"}, monkeypatch, capsys)
    assert code == 0 and seen["timeout"] == 1
    assert hook.DRAIN_BUDGET == 1  # also the SIGALRM budget for the whole call


class TmuxRecorder:
    def __init__(self, exc=None):
        self.calls = []
        self.exc = exc

    def __call__(self, argv, **kw):
        self.calls.append(argv)
        assert kw["timeout"] == hook.TMUX_TIMEOUT and kw["check"] is False
        if self.exc:
            raise self.exc


def test_tmux_state_sets_and_clears_the_window_option():
    rec = TmuxRecorder()
    env = {"TMUX": "/tmp/t,1,0", "TMUX_PANE": "%3"}
    hook.tmux_state("held", env, rec)
    hook.tmux_state(None, env, rec)
    assert rec.calls == [["tmux", "set-option", "-w", "-t", "%3", "@claude_state", "held"],
                         ["tmux", "refresh-client", "-S"],
                         ["tmux", "set-option", "-wu", "-t", "%3", "@claude_state"],
                         ["tmux", "refresh-client", "-S"]]


@pytest.mark.parametrize("env", [{}, {"TMUX": "x"}, {"TMUX_PANE": "%1"}])
def test_tmux_state_is_a_no_op_outside_tmux(env):
    rec = TmuxRecorder()
    hook.tmux_state("waiting", env, rec)
    assert rec.calls == []


@pytest.mark.parametrize("exc", [FileNotFoundError("tmux"), __import__("subprocess").TimeoutExpired("tmux", 2)])
def test_tmux_state_never_raises(exc):
    hook.tmux_state("working", {"TMUX": "x", "TMUX_PANE": "%1"}, TmuxRecorder(exc))


def test_events():
    assert hook.EVENTS == ("stop", "drain", "notify", "end", "shell", "mark")


# ---- what Stop marks: the turn's closing text, read back from the transcript

def _at(second):
    return f"2026-01-01T10:00:{second:02d}.000Z"


def _user(second, text):
    return {"type": "user", "timestamp": _at(second), "message": {"role": "user", "content": text}}


def _say(second, text):
    return {"type": "assistant", "timestamp": _at(second),
            "message": {"role": "assistant", "content": [{"type": "text", "text": text}]}}


def _transcript(tmp_path, *entries):
    path = tmp_path / "session.jsonl"
    path.write_text("".join(json.dumps(e) + "\n" for e in entries))
    return str(path)


def _never_sleep(seconds):
    raise AssertionError("slept")


HELD_REPLY = "Spec written.\n\nApprove it?\n▸ tk start-ticket · held · approve the spec"


def test_stop_state_tk_checkpoint_is_held(tmp_path):
    path = _transcript(tmp_path, _user(0, "go"), _say(1, HELD_REPLY))
    assert hook.stop_state({"transcript_path": path}, sleep=_never_sleep) == "held"


def test_stop_state_question_is_waiting(tmp_path):
    path = _transcript(tmp_path, _user(0, "go"), _say(1, "Both work. Want me to take the second?"))
    assert hook.stop_state({"transcript_path": path}, sleep=_never_sleep) == "waiting"


def test_stop_state_question_before_a_blank_text_block_is_waiting(tmp_path):
    path = _transcript(tmp_path, _user(0, "go"), _say(1, "Should I push it?"), _say(2, "\n\n"))
    assert hook.stop_state({"transcript_path": path}, sleep=_never_sleep) == "waiting"


def test_stop_state_plain_reply_is_none(tmp_path):
    path = _transcript(tmp_path, _user(0, "go"), _say(1, "Done: the tests pass."))
    assert hook.stop_state({"transcript_path": path}, sleep=_never_sleep) is None


def test_stop_state_uses_last_assistant_message_over_the_transcript(tmp_path):
    # The transcript isn't guaranteed to hold the final message at Stop: the payload's copy wins.
    path = _transcript(tmp_path, _user(0, "go"), _say(1, "Want me to take the second?"))
    payload = {"transcript_path": path}
    assert hook.stop_state({**payload, "last_assistant_message": "Done."}, sleep=_never_sleep) is None
    assert hook.stop_state({**payload, "last_assistant_message": HELD_REPLY}, sleep=_never_sleep) == "held"
    plain = _transcript(tmp_path, _user(0, "go"), _say(1, "Done."))
    assert hook.stop_state({"transcript_path": plain, "last_assistant_message": "Shall I push it?"},
                           sleep=_never_sleep) == "waiting"


def test_stop_state_held_only_when_the_hold_is_the_newest_breadcrumb(tmp_path):
    path = _transcript(tmp_path, _user(0, "go"), _say(1, "Done."))
    message = "▸ tk start-ticket · held · approve the plan\napproved\n▸ tk start-ticket · done"
    assert hook.stop_state({"transcript_path": path, "last_assistant_message": message}, sleep=_never_sleep) is None


def test_stop_state_without_a_transcript_reads_the_message(tmp_path):
    assert hook.stop_state({"last_assistant_message": "Shall I push it?"}, sleep=_never_sleep) == "waiting"
    assert hook.stop_state({"transcript_path": str(tmp_path / "gone.jsonl"), "last_assistant_message": HELD_REPLY},
                           sleep=_never_sleep) == "held"


def test_stop_state_rereads_once_when_the_final_text_is_not_flushed(tmp_path):
    path = _transcript(tmp_path, _user(0, "go"))
    slept = []

    def flush(seconds):
        slept.append(seconds)
        with open(path, "a") as f:
            f.write(json.dumps(_say(1, "Want me to take the second?")) + "\n")
    assert hook.stop_state({"transcript_path": path}, sleep=flush) == "waiting"
    assert slept == [0.2]


def test_stop_state_rereads_only_once(tmp_path):
    path = _transcript(tmp_path, _user(0, "go"))
    slept = []
    assert hook.stop_state({"transcript_path": path}, sleep=slept.append) is None
    assert slept == [0.2]


@pytest.mark.parametrize("message", [None, "", 3])
def test_stop_state_ignores_an_unusable_message(tmp_path, message):
    path = _transcript(tmp_path, _user(0, "go"), _say(1, "Want me to take the second?"))
    assert hook.stop_state({"transcript_path": path, "last_assistant_message": message},
                           sleep=_never_sleep) == "waiting"


@pytest.mark.parametrize("payload", [{}, {"transcript_path": 3}, {"transcript_path": ""}])
def test_stop_state_without_a_transcript_path_is_none(payload):
    assert hook.stop_state(payload, sleep=_never_sleep) is None


# ---- which events mark, and in what order

@pytest.fixture
def in_tmux(monkeypatch):
    monkeypatch.setenv("TMUX", "/tmp/t,1,0")
    monkeypatch.setenv("TMUX_PANE", "%3")


@pytest.fixture
def marks(monkeypatch):
    seen = []
    monkeypatch.setattr(hook, "tmux_state", lambda s: seen.append(("mark", s)))
    monkeypatch.setattr(hook, "stop_state", lambda payload: payload.get("want"))
    return seen


def test_mark_sets_option_and_exits_0(in_tmux, marks, monkeypatch, capsys):
    monkeypatch.setattr(hook.client, "call", lambda *a, **kw: pytest.fail("mark never talks to fluffled"))
    code, out, err = run_hook("mark", {"session_id": "s", "want": "held"}, monkeypatch, capsys)
    assert (code, out, err) == (0, "", "")
    assert marks == [("mark", "held")]


def test_mark_clears_the_option_for_a_plain_reply(in_tmux, marks, monkeypatch, capsys):
    code, *_ = run_hook("mark", {"session_id": "s"}, monkeypatch, capsys)
    assert code == 0 and marks == [("mark", None)]


def test_stop_marks_before_it_waits(in_tmux, marks, monkeypatch, capsys):
    def wait(op, *, timeout=5.0):
        marks.append(("wait", op["op"]))
        return {"ok": True, "text": ""}
    monkeypatch.setattr(hook.client, "call", wait)
    code, *_ = run_hook("stop", {"session_id": "s", "want": "waiting"}, monkeypatch, capsys)
    assert code == 0 and marks == [("mark", "waiting"), ("wait", "wait")]


@pytest.mark.parametrize("broken", ["stop_state", "tmux_state"])
def test_stop_still_waits_when_marking_fails(broken, in_tmux, marks, monkeypatch, capsys):
    def boom(*a, **kw):
        raise ValueError("unreadable transcript")
    monkeypatch.setattr(hook, broken, boom)
    waited = []

    def wait(op, *, timeout=5.0):
        waited.append(op["op"])
        return {"ok": True, "text": ""}
    monkeypatch.setattr(hook.client, "call", wait)
    code, out, err = run_hook("stop", {"session_id": "s", "want": "held"}, monkeypatch, capsys)
    assert (code, out, err) == (0, "", "") and waited == ["wait"]
    code, out, err = run_hook("mark", {"session_id": "s", "want": "held"}, monkeypatch, capsys)
    assert (code, out, err) == (0, "", "") and waited == ["wait"]

def test_outside_tmux_stop_and_mark_read_no_transcript(monkeypatch, capsys):
    monkeypatch.setattr(hook, "stop_state", lambda payload: pytest.fail("read the transcript outside tmux"))
    monkeypatch.setattr(hook.client, "call", lambda op, *, timeout=5.0: {"ok": True, "text": ""})
    for event in ("stop", "mark"):
        code, out, err = run_hook(event, {"session_id": "s"}, monkeypatch, capsys)
        assert (code, out, err) == (0, "", "")


@pytest.mark.parametrize("event", ["drain", "notify", "end", "shell"])
def test_events_bash_marks_mark_nothing_here(event, in_tmux, marks, monkeypatch, capsys):
    monkeypatch.setattr(hook.client, "call", lambda op, *, timeout=5.0: {"ok": True, "text": ""})
    code, out, err = run_hook(event, {"session_id": "s", "want": "held"}, monkeypatch, capsys)
    assert (code, out, err) == (0, "", "") and marks == []


def test_no_session_id_marks_nothing(in_tmux, marks, monkeypatch, capsys):
    code, *_ = run_hook("mark", {"want": "held"}, monkeypatch, capsys)
    assert code == 0 and marks == []
