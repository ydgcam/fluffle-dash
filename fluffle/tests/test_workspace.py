import shlex
import subprocess
import sys

import pytest

from fluffle import bigbun, workspace


class Tmux:
    """Records tmux calls; answers has-session / split-window / new-session / list-panes."""
    def __init__(self, has_session=False, panes="", prefix=None):
        self.calls = []
        self.has_session = has_session
        self.panes = panes
        self.prefix = prefix  # what `show -gv prefix` prints; None fails the call

    def __call__(self, cmd, **kw):
        self.calls.append(cmd)
        sub = cmd[3]
        out, rc = "", 0
        if sub == "has-session":
            rc = 0 if self.has_session else 1
        elif sub == "new-session":
            out = "%1\n"
        elif sub == "split-window":
            out = "%2\n"
        elif sub == "list-panes":
            out = self.panes
        elif sub == "show":
            out, rc = (f"{self.prefix}\n", 0) if self.prefix is not None else ("", 1)
        if kw.get("check") and rc:
            raise subprocess.CalledProcessError(rc, cmd)
        return subprocess.CompletedProcess(cmd, rc, stdout=out, stderr="")

    def subs(self):
        return [c[3] for c in self.calls]


class Exec:
    def __call__(self, file, args, env):
        self.file, self.args, self.env = file, args, dict(env)


@pytest.fixture
def ws(tmp_path, monkeypatch):
    monkeypatch.setenv("FLUFFLE_STATE_DIR", str(tmp_path / "state dir"))
    monkeypatch.setenv("FLUFFLE_RUNTIME_DIR", str(tmp_path / "rt"))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude"))
    return tmp_path


def test_no_tmux_runs_switchboard_alone(ws):
    t, ex = Tmux(), Exec()
    workspace.main(tmux=None, run=t, execvpe=ex, env={"PATH": "/bin"})
    assert ex.args == [sys.executable, "-m", "fluffle.switchboard"]
    assert t.calls == []


def test_creates_layout_then_attaches(ws):
    t, ex = Tmux(), Exec()
    workspace.main(tmux="/usr/bin/tmux", run=t, execvpe=ex, env={"PATH": "/bin"})
    sock = str(workspace.socket())
    assert all(c[:3] == ["/usr/bin/tmux", "-S", sock] for c in t.calls)
    assert t.subs() == ["has-session", "new-session", "set-option", "set-option",
                        "split-window", "set-option", "select-pane"]
    new = t.calls[1]
    assert new[4:8] == ["-d", "-s", "fluffle", "-P"] or "-d" in new
    assert "FLUFFLE_TMUX_SOCKET=" in new[-1] and "-m fluffle.switchboard" in new[-1]
    split = t.calls[4]
    assert "-h" in split and split[split.index("-c") + 1] == str(bigbun.bigbun_dir())
    assert shlex.split(split[-1])[4:] == bigbun.argv(bigbun.session_id())
    assert ["set-option", "-t", "fluffle", "remain-on-exit", "on"] == t.calls[3][3:]
    assert t.calls[5][3:] == ["set-option", "-p", "-t", "%2", "@fluffle_role", "bigbun"]
    assert t.calls[6][3:] == ["select-pane", "-t", "%1"]
    assert ex.file == "/usr/bin/tmux"
    assert ex.args == ["/usr/bin/tmux", "-S", sock, "attach", "-t", "fluffle"]


def test_existing_session_only_attaches(ws):
    t, ex = Tmux(has_session=True, panes="%1 switchboard 0\n%2 bigbun 0\n"), Exec()
    workspace.main(tmux="/usr/bin/tmux", run=t, execvpe=ex, env={})
    assert {"new-session", "split-window", "respawn-pane"}.isdisjoint(t.subs())
    assert ex.args[-3:] == ["attach", "-t", "fluffle"]


def test_inside_our_server_switches_client(ws):
    t, ex = Tmux(has_session=True), Exec()
    workspace.main(tmux="/usr/bin/tmux", run=t, execvpe=ex,
                   env={"TMUX": f"{workspace.socket()},123,0"})
    assert ex.args[-3:] == ["switch-client", "-t", "fluffle"]
    assert "TMUX" in ex.env


def test_inside_another_tmux_attaches_nested_without_TMUX(ws):
    t, ex = Tmux(has_session=True), Exec()
    workspace.main(tmux="/usr/bin/tmux", run=t, execvpe=ex,
                   env={"TMUX": "/tmp/other,1,0", "PATH": "/bin"})
    assert ex.args[-3:] == ["attach", "-t", "fluffle"]
    assert "TMUX" not in ex.env and ex.env["PATH"] == "/bin"


