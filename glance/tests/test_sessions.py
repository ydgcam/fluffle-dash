import json

import pytest

from fluffle import client, compat, state
from fluffle.worksite import NOWHERE, Worksite
from glance.run import Completed
from glance.snapshot import SourceError
from glance.sources.sessions import (
    Roster,
    Session,
    fetch_sessions,
    merge,
    parse_agents,
    parse_roster,
)


@pytest.fixture(autouse=True)
def no_real_claude_state(tmp_path, monkeypatch):
    """The default transcript and held-record reads must not see the real ~/.claude or ~/.local/state/fluffle."""
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude"))
    monkeypatch.setenv("FLUFFLE_HELD_DIR", str(tmp_path / "held"))


def _sess(sid):
    return Session(sid, sid, "interactive", "busy", "/tmp/x", None, None)


def test_parse_agents_both_shapes():
    rows = [
        {"cwd": "/tmp/a", "kind": "interactive", "name": "one", "pid": 12,
         "sessionId": "s1", "startedAt": 1700000000000, "status": "busy"},
        {"cwd": "/tmp/b", "id": "b1", "kind": "background", "name": "two",
         "sessionId": "s2", "startedAt": 1700000001000, "state": "blocked"},
        {"cwd": "/tmp/c", "kind": "interactive", "sessionId": "s3", "status": "idle"},
        "junk",
    ]
    out = parse_agents(json.dumps(rows))
    assert [s.session_id for s in out] == ["s1", "s2", "s3"]
    assert out[0].activity == "busy" and out[0].pid == 12
    assert out[0].started_at == 1700000000000.0
    assert out[1].activity == "blocked" and out[1].pid is None
    assert out[2].name == "" and out[2].started_at is None


def test_parse_roster():
    r = parse_roster({
        "ok": True,
        "fluffles": [{"id": 1, "name": "alpha"}],
        "members": [{"fluffle_id": 1, "name": "one", "session_id": "s1", "away": False}],
        "bigbun": "s3",
    })
    assert r == Roster({1: "alpha"}, {"s1": (1, "one", False)}, "s3")


def test_merge_labels():
    roster = Roster({1: "alpha"}, {"s1": (1, "one", False), "s2": (1, "two", True)}, "s3")
    view = merge([_sess("s1"), _sess("s2"), _sess("s3"), _sess("s4")], roster, None)
    assert [r.fluffle for r in view.rows] == ["alpha/one", "alpha/two (away)", "Big Bun", "—"]
    assert view.fluffle_note is None


def _runner(rows):
    async def runner(argv, timeout):
        assert argv == ["claude", "agents", "--json"]
        return Completed(0, json.dumps(rows), "")
    return runner


ROWS = [{"sessionId": "s1", "kind": "interactive", "status": "busy", "name": "n", "cwd": "/tmp/a"}]


async def _fetch(exc):
    def roster_call():
        raise exc
    return await fetch_sessions(_runner(ROWS), roster_call)


async def test_fetch_fluffled_offline():
    view = await _fetch(client.NotRunning("nope"))
    assert view.fluffle_note == "fluffled offline"
    assert [r.fluffle for r in view.rows] == ["—"]


async def test_fetch_refused_inside_claude():
    view = await _fetch(client.DaemonError("operator only: claude ancestor"))
    assert view.fluffle_note == "fluffle: run glance from a terminal"


async def test_fetch_old_fluffled():
    view = await _fetch(client.DaemonError("unknown op roster"))
    assert view.fluffle_note == "fluffle: update fluffled (restart it)"


async def test_fetch_other_daemon_error_truncated():
    view = await _fetch(client.DaemonError("x" * 200))
    assert view.fluffle_note == "fluffle: " + "x" * 80


async def test_fetch_ok():
    resp = {"ok": True, "fluffles": [{"id": 1, "name": "alpha"}], "bigbun": None,
            "members": [{"fluffle_id": 1, "name": "one", "session_id": "s1", "away": False}]}
    view = await fetch_sessions(_runner(ROWS), lambda: resp)
    assert view.rows[0].fluffle == "alpha/one"


