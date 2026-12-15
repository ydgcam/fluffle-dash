"""The picker for the worktrees pane's `G`: which merged tickets' containers, sessions and worktrees to clean up."""

import os

from rich.text import Text
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import OptionList, Static
from textual.widgets.option_list import Option

from glance.gitmodals import MODAL_CSS
from glance.render import clean
from glance.sources.worktrees import worktree_for
from glance.ticketclean import Step, TicketPlan

PICKER_HELP = "↑↓ move · space tick/untick · enter confirm the ticked · esc cancel"
STEP_WORDS = {"container": "remove container", "session": "kill session", "worktree": "remove worktree"}

Ref = tuple[int, int]  # (plan index, step index)


def _step_path(step: Step) -> str | None:
    """The path that ties a container or session step to one of its ticket's worktrees."""
    if step.kind == "container":
        return getattr(step.ref, "wt_worktree", None)
    if step.kind == "session":
        return getattr(step.ref, "cwd", None)
    return None


class CleanupPicker(ModalScreen[list[TicketPlan] | None]):
    """Merged tickets and their steps, every runnable step ticked. Blocked steps and skipped tickets show with a ⚠
    and their reason and can't be ticked. Space toggles the highlighted step (on a ticket line: all its steps),
    enter dismisses with the tickets cut down to their ticked steps, escape with None.

    A worktree is only ticked together with the containers and sessions in it: unticking one of those unticks the
    worktree, and ticking the worktree ticks them, so a worktree is never removed under a container or session the
    operator chose to keep.
    """

    CSS = MODAL_CSS.format(name="CleanupPicker") + """
    CleanupPicker OptionList { height: auto; max-height: 24; }
    """
    BINDINGS = [
        Binding("escape", "dismiss(None)", "cancel"),
        Binding("enter", "done", "done", priority=True),
        Binding("space", "toggle", "tick", priority=True),
        Binding("up", "move(-1)", show=False, priority=True),
        Binding("down", "move(1)", show=False, priority=True),
    ]

    def __init__(self, plans: list[TicketPlan]):
        super().__init__()
        self._plans = list(plans)
        self._rows: list[tuple[int, int | None]] = []  # per line: (plan index, step index; None for the ticket)
        self._deps: dict[Ref, Ref] = {}  # container/session step -> the worktree step it sits in
        self.ticked: set[Ref] = set()
        for p, plan in enumerate(self._plans):
            self._rows.append((p, None))
            if plan.skipped:
                continue
            trees = {os.path.normpath(step.ref[1]): s for s, step in enumerate(plan.steps) if step.kind == "worktree"}
            for s, step in enumerate(plan.steps):
                self._rows.append((p, s))
                if step.blocked is None:
                    self.ticked.add((p, s))
                path = _step_path(step)
                owner = worktree_for(path, trees) if path else None
                if owner is not None:
                    self._deps[(p, s)] = (p, trees[owner])

    def compose(self) -> ComposeResult:
        with VerticalScroll():
            yield Static(Text("clean up merged tickets"), markup=False)
            yield OptionList()
            yield Static(Text(PICKER_HELP, style="dim"), markup=False)

    def on_mount(self) -> None:
        self._rebuild(0)
        self.query_one(OptionList).focus()

    def _label(self, p: int, s: int | None) -> Text:
        plan = self._plans[p]
        if s is None:
            if plan.skipped:
                text = Text("⚠ ", style="yellow")
                text.append(f"{clean(plan.key)}  {clean(plan.pr)}  skipped: {clean(plan.skipped)}")
                return text
            return Text(f"{clean(plan.key)}  {clean(plan.pr)}", style="bold")
        step = plan.steps[s]
        what = f"{STEP_WORDS.get(step.kind, step.kind)} {clean(step.label)}"
        if step.blocked:
            text = Text("    ⚠ ", style="yellow")
            text.append(f"{what}: {clean(step.blocked)}", style="dim")
            return text
        return Text(f"    {'[x]' if (p, s) in self.ticked else '[ ]'} {what}")

    def lines(self) -> list[str]:
        return [self._label(p, s).plain for p, s in self._rows]

    def _rebuild(self, at: int) -> None:
        options = self.query_one(OptionList)
        options.clear_options()
        options.add_options([Option(self._label(p, s)) for p, s in self._rows])
        options.highlighted = at if self._rows else None

    def action_move(self, step: int) -> None:
        options = self.query_one(OptionList)
        if not self._rows:
            return
        at = options.highlighted if options.highlighted is not None else 0
        options.highlighted = max(0, min(len(self._rows) - 1, at + step))

    def _runnable(self, p: int) -> list[Ref]:
        return [(p, s) for s, step in enumerate(self._plans[p].steps) if step.blocked is None]

    def _set(self, ref: Ref, on: bool) -> None:
        if on:
            self.ticked.add(ref)
            for dep, tree in self._deps.items():
                if tree == ref and dep in self._runnable(ref[0]):
                    self.ticked.add(dep)
        else:
            self.ticked.discard(ref)
            tree = self._deps.get(ref)
            if tree is not None:
                self.ticked.discard(tree)

    def action_toggle(self) -> None:
        at = self.query_one(OptionList).highlighted
        if at is None or not 0 <= at < len(self._rows):
            return
        p, s = self._rows[at]
        if s is None:
            runnable = self._runnable(p)
            on = not all(ref in self.ticked for ref in runnable)
            for ref in runnable:
                self._set(ref, on)
        elif self._plans[p].steps[s].blocked is None:
            self._set((p, s), (p, s) not in self.ticked)
        else:
            return
        self._rebuild(at)

    def chosen(self) -> list[TicketPlan]:
        """The tickets with at least one ticked step, each cut down to its ticked steps (in run order) and the
        ignored files of its ticked worktrees."""
        out = []
        for p, plan in enumerate(self._plans):
            if plan.skipped:
                continue
            steps = tuple(step for s, step in enumerate(plan.steps) if (p, s) in self.ticked and step.blocked is None)
            if not steps:
                continue
            trees = {step.ref[1] for step in steps if step.kind == "worktree"}
            ignored = {path: paths for path, paths in plan.ignored.items() if path in trees}
            out.append(TicketPlan(plan.key, plan.pr, steps, None, ignored))
        return out

    def action_done(self) -> None:
        self.dismiss(self.chosen())
