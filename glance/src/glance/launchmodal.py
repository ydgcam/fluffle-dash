"""The confirm before a session launch: shows what will run, and lets the operator pick the launch mode."""

from collections.abc import Callable

from rich.text import Text
from textual import events
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import Static

from fluffle.modes import Mode
from glance.gitmodals import MODAL_CSS
from glance.render import clean

RESERVED = {"y", "n"}


def mode_keys(modes: tuple[Mode, ...]) -> dict[str, Mode]:
    """One key per mode: its first letter, or the next free digit when that is y, n or already taken."""
    keys: dict[str, Mode] = {}
    digits = iter("123456789")
    for mode in modes:
        key = mode.name[0]
        if key in RESERVED or key in keys:
            key = next((d for d in digits if d not in keys), "")
            if not key:
                continue  # more than nine clashing modes: the rest can't be picked here
        keys[key] = mode
    return keys


class LaunchConfirmScreen(ModalScreen[Mode | None]):
    """y starts the session in the shown mode (the result is that mode); a mode's key switches to it and redraws the
    body; n and escape cancel (None). Enter does nothing, so a stray Enter never starts a session."""

    CSS = MODAL_CSS.format(name="LaunchConfirmScreen")
    BINDINGS = [
        Binding("y", "confirm", "yes"),
        Binding("n", "dismiss(None)", "no"),
        Binding("escape", "dismiss(None)", "cancel"),
    ]

    def __init__(self, title: str, body: Callable[[Mode], str], modes: tuple[Mode, ...], mode: Mode):
        super().__init__()
        self._title = title
        self._body = body
        self._keys = mode_keys(modes)
        self.mode = mode

    def keys_line(self) -> str:
        switch = [f"{k} {m.name}" for k, m in self._keys.items()] if len(self._keys) > 1 else []
        return " · ".join(["y yes", *switch, "n/esc no"])

    def text(self) -> str:
        """The title, the body for the current mode and the key line, as shown."""
        lines = [clean(line) for line in self._body(self.mode).split("\n")]
        return "\n".join([clean(self._title), "", *lines, "", clean(self.keys_line())])

    def compose(self) -> ComposeResult:
        with VerticalScroll():
            yield Static(Text(self.text()), id="launch-confirm", markup=False)

    def on_key(self, event: events.Key) -> None:
        mode = self._keys.get(event.character or "") if len(self._keys) > 1 else None
        if mode is not None:
            event.stop()
            self.action_mode(mode)

    def action_mode(self, mode: Mode) -> None:
        if mode != self.mode:
            self.mode = mode
            self.query_one("#launch-confirm", Static).update(Text(self.text()))

    def action_confirm(self) -> None:
        self.dismiss(self.mode)
