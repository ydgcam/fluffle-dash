"""Live Claude Code sessions, labelled with their fluffle membership."""

import asyncio
from collections.abc import Callable
from dataclasses import dataclass, replace

from fluffle import client, compat
from fluffle.state import SessionState, derive_state
from fluffle.worksite import Resolver, Worksite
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
    # Where it works now: its checkout, that checkout's live branch and its ticket key (fluffle.worksite); `cwd` is
    # only where it launched. None until resolved.
    worksite: Worksite | None = None
    state: SessionState | None = None  # interactive sessions only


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


Resolve = Callable[[str, str | None, str | None], Worksite]  # (session id, launch cwd, name) -> worksite

_RESOLVER = Resolver()


def _enrich(sessions: list[Session], resolver: Resolve, tail_of: Callable[[str], compat.Tail | None],
            held_of: Callable[[str], float | None]) -> list[Session]:
    """Each session with where it works now, re-resolved (branches read live) on every fetch, and, for an
    interactive one, its state."""
    keep = getattr(resolver, "keep", None)
    if keep is not None:
        keep({s.session_id for s in sessions})
    out = []
    for s in sessions:
        s = replace(s, worksite=_resolve_one(resolver, s))
        if s.kind == "interactive":
            s = replace(s, state=_state_of(s, tail_of, held_of))
        out.append(s)
    return out


def _resolve_one(resolver: Resolve, s: Session) -> Worksite | None:
    """`s`'s worksite, or None when resolving it fails: one odd transcript must not take down the whole panel."""
    try:
        return resolver(s.session_id, s.cwd or None, s.name or None)
    except Exception:
        return None


def _state_of(s: Session, tail_of: Callable[[str], compat.Tail | None],
              held_of: Callable[[str], float | None]) -> SessionState:
    """`s`'s state from its transcript tail and held record. A read that fails counts as no tail or no record, for
    the same reason as in _resolve_one."""
    try:
        tail = tail_of(s.session_id)
    except Exception:
        tail = None
    try:
        held = held_of(s.session_id)
    except Exception:
        held = None
    return derive_state(s.activity, tail, held)


async def fetch_sessions(runner: Runner = run, roster_call: Callable[[], dict] | None = None,
                         resolver: Resolve = _RESOLVER, tail_of: Callable[[str], compat.Tail | None] = _RESOLVER.tail,
                         held_of: Callable[[str], float | None] = compat.read_held) -> SessionsView:
    """List sessions via the claude CLI, with where each works now and what it is doing, labelled from the fluffled
    roster."""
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
    sessions = await asyncio.to_thread(_enrich, parse_agents(done.stdout), resolver, tail_of, held_of)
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