def test_paths_with_spaces_survive(ws):
    t, ex = Tmux(), Exec()
    workspace.main(tmux="/usr/bin/tmux", run=t, execvpe=ex, env={})
    assert " " in str(bigbun.bigbun_dir())
    assert shlex.split(t.calls[4][-1])[4:] == bigbun.argv(bigbun.session_id())
    sw = shlex.split(t.calls[1][-1])
    assert sw[0] == "env" and sw[-2:] == ["-m", "fluffle.switchboard"]


def test_bigbun_pane_found_by_role(ws):
    t = Tmux(has_session=True, panes="%1  0\n%2 bigbun 0\n")
    assert workspace.bigbun_pane(run=t, tmux="/usr/bin/tmux") == "%2"
    t = Tmux(has_session=True, panes="%1  0\n")
    assert workspace.bigbun_pane(run=t, tmux="/usr/bin/tmux") is None


def test_respawn_bigbun(ws):
    t = Tmux(has_session=True, panes="%1  0\n%2 bigbun 0\n")
    assert workspace.respawn_bigbun(run=t, tmux="/usr/bin/tmux") is True
    resp = t.calls[-1]
    assert resp[3:7] == ["respawn-pane", "-k", "-t", "%2"]
    assert resp[resp.index("-c") + 1] == str(bigbun.bigbun_dir())
    assert shlex.split(resp[-1])[4:] == bigbun.argv(bigbun.session_id())
    t = Tmux(has_session=False)
    assert workspace.respawn_bigbun(run=t, tmux="/usr/bin/tmux") is False
    assert "respawn-pane" not in t.subs()
    assert workspace.respawn_bigbun(run=Tmux(), tmux=None) is False


def test_tmux_failure_falls_back_to_switchboard(ws, capsys):
    class Broken(Tmux):
        def __call__(self, cmd, **kw):
            if cmd[3] == "new-session":
                self.calls.append(cmd)
                raise subprocess.CalledProcessError(1, cmd, stderr="socket path too long")
            return super().__call__(cmd, **kw)
    t, ex = Broken(), Exec()
    workspace.main(tmux="/usr/bin/tmux", run=t, execvpe=ex, env={})
    assert ex.args == [sys.executable, "-m", "fluffle.switchboard"]
    assert "socket path too long" in capsys.readouterr().err


def test_bigbun_status(ws):
    assert workspace.bigbun_status(run=Tmux(has_session=True, panes="%1  0\n%2 bigbun 0\n"),
                                   tmux="/usr/bin/tmux") == "running"
    assert workspace.bigbun_status(run=Tmux(has_session=True, panes="%1  0\n%2 bigbun 1\n"),
                                   tmux="/usr/bin/tmux") == "not running"
    assert workspace.bigbun_status(run=Tmux(has_session=True, panes="%1  0\n"),
                                   tmux="/usr/bin/tmux") is None
    assert workspace.bigbun_status(run=Tmux(has_session=False), tmux="/usr/bin/tmux") is None


def test_respawn_recreates_a_closed_bigbun_pane(ws):
    t = Tmux(has_session=True, panes="%1  0\n")  # the Big Bun pane was closed (ctrl-b x)
    assert workspace.respawn_bigbun(run=t, tmux="/usr/bin/tmux") is True
    assert t.subs()[-2:] == ["split-window", "set-option"]
    assert t.calls[-1][3:] == ["set-option", "-p", "-t", "%2", "@fluffle_role", "bigbun"]


# ---- review fixes (#12)

def test_create_tags_the_switchboard_pane(ws):
    t = Tmux()
    workspace.main(tmux="/usr/bin/tmux", run=t, execvpe=Exec(), env={})
    assert ["set-option", "-p", "-t", "%1", "@fluffle_role", "switchboard"] in [c[3:] for c in t.calls]


def test_dead_switchboard_is_respawned_by_fluffle(ws):
    t = Tmux(has_session=True, panes="%1 switchboard 1\n%2 bigbun 0\n")
    ex = Exec()
    workspace.main(tmux="/usr/bin/tmux", run=t, execvpe=ex, env={})
    resp = [c for c in t.calls if c[3] == "respawn-pane"]
    assert resp and resp[0][4:6] == ["-k", "-t"] and resp[0][6] == "%1"
    assert "-m fluffle.switchboard" in resp[0][-1]
    assert ex.args[-3:] == ["attach", "-t", "fluffle"]


def test_missing_switchboard_is_recreated_by_fluffle(ws):
    t = Tmux(has_session=True, panes="%2 bigbun 0\n")
    workspace.main(tmux="/usr/bin/tmux", run=t, execvpe=Exec(), env={})
    split = [c for c in t.calls if c[3] == "split-window"]
    assert split and "-b" in split[0] and "-m fluffle.switchboard" in split[0][-1]


