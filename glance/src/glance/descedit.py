"""`e` in the description popup: edit a Jira issue's description as markdown in $EDITOR, confirm a diff, write it.

The flow:
1. Read the issue past the cache. That description is the base.
2. Refuse when the description holds anything markdown here cannot carry (adfmd.editable). The notice names what
   it found.
3. Open the markdown in $EDITOR. Start from a saved draft for the issue if there is one.
4. Unchanged text means "no change". Otherwise show a diff: y writes, e edits again, n or esc discards.
5. Read the issue again right before writing. If the description changed upstream since step 1, write nothing and
   keep the edited text as a draft. Jira has no conditional update for issues, so a change landing between this
   read and the write is not caught; that window is one request long.
6. Write only the description (JiraClient.update_description).

A draft (the state dir's description-KEY.md, mode 0600) is kept whenever edited text could otherwise be lost:
a refused or failed write, or an editor that failed. A write, "no change" or a discard clears it.
"""

import difflib
from collections.abc import Callable
from pathlib import Path

from rich.text import Text
from textual.app import App, ComposeResult, SuspendNotSupported
from textual.binding import Binding
from textual.containers import VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import Static

from fluffle.common import run_editor, write_atomic
from glance import adfmd, debuglog
from glance.adf import to_adf
from glance.gitmodals import MODAL_CSS
from glance.jira_api import JiraClient
from glance.render import ACCENT, clean
from glance.snapshot import SourceError
from glance.ticket import state_dir

CONFIRM_HELP = "y write to Jira · e edit again · n or esc discard"
SYNTAX_HELP = f"markdown: # heading, **bold**, *italic*, ~~strike~~, `code`, [text](url), - list, 1. list, > quote, " \
              f"``` code block, --- rule; mention: {adfmd.MENTION_SYNTAX}"
DRY_RUN_DONE = "dry run: nothing written"


def edit_markdown(body: str) -> str | None:
    """Edit `body` in $EDITOR on a temp .md file; None if the editor exited with an error."""
    return run_editor(body, suffix=".md", prefix="glance-description-")


def draft_path(key: str) -> Path:
    return state_dir() / f"description-{key}.md"


def load_draft(key: str) -> str | None:
    try:
        return draft_path(key).read_text(encoding="utf-8")
    except FileNotFoundError:
        return None


def save_draft(key: str, text: str) -> Path:
    """Write the draft atomically with mode 0600; returns its path."""
    path = draft_path(key)
    write_atomic(path, text)
    return path


def clear_draft(key: str) -> None:
    draft_path(key).unlink(missing_ok=True)


def diff_text(before: str, after: str) -> Text:
    """A unified diff of the markdown, removed lines red and added green; every line goes in as plain text."""
    out = Text()
    lines = difflib.unified_diff(before.splitlines(), after.splitlines(), "jira", "edited", n=2, lineterm="")
    for n, line in enumerate(lines):
        if n < 2:
            continue  # the ---/+++ file header
        style = "green" if line.startswith("+") else "red" if line.startswith("-") else \
            "dim" if line.startswith("@@") else ""
        out.append(clean(line) + "\n", style=style)
    return out


class ConfirmScreen(ModalScreen[str | None]):
    """The diff to write. Dismisses with "write", "edit" or None (discard)."""

    CSS = MODAL_CSS.format(name="ConfirmScreen")
    BINDINGS = [
        Binding("y", "dismiss('write')", "write"),
        Binding("e", "dismiss('edit')", "edit again"),
        Binding("n", "dismiss(None)", "discard"),
        Binding("escape", "dismiss(None)", "discard"),
    ]

    def __init__(self, key: str, before: str, after: str, *, dry_run: bool = False):
        super().__init__()
        self._key, self._before, self._after, self._dry_run = key, before, after, dry_run

    def compose(self) -> ComposeResult:
        title = f"{self._key}: write this description to Jira?" + (" (dry run)" if self._dry_run else "")
        with VerticalScroll():
            yield Static(Text(clean(title), style=f"bold {ACCENT}"), markup=False)
            yield Static(diff_text(self._before, self._after), id="confirm-diff", markup=False)
            yield Static(Text(CONFIRM_HELP, style="bold"), markup=False)
            yield Static(Text(SYNTAX_HELP, style="dim"), markup=False)

    def on_mount(self) -> None:
        self.query_one(VerticalScroll).focus()


