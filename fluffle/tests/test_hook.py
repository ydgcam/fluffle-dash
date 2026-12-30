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
    hook.tmux_state("waiting", env, rec)
    hook.tmux_state(None, env, rec)
    assert rec.calls == [["tmux", "set-option", "-w", "-t", "%3", "@claude_state", "waiting"],
                         ["tmux", "set-option", "-wu", "-t", "%3", "@claude_state"]]


@pytest.mark.parametrize("env", [{}, {"TMUX": "x"}, {"TMUX_PANE": "%1"}])
def test_tmux_state_is_a_no_op_outside_tmux(env):
    rec = TmuxRecorder()
    hook.tmux_state("waiting", env, rec)
    assert rec.calls == []


@pytest.mark.parametrize("exc", [FileNotFoundError("tmux"), __import__("subprocess").TimeoutExpired("tmux", 2)])
def test_tmux_state_never_raises(exc):
    hook.tmux_state("working", {"TMUX": "x", "TMUX_PANE": "%1"}, TmuxRecorder(exc))


@pytest.mark.parametrize("event, state", [("stop", "waiting"), ("drain", "working"), ("notify", "waiting"),
                                          ("end", None)])
def test_each_event_marks_the_window(event, state, monkeypatch, capsys):
    seen = []
    monkeypatch.setattr(hook, "tmux_state", lambda s: seen.append(s))
    monkeypatch.setattr(hook.client, "call", lambda op, *, timeout=5.0: {"ok": True, "text": ""})
    code, out, err = run_hook(event, {"session_id": "s"}, monkeypatch, capsys)
    assert code == 0 and out == "" and seen == [state]


def test_no_session_id_marks_nothing(monkeypatch, capsys):
    seen = []
    monkeypatch.setattr(hook, "tmux_state", lambda s: seen.append(s))
    code, *_ = run_hook("notify", {}, monkeypatch, capsys)
    assert code == 0 and seen == []