def test_live_switchboard_is_left_alone(ws):
    t = Tmux(has_session=True, panes="%1 switchboard 0\n%2 bigbun 0\n")
    workspace.main(tmux="/usr/bin/tmux", run=t, execvpe=Exec(), env={})
    assert {"respawn-pane", "split-window"}.isdisjoint(t.subs())


def test_bigbun_command_drops_pythonpath_and_claudeai_connectors(ws):
    t = Tmux()
    workspace.main(tmux="/usr/bin/tmux", run=t, execvpe=Exec(), env={})
    cmd = shlex.split(next(c for c in t.calls if c[3] == "split-window")[-1])
    assert cmd[:4] == ["env", "-u", "PYTHONPATH", "ENABLE_CLAUDEAI_MCP_SERVERS=false"]
    assert cmd[4:] == bigbun.argv(bigbun.session_id())


# ---- registration (#13)

def test_main_registers_the_bigbun_with_fluffled(ws):
    calls = []
    workspace.main(tmux="/usr/bin/tmux", run=Tmux(), execvpe=Exec(), env={},
                   call=lambda op, **kw: calls.append(op) or {"ok": True})
    assert calls == [{"op": "set_bigbun", "sid": bigbun.session_id()}]


def test_registration_failure_warns_and_continues(ws, capsys):
    from fluffle.client import DaemonError
    ex = Exec()

    def refuse(op, **kw):
        raise DaemonError("operator only: no controlling terminal")
    workspace.main(tmux="/usr/bin/tmux", run=Tmux(), execvpe=ex, env={}, call=refuse)
    assert ex.args[-3:] == ["attach", "-t", "fluffle"]
    assert "operator only" in capsys.readouterr().err


def test_no_tmux_does_not_register(ws):
    calls = []
    workspace.main(tmux=None, run=Tmux(), execvpe=Exec(), env={},
                   call=lambda op, **kw: calls.append(op))
    assert calls == []


# ---- tmux timeouts and the nested-attach hint

def _hang(cmd, **kw):
    if kw.get("timeout") is None:
        raise AssertionError("tmux call without a timeout")
    raise subprocess.TimeoutExpired(cmd, kw["timeout"])


def test_every_tmux_call_gets_a_timeout(ws):
    seen = []

    class T(Tmux):
        def __call__(self, cmd, **kw):
            seen.append(kw.get("timeout"))
            return super().__call__(cmd, **kw)
    t = T(has_session=True, panes="%1 switchboard 0\n%2 bigbun 0\n")
    workspace.main(tmux="/usr/bin/tmux", run=t, execvpe=Exec(), env={}, call=lambda op: {})
    workspace.respawn_bigbun(run=t, tmux="/usr/bin/tmux")
    workspace.bigbun_status(run=t, tmux="/usr/bin/tmux")
    workspace.kill(run=t, tmux="/usr/bin/tmux")
    assert seen and all(x == workspace.TMUX_TIMEOUT for x in seen)


def test_wedged_tmux_reads_as_failed_call(ws):
    # status polling: a hung tmux means "no workspace", not a hang or a crash
    assert workspace.bigbun_status(run=_hang, tmux="/usr/bin/tmux") is None
    assert workspace.bigbun_pane(run=_hang, tmux="/usr/bin/tmux") is None
    workspace.kill(run=_hang, tmux="/usr/bin/tmux")  # does not raise
    assert workspace.respawn_bigbun(run=_hang, tmux="/usr/bin/tmux") is False


def test_wedged_tmux_in_main_falls_back_to_switchboard_alone(ws, capsys):
    ex = Exec()
    workspace.main(tmux="/usr/bin/tmux", run=_hang, execvpe=ex, env={}, call=lambda op: {})
    assert ex.args == [sys.executable, "-m", "fluffle.switchboard"]
    assert "could not open the tmux workspace" in capsys.readouterr().err


def test_nested_attach_prints_hint(ws, capsys):
    t, ex = Tmux(has_session=True, panes="%1 switchboard 0\n%2 bigbun 0\n"), Exec()
    workspace.main(tmux="/usr/bin/tmux", run=t, execvpe=ex, env={"TMUX": "/other/sock,1,0"},
                   call=lambda op: {})
    assert ex.args[3] == "attach"
    assert "press C-b C-b" in capsys.readouterr().err  # the prefix lookup failed: tmux's default


def test_nested_attach_hint_uses_the_users_prefix(ws, capsys):
    t = Tmux(has_session=True, panes="%1 switchboard 0\n%2 bigbun 0\n", prefix="C-a")
    ex = Exec()
    workspace.main(tmux="/usr/bin/tmux", run=t, execvpe=ex, env={"TMUX": "/other/sock,1,0"},
                   call=lambda op: {})
    show = next(c for c in t.calls if "show" in c)
    assert show == ["/usr/bin/tmux", "-S", "/other/sock", "show", "-gv", "prefix"]  # the outer server
    assert ex.args[3] == "attach"
    assert "fluffle: inside tmux, press C-a C-a" in capsys.readouterr().err


