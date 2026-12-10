import os
import socket
import subprocess

import pytest

from fluffle import peer
from fluffle.peer import Proc

LAUNCHD = Proc(0, "??", "/sbin/launchd")


def test_terminal_caller_allowed():
    t = {30: Proc(20, "ttys001", "fluffle"), 20: Proc(1, "ttys001", "-zsh"), 1: LAUNCHD}
    assert peer.refusal(30, t) is None


def test_claude_ancestor_refused():
    t = {30: Proc(20, "ttys001", "fluffle"), 20: Proc(10, "ttys001", "claude"),
         10: Proc(1, "ttys001", "-zsh"), 1: LAUNCHD}
    assert "Claude" in peer.refusal(30, t)


def test_npm_claude_ancestor_refused():
    t = {30: Proc(20, "pts/1", "fluffle"),
         20: Proc(1, "pts/1", "node /usr/lib/node_modules/@anthropic-ai/claude-code/cli.js"),
         1: LAUNCHD}
    assert peer.refusal(30, t) is not None


def test_no_tty_refused():
    for tty in ("??", "?", ""):
        t = {30: Proc(20, tty, "python"), 20: Proc(1, "ttys001", "-zsh"), 1: LAUNCHD}
        assert "terminal" in peer.refusal(30, t)


def test_unknown_pid_refused():
    t = {30: Proc(1, "ttys001", "fluffle"), 1: LAUNCHD}
    assert peer.refusal(99, {}) is not None
    assert peer.refusal(None, t) is not None
    # a parent missing from the snapshot
    assert peer.refusal(30, {30: Proc(20, "ttys001", "fluffle")}) is not None


def test_cycle_terminates_and_refuses():
    t = {30: Proc(31, "ttys001", "a"), 31: Proc(30, "ttys001", "b")}
    assert peer.refusal(30, t) is not None
    assert peer.refusal(30, {30: Proc(30, "ttys001", "a")}) is not None


def test_is_claude():
    for c in ("claude", "/opt/homebrew/bin/claude --resume", "CLAUDE",
              "node /x/node_modules/@anthropic-ai/claude-code/cli.js"):
        assert peer.is_claude(c), c
    for c in ("vim ~/.claude/x", "claude-env-thing", "-zsh", ""):
        assert not peer.is_claude(c), c


def test_parse_ps_keeps_spaces_in_command():
    out = "  12     1 ttys001  /bin/zsh -l -c foo bar\n"
    assert peer.parse_ps(out) == {12: Proc(1, "ttys001", "/bin/zsh -l -c foo bar")}


def test_parse_ps_skips_garbage_lines():
    out = "junk\n  12     1 ttys001  zsh\n\n x y z w\n"
    assert peer.parse_ps(out) == {12: Proc(1, "ttys001", "zsh")}


class _Writer:
    def get_extra_info(self, key):
        return object()


async def test_process_table_failure_refuses_via_check(monkeypatch):
    def boom():
        raise subprocess.CalledProcessError(1, "ps")
    monkeypatch.setattr(peer, "process_table", boom)
    monkeypatch.setattr(peer, "peer_pid", lambda sock: 1)
    assert await peer.check(_Writer()) is not None


async def test_peer_pid_failure_refuses_via_check(monkeypatch):
    def boom(sock):
        raise OSError("no peer")
    monkeypatch.setattr(peer, "peer_pid", boom)
    assert await peer.check(_Writer()) is not None


def test_peer_pid_real_socketpair():
    a, b = socket.socketpair(socket.AF_UNIX)
    try:
        assert peer.peer_pid(a) == os.getpid()
    finally:
        a.close()
        b.close()


def test_process_table_real_includes_self():
    t = peer.process_table()
    assert t[os.getpid()].ppid == os.getppid()


def test_process_table_uses_absolute_ps(monkeypatch):
    # A ps earlier on PATH (e.g. ~/bin/ps, user-writable) must not be able to fake the table.
    seen = []

    def fake_run(argv, **kw):
        seen.append(argv[0])
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")
    monkeypatch.setattr(peer.subprocess, "run", fake_run)
    peer.process_table()
    assert seen and set(seen) == {"/bin/ps"}


def _ps_times_out(monkeypatch, seen=None):
    def fake_run(argv, **kw):
        if seen is not None:
            seen.append(kw.get("timeout"))
        raise subprocess.TimeoutExpired(argv, kw.get("timeout"))
    monkeypatch.setattr(peer.subprocess, "run", fake_run)


def test_ps_timeout_propagates_from_process_table(monkeypatch):
    seen = []
    _ps_times_out(monkeypatch, seen)
    with pytest.raises(subprocess.TimeoutExpired):
        peer.process_table()
    assert seen == [peer.PS_TIMEOUT]  # bounded, so a hung ps cannot hang fluffled


async def test_ps_timeout_refuses_via_check(monkeypatch):
    _ps_times_out(monkeypatch)
    monkeypatch.setattr(peer, "peer_pid", lambda sock: 1)
    reason = await peer.check(_Writer())
    assert reason == "peer check failed (TimeoutExpired)"


