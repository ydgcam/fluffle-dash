"""Shared snapshot and error types for glance sources."""

from dataclasses import dataclass
from typing import Generic, TypeVar

T = TypeVar("T")


class SourceError(Exception):
    """A source failed. stop: never poll again; pause: wait for a manual refresh."""

    def __init__(self, message: str, *, stop: bool = False, pause: bool = False,
                 retry_after: float | None = None):
        super().__init__(message)
        self.stop = stop
        self.pause = pause
        self.retry_after = retry_after


@dataclass(frozen=True)
class Snapshot(Generic[T]):
    """Last good data, when it was fetched, and the current error (if any)."""

    data: T | None = None
    fetched_at: float | None = None
    error: str | None = None
