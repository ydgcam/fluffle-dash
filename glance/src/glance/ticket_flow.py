"""The `n` ticket flow: edit in $EDITOR, validate, preview, then create the issue (or show it, in dry run)."""

import asyncio
import json
from collections.abc import Awaitable, Callable

from rich.text import Text
from textual.app import App, ComposeResult, SuspendNotSupported
from textual.binding import Binding
from textual.containers import VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import Static

from fluffle.common import strip_hidden
from fluffle.common import run_editor
from glance import debuglog
from glance.config import JiraConfig
from glance.jira_api import JiraClient, JiraError
from glance.render import clean
from glance.sources.jira_sprint import Sprint, find_sprint_field
from glance.ticket import (Draft, Resolved, TemplateError, build_payload, clear_draft, load_draft, parse,
                           SUBMITTED_MARK, mark_submitting, render_template, resolve, save_draft, unmark, with_errors)

EDITOR_FAILED = "editor exited with an error; draft kept"
CANCELLED = "cancelled"
CANCELLED_KEPT = "cancelled; draft kept"
DRY_RUN_DONE = "dry run: nothing sent"
NO_SUSPEND = "cannot open an editor in this terminal; draft kept"
NO_EDITOR = "could not start the editor; draft kept"
NOT_CLEARED = "draft not cleared (delete it before resuming)"
SUBMITTED_WARNING = "this draft may already have been created; check Jira for its summary first"
MAYBE_CREATED = "create may have succeeded — check Jira before resubmitting"
DRAIN_TIMEOUT = 20.0
BUSY = "a ticket is already being written"
MODAL_CSS = """
{name} {{ align: center middle; }}
{name} > VerticalScroll {{ width: 90%; max-width: 110; height: auto; max-height: 90%;
    border: round $accent; background: $surface; padding: 0 1; }}
"""


def _block(text: str) -> list[str]:
    """Multi-line untrusted text as display lines, hidden and control characters removed."""
    return [strip_hidden(line)[0].replace("\t", "    ") for line in text.split("\n")]


class ResumeScreen(ModalScreen[bool | None]):
    """'resume draft? (y/n)': True resume, False start fresh, None (escape) do nothing."""

    CSS = MODAL_CSS.format(name="ResumeScreen")
    BINDINGS = [
        Binding("y", "dismiss(True)", "resume"),
        Binding("n", "dismiss(False)", "fresh"),
        Binding("escape", "dismiss(None)", "cancel"),
    ]

    def __init__(self, submitted: bool = False):
        super().__init__()
        self.prompt_text = "resume draft? (y/n)"
        if submitted:
            self.prompt_text = f"{SUBMITTED_WARNING}\n{self.prompt_text}"

    def compose(self) -> ComposeResult:
        with VerticalScroll():
            yield Static(Text(self.prompt_text), markup=False)


