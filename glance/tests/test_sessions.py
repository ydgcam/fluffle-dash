import json

import pytest

from fluffle import client, compat
from glance.run import Completed
from glance.snapshot import SourceError
from glance.sources.sessions import (
    Roster,
    Session,
    WorkDirs,
    fetch_sessions,
    merge,
    parse_agents,
    parse_roster,
)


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


async def test_fetch_fills_where_each_session_works_now():
    asked = []

    def work_dir(sid):
        asked.append(sid)
        return compat.Trail("/tmp/a", ("/tmp/a-DEMO-1/src/x.py",))

    view = await fetch_sessions(_runner(ROWS), lambda: {"fluffles": [], "members": []}, work_dir=work_dir)
    assert asked == ["s1"]
    got = view.rows[0].session
    assert got.cwd == "/tmp/a" and got.work_cwd == "/tmp/a" and got.work_paths == ("/tmp/a-DEMO-1/src/x.py",)


async def test_fetch_without_a_transcript_leaves_where_it_works_blank():
    view = await fetch_sessions(_runner(ROWS), lambda: {"fluffles": [], "members": []}, work_dir=lambda sid: None)
    assert view.rows[0].session.work_cwd is None and view.rows[0].session.work_paths == ()


def test_work_dirs_rereads_a_transcript_only_when_it_changes(tmp_path, monkeypatch):
    from fluffle import compat
    d = tmp_path / "projects" / "-tmp-a"
    d.mkdir(parents=True)
    t = d / "s1.jsonl"
    t.write_text(json.dumps({"type": "user", "cwd": "/tmp/a"}) + "\n")
    reads = []
    real = compat.work_trail
    monkeypatch.setattr(compat, "work_trail", lambda path, *a, **k: reads.append(path) or real(path, *a, **k))
    dirs = WorkDirs({"CLAUDE_CONFIG_DIR": str(tmp_path)})
    assert dirs("s1") == compat.Trail("/tmp/a", ())
    assert dirs("s1").cwd == "/tmp/a" and len(reads) == 1
    with t.open("a") as f:
        f.write(json.dumps({"type": "user", "cwd": "/tmp/a-DEMO-1"}) + "\n")
    assert dirs("s1") == compat.Trail("/tmp/a-DEMO-1", ("/tmp/a-DEMO-1",)) and len(reads) == 2
    assert dirs("nope") is None
    t.unlink()
    assert dirs("s1") is None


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
