"""Spawn: start a new Claude session in the operator's tmux and invite it into a fluffle, in one step.

The session starts in a launch mode (fluffle.modes, through fluffle.launcher), always with an explicit directory
so the trust check knows where it lands: the mode's root, a subdirectory of the mode's `sub` parent, or a
directory given.

Order: fluffled must answer and know the fluffle; then fluffle.trust.pretrust records workspace trust for the
directory (only under the modes' trust roots; it never overrides a recorded "no", and whatever it returns the
launch goes ahead, the dialog then showing as usual); then the pane starts, with `--session-id` set to a fresh id
and `--name` to the member name. The new session is found in fluffled's session listing by that id, or, where a
mode's command drops its arguments, by its pid descending from the new pane's shell. It is then invited like any
other session, by default with a briefing of the fluffle's history so far (fluffle.brief), which fluffled
delivers framed after the welcome. A starter prompt, when given, never goes on claude's command line: it rides
along with the invite and fluffled delivers it as an operator message after the welcome and briefing, so the new
member starts with the fluffle's context. A session that never shows up within the timeout is left running and
reported, to be invited by hand.

tmux: the operator's own server, never fluffle's private one: TMUX and TMUX_PANE are dropped from the
environment (inside the switchboard they point at fluffle's server), and FLUFFLE_SPAWN_TMUX_SOCKET can name
another socket. The target session is the one whose panes hold the fluffle switchboard's client or this process;
without one, the most recently attached session. Placement inside it follows fluffle.launcher.plan.
"""

import os
import re
import subprocess
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from . import client, trust
from .launcher import (FIELDS, PS, LaunchError, clean, command, fluffle_socket, parse_panes, parse_ps,
                       plan, reserved, tmux_argv, tree)
from .modes import Mode, ModeSet
from .modes import load as load_modes
from .naming import normalize_name

JOIN_TIMEOUT = 45.0  # seconds to wait for the new session to show up in fluffled's listing
POLL = 1.0
TMUX_TIMEOUT = 5
LABEL = "fluffle-spawn"
_SUB = re.compile(r"[A-Za-z0-9_][A-Za-z0-9._-]*")

Run = Callable[[list[str]], subprocess.CompletedProcess]


def default_run(argv: list[str]) -> subprocess.CompletedProcess:
    """Run argv against the operator's tmux server, not the one this process may sit in."""
    env = {k: v for k, v in os.environ.items() if k not in ("TMUX", "TMUX_PANE")}
    return subprocess.run(argv, capture_output=True, text=True, timeout=TMUX_TIMEOUT, env=env)


def tmux_base() -> list[str]:
    sock = os.environ.get("FLUFFLE_SPAWN_TMUX_SOCKET")
    return ["tmux", "-S", sock] if sock else ["tmux"]


def find_mode(name: str | None, modes: ModeSet | None = None) -> Mode:
    """The mode called `name`, or the first configured one when `name` is None."""
    modes = modes or load_modes()
    if name is None:
        return modes.default
    mode = modes.get(name)
    if mode is None:
        raise LaunchError(f"unknown mode: {clean(name)[:20]} (configured: {', '.join(modes.names)})")
    return mode


def resolve_dir(mode: Mode, sub: str | None = None, directory: str | None = None) -> str:
    """The directory a spawn lands in, resolved and checked to exist."""
    if sub is not None and directory is not None:
        raise LaunchError("give a subdirectory or a directory, not both")
    if directory is not None:
        d = Path(os.path.expanduser(directory))
    elif sub is not None:
        if not _SUB.fullmatch(sub) or sub in (".", ".."):
            raise LaunchError(f"not a plain subdirectory name: {clean(sub)[:40]}")
        d = mode.sub_parent / sub
    else:
        d = mode.root
    d = Path(os.path.realpath(d))
    if not d.is_dir():
        raise LaunchError(f"no such directory: {clean(str(d))[:80]}")
    return str(d)


def target_session(panes, procs, own_pid: int, socket: str, sessions_text: str) -> str:
    """The tmux session to spawn into (see the module docstring)."""
    for p in panes:
        pids = tree(p.pid, procs)
        if own_pid in pids or any(reserved(procs[q][1], socket) for q in pids if q in procs):
            return p.session_id
    best = None
    for line in sessions_text.splitlines():
        parts = line.split("\t")
        if len(parts) == 2 and parts[0].isdigit() and parts[1].startswith("$"):
            if best is None or int(parts[0]) > best[0]:
                best = (int(parts[0]), parts[1])
    if best:
        return best[1]
    raise LaunchError("no tmux session to spawn into (start tmux first)")


@dataclass(frozen=True)
class Outcome:
    sid: str | None  # the session invited (None when it never showed up)
    name: str  # the member name asked for, or given by fluffled
    pane_id: str
    where: str  # the window, for the notice
    trust: trust.TrustResult | None
    joined: bool
    detail: str = ""

    def notice(self) -> str:
        t = f" · trust: {self.trust.status}" if self.trust else ""
        if self.joined:
            return clean(f"spawned in {self.where} ({self.pane_id}) · {self.name} joined{t}")
        return clean(f"spawned in {self.where} ({self.pane_id}) · not joined: {self.detail}{t}")


