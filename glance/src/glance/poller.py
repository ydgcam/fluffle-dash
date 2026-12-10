"""Per-source polling loop: last good data, backoff, Retry-After, pause/wake."""

import asyncio
import time
from collections.abc import Awaitable, Callable
from typing import Generic, TypeVar

from glance import debuglog
from glance.snapshot import Snapshot, SourceError

T = TypeVar("T")

MIN_SLEEP = 1.0
MAX_INTERNAL_BACKOFF = 300.0


class Poller(Generic[T]):
    """Run `fetch` every `interval` seconds and publish snapshots via `on_update`."""

    def __init__(
        self,
        name: str,
        fetch: Callable[[], Awaitable[T]],
        interval: float,
        on_update: Callable[[Snapshot[T]], None],
        *,
        clock: Callable[[], float] = time.time,
        backoff: bool = False,
        max_backoff: float = 1800.0,
        manual_cooldown: float = 0.0,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ):
        self.name = name
        self.snapshot: Snapshot[T] = Snapshot()
        self._fetch = fetch
        self._interval = interval
        self._on_update = on_update
        self._clock = clock
        self._backoff = backoff
        self._max_backoff = max_backoff
        self._cooldown = manual_cooldown
        self._sleep = sleep
        self._failures = 0
        self._internal_failures = 0
        self._retry_after: float | None = None
        self._paused = False
        self._wake_event = asyncio.Event()
        self._last_wake_run: float | None = None
        self._ended = False

    def interval_for_next(self) -> float:
        """Seconds to sleep before the next fetch, given the current failure state."""
        delay = self._interval
        if self._backoff and self._failures:
            delay = max(delay, self._interval * 2 ** min(self._failures, 32))
        if self._internal_failures:
            # Unexpected exceptions back off for every source, backoff flag or not.
            cap = min(self._max_backoff, MAX_INTERNAL_BACKOFF)
            delay = max(delay, min(self._interval * 2 ** min(self._internal_failures, 32), cap))
        if self._retry_after is not None:
            delay = max(delay, self._retry_after)
        return max(min(delay, self._max_backoff), MIN_SLEEP)

    def wake(self, *, force: bool = False) -> bool:
        """Queue an immediate run (ends a sleep or pause early).

        True if a run will follow (a pending wake is coalesced); False if blocked by
        the manual cooldown or if run() has ended. force=True skips the cooldown.
        """
        if self._ended:
            return False
        if force or self._paused or self._wake_event.is_set():
            self._wake_event.set()
            return True
        now = self._clock()
        if self._last_wake_run is not None and now - self._last_wake_run < self._cooldown:
            return False
        self._wake_event.set()
        return True

    async def run(self) -> None:
        """Poll until cancelled or a stop error."""
        try:
            while True:
                if await self._poll_once():
                    return
                if self._paused:
                    self._wake_event.clear()  # a stale wake must not release the pause
                    await self._wake_event.wait()
                    self._paused = False
                    self._wake_event.clear()
                    self._last_wake_run = self._clock()
                    continue
                if await self._sleep_or_wake(self.interval_for_next()):
                    self._last_wake_run = self._clock()
        finally:
            self._ended = True
            self._wake_event.clear()

    async def _sleep_or_wake(self, delay: float) -> bool:
        """Sleep `delay` seconds; return True if wake() ended it early."""
        if self._wake_event.is_set():
            self._wake_event.clear()
            return True
        sleeper = asyncio.ensure_future(self._sleep(delay))
        waker = asyncio.ensure_future(self._wake_event.wait())
        try:
            await asyncio.wait({sleeper, waker}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for t in (sleeper, waker):
                t.cancel()
        woke = self._wake_event.is_set()
        self._wake_event.clear()
        return woke

    async def _poll_once(self) -> bool:
        """One fetch and publish. Returns True when the loop should end."""
        try:
            data = await self._fetch()
        except SourceError as e:
            self._internal_failures = 0
            self._fail(str(e), e.retry_after)
            self._paused = e.pause
            return e.stop
        except Exception as e:
            debuglog.log_exception(e)
            self._internal_failures += 1
            self._fail(f"internal error: {type(e).__name__}", None)
            return False
        self._failures = 0
        self._internal_failures = 0
        self._retry_after = None
        self._publish(Snapshot(data, self._clock(), None))
        return False

    def _fail(self, message: str, retry_after: float | None) -> None:
        self._failures += 1
        self._retry_after = retry_after
        self._publish(Snapshot(self.snapshot.data, self.snapshot.fetched_at, message))

    def _publish(self, snap: Snapshot[T]) -> None:
        if snap != self.snapshot:
            self.snapshot = snap
            try:
                self._on_update(snap)
            except Exception as e:
                debuglog.log_exception(e)
