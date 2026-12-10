"""Formats fluffle events into the body of the Big Bun's periodic digest.

Pure: no I/O and no clock. Event text is already one line (fluffled's _record
passes it through framing.inline), and the body carries ids, names and
decisions only, never message bodies.
"""
from dataclasses import dataclass

# Keeps one noisy fluffle from burying the rest of the digest.
DIGEST_FLUFFLE_CAP = 50


@dataclass(frozen=True)
class DigestEvent:
    at: float
    fluffle_id: int
    fluffle_name: str
    sid: str | None
    text: str
    # "idle" for a busy -> idle change, "busy" for idle -> busy, else None.
    # For a turn event, `text` holds the member's name.
    turn: str | None = None


def _turn_line(turns: list[DigestEvent]) -> str:
    """One line for all of a member's busy/idle changes in the window, under
    the member's latest recorded name."""
    name = turns[-1].text
    finished = sum(1 for t in turns if t.turn == "idle")
    working_again = turns[-1].turn == "busy"
    if not finished:
        return f"{name} started working"
    line = f"{name} finished a turn" if finished == 1 else f"{name} finished {finished} turns"
    return line + (" (working again)" if working_again else "")


def _fluffle_lines(events: list[DigestEvent]) -> list[str]:
    turns: dict[str | None, list[DigestEvent]] = {}
    for e in events:
        if e.turn:
            turns.setdefault(e.sid, []).append(e)
    lines: list[str] = []
    seen: set[str | None] = set()
    for e in events:
        if not e.turn:
            lines.append(e.text)
        elif e.sid not in seen:
            # The collapsed line sits where the member's first turn event was.
            seen.add(e.sid)
            lines.append(_turn_line(turns[e.sid]))
    if len(lines) > DIGEST_FLUFFLE_CAP:
        extra = len(lines) - DIGEST_FLUFFLE_CAP
        lines = lines[:DIGEST_FLUFFLE_CAP] + [f"… and {extra} more"]
    return lines


def format_body(events: list[DigestEvent], dropped: int = 0) -> str:
    """Digest body, grouped by fluffle in first-event order; "" for no events.
    `dropped` counts events the caller discarded to bound its buffer; when
    positive, a line saying so comes first."""
    groups: dict[int, list[DigestEvent]] = {}
    for e in events:
        groups.setdefault(e.fluffle_id, []).append(e)
    out: list[str] = []
    if dropped > 0:
        out.append("1 earlier event was dropped" if dropped == 1 else f"{dropped} earlier events were dropped")
    for group in groups.values():
        # Latest name, so a rename's lines sit under the new name.
        out.append(f"fluffle {group[-1].fluffle_name}")
        out.extend(f"- {line}" for line in _fluffle_lines(group))
    return "\n".join(out)
