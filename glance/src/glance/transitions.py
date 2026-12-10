"""Move a sprint issue to another status (swimlane) through Jira's own transitions for that issue.

The choices come from GET /issue/{key}/transitions?expand=transitions.fields, never a fixed list: Jira returns only
the transitions this account may run from the issue's current status. A transition whose screen has a required field
without a default (a resolution, say) is shown but blocked: glance never sends a half-filled transition, so it says
to do that one in Jira.
"""

import re
from dataclasses import dataclass

from textual.binding import Binding
from textual.widgets import OptionList

from glance.containermodals import PICKER_CSS, _Picker
from glance.render import clean

_ID = re.compile(r"[0-9]+")
NO_TRANSITIONS = "no transitions available for {key} (the Jira account may lack the Transition Issues permission)"
DENIED = "Jira refused the transition (403): the account may lack the Transition Issues permission"


@dataclass(frozen=True)
class Transition:
    id: str
    name: str
    to: str  # the status it moves the issue to
    blocked: str | None = None  # why glance won't send it; None when it can


def _required(fields) -> list[str]:
    """Names of the screen's required fields that have no default value."""
    if not isinstance(fields, dict):
        return []
    out = []
    for field_id, meta in fields.items():
        if isinstance(meta, dict) and meta.get("required") is True and meta.get("hasDefaultValue") is not True:
            name = meta.get("name")
            out.append(clean(name) if isinstance(name, str) and name.strip() else clean(str(field_id)))
    return out


def parse(data) -> list[Transition]:
    """Jira's transitions response as Transitions, in Jira's order. An entry without a numeric id, a name or a target
    status, or one Jira marks unavailable, is left out."""
    raw = data.get("transitions") if isinstance(data, dict) else None
    out = []
    for t in raw if isinstance(raw, list) else []:
        if not isinstance(t, dict) or t.get("isAvailable") is False:
            continue
        tid, name, to = t.get("id"), t.get("name"), t.get("to")
        target = to.get("name") if isinstance(to, dict) else None
        if not (isinstance(tid, str) and _ID.fullmatch(tid) and isinstance(name, str) and isinstance(target, str)):
            continue
        needs = _required(t.get("fields"))
        blocked = f"needs {', '.join(needs)}: do this one in Jira" if needs else None
        out.append(Transition(tid, clean(name), clean(target), blocked))
    return out


def preselect(options: list[Transition], suggested: str | None) -> int | None:
    """The index of the sendable transition to the suggested status (case-insensitive), else None."""
    if not suggested:
        return None
    want = suggested.casefold()
    return next((n for n, t in enumerate(options) if t.blocked is None and t.to.casefold() == want), None)


def label(t: Transition, suggested: bool) -> str:
    text = f"→ {t.to}" + (f"  ({t.name})" if t.name.casefold() != t.to.casefold() else "")
    if suggested:
        text += "  · suggested"
    if t.blocked:
        text += f"  · {t.blocked}"
    return text


def confirm_body(key: str, current: str, t: Transition) -> str:
    return "\n".join([f"move {key}?", "", f"{key} · {clean(current)} → {t.to}", f"transition: {t.name}"])


class TransitionPicker(_Picker[Transition]):
    """The issue's transitions; enter picks, escape cancels. The swimlane check's suggestion starts highlighted."""

    CSS = PICKER_CSS.format(name="TransitionPicker")
    BINDINGS = [Binding("escape", "dismiss(None)", "cancel")]

    def __init__(self, key: str, current: str, options: list[Transition], start: int | None):
        labels = [label(t, n == start) for n, t in enumerate(options)]
        super().__init__(f"move {key} from {clean(current)}", labels, options)
        self._start = start or 0

    def on_mount(self) -> None:
        # Textual runs _Picker's on_mount too (it highlights the first entry), so move the highlight after it.
        self.call_after_refresh(self._highlight_start)

    def _highlight_start(self) -> None:
        if self._values:
            self.query_one(OptionList).highlighted = self._start
