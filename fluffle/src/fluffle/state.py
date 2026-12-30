"""What a session is doing, as glance and the tmux marking show it: active, in a shell command, held on the operator,
waiting on an answer, or idle. Pure: the caller reads the listing, the transcript tail and the held record."""

import re
from dataclasses import dataclass

from . import compat

ACTIVE, SHELL, HELD, WAITING, IDLE = "active", "shell", "held", "waiting", "idle"

SHORT = {"start-ticket": "start", "resume-ticket": "resume", "create-ticket": "create"}

# Tools that stop to ask the operator, and what the session is then held on.
_ASKING_TOOLS = {"AskUserQuestion": "question", "ExitPlanMode": "plan approval"}

_CODE_SPAN_RE = re.compile(r"(`+)[^\n]*?\1")
# Punctuation closing a link stays in the text: a `?` after a URL still asks.
_URL_RE = re.compile(r"""https?://\S+?(?=[?.!,:;)\]}>*"']*(?:\s|$))""")
_ASKING_RE = re.compile(
    r"\b(?:let me know|want me to|should i|shall i|say the word|ready when you are|your call|sounds? good)\b", re.I)


@dataclass(frozen=True)
class SessionState:
    kind: str
    label: str
    since: float | None
    floor: bool = False  # `since` is only a lower bound, rendered `>2h`


def step_label(b: compat.Breadcrumb | None) -> str:
    """`start·7 plan` for a breadcrumb that names a step; "" for none, done or held."""
    if b is None or b.done or b.held:
        return ""
    return f"{SHORT.get(b.skill, b.skill)}·{b.step} {b.label}"


def looks_like_question(text: str) -> bool:
    """Whether a turn's closing text leaves something for the operator to answer. Code, links and breadcrumbs don't
    count. Errs towards True."""
    prose = "\n".join(line for line in compat.unfenced_lines(text) if not compat.BREADCRUMB_RE.match(line))
    prose = _URL_RE.sub("", _CODE_SPAN_RE.sub("", prose)).strip()
    if "?" in prose:
        return True
    return bool(prose) and _ASKING_RE.search(prose.splitlines()[-1]) is not None


def derive_state(activity: str, tail: compat.Tail | None, held_at: float | None) -> SessionState:
    """The session's display state from its listed activity, its transcript tail and when it was last held on an
    input-needing notification (compat.read_held). The first rule that matches wins."""
    busy = activity == "busy"
    if tail is None:
        return SessionState(ACTIVE, "active", None) if busy else SessionState(IDLE, "idle", None)

    pending = tail.pending
    if pending and pending.name in _ASKING_TOOLS:
        return SessionState(HELD, f"(held) {_ASKING_TOOLS[pending.name]}", pending.at)
    # A record older than the pending call belongs to an earlier prompt; the second absorbs clock rounding. Once the
    # call has started running (where Claude Code records that), a record from before the start was approved.
    if (pending and held_at is not None and held_at >= pending.at - 1
            and (pending.started_at is None or pending.started_at < held_at - 1)):
        return SessionState(HELD, f"(held) permission {pending.name}", held_at)
    # An input prompt with no tool call behind it (an agent asking for input). Drain, Stop and SessionEnd clear the
    # record, so one newer than everything in the transcript is still current. With no times read, it stands.
    if not pending and held_at is not None:
        newest = max((x for x in (tail.final_at, tail.turn_start, tail.oldest) if x is not None), default=held_at)
        if held_at >= newest - 1:
            return SessionState(HELD, "(held) input", held_at)

    if not busy:
        if held := tail.held:
            need = f"{SHORT.get(held.skill, held.skill)} {held.label}"
            return SessionState(HELD, f"(held) {step_label(tail.step) or need}", tail.final_at)
        if looks_like_question(tail.final_text):
            return SessionState(WAITING, "(waiting)", tail.final_at)
        return SessionState(IDLE, "idle", None)

    floor = tail.turn_start is None
    since = tail.oldest if floor else tail.turn_start
    if pending and pending.name == "Bash":
        return SessionState(SHELL, f"shell {pending.head}", since, floor)
    label = step_label(tail.step)
    if not label and not tail.turn_has_text:
        label = step_label(tail.prev_step)
    return SessionState(ACTIVE, label or "active", since, floor)
