import io
from pathlib import Path
import json

import pytest

from fluffle import cli, orphans
from fluffle.client import DaemonError, NotRunning


def state():
    return {
        "fluffles": [{"id": 1, "name": "tooling", "deleted": None},
                  {"id": 2, "name": "mail", "deleted": None}],
        "members": [
            {"session_id": "s1", "name": "peek", "fluffle_id": 1, "joined": 0, "left": None,
             "away": None, "cwd": "/w", "pid": 1},
            {"session_id": "s2", "name": "mailer", "fluffle_id": 1, "joined": 0, "left": None,
             "away": None, "cwd": "/w", "pid": 2},
            {"session_id": "s3", "name": "gone", "fluffle_id": 1, "joined": 0, "left": None,
             "away": 5.0, "cwd": "/w", "pid": 3},
        ],
        "held": [{"id": 7, "fluffle_id": 1, "sender": "s1", "recipient": "s2", "kind": "request",
                  "body": "run​ tests\nthen report", "state": "held", "edited_body": None,
                  "created": 0.0, "decided": None}],
        "rules": [],
        "log": {"1": [{"id": i, "fluffle_id": 1, "sender": "s1", "recipient": "s2", "kind": "status",
                       "body": f"msg {i}", "state": "delivered", "edited_body": None,
                       "created": float(i), "decided": None} for i in range(1, 31)],
                "2": []},
        "sessions": [{"sessionId": "s1", "status": "busy"}, {"sessionId": "s2", "status": "idle"}],
        "waiters": [],
    }


class Fake:
    def __init__(self, st=None, error=None, raises=None):
        self.st = st or state()
        self.ops = []
        self.error = error
        self.raises = raises

    def __call__(self, op, *, timeout=5.0):
        if self.raises:
            raise self.raises
        if op["op"] == "state":
            return {"ok": True, **self.st}
        self.ops.append(op)
        if self.error:
            raise DaemonError(self.error)
        if op["op"] == "operator_send":
            return {"ok": True, "results": [{"to": op["to"], "state": "pending-delivery"}]}
        return {"ok": True}


def run(argv, fake=None, stdin=""):
    out, err = io.StringIO(), io.StringIO()
    fake = fake or Fake()
    code = cli.main(argv, call=fake, stdin=io.StringIO(stdin), stdout=out, stderr=err)
    return code, out.getvalue(), err.getvalue(), fake


def test_status_text():
    code, out, _, _ = run(["status"])
    assert code == 0
    assert "tooling (#1)" in out and "mail (#2)" in out
    assert "● peek" in out and "busy" in out
    assert "○ mailer" in out and "no waiter" in out
    assert "◌ gone" in out and "away" in out
    assert "held: 1" in out


def test_status_json():
    code, out, _, _ = run(["status", "--json"])
    data = json.loads(out)
    assert data["held"] == 1
    assert data["fluffles"][0] == {"id": 1, "name": "tooling", "members": [
        {"name": "peek", "status": "busy", "away": False, "waiter": False},
        {"name": "mailer", "status": "idle", "away": False, "waiter": False},
        {"name": "gone", "status": "away", "away": True, "waiter": False}]}


def test_held_shows_full_cleaned_body_and_hidden_note():
    code, out, _, _ = run(["held"])
    assert code == 0
    assert "#7" in out and "tooling" in out and "peek → mailer" in out and "request" in out
    assert "│ run tests" in out and "│ then report" in out
    assert "​" not in out
    assert "1 hidden character" in out


def test_held_json():
    _, out, _, _ = run(["held", "--json"])
    assert json.loads(out) == [{"id": 7, "fluffle": "tooling", "from": "peek", "to": "mailer",
                                "kind": "request", "body": "run tests\nthen report", "hidden": 1}]


def test_approve_always_and_drop():
    _, _, _, f = run(["approve", "7"])
    assert f.ops == [{"op": "decide", "msg_id": 7, "action": "approve"}]
    _, _, _, f = run(["approve", "--always", "7"])
    assert f.ops == [{"op": "decide", "msg_id": 7, "action": "approve_always"}]
    _, _, _, f = run(["drop", "7"])
    assert f.ops == [{"op": "decide", "msg_id": 7, "action": "drop"}]


def test_send_with_body_and_by_id():
    code, out, _, f = run(["send", "TOOLING", "mailer", "hello", "there"])
    assert code == 0
    assert f.ops == [{"op": "operator_send", "fluffle_id": 1, "to": "mailer", "body": "hello there"}]
    assert "mailer: pending-delivery" in out
    _, _, _, f = run(["send", "#2", "fluffle", "hi"])
    assert f.ops == [{"op": "operator_send", "fluffle_id": 2, "to": "fluffle", "body": "hi"}]


def test_send_body_from_stdin():
    _, _, _, f = run(["send", "tooling", "fluffle"], stdin="line one\nline two\n")
    assert f.ops[0]["body"] == "line one\nline two\n"


def test_send_empty_body_is_usage_error():
    code, _, err, f = run(["send", "tooling", "fluffle"], stdin="  \n")
    assert code == 2 and f.ops == [] and "body" in err


def test_unknown_and_ambiguous_fluffle():
    code, _, err, _ = run(["send", "nope", "fluffle", "hi"])
    assert code == 2 and "no fluffle named nope" in err
    st = state()
    st["fluffles"].append({"id": 3, "name": "Tooling", "deleted": None})
    code, _, err, _ = run(["log", "tooling"], Fake(st))
    assert code == 2 and "#1" in err and "#3" in err


