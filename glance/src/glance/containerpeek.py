"""Looking into one container from the containers panel: its recent logs (`l`), a shell in a tmux pane (`e`) and the
URL it serves (`o`). Pure: argv and text only; the app runs them. Works the same on compose and non-compose
containers, since it goes by container id."""

import re
from urllib.parse import urlunsplit

from fluffle.common import strip_hidden
from fluffle.launcher import window_name
from glance.sources.containers import Container

LOG_TAIL = 300
SHELL = "command -v bash >/dev/null 2>&1 && exec bash || exec sh"
_ANSI = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b[@-Z\\-_]")
# A label is untrusted: only a plain host name (and port) goes into a URL; anything else falls back to the port.
_HOST = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9.-]*[A-Za-z0-9])?(?::\d{1,5})?")
# `logs --timestamps` puts an RFC 3339 time first on every line the container wrote.
_STAMP = re.compile(r"^(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d+)?(?:Z|[+-]\d\d:\d\d))\s")


def logs_argv(c: Container, tail: int = LOG_TAIL) -> list[str]:
    return [c.engine, "logs", "--tail", str(tail), "--timestamps", "--", c.id]


def exec_argv(c: Container) -> list[str]:
    """An interactive shell in the container: bash when it has one, else sh."""
    return [c.engine, "exec", "-it", "--", c.id, "sh", "-c", SHELL]


def own_window_argv(own_pane: str) -> list[str]:
    """The id (@N) of the window holding glance's pane: new-window takes a window, not a pane, as its target."""
    return ["tmux", "display-message", "-p", "-t", own_pane, "#{window_id}"]


def shell_window_argv(c: Container, own_window: str, home: str) -> list[str]:
    """A tmux window right after glance's own, focused, running a shell in the container."""
    return ["tmux", "new-window", "-a", "-t", own_window, "-n", window_name(f"sh:{c.name}"), "-c", home, *exec_argv(c)]


def url_of(c: Container) -> str | None:
    """The URL the container serves: wt-serve's host when wt-serve serves it, else the first published port on
    localhost; None when it publishes none."""
    if c.wt_host and _HOST.fullmatch(c.wt_host):
        return urlunsplit(("http", c.wt_host, "/", "", ""))
    for p in c.ports:
        host, arrow, _ = p.partition("→")
        if arrow and host.isdigit():
            return f"http://localhost:{host}/"
    return None


def _line(raw: str) -> str:
    return strip_hidden(_ANSI.sub("", raw).expandtabs())[0].rstrip()


def merge_logs(stdout: str, stderr: str) -> list[str]:
    """The engine's stdout and stderr (the container's two streams) as one list in time order, ANSI and control
    characters removed. A line without a timestamp (a stack-trace continuation, say) stays after the line before it
    in its own stream."""
    keyed: list[tuple[str, int, int, str]] = []
    for stream, text in enumerate((stdout, stderr)):
        stamp = ""
        for n, raw in enumerate(text.splitlines()):
            line = _line(raw)
            m = _STAMP.match(line)
            if m:
                stamp = m.group(1)
            keyed.append((stamp, stream, n, line))
    # Same-format stamps sort as text; ties keep stream, then line order.
    return [line for _, _, _, line in sorted(keyed, key=lambda k: (k[0], k[1], k[2]))]
