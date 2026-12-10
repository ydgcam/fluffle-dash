"""Shared fluffle test helpers, importable by name (conftest.py modules collide across suites)."""

import asyncio
import json
from pathlib import Path

from fluffle import daemon
from fluffle.store import Store


def row(sid, name, status="idle"):
    return {"pid": 1, "cwd": "/x", "kind": "interactive", "startedAt": 0,
            "sessionId": sid, "name": name, "status": status}


async def _allow(writer):
    return None


async def _claude_one(writer):
    return 1


class FakeClock:
    """A wall clock that only moves when a test says so."""

    def __init__(self, now: float):
        self.now = now

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class Harness:
    def __init__(self, sock: Path, store: Store):
        self.sock = sock
        self.store = store
        self.clock = FakeClock(1_700_000_000.0)
        self.fluffled: daemon.Fluffled | None = None  # the live Fluffled, set once serve builds it
        self.rows = [row("s1", "one"), row("s2", "two"), row("s3", "three")]
        self.couriered: list[tuple[str, str]] = []
        self.courier_cancelled: list[str] = []
        self.courier_fails = False
        self.agents_fail = False
        self.courier_gate: asyncio.Event | None = None
        self.task: asyncio.Task | None = None
        self.authorize = _allow  # tests swap in a refusing check
        self.session_pid = _claude_one  # matches row()'s pid
        self.agents_calls = 0

    async def _authorize(self, writer):
        return await self.authorize(writer)

    async def _session_pid(self, writer):
        return await self.session_pid(writer)

    def agents(self):
        self.agents_calls += 1
        if self.agents_fail:
            raise RuntimeError("claude agents failed")
        return list(self.rows)

    async def courier(self, name, text):
        self.couriered.append((name, text))
        if self.courier_gate is not None:
            try:
                await self.courier_gate.wait()
            except asyncio.CancelledError:
                self.courier_cancelled.append(name)
                raise
        if self.courier_fails:
            raise RuntimeError("courier exit 1")

    async def call(self, op: dict) -> dict:
        reader, writer = await asyncio.open_unix_connection(str(self.sock))
        writer.write((json.dumps(op) + "\n").encode())
        await writer.drain()
        line = await reader.readline()
        writer.close()
        return json.loads(line)

    async def start(self):
        self.task = asyncio.create_task(daemon.serve(
            self.store, self.sock, agents=self.agents, courier=self.courier, tick=0.05,
            authorize=self._authorize, session_pid=self._session_pid,
            clock=self.clock, digest_interval=300.0,
            on_start=lambda c: setattr(self, "fluffled", c)))
        for _ in range(200):
            if self.task.done():
                self.task.result()
            if self.sock.exists():
                try:
                    _, w = await asyncio.open_unix_connection(str(self.sock))
                    w.close()
                    return
                except OSError:
                    pass
            await asyncio.sleep(0.01)
        raise AssertionError("fluffled did not start")

    async def stop(self):
        if self.task:
            self.task.cancel()
            try:
                await self.task
            except asyncio.CancelledError:
                pass
