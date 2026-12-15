"""The peek popup behind `i`: a ticket's description (sprint, available) or a PR's comment thread (reviews),
fetched when it opens. It only reads; in a description popup `e` hands off to the editor (descedit)."""

from collections.abc import Awaitable, Callable

from rich.text import Text
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import Static

from glance.gitmodals import MODAL_CSS
from glance.render import ACCENT, clean
from glance.snapshot import SourceError

PEEK_HELP = "↑↓ / pgup pgdn scroll · esc or i close"
EDIT_HELP = " · e edit as markdown"
FALLBACK_WIDTH = 80
# What the fetch hands back: the popup's title (None keeps the one it opened with) and a renderer for the body at
# a given width, called again when the popup is resized.
Loaded = tuple[str | None, Callable[[int], Text]]


class PeekScreen(ModalScreen[None]):
    """Title, then "loading…" until `fetch` returns, then the body; a failed fetch shows its error in the popup.

    A SourceError's message is shown as is (the API clients build it from status codes and the service's own error
    text); any other exception shows its type only.
    """

    CSS = MODAL_CSS.format(name="PeekScreen") + """
    PeekScreen > VerticalScroll { height: 90%; }
    """
    BINDINGS = [
        Binding("escape", "dismiss(None)", "close"),
        Binding("i", "dismiss(None)", "close"),
        Binding("e", "edit", "edit"),
    ]
    HELP = PEEK_HELP  # the hint line under the body; a subclass with other keys says so here

    def __init__(self, title: str, fetch: Callable[[], Awaitable[Loaded]], *,
                 edit: Callable[[], object] | None = None):
        super().__init__()
        self._title = title
        self._fetch = fetch
        self._edit = edit  # `e`: the description popup's editor; None elsewhere, and `e` does nothing
        self._renderer: Callable[[int], Text] | None = None
        self.state = "loading"  # loading, loaded or error
        self.error: str | None = None

    def compose(self) -> ComposeResult:
        with VerticalScroll():
            yield Static(self._title_text(), id="peek-title", markup=False)
            yield Static(Text("loading…", style="dim"), id="peek-body", markup=False)
            yield Static(Text(self.HELP + (EDIT_HELP if self._edit else ""), style="dim"), markup=False)

    def _title_text(self) -> Text:
        return Text(clean(self._title), style=f"bold {ACCENT}")

    def on_mount(self) -> None:
        self.query_one(VerticalScroll).focus()
        self.reload()

    def reload(self) -> None:
        """Fetch and draw the body again (after the description was written)."""
        self.state, self.error, self._renderer = "loading", None, None
        self.query_one("#peek-body", Static).update(Text("loading…", style="dim"))
        self.run_worker(self._load(), group="peek-load", exclusive=True, exit_on_error=False)

    def check_action(self, action: str, parameters: tuple[object, ...]) -> bool | None:
        if action == "edit":
            return self._edit is not None
        return True

    def action_edit(self) -> None:
        if self._edit is not None:
            self._edit()

    async def _load(self) -> None:
        try:
            title, renderer = await self._fetch()
        except SourceError as e:
            self._fail(str(e))
            return
        except Exception as e:  # noqa: BLE001 (the popup shows a failure, never crashes glance)
            self._fail(f"internal error: {type(e).__name__}")
            return
        if title is not None:
            self._title = title
            self.query_one("#peek-title", Static).update(self._title_text())
        self._renderer = renderer
        self.state = "loaded"
        self._redraw()

    def _fail(self, message: str) -> None:
        self.state, self.error = "error", clean(message) or "failed"
        self.query_one("#peek-body", Static).update(Text(self.error, style="yellow"))

    def _width(self) -> int:
        width = self.query_one(VerticalScroll).scrollable_content_region.width
        return width if width > 0 else FALLBACK_WIDTH

    def _redraw(self) -> None:
        if self._renderer is None:
            return
        try:
            body = self._renderer(self._width())
        except Exception as e:  # noqa: BLE001
            self._fail(f"internal error: {type(e).__name__}")
            return
        self.query_one("#peek-body", Static).update(body)

    def on_resize(self) -> None:
        self.call_after_refresh(self._redraw)