async def test_ps_timeout_fails_session_pid_lookup(monkeypatch):
    # session_pid raises on lookup failure; fluffled turns that into a refusal.
    _ps_times_out(monkeypatch)
    monkeypatch.setattr(peer, "peer_pid", lambda sock: 1)
    with pytest.raises(subprocess.TimeoutExpired):
        await peer.session_pid(_Writer())


# ---- session binding (#10)

def test_nearest_claude_direct_parent():
    t = {30: Proc(20, "??", "python -m fluffle.hook drain"), 20: Proc(100, "??", "bash fluffle-hook"),
         100: Proc(1, "ttys001", "claude"), 1: LAUNCHD}
    assert peer.nearest_claude(30, t) == 100


def test_nearest_claude_nested():
    t = {30: Proc(200, "??", "hook"), 200: Proc(100, "??", "claude -p"),
         100: Proc(1, "ttys001", "claude"), 1: LAUNCHD}
    assert peer.nearest_claude(30, t) == 200


def test_nearest_claude_none():
    t = {30: Proc(20, "ttys001", "fluffle"), 20: Proc(1, "ttys001", "-zsh"), 1: LAUNCHD}
    assert peer.nearest_claude(30, t) is None


def test_nearest_claude_cycle():
    assert peer.nearest_claude(30, {30: Proc(31, "?", "a"), 31: Proc(30, "?", "b")}) is None


def test_nearest_claude_missing_parent():
    assert peer.nearest_claude(30, {30: Proc(20, "?", "hook")}) is None


class _SockWriter:
    def __init__(self, sock):
        self.sock = sock

    def get_extra_info(self, key):
        return self.sock


async def test_session_pid_real_from_this_process():
    a, b = socket.socketpair(socket.AF_UNIX)
    try:
        got = await peer.session_pid(_SockWriter(a))
    finally:
        a.close()
        b.close()
    if os.environ.get("CLAUDE_CODE_SESSION_ID"):
        assert isinstance(got, int)
    else:
        assert got is None or isinstance(got, int)


# ---- executable name (comm) and incomplete trees

def test_is_claude_by_executable_name():
    # A path with spaces splits the command line; the executable name still says claude.
    assert peer.is_claude("/Users/x/My Apps/claude --resume", "/Users/x/My Apps/claude")
    assert peer.is_claude("/Users/x/My Apps/claude", "claude")  # Linux: bare 15-char name
    assert not peer.is_claude("/Users/x/My Apps/vim", "/Users/x/My Apps/vim")
    assert not peer.is_claude("claude-env-thing", "claude-env-thing")


def test_parse_comm_keeps_spaces():
    out = "  12 /Users/x/My Apps/claude\n 13 zsh\njunk\n"
    assert peer.parse_comm(out) == {12: "/Users/x/My Apps/claude", 13: "zsh"}


def _fake_ps(monkeypatch, command_out, comm_out, seen=None):
    def fake_run(argv, **kw):
        if seen is not None:
            seen.append((argv, kw))
        fields = argv[-1]
        out = command_out if "command=" in fields else comm_out
        return subprocess.CompletedProcess(argv, 0, stdout=out, stderr="")
    monkeypatch.setattr(peer.subprocess, "run", fake_run)


def test_process_table_detects_claude_under_path_with_spaces(monkeypatch):
    seen = []
    _fake_ps(monkeypatch,
             "30 20 ttys001 fluffle\n20 1 ttys001 /Users/x/My Apps/claude --resume\n1 0 ?? /sbin/launchd\n",
             "30 fluffle\n20 /Users/x/My Apps/claude\n1 /sbin/launchd\n", seen)
    t = peer.process_table()
    assert "Claude" in peer.refusal(30, t)
    assert peer.nearest_claude(30, t) == 20
    assert all(argv[0] == "/bin/ps" and kw["timeout"] == peer.PS_TIMEOUT and kw["check"]
               for argv, kw in seen)


def test_process_table_comm_failure_raises(monkeypatch):
    def fake_run(argv, **kw):
        if "command=" in argv[-1]:
            return subprocess.CompletedProcess(argv, 0, stdout="1 0 ?? launchd\n", stderr="")
        raise subprocess.TimeoutExpired(argv, kw["timeout"])
    monkeypatch.setattr(peer.subprocess, "run", fake_run)
    try:
        peer.process_table()
    except subprocess.TimeoutExpired:
        pass
    else:
        raise AssertionError("comm lookup failure must fail closed")


def test_walk_ending_at_ppid_zero_without_pid1_is_refused():
    # Linux across a pid namespace: the parent outside shows as ppid 0.
    t = {30: Proc(20, "pts/1", "fluffle"), 20: Proc(0, "pts/1", "-bash")}
    assert peer.refusal(30, t) == "process tree incomplete (run fluffle from a terminal in this pid namespace)"


def test_walk_through_pid1_still_allowed():
    t = {30: Proc(20, "pts/1", "fluffle"), 20: Proc(1, "pts/1", "-bash"), 1: Proc(0, "?", "/sbin/init")}
    assert peer.refusal(30, t) is None