DEMO2 = Worksite("/r-DEMO-2", "/r", "DEMO-2-fix", "DEMO-2", "work")


async def test_fetch_fills_where_each_session_works_now():
    asked = []

    def resolver(sid, launch_cwd, name):
        asked.append((sid, launch_cwd, name))
        return DEMO2

    view = await fetch_sessions(_runner(ROWS), lambda: {"fluffles": [], "members": []}, resolver=resolver)
    assert asked == [("s1", "/tmp/a", "n")]
    got = view.rows[0].session
    assert got.cwd == "/tmp/a" and got.worksite == DEMO2


async def test_fetch_keeps_only_live_sessions_in_the_resolver():
    class Resolver:
        def __init__(self):
            self.kept = []

        def __call__(self, sid, launch_cwd, name):
            return NOWHERE

        def keep(self, sids):
            self.kept.append(set(sids))

    resolver = Resolver()
    view = await fetch_sessions(_runner(ROWS), lambda: {"fluffles": [], "members": []}, resolver=resolver)
    assert resolver.kept == [{"s1"}]
    assert view.rows[0].session.worksite == NOWHERE


async def test_fetch_resolves_from_the_transcript(tmp_path):
    from fluffle import worksite
    d = tmp_path / "projects" / "-tmp-a"
    d.mkdir(parents=True)
    (d / "s1.jsonl").write_text(json.dumps({"type": "user", "cwd": "/tmp/a",
                                            "message": {"content": "start on DEMO-7"}}) + "\n")
    resolver = worksite.Resolver({"CLAUDE_CONFIG_DIR": str(tmp_path)})
    view = await fetch_sessions(_runner(ROWS), lambda: {"fluffles": [], "members": []}, resolver=resolver)
    got = view.rows[0].session.worksite
    assert (got.key, got.source) == ("DEMO-7", "declared")


async def test_one_session_that_fails_to_resolve_does_not_break_the_others():
    rows = [*ROWS, {"sessionId": "s2", "kind": "interactive", "status": "idle", "name": "m", "cwd": "/tmp/b"}]

    def resolver(sid, launch_cwd, name):
        if sid == "s1":
            raise ValueError("lstat: embedded null character")
        return DEMO2

    view = await fetch_sessions(_runner(rows), lambda: {"fluffles": [], "members": []}, resolver=resolver)
    assert [(r.session.session_id, r.session.worksite) for r in view.rows] == [("s1", None), ("s2", DEMO2)]


def test_a_session_has_no_worksite_until_one_is_resolved():
    assert _sess("s1").worksite is None


def _pending_bash(at):
    return compat.EMPTY_TAIL._replace(turn_start=at - 5, pending=compat.PendingTool("Bash", "sleep 60", at))


async def _fetch_states(rows, tail_of, held_of=lambda sid: None):
    view = await fetch_sessions(_runner(rows), lambda: {"fluffles": [], "members": []},
                                resolver=lambda sid, launch_cwd, name: NOWHERE, tail_of=tail_of, held_of=held_of)
    return [r.session.state for r in view.rows]


async def test_fetch_attaches_state_to_interactive_sessions():
    rows = [*ROWS, {"sessionId": "s2", "kind": "interactive", "status": "idle"}]
    tails = {"s1": _pending_bash(1000.0)}
    busy, idle = await _fetch_states(rows, tails.get)
    assert busy == state.SessionState(state.SHELL, "shell sleep 60", 995.0)
    assert idle.kind == state.IDLE


async def test_fetch_leaves_background_state_none():
    asked = []

    def read(sid):
        asked.append(sid)

    rows = [{"sessionId": "b1", "kind": "background", "state": "running"}]
    assert await _fetch_states(rows, read, read) == [None]
    assert asked == []


async def test_fetch_passes_held_record_through():
    (got,) = await _fetch_states(ROWS, lambda sid: _pending_bash(1000.0), lambda sid: 1010.0)
    assert got.kind == state.HELD and got.since == 1010.0


