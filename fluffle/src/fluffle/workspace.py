"""`fluffle` with tmux: the switchboard and the Big Bun side by side (#8, #12).

A private tmux server (socket in fluffle's runtime dir) holds one session, `fluffle`:
the switchboard pane and the Big Bun pane. Re-running `fluffle` attaches to it.
Without tmux, `fluffle` opens the switchboard alone, as before.

Panes are addressed by id and the Big Bun pane is found by its pane option
@fluffle_role=bigbun: the user's tmux.conf may renumber panes, and Claude Code
rewrites pane titles.
"""
import contextlib
import fcntl
import os
import shlex
import shutil
import subprocess
import sys
import time
from pathlib import Path

from . import bigbun, client, paths

SESSION = "fluffle"
ROLE = "@fluffle_role"
_FOUND = object()
TMUX_TIMEOUT = 5  # seconds: a wedged tmux must not freeze the switchboard's polling
LOCK_TIMEOUT = 10  # seconds another `fluffle` may hold the create-or-attach lock
_LOCK_POLL = 0.05


def _run(run, cmd, **kw):
    """run(cmd) with a timeout. A tmux that hangs reads as a failed call: a
    CalledProcessError when the caller passed check=True, else returncode 124."""
    try:
        return run(cmd, timeout=TMUX_TIMEOUT, **kw)
    except subprocess.TimeoutExpired:
        detail = f"tmux timed out after {TMUX_TIMEOUT}s"
        if kw.get("check"):
            raise subprocess.CalledProcessError(124, cmd, output="", stderr=detail) from None
        return subprocess.CompletedProcess(cmd, 124, stdout="", stderr=detail)


def socket() -> Path:
    return paths.runtime_dir() / "tmux.sock"


def lock_file() -> Path:
    """Serializes create-or-attach between `fluffle` runs; next to the tmux socket."""
    return paths.runtime_dir() / "workspace.lock"


class LockTimeout(Exception):
    pass


@contextlib.contextmanager
def _workspace_lock(timeout: float):
    """Hold an exclusive flock on lock_file(), waiting up to `timeout` seconds."""
    fd = os.open(lock_file(), os.O_RDWR | os.O_CREAT, 0o600)
    try:
        deadline = time.monotonic() + timeout
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise LockTimeout from None
                time.sleep(_LOCK_POLL)
        yield
    finally:
        os.close(fd)  # closing the only descriptor releases the lock


def _which() -> str | None:
    return shutil.which("tmux")


def _t(tmux: str, *args: str, sock=None) -> list[str]:
    return [tmux, "-S", str(sock or socket()), *args]


def _switchboard_cmd() -> str:
    return shlex.join(["env", f"FLUFFLE_TMUX_SOCKET={socket()}",
                       f"PYTHONPATH={os.environ.get('PYTHONPATH', '')}",
                       sys.executable, "-m", "fluffle.switchboard"])


# The tmux server inherits fluffle.workspace's environment: keep fluffle's PYTHONPATH
# out of the Big Bun (it would shadow modules its hooks and statusline import),
# and keep claude.ai connectors (mail, chat, trackers) off as well as
# --strict-mcp-config does.
_BIGBUN_ENV = ["env", "-u", "PYTHONPATH", "ENABLE_CLAUDEAI_MCP_SERVERS=false"]


def _bigbun_cmd() -> tuple[str, str]:
    """(working dir, command) for the Big Bun pane; writes its files first."""
    d = bigbun.prepare()
    return str(d), shlex.join([*_BIGBUN_ENV, *bigbun.argv(bigbun.session_id())])


def _has_session(tmux: str, run, sock=None) -> bool:
    return _run(run, _t(tmux, "has-session", "-t", SESSION, sock=sock), capture_output=True,
               text=True).returncode == 0


def _find_bigbun(tmux: str, run, sock=None, role="bigbun") -> tuple[str, bool] | None:
    """(pane id, dead) of the pane tagged `role`, or None."""
    if not _has_session(tmux, run, sock):
        return None
    out = _run(run, _t(tmux, "list-panes", "-s", "-t", SESSION, "-F",
                 f"#{{pane_id}} #{{{ROLE}}} #{{pane_dead}}", sock=sock),
              capture_output=True, text=True).stdout
    for line in out.splitlines():
        parts = line.split()
        if len(parts) == 3 and parts[1] == role:
            return parts[0], parts[2] == "1"
    return None


def bigbun_pane(*, run=subprocess.run, tmux=_FOUND, sock=None) -> str | None:
    """The Big Bun pane's id, or None when there is no workspace or pane."""
    tmux = _which() if tmux is _FOUND else tmux
    found = _find_bigbun(tmux, run, sock) if tmux else None
    return found[0] if found else None


def bigbun_status(*, run=subprocess.run, tmux=_FOUND, sock=None) -> str | None:
    """"running", "not running" (its pane is dead), or None (no workspace/pane)."""
    tmux = _which() if tmux is _FOUND else tmux
    found = _find_bigbun(tmux, run, sock) if tmux else None
    if found is None:
        return None
    return "not running" if found[1] else "running"


def kill(*, run=subprocess.run, tmux=_FOUND, sock=None) -> None:
    """End the workspace: the switchboard and the Big Bun."""
    tmux = _which() if tmux is _FOUND else tmux
    if tmux:
        _run(run, _t(tmux, "kill-session", "-t", SESSION, sock=sock), capture_output=True, text=True)


