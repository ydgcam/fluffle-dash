"""Popups for the worktree git actions: branch picker, confirm, uncommitted-changes choice, error view."""

from rich.text import Text
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import Input, OptionList, Static
from textual.widgets.option_list import Option

from fluffle.common import strip_hidden
from glance.gitops import BranchChoice
from glance.render import clean

MODAL_CSS = """
{name} {{ align: center middle; }}
{name} > VerticalScroll {{ width: 90%; max-width: 110; height: auto; max-height: 90%;
    border: round $accent; background: $surface; padding: 0 1; }}
"""
MAX_FILES = 10


def _keep_spacing(line: str) -> str:
    """One line of untrusted text with hidden/control characters removed but its spacing kept (render.clean
    collapses whitespace, which flattens git's indented hints and file lists)."""
    return strip_hidden(line)[0]


class BranchPicker(ModalScreen[BranchChoice | None]):
    """Filterable branch list. Dismisses with the picked BranchChoice, or None (escape)."""

    CSS = """
    BranchPicker { align: center middle; }
    BranchPicker > VerticalScroll { width: 90%; max-width: 110; height: auto; max-height: 90%;
        border: round $accent; background: $surface; padding: 0 1; }
    BranchPicker OptionList { height: auto; max-height: 20; }
    """
    BINDINGS = [
        Binding("escape", "dismiss(None)", "cancel"),
        Binding("down", "move(1)", show=False),
        Binding("up", "move(-1)", show=False),
    ]

    def __init__(self, title: str, choices: list[BranchChoice]):
        super().__init__()
        self._title = title
        self._choices = choices
        self._shown: list[BranchChoice] = list(choices)

    def compose(self) -> ComposeResult:
        with VerticalScroll():
            yield Static(Text(clean(self._title)), markup=False)
            yield Input(placeholder="filter branches")
            yield OptionList()

    def on_mount(self) -> None:
        self._refill("")
        self.query_one(Input).focus()

    def _refill(self, needle: str) -> None:
        needle = needle.strip().lower()
        self._shown = [c for c in self._choices if needle in c.name.lower()]
        options = self.query_one(OptionList)
        options.clear_options()
        options.add_options(
            [Option(Text(clean(c.name) + ("  (remote)" if c.remote else ""))) for c in self._shown]
        )
        options.highlighted = 0 if self._shown else None

    def on_input_changed(self, event: Input.Changed) -> None:
        self._refill(event.value)

    def on_input_submitted(self, event: Input.Submitted) -> None:
        event.stop()
        index = self.query_one(OptionList).highlighted
        if index is not None and 0 <= index < len(self._shown):
            self.dismiss(self._shown[index])

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        event.stop()
        if 0 <= event.option_index < len(self._shown):
            self.dismiss(self._shown[event.option_index])

    def action_move(self, step: int) -> None:
        options = self.query_one(OptionList)
        if step > 0:
            options.action_cursor_down()
        else:
            options.action_cursor_up()


class ConfirmScreen(ModalScreen[bool]):
    """y confirms; n and escape cancel; enter confirms only when `enter_confirms`. The last line names the keys."""

    CSS = MODAL_CSS.format(name="ConfirmScreen")
    BINDINGS = [
        Binding("y", "dismiss(True)", "yes"),
        Binding("n", "dismiss(False)", "no"),
        Binding("escape", "dismiss(False)", "cancel"),
        Binding("enter", "enter", show=False),
    ]

    def __init__(self, title: str, body: str, enter_confirms: bool = True):
        super().__init__()
        self._title = title
        self._body = body
        self._enter_confirms = enter_confirms

    def compose(self) -> ComposeResult:
        text = Text(clean(self._title) + "\n\n")
        text.append("\n".join(clean(line) for line in self._body.split("\n")))
        text.append("\n\n" + ("y/enter yes · n/esc no" if self._enter_confirms else "y yes · n/esc no"))
        with VerticalScroll():
            yield Static(text, markup=False)

    def action_enter(self) -> None:
        self.dismiss(self._enter_confirms)


class DirtyChoiceScreen(ModalScreen[str]):
    """Uncommitted changes block a checkout: 'carry', 'stash', 'reset' or 'cancel' (the default)."""

    CSS = MODAL_CSS.format(name="DirtyChoiceScreen")
    BINDINGS = [
        Binding("c", "dismiss('carry')", "carry over"),
        Binding("s", "dismiss('stash')", "stash"),
        Binding("x", "dismiss('reset')", "reset --hard"),
        Binding("n", "dismiss('cancel')", "cancel"),
        Binding("escape", "dismiss('cancel')", "cancel"),
        Binding("enter", "dismiss('cancel')", show=False),
    ]

    def __init__(self, name: str, files: list[str], branch: str):
        super().__init__()
        self._name = name
        self._files = files
        self._branch = branch

    def compose(self) -> ComposeResult:
        branch = clean(self._branch)
        lines = [f"{len(self._files)} uncommitted changes in {clean(self._name)}", ""]
        lines += [clean(f) for f in self._files[:MAX_FILES]]
        if len(self._files) > MAX_FILES:
            lines.append(f"… and {len(self._files) - MAX_FILES} more")
        lines += [
            "",
            "[c] carry over — git switch",
            f'[s] stash — git stash push -m "glance: before switching to {branch}"',
            "[x] reset --hard — git reset --hard, then git switch (asks again)",
            "[n] cancel",
        ]
        with VerticalScroll():
            yield Static(Text("\n".join(lines)), markup=False)


class ErrorScreen(ModalScreen[None]):
    """Full error text, scrollable; escape or enter closes."""

    CSS = MODAL_CSS.format(name="ErrorScreen")
    BINDINGS = [
        Binding("escape", "dismiss(None)", "close"),
        Binding("enter", "dismiss(None)", "close"),
    ]

    def __init__(self, title: str, text: str):
        super().__init__()
        self._title = title
        self._text = text

    def compose(self) -> ComposeResult:
        body = Text(clean(self._title) + "\n\n")
        body.append("\n".join(_keep_spacing(line) for line in self._text.split("\n")))
        with VerticalScroll():
            yield Static(body, markup=False)
