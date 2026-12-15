"""What needs the operator, for the key bar's "needs you" badge: Claude sessions waiting in tmux, fluffle requests
held for approval, and the operator's own PRs with news since they last looked.

- Sessions: claude-env's claude-tmux hook sets the tmux window option @claude_state to "waiting" on Notification
  (a permission or idle prompt) and on Stop. A waiting window is named by the `claude agents` sessions whose
  process descends from one of its panes. The flag is per window, so a window counts once.
- Fluffle: the `held` count in fluffled's roster reply; None (unknown) from a fluffled too old to send it.
- PRs: an authored PR is new when it was updated after the mark in the seen file. A PR is marked when first listed
  (so nothing floods on first run), unless changes were already requested, and again when the operator opens or
  peeks it.
"""

import asyncio
import json
import os
import tempfile
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from fluffle import client
from fluffle.launcher import PS, parse_ps  # noqa: F401 (parse_ps re-exported for tests)
from glance.config import NeedsConfig
from glance.run import Runner
from glance.snapshot import SourceError
from glance.sources.reviews import ReviewItem

FIELDS = "\t".join(["#{window_id}", "#{session_name}", "#{window_index}", "#{window_name}", "#{pane_pid}",
                    "#{@claude_state}"])
TMUX_ARGV = ["tmux", "list-panes", "-a", "-F", FIELDS]
TIMEOUT = 3
MAX_DEPTH = 64  # ancestry walk cap: a ppid loop in a ps snapshot ends here


@dataclass(frozen=True)
class Window:
    window_id: str
    session_name: str
    window_index: str
    name: str
    pane_pids: tuple[int, ...]


@dataclass(frozen=True)
class Raw:
    """One poll: the waiting tmux windows, the process table (only read when something waits), the held count."""

    waiting: tuple[Window, ...]
    procs: dict[int, tuple[int, str]]
    held: int | None


@dataclass(frozen=True)
class Need:
    kind: str  # session, fluffle or pr
    label: str
    target: str | None  # session: the tmux window id; pr: its URL


def parse_waiting(text: str) -> tuple[Window, ...]:
    """The windows whose @claude_state is "waiting", from `tmux list-panes -a -F FIELDS`, with all their panes."""
    found: dict[str, Window] = {}
    for line in text.splitlines():
        parts = line.split("\t")
        if len(parts) != 6 or parts[5] != "waiting" or not parts[4].isdigit():
            continue
        wid, session, index, name, pid, _ = parts
        held = found.get(wid)
        pids = (held.pane_pids if held else ()) + (int(pid),)
        found[wid] = Window(wid, session, index, name, pids)
    return tuple(found.values())


def window_sessions(windows: Iterable[Window], procs: Mapping[int, tuple[int, str]],
                    sessions: Iterable[tuple[str, int]]) -> dict[str, list[str]]:
    """window id -> the names of the sessions (name, pid) running in one of its panes, sorted."""
    pane_window = {pid: w.window_id for w in windows for pid in w.pane_pids}
    out: dict[str, list[str]] = {}
    for name, pid in sessions:
        cur = pid
        for _ in range(MAX_DEPTH):
            if cur in pane_window:
                out.setdefault(pane_window[cur], []).append(name)
                break
            parent = procs.get(cur)
            if parent is None:
                break
            cur = parent[0]
    return {wid: sorted(names) for wid, names in out.items()}


async def _stdout(runner: Runner, argv: list[str]) -> str | None:
    try:
        done = await runner(argv, TIMEOUT)
    except (SourceError, OSError):
        return None
    return done.stdout if done.rc == 0 else None


