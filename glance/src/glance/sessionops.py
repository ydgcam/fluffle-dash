"""Session actions for the sessions pane: go to a session's tmux pane, or end the session.

Every command goes through an injectable Runner and every signal through an injectable kill function, so tests
never touch tmux, ps, claude or real processes.
"""

import os
import signal
from collections.abc import Callable

from fluffle import launcher
from glance.render import clean
from glance.run import Runner
from glance.snapshot import SourceError
from glance.sources.sessions import Session, parse_agents

TIMEOUT = 5
WINDOW_NAME_MAX = 20
# The same tmux and ps formats, and parsers, as fluffle's launcher.
PANES = ["tmux", "list-panes", "-a", "-F", launcher.FIELDS]
PS = launcher.PS
AGENTS = ["claude", "agents", "--json"]


class SessionOpError(Exception):
    """A session action failed; the message is short and shown to the operator as is."""


def label(session: Session) -> str:
    """The session's display name: its name, or the first 8 characters of its id."""
    return clean(session.name) or clean(session.session_id)[:8]


def ref(session: Session) -> str:
    """What `claude attach` and `claude stop` take: the short agent id when known, else the session id."""
    return session.agent_id or session.session_id


def pane_pids(text: str) -> dict[int, str]:
    """pane_pid -> pane_id from `tmux list-panes -F FIELDS`; bad lines are skipped."""
    return {p.pid: p.pane_id for p in launcher.parse_panes(text)}


def parents(text: str) -> dict[int, int]:
    """pid -> parent pid from `ps` (PS); bad lines are skipped."""
    return {pid: ppid for pid, (ppid, _) in launcher.parse_ps(text).items()}


def pane_for(pid: int, panes: dict[int, str], parents: dict[int, int]) -> str | None:
    """The pane whose process is `pid` or its nearest ancestor; None at pid 1, a missing parent or a cycle."""
    seen: set[int] = set()
    while pid > 1 and pid not in seen:
        if pid in panes:
            return panes[pid]
        seen.add(pid)
        if pid not in parents:
            return None
        pid = parents[pid]
    return None


async def _run(runner: Runner, argv: list[str]) -> str:
    """Run argv; its stdout, or SessionOpError naming the command and the first line of stderr."""
    try:
        done = await runner(argv, TIMEOUT)
    except SourceError as e:
        raise SessionOpError(str(e)) from e
    if done.rc != 0:
        detail = clean(next((line for line in done.stderr.splitlines() if line.strip()), "")) or f"exit {done.rc}"
        raise SessionOpError(f"{argv[0]} {argv[1]} failed: {detail}")
    return done.stdout


async def go_to(runner: Runner, session: Session, in_tmux: bool) -> str:
    """Switch to the session's tmux pane (interactive) or attach it in a new window (background)."""
    name = label(session)
    if not in_tmux:
        raise SessionOpError("not inside tmux: can't switch panes")
    if session.kind == "background":
        # tmux expands #{...} and #(...) in window names; ## is a literal #.
        window = (name or ref(session))[:WINDOW_NAME_MAX].replace("#", "##")
        await _run(runner, ["tmux", "new-window", "-n", window, "claude", "attach", ref(session)])
        return f"attached {name} in a new window"
    if session.pid is None:
        raise SessionOpError(f"{name}: no process id")
    panes = pane_pids(await _run(runner, PANES))
    tree = parents(await _run(runner, PS))
    pane = pane_for(session.pid, panes, tree)
    if pane is None:
        raise SessionOpError(f"{name}: not running in a tmux pane")
    for verb in ("switch-client", "select-window", "select-pane"):
        await _run(runner, ["tmux", verb, "-t", pane])
    return f"switched to {name}"


async def kill(runner: Runner, session: Session, kill: Callable[[int, int], None] = os.kill) -> str:
    """End the session: `claude stop` for a background one, SIGTERM for an interactive one.

    Before signalling, the live session list is read again, and the signal is sent only if the same session still
    has the same pid, so a pid reused since the last poll is never hit.
    """
    name = label(session)
    if session.kind == "background":
        await _run(runner, ["claude", "stop", ref(session)])
        return f"stopped {name}"
    gone = SessionOpError(f"{name} already ended or changed; nothing killed")
    if session.pid is None:
        raise SessionOpError(f"{name}: no process id")
    try:
        live = parse_agents(await _run(runner, AGENTS))
    except SourceError as e:
        raise SessionOpError(str(e)) from e
    if not any(s.session_id == session.session_id and s.pid == session.pid for s in live):
        raise gone
    try:
        kill(session.pid, signal.SIGTERM)
    except ProcessLookupError as e:
        raise gone from e
    return f"sent SIGTERM to {name}"