class DescriptionEditor:
    """Edit one issue's description. Run run() in a worker; `busy` is True while it runs."""

    def __init__(self, app: App, client: JiraClient, key: str, *, dry_run: bool = False,
                 editor: Callable[[str], str | None] = edit_markdown,
                 on_written: Callable[[], object] | None = None):
        self._app, self._client, self._key = app, client, key
        self._dry_run = dry_run
        self._editor = editor
        self._on_written = on_written
        self.busy = True  # from the start, so a second `e` before the worker runs is refused; run() clears it

    def _notify(self, message: str, severity: str = "information") -> None:
        self._app.notify(message, severity=severity, markup=False)

    async def run(self) -> None:
        self.busy = True
        try:
            await self._run()
        except Exception as exc:  # noqa: BLE001 (a failed edit is reported, never crashes glance)
            debuglog.log_exception(exc)
            self._notify(f"{self._key}: edit failed: internal error: {type(exc).__name__}", "error")
        finally:
            self.busy = False

    def _keep(self, text: str, why: str) -> None:
        path = save_draft(self._key, text)
        self._notify(f"{self._key}: {why}; your text is kept in {path} and `e` opens it again", "error")

    def _edit(self, text: str, base_md: str) -> str | None:
        """Run the editor; None (after a notice, keeping any edited text as a draft) if it could not."""
        try:
            with self._app.suspend():
                edited = self._editor(text)
        except SuspendNotSupported:
            edited, why = None, "cannot open an editor in this terminal"
        except OSError:
            edited, why = None, "could not start the editor"
        else:
            why = "the editor exited with an error"
        if edited is None:
            if text != base_md:
                self._keep(text, why)
            else:
                self._notify(f"{self._key}: {why}", "warning")
        return edited

    async def _run(self) -> None:
        key = self._key
        try:
            issue = await self._client.issue(key, fresh=True)
        except SourceError as e:
            self._notify(f"{key}: {clean(str(e))}", "error")
            return
        base = issue.get("description")
        base_md, why = adfmd.editable(base)
        if base_md is None:
            self._notify(f"{key}: can't edit this description here ({why}); edit it in Jira (o opens it)",
                         "warning")
            return
        mentions = adfmd.mention_attrs(base)
        text = load_draft(key)
        if text is not None:
            self._notify(f"{key}: opening your saved draft; the diff will compare it with Jira's current text")
        else:
            text = base_md
        while True:
            edited = self._edit(text, base_md)
            if edited is None:
                return
            new = to_adf(edited, mentions=mentions)
            description = new if new["content"] else None
            if adfmd.normalize(description) == adfmd.normalize(base):
                clear_draft(key)
                self._notify(f"{key}: no change")
                return
            answer = await self._app.push_screen_wait(ConfirmScreen(key, base_md, edited, dry_run=self._dry_run))
            if answer == "edit":
                text = edited
                continue
            if answer != "write":
                clear_draft(key)
                self._notify(f"{key}: edit discarded")
                return
            break
        if self._dry_run:
            clear_draft(key)
            self._notify(f"{key}: {DRY_RUN_DONE}")
            return
        try:
            latest = await self._client.issue(key, fresh=True)
            if latest.get("description") != base:
                self._keep(edited, "the description changed in Jira since you started editing; nothing written")
                return
            await self._client.update_description(key, description)
        except SourceError as e:
            self._keep(edited, f"not written: {clean(str(e))}")
            return
        except Exception as e:  # noqa: BLE001 (keep the text whatever went wrong)
            debuglog.log_exception(e)
            self._keep(edited, f"not written: internal error: {type(e).__name__}")
            return
        clear_draft(key)
        self._notify(f"{key}: description updated")
        if self._on_written is not None:
            self._on_written()
