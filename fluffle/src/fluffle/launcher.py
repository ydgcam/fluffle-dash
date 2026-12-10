"""Start an interactive Claude session in a tmux pane: placement and the launch command.

Shared by `fluffle spawn` and glance's launch shortcuts. Everything here is pure: callers run the tmux and ps calls
themselves (through their own runners), so tests never touch tmux, ps or claude.

Command: the session starts in a mode (fluffle.modes) and always in an explicit directory, the one asked for or the
mode's root. The pane runs the user's interactive login shell, so their PATH and shell functions are there, as
`$SHELL -lic SCRIPT <label> DIR ARGS...`: tmux execs those words directly (no `sh -c`), SCRIPT is a fixed literal
built only from the mode's validated command name, and DIR and ARGS are only ever its positional parameters, so
nothing in them is parsed by a shell. A mode with a `command` runs `COMMAND -d DIR -- ARGS` (a function such as the
user's own `work`); without one the script cds to DIR and execs `claude ARGS`. When the command, claude or the
directory is missing, the pane says so for a few seconds instead of closing at once.

Placement: a window that holds glance, the fluffle switchboard, a tmux client of fluffle's own server, or the
launching process is never used; it is recognised by the commands in its panes' process trees, never by titles.
Of the other windows with fewer than MAX_PANES panes the most recently active gets a new pane (then a tiled
layout); with none, a new window is made.
"""

import os
import re
from dataclasses import dataclass
from pathlib import Path

from .common import clean  # noqa: F401 (re-exported)
from .modes import COMMAND_RE, Mode

MAX_PANES = 4
WINDOW_NAME_MAX = 20
MISSING_PAUSE = 10  # seconds the pane stays open to show why a launch could not start
FIELDS = "\t".join(["#{session_id}", "#{window_id}", "#{window_index}", "#{window_activity}", "#{pane_id}",
                    "#{pane_pid}", "#{window_name}"])
PS = ["ps", "-A", "-o", "pid=,ppid=,command="]

_GLANCE = re.compile(r"(?:^|\s)-m\s+glance(?:\.__main__)?(?:\s|$)")
_SWITCHBOARD = re.compile(r"(?:^|\s)-m\s+fluffle\.(?:workspace|switchboard)(?:\s|$)")


class LaunchError(Exception):
    """A launch can't go ahead; the message is short and shown as is."""


def _fail(message: str, code: int) -> str:
    return f'{{ echo "{message}" >&2; sleep {MISSING_PAUSE}; exit {code}; }}'


def script(mode: Mode) -> str:
    """The fixed shell script for `mode`: $1 is the directory, the rest go to claude (or to the mode's command)."""
    if mode.command is not None:
        if not COMMAND_RE.fullmatch(mode.command):
            raise ValueError(f"not a plain command name: {clean(mode.command)[:40]}")
        c = mode.command
        return (f'command -v {c} >/dev/null 2>&1 || {_fail(f"the {c} command is not defined", 127)}; '
                f'd="$1"; shift; {c} -d "$d" -- "$@"')
    return (f'command -v claude >/dev/null 2>&1 || {_fail("claude is not on PATH", 127)}; '
            f'd="$1"; shift; cd -- "$d" || {_fail("cannot enter the directory", 1)}; exec claude "$@"')


def command(shell: str | None, mode: Mode, cwd: str | None, args: list[str], label: str = "fluffle-launch") -> list[str]:
    """The argv the new pane runs. `cwd` None starts in the mode's root; `args` go to claude."""
    return [shell or "/bin/sh", "-lic", script(mode), label, cwd or str(mode.root), *args]


@dataclass(frozen=True)
class Pane:
    session_id: str
    window_id: str
    window_index: str
    activity: int
    pane_id: str
    pid: int
    window_name: str


def parse_panes(text: str) -> list[Pane]:
    """`tmux list-panes -F FIELDS` output; bad lines are skipped. The window name is last and may hold tabs."""
    out = []
    for line in text.splitlines():
        parts = line.split("\t", 6)
        if len(parts) != 7:
            continue
        session, window, index, activity, pane, pid, name = parts
        if not (window.startswith("@") and pane.startswith("%") and pid.isdigit()):
            continue
        out.append(Pane(session, window, index, int(activity) if activity.isdigit() else 0, pane, int(pid), name))
    return out


