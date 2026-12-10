import asyncio
import os

import pytest

from glance.run import Completed, run, stream
from glance.snapshot import SourceError


async def test_run_timeout_kills():
    with pytest.raises(SourceError, match="timed out"):
        await run(["sleep", "5"], 0.2)


async def test_run_missing_binary():
    with pytest.raises(SourceError) as ei:
        await run(["glance-no-such-binary"], 1)
    assert ei.value.stop is True
    assert "not installed" in str(ei.value)


async def test_run_captures():
    got = await run(["sh", "-c", "echo hi; echo err >&2; exit 3"], 5)
    assert got == Completed(3, "hi\n", "err\n")


@pytest.fixture
def procs(monkeypatch):
    """Record every process run() starts."""
    import asyncio

    started = []
    real = asyncio.create_subprocess_exec

    async def recording(*args, **kw):
        proc = await real(*args, **kw)
        started.append(proc)
        return proc

    monkeypatch.setattr(asyncio, "create_subprocess_exec", recording)
    return started


async def test_run_timeout_reaps_child(procs):
    with pytest.raises(SourceError, match="timed out"):
        await run(["sleep", "5"], 0.2)
    assert procs and procs[0].returncode is not None


async def test_run_cancel_kills_and_reaps_child(procs):
    import asyncio

    task = asyncio.create_task(run(["sleep", "5"], 10))
    await asyncio.sleep(0.1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert procs and procs[0].returncode is not None


async def test_run_kill_race_still_reports_timeout(monkeypatch):
    import asyncio

    class RacingProc:
        returncode = None

        async def communicate(self):
            await asyncio.sleep(5)

        def kill(self):
            raise ProcessLookupError

        async def wait(self):
            self.returncode = 0
            return 0

    async def fake_exec(*args, **kw):
        return RacingProc()

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
    with pytest.raises(SourceError, match="sleep timed out"):
        await run(["sleep", "5"], 0.05)


async def test_run_passes_env_and_new_session(monkeypatch):
    seen = {}
    real = asyncio.create_subprocess_exec

    async def spy(*argv, **kw):
        seen.update(kw)
        return await real(*argv, **kw)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", spy)
    done = await run(
        ["sh", "-c", "echo $GLANCE_T"],
        5,
        env={"PATH": os.environ["PATH"], "GLANCE_T": "x"},
        new_session=True,
    )
    assert done.stdout.strip() == "x"
    assert seen["start_new_session"] is True


async def test_run_defaults_unchanged(monkeypatch):
    seen = {}
    real = asyncio.create_subprocess_exec

    async def spy(*argv, **kw):
        seen.update(kw)
        return await real(*argv, **kw)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", spy)
    await run(["true"], 5)
    assert seen.get("env") is None and not seen.get("start_new_session", False)


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


async def test_run_timeout_kills_the_whole_session(tmp_path):
    """With new_session, a timeout kills the child's process group, so a grandchild git spawned can't linger."""
    pidfile = tmp_path / "grandchild.pid"
    with pytest.raises(SourceError, match="timed out"):
        await run(["sh", "-c", f"sleep 30 & echo $! > '{pidfile}'; wait"], 0.5, new_session=True)
    pid = int(pidfile.read_text())
    for _ in range(100):  # the orphaned grandchild is reaped by init shortly after the kill
        if not _alive(pid):
            break
        await asyncio.sleep(0.02)
    else:
        os.kill(pid, 9)
        pytest.fail("grandchild still running after the timeout")


async def test_run_cwd_passed(tmp_path):
    done = await run(["sh", "-c", "pwd -P"], 5, cwd=str(tmp_path))
    assert done.stdout.strip() == str(tmp_path.resolve())


async def test_stream_lines_in_order_and_rc():
    lines: list[str] = []
    rc = await stream(["sh", "-c", "echo a; echo b >&2; exit 3"], lines.append)
    assert lines == ["a", "b"]
    assert rc == 3


async def test_stream_final_line_without_newline():
    lines: list[str] = []
    rc = await stream(["sh", "-c", "printf 'a\\nb'"], lines.append)
    assert lines == ["a", "b"] and rc == 0


async def test_stream_cwd(tmp_path):
    lines: list[str] = []
    await stream(["sh", "-c", "pwd -P"], lines.append, cwd=str(tmp_path))
    assert lines == [str(tmp_path.resolve())]


async def test_stream_cancel_kills_group(tmp_path):
    pidfile = tmp_path / "grandchild.pid"
    task = asyncio.create_task(stream(["sh", "-c", f"sleep 30 & echo $! > '{pidfile}'; wait"], lambda line: None))
    for _ in range(100):
        if pidfile.exists() and pidfile.read_text().strip():
            break
        await asyncio.sleep(0.02)
    else:
        task.cancel()
        pytest.fail("pidfile never appeared")
    pid = int(pidfile.read_text())
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    for _ in range(100):
        if not _alive(pid):
            break
        await asyncio.sleep(0.02)
    else:
        os.kill(pid, 9)
        pytest.fail("grandchild still running after cancel")


async def test_stream_stdin_closed():
    lines: list[str] = []
    await stream(["sh", "-c", "read x; echo got:$x"], lines.append)
    assert lines == ["got:"]


async def test_stream_missing_binary():
    with pytest.raises(SourceError, match="glance-no-such-binary not installed"):
        await stream(["glance-no-such-binary"], lambda line: None)


async def _wait_pid(pidfile) -> int:
    for _ in range(100):
        if pidfile.exists() and pidfile.read_text().strip():
            return int(pidfile.read_text())
        await asyncio.sleep(0.02)
    pytest.fail("pidfile never appeared")


async def _assert_dies(pid: int) -> None:
    for _ in range(100):
        if not _alive(pid):
            return
        await asyncio.sleep(0.02)
    os.kill(pid, 9)
    pytest.fail("grandchild still running")


async def test_stream_cancel_kills_group_after_leader_exits(tmp_path):
    pf = tmp_path / "pf"
    task = asyncio.create_task(stream(["sh", "-c", f"sleep 30 & echo $! > '{pf}'; echo hi"], lambda line: None))
    pid = await _wait_pid(pf)
    await asyncio.sleep(0.1)  # let the leader exit
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await _assert_dies(pid)


async def test_stream_on_line_raising_kills_group(tmp_path):
    pf = tmp_path / "pf"

    def boom(line: str) -> None:
        raise ValueError("boom")

    with pytest.raises(ValueError, match="boom"):
        await stream(["sh", "-c", f"sleep 30 & echo $! > '{pf}'; echo hi; wait"], boom)
    await _assert_dies(int(pf.read_text()))


async def test_run_timeout_kills_group_after_leader_exits(tmp_path):
    pf = tmp_path / "pf"
    with pytest.raises(SourceError, match="timed out"):
        await run(["sh", "-c", f"sleep 30 & echo $! > '{pf}'; echo hi"], 0.5, new_session=True)
    await _assert_dies(int(pf.read_text()))


# --- a vanished working dir is not a missing binary


async def test_run_vanished_cwd_says_working_dir_gone(tmp_path):
    gone = str(tmp_path / "shop")
    with pytest.raises(SourceError) as ei:
        await run(["sh", "-c", "true"], 5, cwd=gone)
    assert str(ei.value) == f"working dir is gone: {gone}"
    assert "not installed" not in str(ei.value)


async def test_stream_vanished_cwd_says_working_dir_gone(tmp_path):
    gone = str(tmp_path / "shop")
    with pytest.raises(SourceError) as ei:
        await stream(["sh", "-c", "true"], lambda line: None, cwd=gone)
    assert str(ei.value) == f"working dir is gone: {gone}"


async def test_vanished_cwd_is_tilded(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    with pytest.raises(SourceError, match=r"^working dir is gone: ~/shop$"):
        await stream(["sh", "-c", "true"], lambda line: None, cwd=str(tmp_path / "shop"))
    with pytest.raises(SourceError, match=r"^working dir is gone: ~/shop$"):
        await run(["sh", "-c", "true"], 5, cwd=str(tmp_path / "shop"))


async def test_missing_binary_with_existing_cwd_is_not_installed(tmp_path):
    with pytest.raises(SourceError, match="^glance-no-such-binary not installed$"):
        await stream(["glance-no-such-binary"], lambda line: None, cwd=str(tmp_path))
    with pytest.raises(SourceError, match="^glance-no-such-binary not installed$"):
        await run(["glance-no-such-binary"], 1, cwd=str(tmp_path))
