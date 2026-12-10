"""The reviewer picker for the reviews pane's `e` action."""

from rich.text import Text
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import Input, OptionList, Static
from textual.widgets.option_list import Option

from glance.gitmodals import MODAL_CSS
from glance.prwrites import Person
from glance.render import clean

PICKER_HELP = "type to filter · ↑↓ move · space tick/untick · enter done · esc cancel"


class FilterInput(Input):
    """The name filter. It never claims space, so the picker's space binding ticks instead of typing a blank."""

    def check_consume_key(self, key: str, character: str | None) -> bool:
        if key == "space":
            return False
        return super().check_consume_key(key, character)


class ReviewerPicker(ModalScreen[set[str] | None]):
    """Tick the PR's reviewers. Dismisses with the ticked uuids on enter, None on escape. Typing filters by name;
    space never reaches the filter, so a filter is one word (any part of a name)."""

    CSS = MODAL_CSS.format(name="ReviewerPicker") + """
    ReviewerPicker OptionList { height: auto; max-height: 16; }
    """
    BINDINGS = [
        Binding("escape", "dismiss(None)", "cancel"),
        Binding("enter", "done", "done", priority=True),
        Binding("space", "toggle", "tick", priority=True),
        Binding("up", "move(-1)", show=False, priority=True),
        Binding("down", "move(1)", show=False, priority=True),
    ]

    def __init__(self, title: str, offered: list[Person], chosen: set[str], defaults: set[str] | None = None):
        super().__init__()
        self._title = title
        self._offered = list(offered)
        self.chosen = set(chosen)
        self._defaults = defaults or set()
        self.shown: list[Person] = list(offered)

    def compose(self) -> ComposeResult:
        with VerticalScroll():
            yield Static(Text(clean(self._title)), markup=False)
            yield FilterInput(placeholder="filter by name")
            yield OptionList()
            yield Static(Text(PICKER_HELP, style="dim"), markup=False)

    def on_mount(self) -> None:
        self._rebuild()
        self.query_one(Input).focus()

    def _label(self, p: Person) -> Text:
        mark = "[x]" if p.uuid in self.chosen else "[ ]"
        text = Text(f"{mark} {clean(p.name)}")
        if p.uuid in self._defaults:
            text.append("  default reviewer", style="dim")
        return text

    def _rebuild(self, keep: str | None = None) -> None:
        needle = self.query_one(Input).value.strip().casefold()
        self.shown = [p for p in self._offered if needle in p.name.casefold()]
        options = self.query_one(OptionList)
        options.clear_options()
        options.add_options([Option(self._label(p)) for p in self.shown])
        at = next((n for n, p in enumerate(self.shown) if p.uuid == keep), 0)
        options.highlighted = at if self.shown else None

    def on_input_changed(self, event: Input.Changed) -> None:
        event.stop()
        self._rebuild()

    def highlighted(self) -> Person | None:
        at = self.query_one(OptionList).highlighted
        return self.shown[at] if at is not None and 0 <= at < len(self.shown) else None

    def action_move(self, step: int) -> None:
        options = self.query_one(OptionList)
        if not self.shown:
            return
        at = options.highlighted if options.highlighted is not None else 0
        options.highlighted = max(0, min(len(self.shown) - 1, at + step))

    def action_toggle(self) -> None:
        p = self.highlighted()
        if p is None:
            return
        self.chosen.symmetric_difference_update({p.uuid})
        self._rebuild(keep=p.uuid)

    def action_done(self) -> None:
        self.dismiss(set(self.chosen))