@pytest.mark.parametrize("ref", ["#x", "#+1", "# 1", "#1_0"])
def test_loose_fluffle_id_is_usage_error(ref):
    code, _, err, f = run(["log", ref])
    assert code == 2 and f"no fluffle named {ref}" in err


def test_fluffle_by_id():
    code, out, _, _ = run(["log", "#1"])
    assert code == 0 and out


def test_log_default_and_n():
    _, out, _, _ = run(["log", "tooling"])
    lines = out.strip().splitlines()
    assert len(lines) == 20 and "msg 11" in lines[0] and "msg 30" in lines[-1]
    _, out, _, _ = run(["log", "tooling", "-n", "2"])
    assert len(out.strip().splitlines()) == 2
    _, out, _, _ = run(["log", "tooling", "-n", "1", "--json"])
    assert json.loads(out) == [{"id": 30, "from": "peek", "to": "mailer", "kind": "status",
                                "state": "delivered", "body": "msg 30", "edited": False, "created": 30.0,
                                "reply_to": None, "decided_by": None}]


def test_not_running_and_daemon_errors_exit_1():
    code, _, err, _ = run(["status"], Fake(raises=NotRunning("refused")))
    assert code == 1 and "fluffled is not running" in err
    code, _, err, _ = run(["approve", "7"], Fake(error="operator only: no controlling terminal"))
    assert code == 1 and "operator only: no controlling terminal" in err


def test_bad_usage_exits_2():
    code, _, _, _ = run(["approve", "seven"])
    assert code == 2
    code, _, _, _ = run([])
    assert code == 2


def test_status_json_has_waiter_flag():
    st = state()
    st["waiters"] = ["s2"]
    _, out, _, _ = run(["status", "--json"], Fake(st))
    members = json.loads(out)["fluffles"][0]["members"]
    assert [m["waiter"] for m in members] == [False, True, False]


def test_help_documents_json_and_dash_dash(capsys):
    assert cli.main(["--help"]) == 0
    top = capsys.readouterr().out
    for key in ('"fluffles"', '"members"', '"waiter"', '"held"', '"hidden"', '"created"',
                '"reply_to"', '"decided_by"', '"edited"'):
        assert key in top, key
    # these keys sit in the log line's documented shape, not just anywhere in the text
    log_line = next(ln for ln in top.splitlines() if '"state"' in ln)
    assert '"reply_to"' in log_line and '"decided_by"' in log_line and '"edited"' in log_line
    assert cli.main(["send", "--help"]) == 0
    assert "--" in capsys.readouterr().out.split("body")[-1]


# ---- against a real fluffled (the conftest Harness)

import asyncio  # noqa: E402
import socket as _socket  # noqa: E402


def _sync_call(sock_path):
    def call(op, *, timeout=5.0):
        s = _socket.socket(_socket.AF_UNIX)
        s.settimeout(timeout)
        s.connect(str(sock_path))
        s.sendall((json.dumps(op) + "\n").encode())
        buf = b""
        while not buf.endswith(b"\n"):
            chunk = s.recv(65536)
            if not chunk:
                break
            buf += chunk
        s.close()
        resp = json.loads(buf)
        if not resp.get("ok"):
            raise DaemonError(resp.get("error"))
        return resp
    return call


async def _cli(h, argv, stdin=""):
    out, err = io.StringIO(), io.StringIO()
    code = await asyncio.to_thread(cli.main, argv, call=_sync_call(h.sock),
                                   stdin=io.StringIO(stdin), stdout=out, stderr=err)
    return code, out.getvalue(), err.getvalue()


async def _fluffle(h):
    async def ok(op):
        r = await h.call(op)
        assert r["ok"], r
        return r
    fluffle = await ok({"op": "new_fluffle", "name": "tooling"})
    for sid, name in (("s1", "one"), ("s2", "two")):
        await ok({"op": "invite", "fluffle_id": fluffle["fluffle_id"], "sid": sid, "name": name})
        await ok({"op": "drain", "sid": sid})
    return ok


async def test_real_status_held_approve_log(h):
    ok = await _fluffle(h)
    await ok({"op": "send", "sid": "s1", "to": "two", "kind": "request", "body": "run tests"})
    code, out, _ = await _cli(h, ["status", "--json"])
    data = json.loads(out)
    assert code == 0 and data["held"] == 1
    assert [m["name"] for m in data["fluffles"][0]["members"]] == ["one", "two"]
    code, out, _ = await _cli(h, ["held", "--json"])
    held = json.loads(out)
    assert held[0]["from"] == "one" and held[0]["to"] == "two" and held[0]["body"] == "run tests"
    code, out, _ = await _cli(h, ["approve", str(held[0]["id"])])
    assert code == 0
    assert "│ run tests" in (await ok({"op": "drain", "sid": "s2"}))["text"]
    code, out, _ = await _cli(h, ["log", "tooling", "--json"])
    assert any(m["body"] == "run tests" and m["state"] == "delivered" for m in json.loads(out))


async def test_real_send_and_drop(h):
    ok = await _fluffle(h)
    code, out, _ = await _cli(h, ["send", "tooling", "fluffle"], stdin="hello all\n")
    assert code == 0 and "one: pending-delivery" in out and "two: pending-delivery" in out
    assert "│ hello all" in (await ok({"op": "drain", "sid": "s1"}))["text"]
    await ok({"op": "send", "sid": "s1", "to": "two", "kind": "request", "body": "x"})
    held = json.loads((await _cli(h, ["held", "--json"]))[1])
    assert (await _cli(h, ["drop", str(held[0]["id"])]))[0] == 0
    assert json.loads((await _cli(h, ["held", "--json"]))[1]) == []


