import asyncio

import pytest

from glance.poller import Poller
from glance.snapshot import Snapshot, SourceError


class Harness:
    """Fake sleep + clock + update sink for a Poller."""

    def __init__(self, block=False):
        self.sleeps = []
        self.updates = []
        self.now = 1000.0
        self.block = block
        self._never = None

    def clock(self):
        return self.now

    async def sleep(self, d):
        self.sleeps.append(d)
        if self.block:
            await asyncio.Event().wait()

    def make(self, fetch, interval=120.0, **kw):
        return Poller("t", fetch, interval, self.updates.append, clock=self.clock, sleep=self.sleep, **kw)


async def settle(n=30):
    for _ in range(n):
        await asyncio.sleep(0)


def script(*steps):
    """Fetch returning/raising each step in turn; the last stops the poller."""
    it = iter(steps)

    async def fetch():
        step = next(it)
        if isinstance(step, BaseException):
            raise step
        return step

    return fetch


STOP = SourceError("done", stop=True)


async def test_success_publishes():
    h = Harness()
    p = h.make(script("a", STOP))
    await p.run()
    assert h.updates[0] == Snapshot("a", 1000.0, None)
    assert h.sleeps == [120.0]


async def test_error_keeps_last_data():
    h = Harness()
    p = h.make(script("a", SourceError("boom"), STOP))
    await p.run()
    assert h.updates[1] == Snapshot("a", 1000.0, "boom")


async def test_stop_ends_loop():
    h = Harness()
    p = h.make(script(SourceError("gone", stop=True)))
    await p.run()
    assert p.snapshot.error == "gone"
    assert h.sleeps == []


async def test_pause_until_wake():
    h = Harness(block=True)
    p = h.make(script(SourceError("auth", pause=True), "ok", STOP))
    task = asyncio.create_task(p.run())
    await settle()
    assert p.snapshot.error == "auth"
    assert h.sleeps == []
    assert p.wake() is True
    await settle()
    assert p.snapshot.data == "ok"
    assert task.done() is False  # sleeping again after success
    assert h.sleeps == [120.0]
    task.cancel()


async def test_wake_during_pause_ignores_cooldown():
    h = Harness(block=True)
    p = h.make(
        script("a", SourceError("auth", pause=True), "b", STOP),
        manual_cooldown=15.0,
    )
    task = asyncio.create_task(p.run())
    await settle()
    assert p.wake() is True  # wakes sleep, run "auth" starts at now
    await settle()
    assert p.snapshot.error == "auth"
    assert p.wake() is True  # paused: cooldown does not apply
    await settle()
    assert p.snapshot.data == "b"
    task.cancel()


async def test_retry_after_respected():
    h = Harness()
    p = h.make(script(SourceError("slow", retry_after=300), SourceError("x", retry_after=30), STOP))
    await p.run()
    assert h.sleeps == [300.0, 120.0]


async def test_retry_after_beats_smaller_backoff():
    h = Harness()
    p = h.make(script(SourceError("slow", retry_after=1000), STOP), backoff=True)
    await p.run()
    assert h.sleeps == [1000.0]


async def test_backoff_doubles_and_caps():
    h = Harness()
    fails = [SourceError("e") for _ in range(6)]
    p = h.make(script(*fails, STOP), backoff=True)
    await p.run()
    assert h.sleeps == [240.0, 480.0, 960.0, 1800.0, 1800.0, 1800.0]


async def test_no_backoff_uses_interval():
    h = Harness()
    p = h.make(script(SourceError("e"), SourceError("e"), STOP))
    await p.run()
    assert h.sleeps == [120.0, 120.0]


async def test_backoff_resets_on_success():
    h = Harness()
    p = h.make(script(SourceError("e"), SourceError("e"), "ok", SourceError("e"), STOP), backoff=True)
    await p.run()
    assert h.sleeps == [240.0, 480.0, 120.0, 240.0]


async def test_sleep_clamped_to_one_second():
    h = Harness()
    p = h.make(script("a", STOP), interval=0)
    await p.run()
    assert h.sleeps == [1.0]


