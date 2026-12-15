"""Popups for the container actions: the action log, the prune level and engine pickers, the volume warning,
and a container's logs."""

import re
import time
from collections import deque
from collections.abc import Callable, Sequence
from typing import Generic, Protocol, TypeVar

from rich.text import Text
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Vertical, VerticalScroll
from textual.css.query import NoMatches
from textual.screen import ModalScreen
from textual.timer import Timer
from textual.widgets import Log, OptionList, Static
from textual.widgets.option_list import Option

from glance import debuglog
from glance.gitmodals import MODAL_CSS, ConfirmScreen, _keep_spacing
from glance.peekmodal import PeekScreen
from glance.render import bytes_text, clean

LOG_CAP = 5000
LEVEL_LINES: dict[int, str] = {
    1: "1  stopped containers, dangling images, unused networks, build cache",
    2: "2  everything in 1, plus unused images",
    3: "3  everything in 2, plus unused volumes",
}
VOLUME_WARNING = "these volumes will be deleted and their data cannot be recovered"
KEPT_HEADING = "kept (down stacks — forget the stack first to prune these):"
_ANSI = re.compile(r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\)?|[@-Z\\-_])")

# A listener gets the appended line, or None when the state changed.
Listener = Callable[[str | None], None]


class ActionLog:
    """Output and state of the running (or last) container action. `lines` keeps the last LOG_CAP lines as given;
    LogScreen cleans them for display. Change state only via finish(), so listeners hear about it."""

    def __init__(self, title: str, *, clock: Callable[[], float] = time.monotonic):
        self.title = title
        self.lines: deque[str] = deque(maxlen=LOG_CAP)
        self.state = "running"
        self.rc: int | None = None
        self._clock = clock
        self.started = clock()
        self.ended: float | None = None
        self._listeners: list[Listener] = []

    def add_listener(self, cb: Listener) -> None:
        self._listeners.append(cb)

    def remove_listener(self, cb: Listener) -> None:
        if cb in self._listeners:
            self._listeners.remove(cb)

    def _notify(self, line: str | None) -> None:
        for cb in list(self._listeners):
            try:
                cb(line)
            except Exception as e:  # a listener (e.g. a screen mid-teardown) must never break the action
                debuglog.log_exception(e)

    def append(self, line: str) -> None:
        self.lines.append(line)
        self._notify(line)

    def finish(self, state: str, rc: int | None = None) -> None:
        """Ends the action: state is "done", "failed" or "cancelled"."""
        self.state = state
        self.rc = rc
        self.ended = self._clock()
        self._notify(None)

    def elapsed(self) -> float:
        return (self.ended if self.ended is not None else self._clock()) - self.started


def _duration(seconds: float) -> str:
    total = max(0, int(seconds))
    hours, rest = divmod(total, 3600)
    minutes, secs = divmod(rest, 60)
    return f"{hours}:{minutes:02d}:{secs:02d}" if hours else f"{minutes}:{secs:02d}"


def status_text(log: ActionLog) -> str:
    if log.state == "running":
        return f"running {_duration(log.elapsed())}"
    if log.state == "failed":
        return f"failed (exit {log.rc})"
    return log.state


def display_line(line: str) -> str:
    """One output line for display: escape sequences and control characters removed, spacing kept (tabs become
    four spaces), and only the last frame of a carriage-return progress line."""
    line = _ANSI.sub("", line).rstrip("\r\n")
    line = line.rsplit("\r", 1)[-1]
    return _keep_spacing(line).replace("\t", "    ").replace("\n", " ")