class PreviewScreen(ModalScreen[tuple[str, Sprint | None] | None]):
    """The issue as it will be sent. Dismisses with ('submit', sprint), ('edit', None) or None (cancel).

    With two or more sprint choices a picker comes first; y/enter does nothing until one is picked.
    """

    CSS = MODAL_CSS.format(name="PreviewScreen")
    BINDINGS = [
        Binding("y", "submit", "submit"),
        Binding("enter", "submit", "submit"),
        Binding("e", "dismiss(('edit', None))", "edit"),
        Binding("escape", "dismiss(None)", "cancel"),
        *(Binding(str(n), f"pick({n})", show=False) for n in range(1, 10)),
    ]

    def __init__(self, draft: Draft, resolved: Resolved, *, dry_run: bool):
        super().__init__()
        self._draft = draft
        self._resolved = resolved
        self._dry_run = dry_run
        choices = resolved.sprint_choices
        self._picked = len(choices) < 2
        self._sprint: Sprint | None = choices[0] if len(choices) == 1 else None
        self.body_text = Text()

    def compose(self) -> ComposeResult:
        with VerticalScroll():
            yield Static(markup=False)

    def on_mount(self) -> None:
        self._redraw()

    def _redraw(self) -> None:
        self.body_text = self._picker() if not self._picked else self._preview()
        self.query_one(Static).update(self.body_text)

    def _picker(self) -> Text:
        out = Text()
        out.append("You are in more than one open sprint. Which one?\n\n", style="bold")
        for n, s in enumerate(self._resolved.sprint_choices[:9], 1):
            out.append(f"  {n}  ")
            out.append(clean(s.name))
            out.append("\n")
        out.append("\n1-9 pick · e edit · esc cancel", style="dim")
        return out

    def _where(self) -> str:
        if self._sprint is None:
            return ""
        if self._resolved.sprint_field_on_create:
            return " (set on create via the Sprint field)"
        return " (added after create via the agile API)"

    def _preview(self) -> Text:
        d = self._draft
        out = Text()
        if self._dry_run:
            out.append("DRY RUN: nothing will be sent\n\n", style="bold yellow")
        rows = [
            ("Project", d.project),
            ("Type", d.type),
            ("Summary", d.summary),
            ("Priority", d.priority or "default"),
            ("Labels", ", ".join(d.labels) or "none"),
            ("Assignee", "me" if d.assign == "me" else "none"),
        ]
        for label, value in rows:
            out.append(f"{label:<9}", style="bold")
            out.append(clean(value))
            out.append("\n")
        out.append(f"{'Sprint':<9}", style="bold")
        out.append(clean(self._sprint.name) if self._sprint else "none")
        out.append(self._where(), style="dim")
        out.append("\n\nDescription\n", style="bold")
        out.append("\n".join(_block(d.description)) if d.description else "(empty)")
        out.append("\n")
        if self._dry_run:
            payload = build_payload(d, self._resolved, self._sprint)
            out.append("\nPayload (POST /rest/api/3/issue)\n", style="bold")
            out.append("\n".join(_block(json.dumps(payload, indent=2, ensure_ascii=False))))
            out.append("\n")
            out.append("\ny/enter close (dry run) · e edit · esc cancel", style="dim")
        else:
            out.append("\ny/enter submit · e edit · esc cancel", style="dim")
        return out

    def action_pick(self, n: int) -> None:
        choices = self._resolved.sprint_choices
        if self._picked or not 1 <= n <= min(len(choices), 9):
            return
        self._sprint = choices[n - 1]
        self._picked = True
        self._redraw()

    def action_submit(self) -> None:
        if self._picked:
            self.dismiss(("submit", self._sprint))