async def test_wake_cooldown():
    h = Harness(block=True)
    p = h.make(script("a", "b", "c", "d", "e"), manual_cooldown=15.0)
    task = asyncio.create_task(p.run())
    await settle()
    assert p.wake() is True  # first wake always accepted
    await settle()
    h.now += 5
    assert p.wake() is False
    h.now += 10  # 15 s since the wake-triggered run started
    assert p.wake() is True
    await settle()
    assert p.snapshot.data == "c"
    task.cancel()


async def test_internal_error_named(capsys, monkeypatch):
    monkeypatch.delenv("GLANCE_DEBUG", raising=False)
    h = Harness()
    p = h.make(script(KeyError("secret"), STOP), backoff=True)
    await p.run()
    assert h.updates[0].error == "internal error: KeyError"
    assert h.sleeps == [240.0]
    assert capsys.readouterr().err == ""


async def test_internal_error_debug_traceback(capsys, monkeypatch, glance_state):
    monkeypatch.setenv("GLANCE_DEBUG", "1")
    h = Harness()
    p = h.make(script(KeyError("kaboom"), STOP))
    await p.run()
    assert capsys.readouterr().err == ""
    assert "KeyError" in (glance_state / "debug.log").read_text()


async def test_no_update_when_unchanged():
    h = Harness()
    p = h.make(script(SourceError("e"), SourceError("e"), STOP))
    await p.run()
    # identical error snapshots (no data) publish once; the stop error differs
    assert [u.error for u in h.updates] == ["e", "done"]


async def test_success_always_publishes_new_fetched_at():
    h = Harness()
    calls = 0

    async def fetch():
        nonlocal calls
        calls += 1
        h.now += 1
        if calls == 3:
            raise STOP
        return "same"

    await h.make(fetch).run()
    assert [u.fetched_at for u in h.updates[:2]] == [1001.0, 1002.0]


async def test_never_overlaps():
    h = Harness(block=True)
    running = 0
    peak = 0
    runs = 0

    async def fetch():
        nonlocal running, peak, runs
        running += 1
        runs += 1
        peak = max(peak, running)
        await asyncio.sleep(0.01)
        running -= 1
        return runs

    p = h.make(fetch)
    task = asyncio.create_task(p.run())
    for _ in range(100):
        p.wake()
        await asyncio.sleep(0.001)
    task.cancel()
    assert peak == 1
    assert runs > 1


async def test_backoff_survives_huge_failure_count():
    h = Harness()
    p = h.make(script(*[SourceError("e") for _ in range(1200)], STOP), backoff=True)
    await p.run()
    assert len(h.sleeps) == 1200
    assert h.sleeps[-1] == 1800.0


async def test_retry_after_capped_at_max_backoff():
    h = Harness()
    p = h.make(script(SourceError("slow", retry_after=1e9), STOP))
    await p.run()
    assert h.sleeps == [1800.0]


class Gated:
    """Fetch that blocks on a gate and counts calls."""

    def __init__(self, results=None):
        self.calls = 0
        self.gate = asyncio.Event()
        self.results = results or {}

    async def fetch(self):
        self.calls += 1
        await self.gate.wait()
        r = self.results.get(self.calls, self.calls)
        if isinstance(r, BaseException):
            raise r
        return r


async def test_wake_during_fetch_queues_one_followup():
    h = Harness(block=True)
    g = Gated()
    p = h.make(g.fetch)
    task = asyncio.create_task(p.run())
    await settle()
    assert g.calls == 1
    assert p.wake() is True
    assert p.wake() is True  # coalesced, not refused
    g.gate.set()
    await settle()
    assert g.calls == 2
    task.cancel()


async def test_wake_after_stop_returns_false():
    h = Harness()
    p = h.make(script(STOP))
    await p.run()
    assert p.wake() is False


async def test_wake_after_cancel_returns_false():
    h = Harness(block=True)
    p = h.make(script("a", "b"))
    task = asyncio.create_task(p.run())
    await settle()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert p.wake() is False