async def test_real_refusal_exits_1(h):
    await _fluffle(h)

    async def refuse(writer):
        return "no controlling terminal"
    h.authorize = refuse
    code, _, err = await _cli(h, ["status"])
    assert code == 1 and "operator only: no controlling terminal" in err


def test_json_names_are_cleaned():
    st = state()
    st["fluffles"][0]["name"] = "evil\x1b]0;pwn\x07‮"
    st["members"][0]["name"] = "pe​ek"
    _, out, _, _ = run(["status", "--json"], Fake(st))
    data = json.loads(out)
    assert data["fluffles"][0]["name"] == "evil]0;pwn"
    assert data["fluffles"][0]["members"][0]["name"] == "peek"
    _, out, _, _ = run(["held", "--json"], Fake(st))
    h = json.loads(out)[0]
    assert h["fluffle"] == "evil]0;pwn" and h["from"] == "peek"


def test_log_shows_ids_and_reply_to():
    st = state()
    st["log"]["1"] = [dict(st["log"]["1"][0], id=1, reply_to=None),
                      dict(st["log"]["1"][1], id=2, reply_to=1)]
    _, out, _, _ = run(["log", "tooling"], Fake(st))
    lines = out.strip().splitlines()
    assert lines[0].startswith("#1 ") and lines[1].startswith("#2 ") and "re #1" in lines[1]
    _, out, _, _ = run(["log", "tooling", "--json"], Fake(st))
    assert [m["reply_to"] for m in json.loads(out)] == [None, 1]


def test_log_names_bigbun():
    st = state()
    st["bigbun"] = "sB"
    base = st["log"]["1"][0]
    st["log"]["1"] = [dict(base, id=9, sender="Big Bun", recipient="s1", reply_to=None),
                      dict(base, id=10, sender="s1", recipient="sB", reply_to=None)]
    _, out, _, _ = run(["log", "tooling"], Fake(st))
    lines = out.strip().splitlines()
    assert "Big Bun" in lines[0].split("→")[0] and "→ Big Bun" in lines[1]
    assert "sB" not in out
    _, out, _, _ = run(["log", "tooling", "--json"], Fake(st))
    rows = json.loads(out)
    assert (rows[0]["from"], rows[1]["to"]) == ("Big Bun", "Big Bun")


def test_log_names_past_bigbun():
    st = state()
    st["bigbun"], st["bigbun_past"] = "sB2", ["sB", "sB2"]
    base = st["log"]["1"][0]
    st["log"]["1"] = [dict(base, id=10, sender="s1", recipient="sB", reply_to=None),
                      dict(base, id=11, sender="sB", recipient="s1", reply_to=None)]
    _, out, _, _ = run(["log", "tooling"], Fake(st))
    lines = out.strip().splitlines()
    assert "→ Big Bun" in lines[0] and "Big Bun" in lines[1].split("→")[0]
    assert "sB" not in out


def test_fluffle_by_cleaned_and_hash_name():
    st = state()
    st["fluffles"] += [{"id": 5, "name": "ops [nightly]", "deleted": None},
                    {"id": 6, "name": "#frontend", "deleted": None}]
    st["log"]["5"], st["log"]["6"] = [], []
    for ref in ("ops nightly", "#frontend"):
        code, _, err, _ = run(["log", ref], Fake(st))
        assert code == 0, err


def test_namer_maps_bigbun():
    who = cli._namer({**state(), "bigbun": "sB"})
    assert who("Big Bun") == "Big Bun" and who("sB") == "Big Bun"
    assert cli._namer(state())("sB") == "sB"


def test_bigbun_new_rotates_and_respawns(tmp_path, monkeypatch):
    from fluffle import bigbun, workspace
    monkeypatch.setenv("FLUFFLE_STATE_DIR", str(tmp_path / "state"))
    calls = []
    monkeypatch.setattr(workspace, "respawn_bigbun", lambda **kw: calls.append(1) or True)
    before = bigbun.session_id()
    code, out, _, f = run(["bigbun", "--new", "--yes"])
    assert code == 0 and bigbun.session_id() != before and calls == [1]
    assert "new conversation" in out
    assert f.ops == [{"op": "set_bigbun", "sid": bigbun.session_id()}]  # #13


def test_bigbun_new_reports_tmux_failure(tmp_path, monkeypatch):
    import subprocess
    from fluffle import workspace
    monkeypatch.setenv("FLUFFLE_STATE_DIR", str(tmp_path / "state"))

    def boom(**kw):
        raise subprocess.CalledProcessError(1, ["tmux"], stderr="server exited")
    monkeypatch.setattr(workspace, "respawn_bigbun", boom)
    code, _, err, _ = run(["bigbun", "--new", "--yes"])
    assert code == 1 and "server exited" in err


def test_bigbun_new_refused_changes_nothing(tmp_path, monkeypatch):
    from fluffle import bigbun, workspace
    monkeypatch.setenv("FLUFFLE_STATE_DIR", str(tmp_path / "state"))
    respawned = []
    monkeypatch.setattr(workspace, "respawn_bigbun", lambda **kw: respawned.append(1) or True)
    before = bigbun.session_id()
    code, _, err, _ = run(["bigbun", "--new", "--yes"], Fake(error="operator only: no controlling terminal"))
    assert code == 1 and "operator only" in err
    assert bigbun.session_id() == before and respawned == []


