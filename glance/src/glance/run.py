"""Async subprocess runner shared by glance sources."""

import asyncio
import os
import signal
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from glance.snapshot import SourceError


@dataclass(frozen=True)
class Completed:
    rc: int
    stdout: str
    stderr: str


Runner = Callable[[list[str], float], Awaitable[Completed]]
Streamer = Callable[..., Awaitable[int]]


def _not_found(e: FileNotFoundError, argv: list[str], cwd: str | None, *, stop: bool) -> SourceError:
    """A missing cwd (the chdir fails before the exec) is not a missing binary; `stop` marks only the latter."""
    if cwd is not None and (e.filename == cwd or not os.path.isdir(cwd)):
        from glance.render import tilde  # render imports the sources, which import this module

        return SourceError(f"working dir is gone: {tilde(cwd)}")
    return SourceError(f"{argv[0]} not installed", stop=stop)


async def _reap(proc: asyncio.subprocess.Process, group: bool = False) -> None:
    """Kill the child if it is still running (it may exit first), then wait for it.

    With `group` (the child leads its own session) the whole process group is killed, so anything it spawned
    (git's hooks, credential helpers, subprocesses) dies with it rather than being orphaned. The group is
    killed even when the leader has already exited, since a grandchild may still be running and holding the pipes.
    """
    if group or proc.returncode is None:
        try:
            if group:
                os.killpg(proc.pid, signal.SIGKILL)
            else:
                proc.kill()
        except ProcessLookupError:
            pass
        except PermissionError:  # macOS: killpg on a group of only zombies is EPERM; the child already exited
            pass
    await proc.wait()


async def run(
    argv: list[str],
    timeout: float,
    *,
    env: dict[str, str] | None = None,
    new_session: bool = False,
    cwd: str | None = None,
) -> Completed:
    """Run argv with stdin closed; on timeout or cancellation the child is killed and reaped.

    env replaces the child's whole environment when given; new_session detaches it from the terminal; cwd is the
    child's working directory.
    """
    try:
        proc = await asyncio.create_subprocess_exec(
            *argv,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=env,
            start_new_session=new_session,
            cwd=cwd,
        )
    except FileNotFoundError as e:
        raise _not_found(e, argv, cwd, stop=True) from e
    try:
        out, err = await asyncio.wait_for(proc.communicate(), timeout)
    except asyncio.TimeoutError as e:
        await _reap(proc, new_session)
        raise SourceError(f"{argv[0]} timed out") from e
    except BaseException:  # cancelled (or any other exit): never leave the child or its group running
        await _reap(proc, new_session)
        raise
    return Completed(
        proc.returncode,
        out.decode(errors="replace"),
        err.decode(errors="replace"),
    )


async def stream(
    argv: list[str],
    on_line: Callable[[str], None],
    *,
    env: dict[str, str] | None = None,
    cwd: str | None = None,
) -> int:
    """Run argv in its own session with stdin closed, calling on_line for each line of stdout+stderr merged.

    Lines are split on \n only and delivered without it; a final unterminated line is delivered too. Returns the
    exit code. On cancellation, or if on_line raises, the whole process group is killed and reaped before the
    exception propagates, and a partial (unterminated) line still buffered is dropped. On normal completion the
    group is left alone.
    """
    try:
        proc = await asyncio.create_subprocess_exec(
            *argv,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
            env=env,
            cwd=cwd,
            start_new_session=True,
        )
    except FileNotFoundError as e:
        raise _not_found(e, argv, cwd, stop=False) from e
    pending = b""
    try:
        while chunk := await proc.stdout.read(65536):
            pending += chunk
            *whole, pending = pending.split(b"\n")
            for raw in whole:
                on_line(raw.decode(errors="replace"))
        if pending:
            on_line(pending.decode(errors="replace"))
        await proc.wait()
    except BaseException:
        await _reap(proc, group=True)
        raise
    # no group kill on normal completion: podman's conmon may share the session and must outlive `up -d`
    return proc.returncode