async def test_wake_spam_bounded():
    h = Harness(block=True)
    g = Gated()
    g.gate.set()
    p = h.make(g.fetch)
    task = asyncio.create_task(p.run())
    wakes = 0
    for _ in range(50):
        p.wake()
        wakes += 1
        await asyncio.sleep(0)
    await settle()
    assert g.calls <= wakes + 1
    task.cancel()


async def test_stale_wake_does_not_release_pause():
    h = Harness(block=True)
    g = Gated({1: SourceError("auth", pause=True)})
    p = h.make(g.fetch)
    task = asyncio.create_task(p.run())
    await settle()
    assert p.wake() is True  # during the in-flight fetch
    g.gate.set()
    await settle()
    assert p.snapshot.error == "auth"
    assert g.calls == 1
    assert p.wake() is True  # arrives after the pause began
    await settle()
    assert g.calls == 2
    task.cancel()


async def test_on_update_exception_does_not_kill_loop(capsys, monkeypatch, glance_state):
    monkeypatch.setenv("GLANCE_DEBUG", "1")
    h = Harness()
    seen = []

    def bad(snap):
        seen.append(snap)
        raise RuntimeError("ui exploded")

    p = Poller("t", script("a", "b", STOP), 120.0, bad, clock=h.clock, sleep=h.sleep)
    await p.run()
    assert [s.data for s in seen] == ["a", "b", "b"]
    assert capsys.readouterr().err == ""
    assert "ui exploded" in (glance_state / "debug.log").read_text()


async def test_on_update_exception_silent_without_debug(capsys, monkeypatch, glance_state):
    monkeypatch.delenv("GLANCE_DEBUG", raising=False)
    h = Harness()

    def bad(snap):
        raise RuntimeError("ui exploded")

    p = Poller("t", script("a", STOP), 120.0, bad, clock=h.clock, sleep=h.sleep)
    await p.run()
    assert capsys.readouterr().err == ""
    assert not (glance_state / "debug.log").exists()


def only_current_task():
    return [t for t in asyncio.all_tasks() if t is not asyncio.current_task()]


async def test_cancel_mid_sleep_leaves_no_tasks():
    h = Harness(block=True)
    p = h.make(script("a"))
    task = asyncio.create_task(p.run())
    await settle()
    assert h.sleeps == [120.0]
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await settle()
    assert only_current_task() == []


async def test_cancel_mid_fetch_leaves_no_tasks():
    h = Harness(block=True)
    g = Gated()
    p = h.make(g.fetch)
    task = asyncio.create_task(p.run())
    await settle()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await settle()
    assert only_current_task() == []


async def test_internal_errors_back_off_without_backoff_flag(monkeypatch):
    monkeypatch.delenv("GLANCE_DEBUG", raising=False)
    h = Harness()
    p = h.make(script(RuntimeError("x"), RuntimeError("y"), "ok", STOP), interval=3.0)
    await p.run()
    assert h.sleeps[:3] == [6.0, 12.0, 3.0]


async def test_internal_backoff_is_capped_at_300():
    h = Harness()
    p = h.make(script(*[RuntimeError("x")] * 12, STOP), interval=3.0)
    await p.run()
    assert max(h.sleeps) == 300.0


async def test_source_error_keeps_plain_interval_and_resets_internal_backoff():
    h = Harness()
    p = h.make(script(RuntimeError("x"), SourceError("timed out"), SourceError("timed out"), STOP), interval=3.0)
    await p.run()
    assert h.sleeps == [6.0, 3.0, 3.0]


async def test_forced_wake_skips_cooldown():
    h = Harness(block=True)
    p = h.make(script("a", "b", "c", STOP), manual_cooldown=15.0)
    task = asyncio.create_task(p.run())
    await settle()
    assert p.wake() is True
    await settle()
    assert p.snapshot.data == "b"
    h.now += 1
    assert p.wake() is False  # inside the cooldown
    assert p.wake(force=True) is True
    await settle()
    assert p.snapshot.data == "c"
    task.cancel()
    await settle()
    assert p.wake(force=True) is False  # ended
