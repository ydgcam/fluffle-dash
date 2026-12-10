"""Live Claude Code sessions, labelled with their fluffle membership."""

import asyncio
from collections.abc import Callable
from dataclasses import dataclass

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


async def fetch_sessions(runner: Runner = run, roster_call: Callable[[], dict] | None = None) -> SessionsView:
    """List sessions via the claude CLI and label them from the fluffled roster."""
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
    sessions = parse_agents(done.stdout)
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