def test_nested_attach_hint_falls_back_on_a_wedged_tmux(ws, capsys):
    def run(cmd, **kw):
        if "show" in cmd:
            raise subprocess.TimeoutExpired(cmd, kw.get("timeout"))
        return Tmux(has_session=True, panes="%1 switchboard 0\n%2 bigbun 0\n")(cmd, **kw)
    ex = Exec()
    workspace.main(tmux="/usr/bin/tmux", run=run, execvpe=ex, env={"TMUX": "/other/sock,1,0"},
                   call=lambda op: {})
    assert ex.args[3] == "attach"
    assert "press C-b C-b" in capsys.readouterr().err


def test_no_hint_outside_tmux_or_on_switch_client(ws, capsys):
    panes = "%1 switchboard 0\n%2 bigbun 0\n"
    workspace.main(tmux="/usr/bin/tmux", run=Tmux(has_session=True, panes=panes), execvpe=Exec(),
                   env={}, call=lambda op: {})
    ex = Exec()
    workspace.main(tmux="/usr/bin/tmux", run=Tmux(has_session=True, panes=panes), execvpe=ex,
                   env={"TMUX": f"{workspace.socket()},1,0"}, call=lambda op: {})
    assert ex.args[3] == "switch-client"
    assert capsys.readouterr().err == ""


# ---- create-or-attach lock (two `fluffle` runs at once)

import fcntl  # noqa: E402
import os  # noqa: E402
import stat  # noqa: E402
import threading  # noqa: E402
import time  # noqa: E402


class SlowTmux(Tmux):
    """Shared by two runs: has-session is slow enough for both to see "no session"
    unless create-or-attach is serialized; new-session makes the session exist."""
    def __init__(self):
        super().__init__()
        self.mu = threading.Lock()

    def __call__(self, cmd, **kw):
        sub = cmd[3]
        if sub == "has-session":
            seen = self.has_session
            time.sleep(0.1)
            with self.mu:
                self.calls.append(cmd)
            rc = 0 if seen else 1
            if kw.get("check") and rc:
                raise subprocess.CalledProcessError(rc, cmd)
            return subprocess.CompletedProcess(cmd, rc, stdout="", stderr="")
        with self.mu:
            if sub == "new-session":
                self.has_session = True
                self.panes = "%1 switchboard 0\n%2 bigbun 0\n"
            return super().__call__(cmd, **kw)


def _lock_is_free() -> bool:
    fd = os.open(workspace.lock_file(), os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except BlockingIOError:
        return False
    finally:
        os.close(fd)


def test_concurrent_runs_create_once_and_both_attach(ws):
    t = SlowTmux()
    execs, rcs = [], []

    class LockCheckingExec(Exec):
        def __call__(self, file, args, env):
            super().__call__(file, args, env)
            execs.append((args, _lock_is_free()))

    def one():
        rcs.append(workspace.main(tmux="/usr/bin/tmux", run=t, execvpe=LockCheckingExec(), env={},
                                  call=lambda op: {}))
    threads = [threading.Thread(target=one) for _ in range(2)]
    for th in threads:
        th.start()
    for th in threads:
        th.join(10)
    assert t.subs().count("new-session") == 1
    assert rcs == [0, 0]
    assert [a[-3:] for a, _ in execs] == [["attach", "-t", "fluffle"]] * 2
    assert all(free for _, free in execs)  # the lock is released before attaching


def test_lock_file_is_private_in_the_runtime_dir(ws):
    workspace.main(tmux="/usr/bin/tmux", run=Tmux(), execvpe=Exec(), env={}, call=lambda op: {})
    lock = workspace.lock_file()
    assert lock.parent == workspace.socket().parent
    assert stat.S_IMODE(lock.stat().st_mode) == 0o600
    assert stat.S_IMODE(lock.parent.stat().st_mode) == 0o700


def test_lock_timeout_exits_nonzero_without_touching_tmux(ws, capsys):
    fd = os.open(workspace.lock_file(), os.O_RDWR | os.O_CREAT, 0o600)
    fcntl.flock(fd, fcntl.LOCK_EX)
    try:
        t, ex = Tmux(), Exec()
        rc = workspace.main(tmux="/usr/bin/tmux", run=t, execvpe=ex, env={}, call=lambda op: {},
                            lock_timeout=0.2)
    finally:
        os.close(fd)
    assert rc != 0
    assert t.calls == [] and not hasattr(ex, "args")
    err = capsys.readouterr().err
    assert "another `fluffle` is still opening the workspace" in err
