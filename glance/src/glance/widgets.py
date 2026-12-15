"""glance panel widgets: a bordered, scrollable box with a title and one Static body."""

from collections.abc import Callable

from rich.text import Text
from textual import events
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import VerticalScroll
from textual.widgets import Static

from glance import debuglog

FALLBACK_WIDTH = 60


def _internal(e: Exception) -> str:
    """'internal error: <Type>'; the traceback goes to the debug log only with GLANCE_DEBUG=1."""
    debuglog.log_exception(e)
    return f"internal error: {type(e).__name__}"


class Panel(VerticalScroll):
    """One dashboard panel. The app supplies the body and title renderers."""

    def __init__(self, panel_name: str, body: Callable[[int], Text],
                 titler: Callable[[float], tuple[Text, bool]], *, id: str):
        super().__init__(id=id)
        self.panel_name = panel_name
        self._body = body
        self._titler = titler
        self.body_text = Text()
        self.title_text = Text()

    def compose(self) -> ComposeResult:
        yield Static(markup=False)

    def _width(self) -> int:
        width = self.scrollable_content_region.width
        return width if width > 0 else FALLBACK_WIDTH

    def redraw(self) -> None:
        """Re-render the body at the current width (only called when its data or size changes)."""
        if not self.is_mounted:
            return
        try:
            text = self._body(self._width())
        except Exception as e:
            text = Text(_internal(e), style="yellow")
        if text != self.body_text:
            self.body_text = text
            self.query_one(Static).update(text)

    def retitle(self, now: float) -> None:
        try:
            text, error = self._titler(now)
        except Exception as e:
            text = Text(" ")
            text.append(f"{self.panel_name} · {_internal(e)}", style="bold yellow")
            text.append(" ")
            error = True
        self.set_class(error, "error")
        if text != self.title_text:
            self.title_text = text
            self.border_title = text

    def on_resize(self) -> None:
        self.redraw()

    def on_focus(self) -> None:
        self.redraw()

    def on_blur(self) -> None:
        self.redraw()


class SelectPanel(Panel):
    """A panel with a selected row: ↑↓ move the selection instead of scrolling."""

    BINDINGS = [
        Binding("up", "select(-1)", "select", show=False),
        Binding("down", "select(1)", "select", show=False),
    ]

    def action_select(self, step: int) -> None:
        self.app.move_selection(step, self.panel_name)


class LaunchMixin:
    """Keys that start a Claude session on the selected row (the app confirms first)."""

    def action_launch(self, kind: str) -> None:
        self.app.action_launch(kind, self.panel_name)


class SortMixin:
    """←/→ sort by the column to the left or right (replacing the scroll container's sideways scroll: rows are fitted
    to the width, so there is never anything to scroll to); s flips the sort direction."""

    SORT_BINDINGS = [
        Binding("left", "sort_column(-1)", "sort", show=False),
        Binding("right", "sort_column(1)", "sort", show=False),
        Binding("s", "flip_sort", "flip", show=False),
    ]

    def action_sort_column(self, step: int) -> None:
        self.app.move_sort(self.panel_name, step)

    def action_flip_sort(self) -> None:
        self.app.flip_sort(self.panel_name)


class PeekMixin:
    """`i` opens a read-only popup on the selected row: the ticket's description, or a PR's comment thread."""

    def action_peek(self) -> None:
        self.app.action_peek(self.panel_name)


class SprintPanel(PeekMixin, SortMixin, LaunchMixin, SelectPanel):
    """The sprint panel: ↑↓ move the selected issue, ←/→ pick the sort column and s flips it, g toggles grouping by
    repo; t, c and a start a Claude session with /start-ticket, /resume-ticket or /pr-assist on the selected issue."""

    BINDINGS = [
        *SortMixin.SORT_BINDINGS,
        Binding("g", "sprint_group", "group by repo", show=False),
        Binding("t", "launch('start')", "start", show=False),
        Binding("c", "launch('resume')", "resume", show=False),
        Binding("a", "launch('assist')", "pr-assist", show=False),
        Binding("m", "transition", "move", show=False),
        Binding("i", "peek", "details", show=False),
    ]

    def action_transition(self) -> None:
        self.app.action_transition()

    def action_sprint_group(self) -> None:
        self.app.toggle_sprint_group()