def test_bigbun_new_without_fluffled_still_rotates(tmp_path, monkeypatch):
    from fluffle import bigbun, workspace
    monkeypatch.setenv("FLUFFLE_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setattr(workspace, "respawn_bigbun", lambda **kw: False)
    before = bigbun.session_id()
    code, out, _, _ = run(["bigbun", "--new", "--yes"], Fake(raises=NotRunning("down")))
    assert code == 0 and bigbun.session_id() != before


# ---- Big Bun delegate mode (#15)

@pytest.mark.parametrize("delegate, session, line, shown", [
    (True, "busy", "Big Bun: busy · delegate ON", {"status": "busy", "delegate": True}),
    (False, "idle", "Big Bun: idle", {"status": "idle", "delegate": False}),
    (None, None, "Big Bun: not running", {"status": "not running", "delegate": False}),  # older fluffled: no delegate
])
def test_status_shows_bigbun_and_delegate(delegate, session, line, shown):
    st = state()
    st["bigbun"] = "sB"
    if delegate is not None:
        st["delegate"] = delegate
    if session is not None:
        st["sessions"].append({"sessionId": "sB", "status": session})
    _, out, _, _ = run(["status"], Fake(st))
    assert out.strip().splitlines()[-2:] == [line, "held: 1 waiting for your approval"]
    _, out, _, _ = run(["status", "--json"], Fake(st))
    assert json.loads(out)["bigbun"] == shown


def test_status_without_bigbun():
    st = {**state(), "bigbun": None}
    _, out, _, _ = run(["status"], Fake(st))
    assert "Big Bun: not set up\n" in out
    _, out, _, _ = run(["status", "--json"], Fake(st))
    assert json.loads(out)["bigbun"] is None


def test_status_older_fluffled_without_bigbun_key():
    st = state()
    assert "bigbun" not in st
    _, out, _, _ = run(["status"], Fake(st))
    assert "Big Bun: unknown (restart fluffled)\n" in out
    assert "not set up" not in out
    _, out, _, _ = run(["status", "--json"], Fake(st))
    assert json.loads(out)["bigbun"] is None


def test_log_by_big_bun():
    st = state()
    base = st["log"]["1"][0]
    st["log"]["1"] = [dict(base, id=1, state="delivered", decided_by="Big Bun"),
                      dict(base, id=2, state="dropped", decided_by=None),
                      dict(base, id=3)]
    _, out, _, _ = run(["log", "tooling"], Fake(st))
    lines = out.strip().splitlines()
    assert "(delivered, by Big Bun)" in lines[0]
    assert "(dropped)" in lines[1] and "by Big Bun" not in lines[1]
    assert "(delivered)" in lines[2]
    _, out, _, _ = run(["log", "tooling", "--json"], Fake(st))
    assert [m["decided_by"] for m in json.loads(out)] == ["Big Bun", None, None]


# ---- backlog batch

class Tty(io.StringIO):
    def isatty(self):
        return True


def run_tty(argv, stdin="", fake=None):
    out, err = io.StringIO(), io.StringIO()
    fake = fake or Fake()
    code = cli.main(argv, call=fake, stdin=Tty(stdin), stdout=out, stderr=err)
    return code, out.getvalue(), err.getvalue(), fake


def _bigbun_env(tmp_path, monkeypatch):
    from fluffle import workspace
    monkeypatch.setenv("FLUFFLE_STATE_DIR", str(tmp_path / "state"))
    calls = []
    monkeypatch.setattr(workspace, "respawn_bigbun", lambda **kw: calls.append(1) or True)
    return calls


def test_bigbun_new_asks_on_tty_and_yes_proceeds(tmp_path, monkeypatch):
    from fluffle import bigbun
    calls = _bigbun_env(tmp_path, monkeypatch)
    before = bigbun.session_id()
    code, out, err, _ = run_tty(["bigbun", "--new"], stdin="y\n")
    assert code == 0 and calls == [1] and bigbun.session_id() != before
    # stdout may be piped: the question goes to stderr
    assert "start a new Big Bun conversation? the current one is replaced [y/N]" in err
    assert "[y/N]" not in out


@pytest.mark.parametrize("answer", ["n\n", "\n", "", "yes please\n"])
def test_bigbun_new_declined_changes_nothing(tmp_path, monkeypatch, answer):
    from fluffle import bigbun
    calls = _bigbun_env(tmp_path, monkeypatch)
    before = bigbun.session_id()
    code, _, _, f = run_tty(["bigbun", "--new"], stdin=answer)
    assert code == 1 and calls == [] and f.ops == [] and bigbun.session_id() == before


def test_bigbun_new_flag_skips_prompt(tmp_path, monkeypatch):
    calls = _bigbun_env(tmp_path, monkeypatch)
    for flag in ("--yes", "-y"):
        code, out, err, _ = run_tty(["bigbun", "--new", flag])
        assert code == 0 and "[y/N]" not in out and "[y/N]" not in err
    assert calls == [1, 1]


def test_bigbun_new_no_tty_no_yes_refuses(tmp_path, monkeypatch):
    from fluffle import bigbun
    calls = _bigbun_env(tmp_path, monkeypatch)
    before = bigbun.session_id()
    code, _, err, f = run(["bigbun", "--new"])
    assert code == 2 and "--yes" in err and calls == [] and f.ops == []
    assert bigbun.session_id() == before


def test_log_rejects_n_below_one():
    for n in ("0", "-1", "-20"):
        code, out, err, _ = run(["log", "tooling", "-n", n])
        assert code == 2 and out == "" and "-n" in err


def test_log_clamps_n_over_cap_with_note():
    st = state()
    st["log"]["1"] = [dict(st["log"]["1"][0], id=i) for i in range(1, 251)]
    code, out, err, _ = run(["log", "tooling", "-n", "500"], Fake(st))
    assert code == 0 and len(out.strip().splitlines()) == 200
    assert err == "fluffle: showing at most 200 messages\n"
    code, out, err, _ = run(["log", "tooling", "-n", "200"], Fake(st))
    assert code == 0 and err == ""


class BadUtf8(io.StringIO):
    def read(self, *a):
        raise UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid start byte")


def test_send_invalid_utf8_stdin_is_usage_error():
    out, err = io.StringIO(), io.StringIO()
    code = cli.main(["send", "tooling", "peek"], call=Fake(), stdin=BadUtf8(), stdout=out, stderr=err)
    assert code == 2 and "UTF-8" in err.getvalue() and "Traceback" not in err.getvalue()


class PipeClosed(io.StringIO):
    def write(self, s):
        raise BrokenPipeError()


def test_broken_pipe_exits_quietly_with_zero():
    err = io.StringIO()
    code = cli.main(["log", "tooling"], call=Fake(), stdin=io.StringIO(), stdout=PipeClosed(), stderr=err)
    assert code == cli.EXIT_BROKEN_PIPE == 0 and err.getvalue() == ""


@pytest.mark.parametrize("argv", [["status"], ["held"], ["log", "tooling"], ["log", "tooling", "--json"],
                                  ["status", "--json"], ["send", "tooling", "peek", "hi"]])
def test_odd_state_shape_is_clean_error(argv):
    st = state()
    del st["members"][0]["name"]
    del st["held"][0]["body"]
    del st["log"]["1"][0]["state"]
    st["fluffles"][0]["name"] = None
    code, _, err, _ = run(argv, Fake(st))
    assert code == 1 and err.startswith("fluffle: unexpected response from fluffled (")
    assert err.endswith("); restart fluffled?\n") and "Traceback" not in err


def test_unknown_op_says_fluffled_is_older():
    older = "fluffle: fluffled is older than this command; restart it (fluffle --stop, then fluffle)\n"
    code, _, err, _ = run(["status"], Fake(raises=DaemonError("unknown op 'state'")))
    assert code == 1 and err == older
    code, _, err, _ = run(["approve", "7"], Fake(error="unknown op 'decide'"))
    assert code == 1 and err == older


def test_bigbun_new_unknown_op_says_fluffled_is_older(tmp_path, monkeypatch):
    _bigbun_env(tmp_path, monkeypatch)
    code, _, err, _ = run(["bigbun", "--new", "-y"], Fake(error="unknown op 'set_bigbun'"))
    assert code == 1 and "fluffled is older than this command" in err


def test_status_held_wording():
    _, out, _, _ = run(["status"])
    assert "held: 1 waiting for your approval\n" in out and "(fluffle held)" not in out
    st = state()
    st["held"] = []
    _, out, _, _ = run(["status"], Fake(st))
    assert "held: none\n" in out


# ---- review fixes

def test_odd_state_names_the_exception(monkeypatch):
    monkeypatch.delenv("FLUFFLE_DEBUG", raising=False)
    st = state()
    del st["members"][0]["name"]
    code, _, err, _ = run(["status"], Fake(st))
    assert code == 1 and err == "fluffle: unexpected response from fluffled (KeyError: 'name'); restart fluffled?\n"


def test_odd_state_traceback_with_fluffle_debug(monkeypatch):
    monkeypatch.setenv("FLUFFLE_DEBUG", "1")
    st = state()
    del st["members"][0]["name"]
    code, _, err, _ = run(["status"], Fake(st))
    assert code == 1 and "Traceback" in err and "KeyError" in err
    assert err.endswith("fluffle: unexpected response from fluffled (KeyError: 'name'); restart fluffled?\n")


def test_cli_bug_outside_state_reading_is_not_hidden():
    # A KeyError from somewhere other than reading fluffled's reply is a bug: let it show.
    with pytest.raises(KeyError):
        run(["approve", "7"], Fake(raises=KeyError("boom")))


def test_log_shows_edited_body():
    st = state()
    base = st["log"]["1"][0]
    st["log"]["1"] = [dict(base, id=1, body="run tests", edited_body="run unit tests"),
                      dict(base, id=2, body="plain")]
    _, out, _, _ = run(["log", "tooling"], Fake(st))
    lines = out.strip().splitlines()
    assert lines[0].endswith("run unit tests (edited)") and "run tests" not in lines[0].replace("run unit tests", "")
    assert lines[1].endswith("plain") and "(edited)" not in lines[1]
    _, out, _, _ = run(["log", "tooling", "--json"], Fake(st))
    rows = json.loads(out)
    assert [(r["body"], r["edited"]) for r in rows] == [("run unit tests", True), ("plain", False)]


# --- spawn --------------------------------------------------------------------------------------------------------


class FakeSpawner:
    def __init__(self, outcome=None, error=None):
        self.calls, self.prompts, self.outcome, self.error = [], [], outcome, error

    def spawn(self, fluffle_id, mode, cwd, name, brief=True, prompt=None):
        from fluffle import spawn
        self.calls.append((fluffle_id, mode, cwd, name, brief))
        self.prompts.append(prompt)
        if self.error:
            raise spawn.LaunchError(self.error)
        return self.outcome or spawn.Outcome("sid-1", name, "%20", 'window 2 "x"', None, True)


def spawn_modes(home):
    from fluffle.modes import Mode, ModeSet
    return ModeSet((Mode("work", home / "code", "services", "work"), Mode("play", home / "toys")))


def run_spawn(argv, spawner, call=None, modes=None):
    out, err = io.StringIO(), io.StringIO()
    modes = modes or spawn_modes(Path("/home/u"))
    code = cli.main(argv, call=call or Fake(), stdout=out, stderr=err, spawner=lambda c: spawner,
                    modes=lambda: modes)
    return code, out.getvalue(), err.getvalue()


def test_spawn_into_a_directory(tmp_path):
    sp = FakeSpawner()
    code, out, err = run_spawn(["spawn", "tooling", "play", "-d", str(tmp_path), "--name", "toy"], sp)
    assert code == 0, err
    assert [(c[0], c[1].name, *c[2:]) for c in sp.calls] == [(1, "play", str(tmp_path.resolve()), "toy", True)]
    assert "toy joined" in out


def test_spawn_default_name_is_the_directory(tmp_path):
    sp = FakeSpawner()
    d = tmp_path / "shop"
    d.mkdir()
    run_spawn(["spawn", "#1", "work", "-d", str(d)], sp)
    assert sp.calls[0][3] == "shop"


def test_spawn_sub_resolves_under_the_modes_sub_parent(tmp_path):
    (tmp_path / "code/services/shop").mkdir(parents=True)
    sp = FakeSpawner()
    code, _, err = run_spawn(["spawn", "tooling", "work", "-s", "shop"], sp, modes=spawn_modes(tmp_path))
    assert code == 0, err
    assert sp.calls[0][2] == str((tmp_path / "code/services/shop").resolve())


def test_spawn_without_a_mode_uses_the_first(tmp_path):
    (tmp_path / "code").mkdir()
    sp = FakeSpawner()
    code, _, err = run_spawn(["spawn", "tooling"], sp, modes=spawn_modes(tmp_path))
    assert code == 0, err
    assert sp.calls[0][1].name == "work" and sp.calls[0][2] == str((tmp_path / "code").resolve())


def test_spawn_reports_mode_problems(tmp_path):
    from fluffle.modes import ModeSet, default_mode
    modes = ModeSet((default_mode(tmp_path),), ("mode Bad: the name must be lowercase",), configured=False)
    code, _, err = run_spawn(["spawn", "tooling"], FakeSpawner(), modes=modes)
    assert code == 0 and "modes: mode Bad" in err


def test_spawn_not_joined_exits_1(tmp_path):
    from fluffle import spawn
    sp = FakeSpawner(spawn.Outcome(None, "x", "%20", "w", None, False, "did not show up"))
    code, out, _ = run_spawn(["spawn", "tooling", "play", "-d", str(tmp_path)], sp)
    assert code == 1 and "not joined" in out


def test_spawn_errors(tmp_path):
    code, _, err = run_spawn(["spawn", "tooling", "play", "-d", str(tmp_path / "nope")], FakeSpawner())
    assert code == 1 and "no such directory" in err
    code, _, err = run_spawn(["spawn", "tooling", "play", "-d", str(tmp_path)], FakeSpawner(error="no tmux session"))
    assert code == 1 and "no tmux session" in err
    code, _, err = run_spawn(["spawn", "nosuch", "play", "-d", str(tmp_path)], FakeSpawner())
    assert code == 2
    code, _, err = run_spawn(["spawn", "tooling", "sudo"], FakeSpawner())
    assert code == 1 and "unknown mode: sudo (configured: work, play)" in err
    code, _, _ = run_spawn(["spawn", "tooling", "play", "-s", "a", "-d", str(tmp_path)], FakeSpawner())
    assert code == 2


def test_spawn_no_brief(tmp_path):
    sp = FakeSpawner()
    run_spawn(["spawn", "tooling", "play", "-d", str(tmp_path), "--no-brief"], sp)
    assert sp.calls[0][4] is False


@pytest.mark.parametrize("flag", ["-p", "--prompt"])
def test_spawn_passes_the_starter_prompt(tmp_path, flag):
    sp = FakeSpawner()
    code, _, err = run_spawn(["spawn", "tooling", "play", "-d", str(tmp_path), flag, "fix the spawn bug"], sp)
    assert code == 0, err
    assert sp.prompts == ["fix the spawn bug"]


def test_spawn_without_a_prompt_passes_none(tmp_path):
    sp = FakeSpawner()
    run_spawn(["spawn", "tooling", "play", "-d", str(tmp_path)], sp)
    assert sp.prompts == [None]


ORPHAN_REFUSAL = "fluffle: orphans runs in a terminal (the Big Bun has its bigbun_orphans tool)\n"


@pytest.fixture
def orphan_env(monkeypatch):
    """A terminal with no real git, transcripts or claude behind the orphan pipeline. Returns the tagger's calls;
    set `orphan_env.reply` to what it should answer."""
    class Tagger(list):
        reply: dict | None = {}

        def __call__(self, digests, **kwargs):
            self.append([d.sid for d in digests])
            return self.reply

    def digest(session, **kwargs):
        cwd = session.get("cwd") or ""
        return orphans.Digest(sid=session["sessionId"], name=session.get("name") or "", cwd=cwd, status="idle",
                              repo=Path(cwd).name or None, branch=None, prompts=("do the thing",), actions=(),
                              paths=(), tickets=())

    tagger = Tagger()
    monkeypatch.delenv("CLAUDE_CODE_SESSION_ID", raising=False)
    monkeypatch.delenv("FLUFFLE_ORPHANS_MODEL", raising=False)
    monkeypatch.setattr(orphans, "digest", digest)
    monkeypatch.setattr(orphans, "structural_tags", lambda d, home=None: {f"repo:{d.repo}": 3.0} if d.repo else {})
    monkeypatch.setattr(orphans, "topic_tags", tagger)
    return tagger


def orphan_state(*loose):
    """Two one-member fluffles, plus `loose` (sid, name, cwd) sessions in neither."""
    members = [("m1", "releaser", "/work/app", 1, "release"), ("m2", "mailer", "/work/mail", 2, "mail")]
    rows = [(sid, name, cwd) for sid, name, cwd, _, _ in members] + list(loose)
    return {
        "fluffles": [{"id": fid, "name": fluffle} for *_, fid, fluffle in members],
        "members": [{"session_id": sid, "name": name, "cwd": cwd, "fluffle_id": fid}
                    for sid, name, cwd, fid, _ in members],
        "sessions": [{"sessionId": sid, "name": name, "cwd": cwd, "pid": i, "startedAt": i}
                     for i, (sid, name, cwd) in enumerate(rows, 1)],
        "removed": [],
        "sessions_age": 1.0,
    }


class OrphanFake:
    def __init__(self, st, error=None):
        self.st, self.error, self.ops = st, error, []

    def __call__(self, op, *, timeout=5.0):
        self.ops.append(op)
        if self.error:
            raise DaemonError(self.error)
        if op["op"] == "bigbun_overview":  # members nested under their fluffle, as the daemon sends them
            nested = [{**f, "members": [m for m in self.st["members"] if m["fluffle_id"] == f["id"]]}
                      for f in self.st["fluffles"]]
            return {"ok": True, "fluffles": nested,
                    **{k: self.st[k] for k in ("sessions", "removed", "sessions_age") if k in self.st}}
        return {"ok": True, **self.st}


LOOSE = (("s9", "fixer", "/work/app"), ("s10", "alpha", "/work/other"), ("s11", "beta", "/work/other"),
         ("s12", "lonely", "/work/lone"))


def test_orphans_terminal_uses_state(orphan_env):
    orphan_env.reply = {"m1": {"topic:release": 3.0}, "s9": {"topic:release": 3.0}}
    code, out, err, f = run(["orphans"], OrphanFake(orphan_state(*LOOSE)))
    assert (code, err) == (0, "")
    assert f.ops == [{"op": "state"}]
    assert out.splitlines() == [
        "fixer  → release (repo:app, topic:release)",
        'alpha  → new fluffle "other" with beta (repo:other)',
        'beta  → new fluffle "other" with alpha (repo:other)',
        "lonely  → no match",
    ]
    assert [sorted(sids) for sids in orphan_env] == [sorted(["m1", "m2", "s9", "s10", "s11", "s12"])]


def test_orphans_in_session_uses_bigbun_overview(orphan_env, monkeypatch):
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "b0")
    code, out, _, f = run(["orphans"], OrphanFake(orphan_state(*LOOSE)))
    assert code == 0
    assert f.ops == [{"op": "bigbun_overview", "sid": "b0"}]
    assert "fixer  → release (repo:app)" in out