class Spawner:
    def __init__(self, *, run: Run = default_run, call=client.call, pretrust=trust.pretrust,
                 sleep=time.sleep, clock=time.monotonic, new_sid=lambda: str(uuid.uuid4()),
                 shell: str | None = None, own_pid: int | None = None, socket: str | None = None,
                 tmux: list[str] | None = None, join_timeout: float = JOIN_TIMEOUT, poll: float = POLL):
        self.run, self.call, self.pretrust = run, call, pretrust
        self.sleep, self.clock, self.new_sid = sleep, clock, new_sid
        self.shell = shell or os.environ.get("SHELL")
        self.own_pid = os.getpid() if own_pid is None else own_pid
        self.socket = socket or fluffle_socket()
        self.tmux = tmux or tmux_base()
        self.join_timeout, self.poll = join_timeout, poll

    def _out(self, argv: list[str]) -> str:
        try:
            r = self.run(argv)
        except (OSError, subprocess.SubprocessError) as e:
            raise LaunchError(clean(f"{argv[1] if len(argv) > 1 else argv[0]} failed: {e}")[:200]) from e
        if r.returncode != 0:
            raise LaunchError(clean(f"{argv[1] if len(argv) > 1 else argv[0]} failed: "
                                    f"{(r.stderr or '').strip() or r.returncode}")[:200])
        return r.stdout or ""

    def _state(self) -> dict:
        try:
            return self.call({"op": "state"})
        except client.NotRunning as e:
            raise LaunchError("fluffled is not running (start it with `fluffle`)") from e
        except client.DaemonError as e:
            raise LaunchError(clean(str(e))[:200]) from e

    def _trust(self, cwd: str) -> trust.TrustResult:
        try:
            return self.pretrust(cwd)
        except Exception as e:  # noqa: BLE001 (trust is best effort; the dialog shows as usual)
            return trust.TrustResult(trust.ERROR, None, f"internal error: {type(e).__name__}")

    def spawn(self, fluffle_id: int, mode: Mode, cwd: str, name: str, brief: bool = True,
              prompt: str | None = None) -> Outcome:
        name = normalize_name(name) or normalize_name(os.path.basename(cwd)) or "spawned"
        prompt = prompt if prompt and prompt.strip() else None
        lost = "; prompt not delivered" if prompt else ""
        st = self._state()
        if not any(f.get("id") == fluffle_id for f in st.get("fluffles", [])):
            raise LaunchError(f"no fluffle #{fluffle_id}")
        panes = parse_panes(self._out([*self.tmux, "list-panes", "-a", "-F", FIELDS]))
        procs = parse_ps(self._out(PS))
        try:
            target = target_session(panes, procs, self.own_pid, self.socket, "")
        except LaunchError:
            sessions = self._out([*self.tmux, "list-sessions", "-F", "#{session_last_attached}\t#{session_id}"])
            target = target_session([], {}, self.own_pid, self.socket, sessions)
        where = plan([p for p in panes if p.session_id == target] or _no_panes(), procs, self.own_pid, self.socket)
        result = self._trust(cwd)
        sid = self.new_sid()
        argv = command(self.shell, mode, cwd, ["--session-id", sid, "--name", name], label=LABEL)
        calls = tmux_argv(where, cwd, argv, name, tmux=self.tmux)
        pane_id = self._out(calls[0]).strip()
        for c in calls[1:]:
            self._out(c)
        label = where.label(name)
        try:
            pane_pid = int(self._out([*self.tmux, "display-message", "-p", "-t", pane_id, "#{pane_pid}"]).strip())
        except (LaunchError, ValueError):
            pane_pid = None
        found = self._wait_for(sid, pane_pid)
        if found is None:
            return Outcome(None, name, pane_id, label, result, False,
                           f"the session did not show up within {self.join_timeout:.0f}s; invite it by hand{lost}")
        invite = {"op": "invite", "fluffle_id": fluffle_id, "sid": found, "name": name, "brief": brief}
        if prompt:
            invite["prompt"] = prompt
        try:
            resp = self.call(invite)
        except (client.DaemonError, client.NotRunning) as e:
            return Outcome(found, name, pane_id, label, result, False, clean(str(e))[:200] + lost)
        return Outcome(found, str(resp.get("name") or name), pane_id, label, result, True)

    def _wait_for(self, sid: str, pane_pid: int | None) -> str | None:
        """The new session's id once fluffled lists it: by `sid`, else by a pid under the pane's shell."""
        deadline = self.clock() + self.join_timeout
        while True:
            try:
                rows = self.call({"op": "state"}).get("sessions") or []
            except (client.NotRunning, client.DaemonError):
                rows = []
            if any(r.get("sessionId") == sid for r in rows):
                return sid
            if pane_pid is not None and rows:
                try:
                    under = tree(pane_pid, parse_ps(self._out(PS)))
                except LaunchError:
                    under = set()
                for r in rows:
                    try:
                        pid = int(r.get("pid"))
                    except (TypeError, ValueError):
                        continue
                    if pid in under and pid != pane_pid and isinstance(r.get("sessionId"), str):
                        return r["sessionId"]
            if self.clock() >= deadline:
                return None
            self.sleep(self.poll)


def _no_panes():
    raise LaunchError("tmux listed no panes in the target session")
