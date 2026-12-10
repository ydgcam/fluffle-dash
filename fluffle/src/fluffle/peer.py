"""Who is on the other end of a fluffled connection, and may it act as the operator?

Every process of the user can open fluffled's socket, including commands a fluffle
member runs through its Bash tool. Operator ops (approving, inviting, reading
every fluffle's messages, ...) are refused unless the caller has a controlling
terminal and no Claude Code process among its ancestors: true of the
switchboard run from the user's terminal, false of a session's Bash.

This stops a session's plain Bash call, not a determined same-user process.
Anything that detaches from the `claude` parent and runs under a pseudo-terminal
gets through, and stock tools do both in one line (`screen -dm ...`,
`tmux new -d ...`, opening a Terminal window). Writing fluffle.db directly needs
no socket at all. Only OS-level isolation (e.g. Claude Code's Bash sandbox)
closes those.
"""
import asyncio
import os
import socket
import struct
import subprocess
import sys
from typing import NamedTuple

MAX_DEPTH = 128
PS = "/bin/ps"  # macOS; /bin -> /usr/bin on current Linux
PS_TIMEOUT = 5.0
_NO_TTY = ("", "?", "??")
_NPM_MARKER = "@anthropic-ai/claude-code"


class Proc(NamedTuple):
    ppid: int
    tty: str
    command: str
    comm: str = ""  # executable: the full path on macOS, the 15-char name on Linux


def parse_ps(out: str) -> dict[int, Proc]:
    """`ps -A -o pid=,ppid=,tty=,command=` output by pid; unparsable lines skipped."""
    table = {}
    for line in out.splitlines():
        parts = line.split(None, 3)
        if len(parts) < 3:
            continue
        try:
            pid, ppid = int(parts[0]), int(parts[1])
        except ValueError:
            continue
        table[pid] = Proc(ppid, parts[2], parts[3] if len(parts) > 3 else "")
    return table


def parse_comm(out: str) -> dict[int, str]:
    """`ps -A -o pid=,comm=` output by pid (the name may hold spaces); unparsable lines skipped."""
    names = {}
    for line in out.splitlines():
        parts = line.split(None, 1)
        if len(parts) < 2:
            continue
        try:
            names[int(parts[0])] = parts[1].strip()
        except ValueError:
            continue
    return names


def _ps(fields: str) -> str:
    # Absolute: a `ps` earlier on PATH (~/bin is user-writable) could fake the table.
    return subprocess.run([PS, "-A", "-o", fields], capture_output=True, text=True,
                          timeout=PS_TIMEOUT, check=True, stdin=subprocess.DEVNULL).stdout


def process_table() -> dict[int, Proc]:
    """A snapshot of every process; raises on any ps failure. The executable
    name comes from a second ps run: comm and command may both hold spaces, so
    one line cannot carry both."""
    table = parse_ps(_ps("pid=,ppid=,tty=,command="))
    comms = parse_comm(_ps("pid=,comm="))
    return {pid: p._replace(comm=comms.get(pid, "")) for pid, p in table.items()}


def is_claude(command: str, comm: str = "") -> bool:
    """A Claude Code process: the native `claude` binary (by its command line's
    first word or its executable name), or the npm package under node."""
    first = command.split(None, 1)[0] if command.strip() else ""
    return (os.path.basename(first).lower() == "claude"
            or os.path.basename(comm).lower() == "claude"
            or _NPM_MARKER in command)


def refusal(pid: int | None, table: dict[int, Proc]) -> str | None:
    """Why `pid` may not act as the operator, or None if it may. Fails closed."""
    if pid is None or pid not in table:
        return "caller not found"
    if table[pid].tty in _NO_TTY:
        return "no controlling terminal"
    seen: set[int] = set()
    cur = pid
    while cur > 1:
        if cur in seen or len(seen) >= MAX_DEPTH:
            return "process tree unreadable"
        seen.add(cur)
        proc = table.get(cur)
        if proc is None:
            return "process tree unreadable"
        if is_claude(proc.command, proc.comm):
            return "started from a Claude session"
        cur = proc.ppid
    if cur != 1:
        # Ended at ppid 0 short of pid 1 (e.g. a parent in another pid
        # namespace): ancestors are missing, so a claude may be among them.
        # Also docker exec / devcontainer / kubectl exec shells: still refused.
        return "process tree incomplete (run fluffle from a terminal in this pid namespace)"
    return None


def nearest_claude(pid: int, table: dict[int, Proc]) -> int | None:
    """The closest Claude Code process at or above `pid`, or None (none found,
    or the tree is unreadable). The nearest one counts: a claude run inside
    another session is its own session."""
    seen: set[int] = set()
    cur = pid
    while cur > 1:
        if cur in seen or len(seen) >= MAX_DEPTH:
            return None
        seen.add(cur)
        proc = table.get(cur)
        if proc is None:
            return None
        if is_claude(proc.command, proc.comm):
            return cur
        cur = proc.ppid
    return None


def peer_pid(sock: socket.socket) -> int:
    """The pid of the process connected to unix socket `sock`."""
    if sys.platform == "darwin":
        return struct.unpack("i", sock.getsockopt(0, 2, 4))[0]  # SOL_LOCAL, LOCAL_PEERPID
    if sys.platform.startswith("linux"):
        return struct.unpack("3i", sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED,
                                                   struct.calcsize("3i")))[0]
    raise OSError(f"no peer credentials on {sys.platform}")


async def session_pid(writer) -> int | None:
    """pid of the Claude Code process the connecting peer runs under; raises
    on lookup failure (fluffled refuses)."""
    pid = peer_pid(writer.get_extra_info("socket"))
    table = await asyncio.to_thread(process_table)
    return nearest_claude(pid, table)


async def check(writer) -> str | None:
    """fluffled's authorizer for operator ops: a refusal reason, or None to allow."""
    try:
        pid = peer_pid(writer.get_extra_info("socket"))
        table = await asyncio.to_thread(process_table)
        return refusal(pid, table)
    except Exception as e:
        return f"peer check failed ({type(e).__name__})"