@pytest.mark.parametrize("error", ["only the Big Bun can use this", "operator only: run from a Claude session"])
def test_orphans_non_bigbun_session_refused_cleanly(orphan_env, monkeypatch, error):
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "s9")
    code, out, err, _ = run(["orphans"], OrphanFake(orphan_state(), error))
    assert (code, out, err) == (1, "", ORPHAN_REFUSAL)


def test_orphans_other_daemon_errors_keep_their_text(orphan_env, monkeypatch):
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "s9")
    code, _, err, _ = run(["orphans"], OrphanFake(orphan_state(), "not your session: session not found"))
    assert (code, err) == (1, "fluffle: not your session: session not found\n")


@pytest.mark.parametrize("argv, env", [(["--no-model"], None), ([], "off")])
def test_orphans_json_shape(orphan_env, monkeypatch, argv, env):
    if env:
        monkeypatch.setenv("FLUFFLE_ORPHANS_MODEL", env)
    code, out, _, _ = run(["orphans", "--json", *argv], OrphanFake(orphan_state(*LOOSE)))
    data = json.loads(out)
    assert code == 0 and orphan_env == []
    assert list(data) == ["orphans", "members", "tags", "proposals", "model"]
    assert [d["sid"] for d in data["members"]] == ["m1", "m2"]
    assert list(data["members"][0]) == list(data["orphans"][0])
    assert data["model"] == "off"
    assert [d["sid"] for d in data["orphans"]] == ["s9", "s10", "s11", "s12"]
    assert data["orphans"][0]["prompts"] == ["do the thing"]
    assert sorted(data["tags"]) == sorted(["m1", "m2", "s9", "s10", "s11", "s12"])
    assert [p["sid"] for p in data["proposals"]] == ["s9", "s10", "s11", "s12"]
    assert data["proposals"][1]["group"] == ["s10", "s11"]