class LogScreen(ModalScreen[None]):
    """The action log, live. Follows new lines unless scrolled up; esc hides; k cancels (y-only) while running."""

    CSS = """
    LogScreen { align: center middle; }
    LogScreen > Vertical { width: 95%; max-width: 160; height: 90%;
        border: round $accent; background: $surface; padding: 0 1; }
    LogScreen Log { height: 1fr; }
    LogScreen #log-head, LogScreen #log-keys { height: auto; }
    """
    BINDINGS = [
        Binding("escape", "dismiss(None)", "hide"),
        Binding("k", "cancel", "cancel"),
    ]

    def __init__(self, log: ActionLog, on_cancel: Callable[[], None]):
        super().__init__()
        self._log = log
        self._on_cancel = on_cancel
        self._timer: Timer | None = None

    def compose(self) -> ComposeResult:
        with Vertical():
            yield Static(id="log-head", markup=False)
            yield Log(max_lines=LOG_CAP, auto_scroll=False)
            yield Static(id="log-keys", markup=False)

    def on_mount(self) -> None:
        widget = self.query_one(Log)
        widget.write_lines([display_line(line) for line in self._log.lines], scroll_end=False)
        widget.scroll_end(animate=False, immediate=True, x_axis=False)
        widget.focus()
        self._refresh_head()
        self._log.add_listener(self._on_log)
        if self._log.state == "running":
            self._timer = self.set_interval(1, self._tick)

    def on_unmount(self) -> None:
        self._log.remove_listener(self._on_log)
        self._stop_timer()

    def _on_log(self, line: str | None) -> None:
        if not self.is_mounted:
            return
        if line is None:
            self._refresh_head()
            if self._log.state != "running":
                self._stop_timer()
            return
        try:
            widget = self.query_one(Log)
        except NoMatches:
            return
        following = widget.max_scroll_y - widget.scroll_y <= 1
        widget.write_line(display_line(line), scroll_end=False)
        if following:
            widget.scroll_end(animate=False, immediate=True, x_axis=False)

    def _tick(self) -> None:
        self._refresh_head()
        if self._log.state != "running":
            self._stop_timer()

    def _stop_timer(self) -> None:
        if self._timer is not None:
            self._timer.stop()
            self._timer = None

    def _refresh_head(self) -> None:
        running = self._log.state == "running"
        try:
            head = self.query_one("#log-head", Static)
            keys = self.query_one("#log-keys", Static)
        except NoMatches:
            return
        head.update(Text(f"{clean(self._log.title)}  ·  {status_text(self._log)}"))
        keys.update(Text("esc hide · k cancel" if running else "esc hide"))

    def action_cancel(self) -> None:
        if self._log.state != "running":
            return

        def answered(ok: bool | None) -> None:
            if ok and self._log.state == "running":
                self._on_cancel()

        self.app.push_screen(ConfirmScreen("cancel", f"cancel {self._log.title}?", enter_confirms=False), answered)


PICKER_CSS = MODAL_CSS + """
{name} OptionList {{ height: auto; max-height: 20; }}
"""


T = TypeVar("T")


class _Picker(ModalScreen[T | None], Generic[T]):
    """A titled list; enter picks the highlighted entry, escape gives None."""

    BINDINGS = [Binding("escape", "dismiss(None)", "cancel")]

    def __init__(self, title: str, labels: list[str], values: Sequence[T]):
        super().__init__()
        self._title = title
        self._labels = labels
        self._values = list(values)

    def compose(self) -> ComposeResult:
        with VerticalScroll():
            yield Static(Text(self._title), markup=False)
            yield OptionList(*(Option(Text(label)) for label in self._labels))

    def on_mount(self) -> None:
        options = self.query_one(OptionList)
        options.highlighted = 0 if self._values else None
        options.focus()

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        event.stop()
        if 0 <= event.option_index < len(self._values):
            self.dismiss(self._values[event.option_index])


class LevelPicker(_Picker[int]):
    """Prune level: 1, 2 or 3 (number keys or arrows and enter); None on escape."""

    CSS = PICKER_CSS.format(name="LevelPicker")
    BINDINGS = [Binding(str(n), f"dismiss({n})", show=False) for n in LEVEL_LINES]

    def __init__(self):
        super().__init__("prune level", list(LEVEL_LINES.values()), list(LEVEL_LINES))


class EnginePicker(_Picker[str]):
    """Which engine to act on; None on escape."""

    CSS = PICKER_CSS.format(name="EnginePicker")

    def __init__(self, engines: list[str]):
        super().__init__("engine", [clean(e) for e in engines], engines)


class NeedsPicker(_Picker[int]):
    """`!`: what needs the operator, one line each; enter acts on the highlighted one (its index), escape gives
    None."""

    CSS = PICKER_CSS.format(name="NeedsPicker")

    def __init__(self, labels: list[str]):
        super().__init__("needs you · enter goes there", [clean(label) for label in labels], range(len(labels)))


class Sized(Protocol):
    label: str
    size: int | None