async def test_one_session_whose_state_fails_to_read_does_not_break_the_others():
    rows = [*ROWS, {"sessionId": "s2", "kind": "interactive", "status": "busy"}]

    def boom(sid):
        if sid == "s1":
            raise ValueError("lstat: embedded null character")
        return None

    def tail_of(sid):
        boom(sid)
        return _pending_bash(1000.0)

    first, second = await _fetch_states(rows, tail_of, boom)
    assert first == state.SessionState(state.ACTIVE, "active", None)
    assert second == state.SessionState(state.SHELL, "shell sleep 60", 995.0)


async def test_fetch_reads_the_transcript_and_held_record_by_default(tmp_path):
    d = tmp_path / "claude" / "projects" / "-tmp-a"
    d.mkdir(parents=True)
    call = {"type": "tool_use", "id": "t1", "name": "Bash", "input": {"command": "sleep 60"}}
    (d / "s1.jsonl").write_text(json.dumps({"type": "assistant", "timestamp": "2026-01-01T00:00:00Z",
                                            "message": {"content": [call]}}) + "\n")
    (tmp_path / "held").mkdir()
    (tmp_path / "held" / "s1").write_text("1900000000\n")
    view = await fetch_sessions(_runner(ROWS), lambda: {"fluffles": [], "members": []})
    got = view.rows[0].session.state
    assert got.kind == state.HELD and got.since == 1900000000.0


async def test_fetch_agents_failure_raises():
    async def runner(argv, timeout):
        return Completed(1, "", "boom\n")
    with pytest.raises(SourceError, match="^claude agents: boom$"):
        await fetch_sessions(runner, lambda: {})


async def test_fetch_missing_claude():
    async def runner(argv, timeout):
        raise SourceError("claude not installed", stop=True)
    with pytest.raises(SourceError) as ei:
        await fetch_sessions(runner, lambda: {})
    assert str(ei.value) == "claude CLI not found" and ei.value.stop is True


def test_background_shows_state_even_when_status_present():
    rows = [
        {"kind": "background", "sessionId": "b1", "status": "busy", "state": "blocked"},
        {"kind": "background", "sessionId": "b2", "status": "idle"},
        {"kind": "interactive", "sessionId": "i1", "status": "idle", "state": "done"},
    ]
    out = parse_agents(json.dumps(rows))
    assert [s.activity for s in out] == ["blocked", "idle", "idle"]


@pytest.mark.parametrize("reply", [
    {"members": [{}]},
    {"fluffles": [{"name": "alpha"}]},
    {"fluffles": "alpha"},
    {"members": [None]},
])
async def test_malformed_roster_keeps_sessions_listed(reply):
    view = await fetch_sessions(_runner(ROWS), lambda: reply)
    assert [r.session.session_id for r in view.rows]
    assert view.fluffle_note == "fluffle: unexpected roster reply"
    assert all(r.fluffle == "—" for r in view.rows)


def test_parse_agents_reads_agent_id():
    rows = [
        {"cwd": "/tmp/b", "id": "ab12cd34", "kind": "background", "name": "nightly", "sessionId": "s2",
         "state": "blocked"},
        {"cwd": "/tmp/a", "kind": "interactive", "name": "one", "pid": 12, "sessionId": "s1", "status": "busy"},
    ]
    out = parse_agents(json.dumps(rows))
    assert out[0].agent_id == "ab12cd34"
    assert out[1].agent_id == ""


def test_parse_agents_goes_through_fluffle_compat(monkeypatch):
    from fluffle import compat
    from glance.sources import sessions
    calls = []
    real = compat.parse_agents

    def spy(text):
        calls.append(text)
        return real(text)

    monkeypatch.setattr(compat, "parse_agents", spy)
    text = '[{"sessionId": "s1", "kind": "background", "state": "running", "id": "bg-1", "pid": 7}]'
    (s,) = sessions.parse_agents(text)
    assert calls == [text]
    assert (s.session_id, s.activity, s.agent_id, s.pid) == ("s1", "running", "bg-1", 7)