@pytest.mark.parametrize("age", [None, 31.0])
@pytest.mark.parametrize("in_session", [False, True])
def test_orphans_refuses_a_stale_session_list(orphan_env, monkeypatch, age, in_session):
    if in_session:
        monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "b0")
    st = orphan_state(*LOOSE)
    st["sessions_age"] = age
    code, out, err, _ = run(["orphans", "--json"], OrphanFake(st))
    assert (code, out) == (1, "")
    assert err == "fluffle: session list unavailable (claude agents failing); try again shortly\n"
    assert orphan_env == []


@pytest.mark.parametrize("key", ["removed", "sessions_age"])
@pytest.mark.parametrize("in_session", [False, True])
def test_orphans_refuses_an_older_fluffled(orphan_env, monkeypatch, key, in_session):
    if in_session:
        monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "b0")
    st = orphan_state(*LOOSE)
    del st[key]  # without "removed", a removed member would be proposed back into its fluffle
    code, out, err, _ = run(["orphans"], OrphanFake(st))
    assert (code, out) == (1, "")
    assert err == "fluffle: fluffled is older than this command; restart it (fluffle --stop, then fluffle)\n"
    assert orphan_env == []


def test_orphans_json_is_cleaned_of_hidden_characters(orphan_env):
    st = orphan_state(("s9", "fix\u200ber\x1b", "/work/app"))
    _, out, _, _ = run(["orphans", "--json", "--no-model"], OrphanFake(st))
    assert json.loads(out)["orphans"][0]["name"] == "fixer"