class ReviewsPanel(PeekMixin, SortMixin, LaunchMixin, SelectPanel):
    """The reviews panel. A click selects a row; shift+click or a double-click also opens it. ←/→ pick the sort
    column and s flips it, g groups into mine / assigned to me. a starts /pr-assist on one of the operator's own PRs, v starts /review-pr on any.

    Terminals (kitty, tmux) often keep shift+click for text selection, so double-click and `o` are the
    paths that always work.
    """

    BINDINGS = [
        *SortMixin.SORT_BINDINGS,
        Binding("g", "reviews_group", "group mine / assigned", show=False),
        Binding("a", "launch('assist')", "pr-assist", show=False),
        Binding("v", "launch('review')", "review", show=False),
        Binding("e", "review_write('reviewers')", "reviewers", show=False),
        Binding("A", "review_write('approve')", "approve", show=False),
        Binding("C", "review_write('request_changes')", "request changes", show=False),
        Binding("i", "peek", "comments", show=False),
    ]

    def action_review_write(self, kind: str) -> None:
        self.app.action_review_write(kind)

    def action_reviews_group(self) -> None:
        self.app.toggle_reviews_group()

    def line_at(self, screen_y: int) -> int | None:
        """The body line under a screen row, counting the lines scrolled out of view; None outside the body."""
        region = self.scrollable_content_region
        if not region.y <= screen_y < region.y + region.height:
            return None
        return screen_y - region.y + int(self.scroll_offset.y)

    def on_click(self, event: events.Click) -> None:
        line = self.line_at(event.screen_y)
        if line is None:
            return
        self.app.click_review(line, shift=bool(event.shift), chain=event.chain)


class AvailablePanel(PeekMixin, SortMixin, LaunchMixin, SelectPanel):
    """The available panel: ↑↓ move the selected issue, ←/→ pick the sort column and s flips it; t starts
    /start-ticket on it."""

    BINDINGS = [
        *SortMixin.SORT_BINDINGS,
        Binding("t", "launch('start')", "start", show=False),
        Binding("i", "peek", "details", show=False),
    ]


class WorktreesPanel(SelectPanel):
    """The worktrees panel: ↑↓ move the selected repo; c, p, P and g run git actions on it."""

    BINDINGS = [
        Binding("up", "select(-1)", "select repo", show=False),
        Binding("down", "select(1)", "select repo", show=False),
        Binding("c", "git('checkout')", "checkout", show=False),
        Binding("p", "git('pull')", "pull", show=False),
        Binding("P", "git('push')", "push", show=False),
        Binding("g", "git('clean')", "gitclean", show=False),
        Binding("G", "app.cleanup", "cleanup merged", show=False),
    ]

    def action_git(self, kind: str) -> None:
        self.app.action_git(kind)


class SessionsPanel(SelectPanel):
    """The sessions panel: ↑↓ move the selected session; enter goes to it, x kills it (after a confirm)."""

    BINDINGS = [
        Binding("enter", "session('go')", "go to", show=False),
        Binding("x", "session('kill')", "kill", show=False),
    ]

    def action_session(self, kind: str) -> None:
        self.app.action_session(kind)


class ContainersPanel(SelectPanel):
    """The containers panel: ↑↓ move the selected stack or container; D, U, b and B run compose on it (on a container
    outside any stack D stops it, U starts it, S restarts it and X removes it); x prunes. On a container, l shows its
    logs, e opens a shell in it and o opens the URL it serves."""

    BINDINGS = [
        Binding("D", "container('down')", "down", show=False),
        Binding("U", "container('up')", "up", show=False),
        Binding("S", "container('restart')", "restart", show=False),
        Binding("b", "container('build')", "build", show=False),
        Binding("B", "container('build_nc')", "build no-cache", show=False),
        Binding("X", "container('rm')", "remove", show=False),
        Binding("x", "container('prune')", "prune", show=False),
        Binding("l", "container_look('logs')", "logs", show=False),
        Binding("e", "container_look('shell')", "shell", show=False),
        Binding("o", "container_look('open')", "open", show=False),
    ]

    def action_container(self, kind: str) -> None:
        self.app.action_container(kind)

    def action_container_look(self, kind: str) -> None:
        self.app.action_container_look(kind)