async def fetch(runner: Runner, roster_call: Callable[[], dict], env: Mapping[str, str] = os.environ) -> Raw:
    """Never raises: a part that fails reads as nothing waiting (tmux) or unknown (held)."""
    waiting: tuple[Window, ...] = ()
    procs: dict[int, tuple[int, str]] = {}
    if env.get("TMUX"):
        text = await _stdout(runner, TMUX_ARGV)
        waiting = parse_waiting(text) if text else ()
        if waiting:
            ps = await _stdout(runner, PS)
            procs = parse_ps(ps) if ps else {}
    held = None
    try:
        resp = await asyncio.to_thread(roster_call)
        value = resp.get("held") if isinstance(resp, dict) else None
        if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
            held = value
    except (client.NotRunning, client.DaemonError, OSError):
        pass
    return Raw(waiting, procs, held)


# ---- seen state


def seen_path(env: Mapping[str, str] = os.environ) -> Path:
    base = env.get("XDG_STATE_HOME") or os.path.join(env.get("HOME") or os.path.expanduser("~"), ".local", "state")
    return Path(base) / "glance" / "seen.json"


def load_seen(path: Path) -> dict[str, str]:
    """PR key -> the stamp it was last seen at; {} when the file is missing or unreadable."""
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError):
        return {}
    prs = data.get("prs") if isinstance(data, dict) else None
    if not isinstance(prs, dict):
        return {}
    return {k: v for k, v in prs.items() if isinstance(k, str) and isinstance(v, str)}


def save_seen(path: Path, prs: Mapping[str, str]) -> None:
    """Write atomically (temp file, then rename). OSError goes to the caller."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".seen-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w") as f:
            json.dump({"prs": dict(prs)}, f, indent=1, sort_keys=True)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def stamp(when: datetime) -> str:
    """A sortable UTC stamp; "" sorts before every stamp, so a PR marked "" reads as new."""
    return when.astimezone(timezone.utc).isoformat(timespec="microseconds")


def pr_key(item: ReviewItem) -> str:
    return f"{item.repo}#{item.pr_id}"


def seed(seen: dict[str, str], items: Iterable[ReviewItem], *, prune: bool = False) -> dict[str, str]:
    """Mark authored PRs seen when first listed ("" when changes were requested already, so those show). With
    `prune` (the listing was complete), PRs no longer listed are dropped. Returns `seen` itself when unchanged."""
    authored = {pr_key(i): i for i in items if i.authored}
    out = {k: v for k, v in seen.items() if k in authored} if prune else dict(seen)
    for key, i in authored.items():
        if key not in out:
            out[key] = "" if i.changes_requested else stamp(i.updated)
    return seen if out == seen else out


def is_new(item: ReviewItem, seen: Mapping[str, str]) -> bool:
    key = pr_key(item)
    return item.authored and key in seen and stamp(item.updated) > seen[key]


def mark(seen: dict[str, str], item: ReviewItem) -> dict[str, str]:
    if not item.authored:
        return seen
    return {**seen, pr_key(item): stamp(item.updated)}


# ---- collect


def collect(raw: Raw, sessions: Iterable[tuple[str, int]], items: Iterable[ReviewItem], seen: Mapping[str, str],
            cfg: NeedsConfig) -> list[Need]:
    """Everything waiting on the operator: sessions, then fluffle requests, then PRs."""
    out: list[Need] = []
    if cfg.sessions:
        names = window_sessions(raw.waiting, raw.procs, sessions)
        for w in raw.waiting:
            who = names.get(w.window_id)
            label = f"{w.name}: {', '.join(who)}" if who else f"window {w.window_index} {w.name}"
            out.append(Need("session", label, w.window_id))
    if cfg.fluffle and raw.held:
        out.append(Need("fluffle", f"{raw.held} fluffle request{'' if raw.held == 1 else 's'} held for you", None))
    if cfg.prs:
        for i in items:
            if is_new(i, seen):
                why = "changes requested" if i.changes_requested else "new activity"
                out.append(Need("pr", f"{i.repo}#{i.pr_id} {why}: {i.title}", i.url))
    return out


def badge_text(found: list[Need]) -> str | None:
    if not found:
        return None
    return f"● {len(found)} need{'s' if len(found) == 1 else ''} you · !"