def test_orphans_json_carries_member_prompts_and_actions(orphan_env, monkeypatch):
    def digest(session, **kwargs):
        sid = session["sessionId"]
        return orphans.Digest(sid=sid, name=session.get("name") or "", cwd="", status="idle", repo=None, branch=None,
                              prompts=(f"prompt of {sid}\u200b",), actions=(f"Bash from {sid}",), paths=(),
                              tickets=())

    monkeypatch.setattr(orphans, "digest", digest)
    _, out, _, _ = run(["orphans", "--json", "--no-model"], OrphanFake(orphan_state(*LOOSE)))
    member = json.loads(out)["members"][0]
    assert (member["prompts"], member["actions"]) == (["prompt of m1"], ["Bash from m1"])


def test_orphans_with_none_skips_the_tagger(orphan_env):
    code, out, _, _ = run(["orphans"], OrphanFake(orphan_state()))
    assert (code, out) == (0, "no orphaned sessions\n")
    assert orphan_env == []


def test_orphans_json_with_none_digests_nothing_and_says_model_off(orphan_env, monkeypatch):
    digested = []
    monkeypatch.setattr(orphans, "digest", lambda session, **kw: digested.append(session))
    code, out, _, _ = run(["orphans", "--json"], OrphanFake(orphan_state()))
    assert code == 0 and digested == [] and orphan_env == []
    assert json.loads(out) == {"orphans": [], "members": [], "tags": {}, "proposals": [], "model": "off"}


