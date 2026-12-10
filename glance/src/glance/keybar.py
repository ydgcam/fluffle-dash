"""The key bar: the focused pane's keys, read from its own bindings plus the app keys that act on it."""

from rich.cells import cell_len
from rich.text import Text
from textual.binding import Binding

from glance import render
from glance.widgets import Panel

SEP = " · "
NO_FOCUS = "tab to focus a pane"
# App-level keys that act on a pane, beyond its own bindings. Every pane also gets REFRESH, last.
APP_KEYS: dict[str, list[tuple[str, str]]] = {
    "sprint": [("o", "open")],
    "reviews": [("o", "open")],
    "available": [("o", "open")],
}
REFRESH = ("r", "refresh")
LOG = ("L", "log")  # every pane, once a container action has a log; the app appends it


def _bindings(panel: Panel) -> dict[str, str]:
    """key -> description across glance's own panel classes (Textual's scroll keys are not pane actions).

    A base class fixes the order; a subclass may re-describe a key.
    """
    found: dict[str, str] = {}
    for cls in reversed(type(panel).__mro__):
        if not issubclass(cls, Panel):
            continue
        for b in cls.__dict__.get("BINDINGS", []):
            if isinstance(b, Binding):
                found[b.key] = b.description
            else:
                found[b[0]] = b[2] if len(b) > 2 else ""
    return found


def pane_hints(panel: Panel) -> list[tuple[str, str]]:
    """(key, description) for the focused pane, ↑↓ and ←→ each merged into one entry; keys with no description are
    left out."""
    hints: list[tuple[str, str]] = []
    for key, desc in _bindings(panel).items():
        if key in ("down", "right"):
            continue  # shown with "up" / "left" as one ↑↓ / ←→ entry
        if key == "up":
            key = "↑↓"
        elif key == "left":
            key = "←→"
        if desc:
            hints.append((key, desc))
    return [*hints, *APP_KEYS.get(panel.panel_name, []), REFRESH]


def keybar_text(name: str | None, hints: list[tuple[str, str]], width: int, status: str | None = None) -> Text:
    """'<pane> · k desc · …', or the no-focus hint, then ' · <status>' when given; cut with an ellipsis when wider
    than `width`. The status wins the room: the keys are cut first (`?` lists them all), the status only when it
    alone is too wide."""
    line = NO_FOCUS if name is None else SEP.join([name, *(f"{k} {d}" for k, d in hints)])
    if status:
        tail = SEP + status
        if cell_len(line + tail) > width and cell_len(tail) < width - 1:
            line = render.fit(line, width - cell_len(tail)).rstrip()
        line += tail
    if cell_len(line) > width:
        line = render.fit(line, width)
    return Text(line, style="dim")
