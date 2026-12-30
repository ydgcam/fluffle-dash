"""What needs the operator, for the key bar's "needs you" badge: Claude sessions held on the operator, fluffle
requests held for approval, and other people's news on the PRs the operator wrote or reviews.

- Sessions: a session whose derived state (fluffle.state) is held: a permission or other input prompt, a question or
  plan approval, or a flow step that says it's held. Busy, waiting and idle sessions don't count.
- Fluffle: the `held` count in fluffled's roster reply; None (unknown) from a fluffled too old to send it.
- PRs: other people's events on a PR newer than its mark in the seen file count: changes requested, approvals,
  comments and tasks, and on a PR the operator reviews also its updates. A PR is marked when first listed (so nothing
  floods on first run), unless it is the operator's own with changes already requested, and again when the operator
  opens or peeks it. When the events are unknown, an update after the mark reads as "new activity".
"""

import asyncio
import json
import os
import tempfile
from collections import Counter
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from fluffle import client
from fluffle.launcher import PS, parse_ps
from fluffle.state import HELD
from glance import sessionops
from glance.config import NeedsConfig
from glance.run import Runner
from glance.snapshot import SourceError
from glance.sources.reviews import APPROVAL, CHANGES, COMMENT, TASK, UPDATE, ReviewItem
from glance.sources.sessions import SessionRow

PANES_ARGV = ["tmux", "list-panes", "-a", "-F", "#{window_id}\t#{pane_pid}"]
TIMEOUT = 3
MAX_DEPTH = 64  # ancestry walk cap: a ppid loop in a ps snapshot ends here
# Other people's event kinds that count on the operator's own PRs; a PR the operator reviews also counts updates.
AUTHORED_KINDS = frozenset({CHANGES, APPROVAL, COMMENT, TASK})
REVIEW_KINDS = AUTHORED_KINDS | {UPDATE}


@dataclass(frozen=True)
class Raw:
    """One poll: fluffled's held-request count (None: unknown)."""

    held: int | None


@dataclass(frozen=True)
class Need:
    kind: str  # session, fluffle or pr
    label: str
    target: str | None  # session: its session id; pr: its URL


# ---- a session's tmux window


def parse_panes(text: str) -> dict[int, str]:
    """pane pid -> window id, from `tmux list-panes -a -F "#{window_id}\t#{pane_pid}"` (PANES_ARGV); bad lines are
    skipped."""
    out: dict[int, str] = {}
    for line in text.splitlines():
        parts = line.split("\t")
        if len(parts) == 2 and parts[1].isdigit():
            out[int(parts[1])] = parts[0]
    return out


def window_of(pid: int, panes: dict[int, str], procs: dict[int, tuple[int, str]]) -> str | None:
    """The window of the pane whose process is `pid` or its nearest ancestor; None when no ancestor is a pane."""
    cur = pid
    for _ in range(MAX_DEPTH):
        if cur in panes:
            return panes[cur]
        parent = procs.get(cur)
        if parent is None:
            return None
        cur = parent[0]
    return None


async def _stdout(runner: Runner, argv: list[str]) -> str | None:
    try:
        done = await runner(argv, TIMEOUT)
    except (SourceError, OSError):
        return None
    return done.stdout if done.rc == 0 else None


async def find_window(runner: Runner, pid: int) -> str | None:
    """The tmux window process `pid` runs in; None when tmux or ps fails or it is in no pane. Never raises."""
    text = await _stdout(runner, PANES_ARGV)
    if not text:
        return None
    ps = await _stdout(runner, PS)
    return window_of(pid, parse_panes(text), parse_ps(ps) if ps else {})


async def fetch(roster_call: Callable[[], dict]) -> Raw:
    """Never raises: a roster call that fails reads as unknown."""
    held = None
    try:
        resp = await asyncio.to_thread(roster_call)
        value = resp.get("held") if isinstance(resp, dict) else None
        if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
            held = value
    except (client.NotRunning, client.DaemonError, OSError):
        pass
    return Raw(held)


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


def _latest(item: ReviewItem) -> str:
    """The stamp to mark a PR at: its update or its newest event, whichever is later (an event need not move the
    PR's updated time)."""
    return stamp(max([item.updated, *(e.at for e in item.events or ())]))


def seed(seen: dict[str, str], items: Iterable[ReviewItem], *, prune: bool = False) -> dict[str, str]:
    """Mark PRs seen when first listed ("" for an authored PR with changes requested already, so those show). With
    `prune` (the listing was complete), PRs no longer listed are dropped. Returns `seen` itself when unchanged."""
    listed = {pr_key(i): i for i in items}
    out = {k: v for k, v in seen.items() if k in listed} if prune else dict(seen)
    for key, i in listed.items():
        if key not in out:
            out[key] = "" if i.authored and i.changes_requested else _latest(i)
    return seen if out == seen else out


def is_new(item: ReviewItem, seen: Mapping[str, str]) -> bool:
    """Updated after its mark; a PR never seeded is not new."""
    key = pr_key(item)
    return key in seen and stamp(item.updated) > seen[key]


def mark(seen: dict[str, str], item: ReviewItem) -> dict[str, str]:
    return {**seen, pr_key(item): _latest(item)}


def _plural(n: int, word: str) -> str:
    return f"{n} {word}{'' if n == 1 else 's'}"


def pr_news(item: ReviewItem, seen: Mapping[str, str]) -> str | None:
    """What other people did on the PR since its mark, e.g. "2 comments, 1 task"; None when nothing counts or the PR
    was never seeded."""
    key = pr_key(item)
    if key not in seen:
        return None
    since = seen[key]
    if since == "" and item.changes_requested:
        return "changes requested"
    if item.events is None:
        return "new activity" if is_new(item, seen) else None
    kinds = AUTHORED_KINDS if item.authored else REVIEW_KINDS
    counts = Counter(e.kind for e in item.events if e.kind in kinds and stamp(e.at) > since)
    parts = [
        "changes requested" if counts[CHANGES] else "",
        "approved" if counts[APPROVAL] else "",
        _plural(counts[COMMENT], "comment") if counts[COMMENT] else "",
        _plural(counts[TASK], "task") if counts[TASK] else "",
        "updated" if counts[UPDATE] else "",
    ]
    return ", ".join(p for p in parts if p) or None


# ---- collect


def collect(raw: Raw, rows: Iterable[SessionRow], items: Iterable[ReviewItem], seen: Mapping[str, str],
            cfg: NeedsConfig) -> list[Need]:
    """Everything waiting on the operator: held sessions, then fluffle requests, then PRs with news."""
    out: list[Need] = []
    if cfg.sessions:
        for row in rows:
            state = row.session.state
            if state is not None and state.kind == HELD:
                out.append(Need("session", f"{sessionops.label(row.session)}: {state.label}", row.session.session_id))
    if cfg.fluffle and raw.held:
        out.append(Need("fluffle", f"{raw.held} fluffle request{'' if raw.held == 1 else 's'} held for you", None))
    for i in items:
        if not (cfg.prs if i.authored else cfg.reviews):
            continue
        why = pr_news(i, seen)
        if why:
            out.append(Need("pr", f"{i.repo}#{i.pr_id} {why}: {i.title}", i.url))
    return out


def badge_text(found: list[Need]) -> str | None:
    if not found:
        return None
    return f"● {len(found)} need{'s' if len(found) == 1 else ''} you · !"