def respawn_bigbun(*, run=subprocess.run, tmux=_FOUND, sock=None) -> bool:
    """Restart the Big Bun pane (same or rotated conversation). False if there
    is no workspace to restart it in."""
    tmux = _which() if tmux is _FOUND else tmux
    if not tmux or not _has_session(tmux, run, sock):
        return False
    pane = bigbun_pane(run=run, tmux=tmux, sock=sock)
    if pane is None:  # the pane was closed outright: make a new one
        _split_bigbun(tmux, run, sock)
        return True
    cwd, cmd = _bigbun_cmd()
    _run(run, _t(tmux, "respawn-pane", "-k", "-t", pane, "-c", cwd, cmd, sock=sock), check=True)
    return True


def _create(tmux: str, run) -> None:
    board = _run(run, _t(tmux, "new-session", "-d", "-s", SESSION, "-P", "-F", "#{pane_id}",
                   _switchboard_cmd()), check=True, capture_output=True, text=True).stdout.strip()
    _run(run, _t(tmux, "set-option", "-p", "-t", board, ROLE, "switchboard"), check=True)
    # A Big Bun that exits leaves its pane, so the switchboard can offer a restart.
    _run(run, _t(tmux, "set-option", "-t", SESSION, "remain-on-exit", "on"), check=True)
    _split_bigbun(tmux, run)
    _run(run, _t(tmux, "select-pane", "-t", board), check=True)


def _split_bigbun(tmux: str, run, sock=None) -> str:
    cwd, cmd = _bigbun_cmd()
    bun = _run(run, _t(tmux, "split-window", "-h", "-t", SESSION, "-c", cwd, "-P", "-F", "#{pane_id}",
                 cmd, sock=sock), check=True, capture_output=True, text=True).stdout.strip()
    _run(run, _t(tmux, "set-option", "-p", "-t", bun, ROLE, "bigbun", sock=sock), check=True)
    return bun


def _heal_switchboard(tmux: str, run) -> None:
    """A switchboard that crashed leaves a dead pane (remain-on-exit) or none:
    bring it back, so `fluffle` never attaches to a workspace without one."""
    found = _find_bigbun(tmux, run, role="switchboard")
    if found is None:
        pane = _run(run, _t(tmux, "split-window", "-h", "-b", "-t", SESSION, "-P", "-F", "#{pane_id}",
                      _switchboard_cmd()), check=True, capture_output=True, text=True).stdout.strip()
        _run(run, _t(tmux, "set-option", "-p", "-t", pane, ROLE, "switchboard"), check=True)
    elif found[1]:
        _run(run, _t(tmux, "respawn-pane", "-k", "-t", found[0], _switchboard_cmd()), check=True)


def _outer_prefix(tmux: str, run, outer_sock: str) -> str:
    """The enclosing tmux server's prefix key (e.g. C-a), or tmux's default C-b
    when it cannot be read."""
    try:
        r = _run(run, _t(tmux, "show", "-gv", "prefix", sock=outer_sock), capture_output=True, text=True)
    except OSError:
        return "C-b"
    words = (r.stdout or "").split() if r.returncode == 0 else []
    return words[0] if len(words) == 1 and words[0].isprintable() else "C-b"


def register(call=client.call, err=None) -> None:
    """Tell fluffled which session is the Big Bun (operator op, #13). Runs from
    the user's terminal, so it passes fluffled's operator check (#9)."""
    try:
        call({"op": "set_bigbun", "sid": bigbun.session_id()})
    except (client.NotRunning, client.DaemonError) as e:
        print(f"fluffle: could not register the Big Bun with fluffled ({e}); "
              "it will not get fluffle mail until `fluffle` runs again", file=err or sys.stderr)


def main(*, tmux=_FOUND, run=subprocess.run, execvpe=os.execvpe, env=None,
         call=client.call, stderr=None, lock_timeout: float = LOCK_TIMEOUT) -> int:
    tmux = _which() if tmux is _FOUND else tmux
    env = dict(os.environ if env is None else env)
    if not tmux:
        execvpe(sys.executable, [sys.executable, "-m", "fluffle.switchboard"], env)
        return 0
    try:
        # Two `fluffle` runs at once must not both create: the loser would get a
        # lone switchboard and could leave a half-built session. Held only for
        # the check and create, so a waiting run then just attaches.
        with _workspace_lock(lock_timeout):
            if not _has_session(tmux, run):
                _create(tmux, run)
            else:
                _heal_switchboard(tmux, run)
    except LockTimeout:
        print(f"fluffle: another `fluffle` is still opening the workspace (waited {lock_timeout:g}s); "
              "try again", file=stderr or sys.stderr)
        return 1
    except (OSError, subprocess.CalledProcessError) as e:
        detail = (getattr(e, "stderr", None) or str(e)).strip()
        print(f"fluffle: could not open the tmux workspace ({detail}); "
              "opening the switchboard alone", file=sys.stderr)
        execvpe(sys.executable, [sys.executable, "-m", "fluffle.switchboard"], env)
        return 1
    register(call)
    if env.get("TMUX", "").split(",")[0] == str(socket()):
        execvpe(tmux, _t(tmux, "switch-client", "-t", SESSION), env)
    else:
        if env.get("TMUX"):  # inside another tmux: nest instead of refusing
            prefix = _outer_prefix(tmux, run, env["TMUX"].split(",")[0])
            print(f"fluffle: inside tmux, press {prefix} {prefix} to reach the fluffle session's prefix",
                  file=stderr or sys.stderr)
            env.pop("TMUX")
        execvpe(tmux, _t(tmux, "attach", "-t", SESSION), env)
    return 0


if __name__ == "__main__":
    sys.exit(main())