def parse_ps(text: str) -> dict[int, tuple[int, str]]:
    """{pid: (ppid, command line)} from `ps -A -o pid=,ppid=,command=`."""
    out: dict[int, tuple[int, str]] = {}
    for line in text.splitlines():
        parts = line.split(None, 2)
        if len(parts) < 2 or not parts[0].isdigit() or not parts[1].isdigit():
            continue
        out[int(parts[0])] = (int(parts[1]), parts[2] if len(parts) == 3 else "")
    return out


def fluffle_socket() -> str:
    """The fluffle tmux server's socket, as bin/fluffle and fluffle.paths place it."""
    runtime = os.environ.get("FLUFFLE_RUNTIME_DIR") or str(Path.home() / ".local/state/fluffle/run")
    return os.path.join(runtime, "tmux.sock")


def reserved(cmdline: str, socket: str) -> bool:
    """A process that marks its window off-limits: glance, the fluffle switchboard, or a tmux client of fluffle's
    own server (how the switchboard shows up in the operator's tmux)."""
    if _GLANCE.search(cmdline) or _SWITCHBOARD.search(cmdline):
        return True
    words = cmdline.split()
    return bool(words) and os.path.basename(words[0]) == "tmux" and f"-S {socket}" in cmdline


def tree(pid: int, procs: dict[int, tuple[int, str]]) -> set[int]:
    """`pid` and every descendant."""
    children: dict[int, list[int]] = {}
    for child, (parent, _) in procs.items():
        children.setdefault(parent, []).append(child)
    seen, todo = set(), [pid]
    while todo:
        p = todo.pop()
        if p not in seen:
            seen.add(p)
            todo.extend(children.get(p, []))
    return seen


@dataclass(frozen=True)
class Placement:
    """Where the session goes: a new pane in `window_id` (split) or a new window in `session_id` (new)."""

    kind: str  # "split" or "new"
    session_id: str
    window_id: str | None = None
    window_index: str | None = None
    window_name: str | None = None
    panes: int = 0

    def describe(self, new_name: str) -> str:
        """For a confirm: which window, and how full it gets."""
        if self.kind == "split":
            return f'{self.label(new_name)} ({self.panes} pane{"" if self.panes == 1 else "s"} → {self.panes + 1})'
        return self.label(new_name)

    def label(self, new_name: str) -> str:
        if self.kind == "split":
            return f'window {self.window_index} "{clean(self.window_name or "")}"'
        return f'new window "{clean(new_name)}"'


def window_off(members: list[Pane], procs: dict[int, tuple[int, str]], own_pid: int, socket: str) -> bool:
    """Whether a window's panes run the launcher itself or anything `reserved`."""
    for p in members:
        pids = tree(p.pid, procs)
        if own_pid in pids or any(reserved(procs[q][1], socket) for q in pids if q in procs):
            return True
    return False


def plan(panes: list[Pane], procs: dict[int, tuple[int, str]], own_pid: int, socket: str) -> Placement:
    """The target for a new pane among one tmux session's panes (see the module docstring)."""
    if not panes:
        raise LaunchError("tmux listed no panes")
    windows: dict[str, list[Pane]] = {}
    for p in panes:
        windows.setdefault(p.window_id, []).append(p)
    open_windows = [ps for ps in windows.values()
                    if len(ps) < MAX_PANES and not window_off(ps, procs, own_pid, socket)]
    if open_windows:
        best = max(open_windows, key=lambda ps: (ps[0].activity, _index(ps[0].window_index)))
        first = best[0]
        return Placement("split", first.session_id, first.window_id, first.window_index, first.window_name,
                         len(best))
    return Placement("new", panes[0].session_id)


def _index(text: str) -> int:
    return int(text) if text.isdigit() else -1


def window_name(label: str) -> str:
    """A tmux window name: cut to WINDOW_NAME_MAX; tmux expands #{...} and #(...), so # is doubled."""
    return clean(label)[:WINDOW_NAME_MAX].replace("#", "##")


def tmux_argv(where: Placement, cwd: str, argv: list[str], name: str, tmux: list[str] | None = None) -> list[list[str]]:
    """The tmux calls that start `argv` in `cwd` at `where`, without moving focus (-d). The first prints the new
    pane's id. `tmux` is the base command (another server's -S socket, say)."""
    t = list(tmux or ["tmux"])
    if where.kind == "split":
        return [
            [*t, "split-window", "-d", "-t", where.window_id, "-c", cwd, "-P", "-F", "#{pane_id}", *argv],
            [*t, "select-layout", "-t", where.window_id, "tiled"],
        ]
    return [[*t, "new-window", "-d", "-t", f"{where.session_id}:", "-n", window_name(name), "-c", cwd,
             "-P", "-F", "#{pane_id}", *argv]]