class VolumeWarningScreen(ModalScreen[bool]):
    """Red warning before volumes are deleted. Only y gives True; enter, n and escape give False."""

    CSS = MODAL_CSS.format(name="VolumeWarningScreen") + """
    VolumeWarningScreen > VerticalScroll { border: round $error; }
    """
    BINDINGS = [
        Binding("y", "dismiss(True)", "yes"),
        Binding("n", "dismiss(False)", "no"),
        Binding("escape", "dismiss(False)", "cancel"),
        Binding("enter", "dismiss(False)", show=False),
    ]

    def __init__(self, volumes: Sequence[Sized], kept: Sequence[Sized] = ()):
        super().__init__()
        self._volumes = list(volumes)
        self._kept = list(kept)

    def compose(self) -> ComposeResult:
        text = Text("delete volumes\n\n", style="bold")
        text.append(VOLUME_WARNING + "\n\n", style="bold red")
        width = max((len(clean(v.label)) for v in self._volumes), default=0)
        for v in self._volumes:
            size = "?" if v.size is None else bytes_text(v.size)
            text.append(f"  {clean(v.label).ljust(width)}  {size}\n", style="red")
        if self._kept:
            text.append("\n")
            text.append(kept_text(self._kept))
        text.append("\ny yes · n/esc no")
        with VerticalScroll():
            yield Static(text, markup=False)


def kept_text(kept: Sequence[Sized]) -> Text:
    """The dim "kept" section: unused volumes of remembered down stacks, which a prune leaves alone."""
    if not kept:
        return Text()
    text = Text(KEPT_HEADING + "\n", style="dim")
    labels = [_keep_spacing(v.label) for v in kept]  # "<name>  (down stack <project>)": keep the gap
    width = max(len(label) for label in labels)
    for v, label in zip(kept, labels):
        size = "?" if v.size is None else bytes_text(v.size)
        text.append(f"  {label.ljust(width)}  {size}\n", style="dim")
    return text


class PruneConfirmScreen(ConfirmScreen):
    """The y-only prune confirm: what is removed, then the kept volumes in a separate dim section."""

    CSS = MODAL_CSS.format(name="PruneConfirmScreen")

    def __init__(self, body: str, kept: Sequence[Sized]):
        super().__init__("prune", body, enter_confirms=False)
        self._kept = list(kept)

    def compose(self) -> ComposeResult:
        text = Text(clean(self._title) + "\n\n")
        text.append("\n".join(clean(line) for line in self._body.split("\n")))
        if self._kept:
            text.append("\n\n")
            text.append(kept_text(self._kept))
            text.rstrip()
        text.append("\n\ny yes · n/esc no")
        with VerticalScroll():
            yield Static(text, markup=False)


class LogsScreen(PeekScreen):
    """`l` on a container: its recent logs, newest at the bottom. r fetches again; f follows (fetches every
    FOLLOW_EVERY seconds while open, pinned to the bottom); esc or l closes."""

    FOLLOW_EVERY = 2.0
    BINDINGS = [
        Binding("escape", "dismiss(None)", "close"),
        Binding("l", "dismiss(None)", "close"),
        Binding("i", "noop", show=False),  # PeekScreen's close key; logs close on l
        Binding("r", "refetch", "reload"),
        Binding("f", "follow", "follow"),
    ]
    HELP = "↑↓ / pgup pgdn scroll · r reload · f follow · esc or l close"

    def __init__(self, title: str, fetch):
        super().__init__(title, fetch)
        self.following = False
        self._timer: Timer | None = None
        self._base_title = title

    def action_noop(self) -> None:
        pass

    def action_refetch(self) -> None:
        """Fetch again, keeping the shown lines until the new ones arrive."""
        self.run_worker(self._load(), group="peek-load", exclusive=True, exit_on_error=False)

    def action_follow(self) -> None:
        self.following = not self.following
        if self.following:
            self._timer = self.set_interval(self.FOLLOW_EVERY, self.action_refetch)
            self.action_refetch()
        elif self._timer is not None:
            self._timer.stop()
            self._timer = None
        self._title = self._base_title + (" · following" if self.following else "")
        self.query_one("#peek-title", Static).update(self._title_text())

    def _redraw(self) -> None:
        super()._redraw()
        if self.state == "loaded":
            self.call_after_refresh(self.query_one(VerticalScroll).scroll_end, animate=False)