class TicketFlow:
    """Draft, validate, preview and submit one Jira issue. Run start() in a worker."""

    def __init__(self, app: App, client: JiraClient, cfg: JiraConfig, sprints: Callable[[], list[Sprint]], *,
                 dry_run: bool, editor: Callable[[str], str | None] = run_editor,
                 sprint_field: Callable[[], Awaitable[str]] | None = None,
                 on_created: Callable[[], object] | None = None):
        self._app = app
        self._client = client
        self._cfg = cfg
        self._sprints = sprints
        self._dry_run = dry_run
        self._editor = editor
        self._sprint_field_fn = sprint_field
        self._sprint_field = cfg.sprint_field or None
        self._on_created = on_created
        self._meta_cache: dict = {}  # createmeta per project, kept for the session
        self.busy = False
        self._inflight: asyncio.Future | None = None

    async def drain(self, timeout: float = DRAIN_TIMEOUT) -> None:
        """Wait (bounded) for a create already in flight, so quitting cannot orphan or repeat it."""
        task = self._inflight
        if task is None or task.done():
            return
        try:
            await asyncio.wait_for(asyncio.shield(task), timeout)
        except (TimeoutError, asyncio.CancelledError, Exception):
            pass

    def _notify(self, message: str, severity: str = "information") -> None:
        self._app.notify(message, severity=severity, markup=False)

    async def _field(self) -> str:
        """The Sprint field id: the sprint source's cached one when given, else config or discovery."""
        if self._sprint_field_fn is not None:
            return await self._sprint_field_fn()
        if not self._sprint_field:
            found = find_sprint_field(await self._client.fields())
            if not found:
                raise JiraError("no sprint field found; set jira.sprint_field")
            self._sprint_field = found
        return self._sprint_field

    async def start(self) -> None:
        if self.busy:
            self._notify(BUSY)
            return
        self.busy = True
        try:
            await self._run()
        except Exception as exc:
            # The worker runs with exit_on_error=False: without this, the failure would vanish.
            debuglog.log_exception(exc)
            self._notify(f"ticket: internal error: {type(exc).__name__}", "error")
        finally:
            self.busy = False

    async def _run(self) -> None:
        template = render_template(self._cfg.default_project, self._cfg.default_type)
        text = template
        saved = load_draft()
        if saved is not None:
            answer = await self._app.push_screen_wait(ResumeScreen(saved.startswith(SUBMITTED_MARK + "\n")))
            if answer is None:
                return
            if answer:
                text = saved
        annotated = False  # this round's text carries with_errors annotations
        while True:
            try:
                with self._app.suspend():
                    edited = self._editor(text)
            except SuspendNotSupported:
                self._keep(text, template)
                self._notify(NO_SUSPEND, "warning")
                return
            except OSError:
                self._keep(text, template)
                self._notify(NO_EDITOR, "warning")
                return
            if edited is None:
                self._keep(text, template)
                self._notify(EDITOR_FAILED, "warning")
                return
            if not edited.strip() or edited == template:
                clear_draft()
                self._notify(CANCELLED)
                return
            if annotated and edited == text:
                # Saved an error-annotated text without changes: keep the work and stop looping.
                save_draft(text)
                self._notify(CANCELLED_KEPT)
                return
            text = edited
            annotated = False
            save_draft(text)
            try:
                draft = parse(text)
                if draft is None:
                    clear_draft()
                    self._notify(CANCELLED)
                    return
                resolved = await resolve(draft, self._client, known_sprints=list(self._sprints()),
                                         sprint_field=await self._field(), meta_cache=self._meta_cache)
            except TemplateError as exc:
                text = with_errors(text, [clean(e) for e in exc.errors])
                annotated = True
                continue
            except JiraError as exc:
                text = with_errors(text, [f"jira: {clean(exc)}"])
                annotated = True
                continue
            choice = await self._app.push_screen_wait(PreviewScreen(draft, resolved, dry_run=self._dry_run))
            if choice is None:
                self._notify(CANCELLED_KEPT)
                return
            action, sprint = choice
            if action == "edit":
                continue
            if self._dry_run:
                self._notify(DRY_RUN_DONE)
                return
            await self._submit(draft, resolved, sprint, text)
            return

    @staticmethod
    def _keep(text: str, template: str) -> None:
        """Save the text last given to the editor, unless it is the untouched template."""
        if text != template:
            save_draft(text)

    async def _submit(self, draft: Draft, resolved: Resolved, sprint: Sprint | None,
                      text: str | None = None) -> None:
        """Send the create. It runs as its own task behind a shield: cancelling this coroutine (quit) leaves the
        create to finish and clear the draft; a create killed mid-flight leaves the SUBMITTED marker behind."""
        if text is None:
            text = load_draft() or ""
        mark_submitting(text)
        task = asyncio.ensure_future(self._create(draft, resolved, sprint, text))
        self._inflight = task
        await asyncio.shield(task)

    async def _create(self, draft: Draft, resolved: Resolved, sprint: Sprint | None, text: str) -> None:
        try:
            key = await self._client.create_issue(build_payload(draft, resolved, sprint))
        except JiraError as exc:
            if exc.status is not None and 400 <= exc.status < 500:
                # Definite rejection: nothing was created, so the draft goes back without the marker.
                try:
                    save_draft(unmark(text))
                except OSError:
                    pass
                self._notify(f"create failed: {clean(exc)}; draft kept", "error")
            else:
                # Network error, 5xx or a bad 2xx body: the issue may exist, so the marker stays.
                self._notify(MAYBE_CREATED, "warning")
            return
        # The issue exists now: whatever fails below, the operator must hear "created KEY".
        key = clean(key)
        message, severity = f"created {key}", "information"
        try:
            clear_draft()
        except OSError:
            # A kept draft would be offered on the next n and could create a duplicate.
            message, severity = f"created {key}; {NOT_CLEARED}", "warning"
        if resolved.sprint_field_on_create is None and sprint is not None:
            detail = None
            try:
                await self._client.add_to_sprint(sprint.id, key)
            except JiraError as exc:
                detail = clean(exc)
            except Exception as exc:
                debuglog.log_exception(exc)
                detail = f"internal error: {type(exc).__name__}"
            if detail is not None and severity == "warning":
                message += f"; not added to sprint: {detail}"
            elif detail is not None:
                message, severity = f"created {key} but not added to sprint: {detail}", "warning"
        self._notify(message, severity)
        if self._on_created is not None:
            try:
                self._on_created()
            except Exception as exc:
                debuglog.log_exception(exc)