def test_orphans_tagger_failure_says_so(orphan_env):
    orphan_env.reply = None
    code, out, err, _ = run(["orphans"], OrphanFake(orphan_state(*LOOSE)))
    assert code == 0 and "fixer  → release (repo:app)" in out
    assert err == "(topic tagging failed; structural tags only)\n"


def test_orphans_score_file_merges_tags(orphan_env, tmp_path):
    # the unrelated fourth session makes a tag shared by two rare enough to reach the minimum score
    fake = lambda: OrphanFake(orphan_state(("s9", "fixer", "/work/solo"), LOOSE[3]))  # noqa: E731
    _, out, _, _ = run(["orphans", "--no-model"], fake())
    assert out == "fixer  → no match\nlonely  → no match\n"
    scores = tmp_path / "f.json"
    scores.write_text(json.dumps({"tags": {
        "s9": {"topic:release": 3, "repo:mail": 3, "topic:Bad": 3, "topic:text": "3"},
        "m2": {"topic:release": 99},
        "nobody": {"topic:release": 3},
    }}))
    code, out, _, _ = run(["orphans", "--score", str(scores)], fake())
    assert (code, out) == (0, "fixer  → mail (topic:release)\nlonely  → no match\n")
    _, out, _, _ = run(["orphans", "--json", "--score", str(scores)], fake())
    data = json.loads(out)
    assert data["model"] == "supplied" and orphan_env == []
    assert data["tags"]["s9"] == {"repo:solo": 3.0, "topic:release": 3.0}
    assert data["tags"]["m2"] == {"repo:mail": 3.0, "topic:release": 3.0}
    assert "nobody" not in data["tags"]


@pytest.mark.parametrize("content", [None, b"nope", b"\xff", b"[]", b"{}", b'{"tags": []}', b'{"tags": {"s9": 3}}',
                                     b"[" * 100_000])
def test_orphans_malformed_score_file_is_usage_error(orphan_env, tmp_path, content):
    scores = tmp_path / "f.json"
    if content is not None:
        scores.write_bytes(content)
    code, out, err, f = run(["orphans", "--score", str(scores)], OrphanFake(orphan_state(*LOOSE)))
    assert (code, out, f.ops) == (2, "", [])
    assert err.startswith("fluffle: --score: ") and err.count("\n") == 1
