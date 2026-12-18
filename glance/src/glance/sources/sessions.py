"""Live Claude Code sessions, labelled with their fluffle membership."""

import asyncio
from collections.abc import Callable
from dataclasses import dataclass, replace
from pathlib import Path

from fluffle import client, compat
from glance.run import Runner, run
from glance.snapshot import SourceError

NO_FLUFFLE = "—"


@dataclass(frozen=True)
class Session:
    session_id: str
    name: str
    kind: str
    activity: str
    cwd: str
    started_at: float | None
    pid: int | None
    agent_id: str = ""  # `claude agents` short id ("id"); what `claude attach` / `claude stop` take
    work_cwd: str | None = None  # where its shell is now (its transcript's latest cwd); `cwd` is where it launched
    work_paths: tuple[str, ...] = ()  # what its recent tool calls aimed at and where its shell moved, newest first


@dataclass(frozen=True)
class Roster:
    fluffles: dict[int, str]
    members: dict[str, tuple[int, str, bool]]  # session_id -> (fluffle_id, name, away)
    bigbun: str | None


@dataclass(frozen=True)
class SessionRow:
    session: Session
    fluffle: str


@dataclass(frozen=True)
class SessionsView:
    rows: list[SessionRow]
    fluffle_note: str | None


def parse_agents(text: str) -> list[Session]:
    """Parse `claude agents --json` output (interactive and background shapes) through fluffle.compat."""
    try:
        rows = compat.parse_agents(text)
    except compat.AgentsError as e:
        raise SourceError(str(e)) from e
    return [Session(session_id=r["sessionId"], name=r["name"], kind=r["kind"], activity=r["activity"], cwd=r["cwd"],
                    started_at=r["startedAt"], pid=r["pid"], agent_id=r["id"]) for r in rows]


def parse_roster(resp: dict) -> Roster:
    """Parse a fluffled roster response."""
    fluffles = {c["id"]: c["name"] for c in resp.get("fluffles") or []}
    members = {
        m["session_id"]: (m["fluffle_id"], m["name"], bool(m.get("away")))
        for m in resp.get("members") or []
    }
    return Roster(fluffles, members, resp.get("bigbun"))


def _label(session_id: str, roster: Roster | None) -> str:
    if roster is None:
        return NO_FLUFFLE
    member = roster.members.get(session_id)
    if member:
        fluffle_id, name, away = member
        label = f"{roster.fluffles.get(fluffle_id, '?')}/{name}"
        return f"{label} (away)" if away else label
    if roster.bigbun and session_id == roster.bigbun:
        return "Big Bun"
    return NO_FLUFFLE


def merge(sessions: list[Session], roster: Roster | None, fluffle_note: str | None) -> SessionsView:
    """Label each session with its fluffle; no roster means every label is blank."""
    return SessionsView([SessionRow(s, _label(s.session_id, roster)) for s in sessions], fluffle_note)


def _fluffle_note(e: client.DaemonError) -> str:
    msg = str(e)
    if msg.startswith("operator only"):
        return "fluffle: run glance from a terminal"
    if msg.startswith("unknown op"):
        return "fluffle: update fluffled (restart it)"
    return "fluffle: " + msg[:80]


class WorkDirs:
    """Where each session works now (compat.work_trail of its transcript's tail); a transcript is re-read only when it
    changed."""

    def __init__(self, env=None):
        self._env = env
        self._cache: dict[str, tuple[Path, tuple[int, int], compat.Trail]] = {}

    def __call__(self, sid: str) -> compat.Trail | None:
        hit = self._cache.get(sid)
        path = hit[0] if hit else compat.transcript_path(sid, self._env)
        if path is None:
            return None
        try:
            st = path.stat()
        except OSError:
            self._cache.pop(sid, None)
            return None
        stamp = (st.st_mtime_ns, st.st_size)
        if hit and hit[1] == stamp:
            return hit[2]
        trail = compat.work_trail(path)
        self._cache[sid] = (path, stamp, trail)
        return trail

    def keep(self, sids: set[str]) -> None:
        """Forget sessions that are gone."""
        for sid in self._cache.keys() - sids:
            del self._cache[sid]


_WORK_DIRS = WorkDirs()


def _with_work_dirs(sessions: list[Session], work_dir: Callable[[str], compat.Trail | None]) -> list[Session]:
    if isinstance(work_dir, WorkDirs):
        work_dir.keep({s.session_id for s in sessions})
    out = []
    for s in sessions:
        trail = work_dir(s.session_id)
        out.append(replace(s, work_cwd=trail.cwd, work_paths=trail.paths) if trail else s)
    return out


async def fetch_sessions(runner: Runner = run, roster_call: Callable[[], dict] | None = None,
                         work_dir: Callable[[str], compat.Trail | None] = _WORK_DIRS) -> SessionsView:
    """List sessions via the claude CLI, with where each works now, labelled from the fluffled roster."""
    if roster_call is None:
        def roster_call() -> dict:
            return client.call({"op": "roster"}, timeout=3)
    try:
        done = await runner(compat.AGENTS_ARGV, 5)
    except SourceError as e:
        if e.stop:
            raise SourceError("claude CLI not found", stop=True) from e
        raise
    if done.rc != 0:
        detail = done.stderr.strip().splitlines()[:1]
        raise SourceError("claude agents: " + (detail[0] if detail else f"exit {done.rc}"))
    sessions = await asyncio.to_thread(_with_work_dirs, parse_agents(done.stdout), work_dir)
    roster, note = None, None
    try:
        roster = parse_roster(await asyncio.to_thread(roster_call))
    except client.NotRunning:
        note = "fluffled offline"
    except client.DaemonError as e:
        note = _fluffle_note(e)
    except (KeyError, TypeError, AttributeError):
        roster, note = None, "fluffle: unexpected roster reply"
    return merge(sessions, roster, note)
