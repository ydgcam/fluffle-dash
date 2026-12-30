"""The `U` review in the switchboard: one proposed fluffle per unassigned session, from the weighted session-tag graph
(fluffle.orphans). Structural proposals show at once; open rows take the topical ones when the tagging call returns.
Nothing is changed until the operator accepts a row."""
import asyncio
from collections import deque
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field, replace

from rich.text import Text
from textual import events
from textual._time import get_time  # the clock Textual stamps events with: shown_at is compared with a key's time
from textual.app import ComposeResult
from textual.css.query import NoMatches
from textual.screen import ModalScreen
from textual.widgets import Label, OptionList, Static
from textual.widgets.option_list import Option

from . import naming
from .orphans import Digest, Proposal, View
from .text import plain

OPEN, ACCEPTED, SKIPPED = "open", "accepted", "skipped"
MARKS = {OPEN: " ", ACCEPTED: "✓", SKIPPED: "–"}
NAME_WIDTH = 24
FLUFFLE_WIDTH = 30
TAGS_WIDTH = 60
HELP = "auto-assign   enter accept   c change   x skip   Y accept all   esc close"


CLICKS_KEPT = 32
NAV_KEYS = {"up": "cursor_up", "down": "cursor_down", "home": "first", "end": "last", "pageup": "page_up",
            "pagedown": "page_down"}


class RowList(OptionList):
    """The review's rows. Keys and clicks reach this list in the order they were made, but the screen handles enter
    and selections only once any accept in flight is done. So moves are made here, in order, and stamped: an enter
    pressed before the highlight last moved is refused. Each click is remembered with the time it was made."""

    def __init__(self, *args, **kwargs):
        self.pending: deque[tuple[int, float]] = deque(maxlen=CLICKS_KEPT)  # (option, click time), one per selection
        self.moved_at = 0.0  # when the highlight last moved to another row
        self._at: int | None = None  # the row highlighted after that move
        self._key_time: float | None = None  # the time of the key making the current move
        super().__init__(*args, **kwargs)  # sets the first highlight, which is not a move

    def _on_key(self, event: events.Key) -> None:
        # Navigation is done here, in key order. As a binding it would run in the app, after the screen has already
        # handled an enter pressed later.
        action = NAV_KEYS.get(event.key)
        if action is None:
            return  # enter and the review's keys go on to the screen
        event.stop()
        event.prevent_default()
        self._key_time = event.time
        try:
            getattr(self, f"action_{action}")()
        finally:
            self._key_time = None

    def _on_click(self, event: events.Click) -> None:
        # Runs before OptionList's own click handler (Textual dispatches each class's), which highlights and selects.
        option = event.style.meta.get("option")
        if option is None or self._options[option].disabled:
            return  # OptionList does nothing with it
        self.pending.append((option, event.time))

    def watch_highlighted(self, highlighted: int | None) -> None:
        super().watch_highlighted(highlighted)
        if highlighted is None or highlighted == self._at:
            return  # cleared for a redraw, or put back where it was
        first, self._at = self._at is None, highlighted
        if not first:
            # A key's move dates from the key: it is made in order, before any later enter is handled. Any other move
            # (a click, or the review advancing) dates from now.
            self.moved_at = max(self.moved_at, self._key_time if self._key_time is not None else get_time())


@dataclass
class Row:
    proposal: Proposal
    state: str = OPEN
    changed: bool = False  # the operator picked this row's target: the tagging call leaves it alone
    shown_at: float = field(default_factory=get_time)  # when the current proposal went on screen

    def show(self, proposal: Proposal) -> None:
        self.proposal, self.shown_at = proposal, get_time()


class AutoAssign(ModalScreen):
    """Review proposed fluffles for unassigned sessions. `mutate` sends a daemon op and returns its reply, or None
    once it has posted the error; `refine` returns topical proposals, or None when tagging failed; no `refine` means
    the model is off. `branch_of` gives a session's cached branch (of where it works now, by session id), if any,
    without blocking. `down` says whether fluffled has been found not running, which ends a `Y` pass at its first
    failure."""
    DEFAULT_CSS = """
    AutoAssign { align: center middle; }
    AutoAssign > Label, AutoAssign > Static, AutoAssign > OptionList { width: 90%; }
    AutoAssign > OptionList { height: auto; max-height: 70%; }
    """
    BINDINGS = [("escape", "dismiss(None)", "close")]
    # enter, Y, c and x are handled in on_key: in the order they were pressed, and with each key's press time.

    def __init__(self, proposals: list[Proposal], view: View, digests: dict[str, Digest],
                 mutate: Callable[[dict], Awaitable[dict | None]],
                 refine: Callable[[], Awaitable[list[Proposal] | None]] | None,
                 branch_of: Callable[[str], str | None] = lambda sid: None,
                 down: Callable[[], bool] = lambda: False):
        super().__init__()
        self._rows = [Row(p) for p in proposals]
        self._view, self._digests = view, digests
        self._mutate, self._refine, self._branch_of, self._down = mutate, refine, branch_of, down
        self._created: dict[str, int] = {}  # new fluffle name -> its id, once made in this review
        self._lock = asyncio.Lock()  # one accept at a time, so a group's fluffle is made once

    def compose(self) -> ComposeResult:
        yield Label(HELP)
        yield RowList(*self._options(), id="rows")
        yield Static(id="status", markup=False)

    def on_mount(self) -> None:
        if self._refine is None:
            self._status("structural tags only (model off)")
            return
        self._status("tagging topics…")
        self.run_worker(self._refined(self._refine))

    # ---- rendering

    def _status(self, text: str) -> None:
        self.query_one("#status", Static).update(Text(text))

    def _session(self, sid: str) -> dict:
        row = next((s for s in self._view.sessions if s.get("sessionId") == sid), None)
        if row is not None:
            return row
        d = self._digests.get(sid)
        return {"sessionId": sid, "name": d.name if d else "", "cwd": d.cwd if d else ""}

    def _session_name(self, sid: str) -> str:
        return plain(self._session(sid).get("name") or "(unnamed)", NAME_WIDTH)

    def _fluffle_name(self, fluffle_id) -> str:
        name = next((f.get("name") for f in self._view.fluffles if f.get("id") == fluffle_id), None)
        if name is None:
            name = next((n for n, i in self._created.items() if i == fluffle_id), f"#{fluffle_id}")
        return plain(name, FLUFFLE_WIDTH)

    def _label(self, row: Row) -> str:
        p = row.proposal
        lead = f"{MARKS[row.state]} {self._session_name(p.sid)}  → "
        reason = f" ({plain(', '.join(p.shared), TAGS_WIDTH)})" if p.shared else ""
        if p.kind == "existing":
            return f"{lead}{self._fluffle_name(p.fluffle_id)}{reason}"
        if p.kind == "new":
            others = [self._session_name(r.proposal.sid) for r in self._rows
                      if r.state == OPEN and r.proposal.sid != p.sid and r.proposal.sid in p.group
                      and r.proposal.kind == "new" and r.proposal.new_name == p.new_name]
            partners = f" with {plain(', '.join(others), TAGS_WIDTH)}" if others else ""
            return f'{lead}new fluffle "{plain(p.new_name or "", FLUFFLE_WIDTH)}"{partners}{reason}'
        return f"{lead}no match"

    def _options(self) -> list[Option]:
        return [Option(Text(self._label(r)), id=str(i)) for i, r in enumerate(self._rows)]

    def _redraw(self) -> None:
        opts = self.query_one("#rows", OptionList)
        keep = opts.highlighted
        opts.clear_options()
        opts.add_options(self._options())
        if self._rows:
            opts.highlighted = min(keep or 0, len(self._rows) - 1)

    def _current(self) -> int | None:
        i = self.query_one("#rows", OptionList).highlighted
        return i if i is not None and i < len(self._rows) else None

    def _advance(self, i: int) -> None:
        """Move the highlight to the next open row after `i`, if there is one. This counts as a move even when the
        highlight is already there, so an enter pressed before the review moved on is refused."""
        nxt = next((j for j in range(i + 1, len(self._rows)) if self._rows[j].state == OPEN), None)
        try:
            rows = self.query_one("#rows", RowList)
        except NoMatches:
            return  # closed meanwhile
        if nxt is not None:
            rows.highlighted = nxt
        rows.moved_at = max(rows.moved_at, get_time())

    # ---- refinement

    async def _refined(self, refine: Callable[[], Awaitable[list[Proposal] | None]]) -> None:
        try:
            found = await refine()
        except Exception:
            found = None
        try:
            if found is None:
                self._status("structural tags only (tagging failed)")
                return
            by_sid = {p.sid: p for p in found}
            async with self._lock:  # never while an accept is acting on what a row showed
                for row in self._rows:
                    if row.state == OPEN and not row.changed and row.proposal.sid in by_sid:
                        if by_sid[row.proposal.sid] != row.proposal:
                            row.show(by_sid[row.proposal.sid])
                self._redraw()
            self._status("topics tagged")
        except NoMatches:
            pass  # the review closed while the tagger ran

    # ---- acting

    async def _send(self, op: dict) -> dict | None:
        try:
            return await self._mutate(op)
        except Exception as e:  # the review must outlive anything the daemon or the app throws
            self.notify(plain(f"{op.get('op')} failed: {e}", 200), severity="error", markup=False)
            return None

    def _member_name(self, sid: str) -> str:
        """`<launch dir>@<branch>`, the branch being that of where the session works now: the cached one, else its
        digest's (both from fluffle.worksite)."""
        session = self._session(sid)
        digest = self._digests.get(sid)
        branch = self._branch_of(sid) or (digest.branch if digest else None)
        return naming.default_name(session, branch) or sid[:8]

    async def _fluffle_for(self, p: Proposal) -> int | None:
        """The fluffle `p` goes to; for a new one, made on its group's first accept and reused after that."""
        if p.kind == "existing":
            return p.fluffle_id
        name = p.new_name or ""
        if name in self._created:
            return self._created[name]
        reply = await self._send({"op": "new_fluffle", "name": name})
        if reply is None:
            return None
        fluffle_id = reply.get("fluffle_id")
        if not isinstance(fluffle_id, int):
            self.notify("fluffled did not say which fluffle it made", severity="error", markup=False)
            return None
        self._created[name] = fluffle_id
        return fluffle_id

    async def _accept(self, i: int, p: Proposal, failed: set[str] | None = None) -> bool:
        """Act on `p`, what open row `i` showed when the operator pressed the key (the caller checks): invite it,
        making its new fluffle first if need be. False leaves the row open. A name in `failed` is a new fluffle that
        couldn't be made in this pass: its rows are left alone. Call it holding the lock."""
        row = self._rows[i]
        if row.state != OPEN or p.kind == "none":
            return False
        if p.kind == "new" and failed is not None and p.new_name in failed:
            return False
        fluffle_id = await self._fluffle_for(p)
        if fluffle_id is None:
            if p.kind == "new" and failed is not None:
                failed.add(p.new_name or "")
            return False
        op = {"op": "invite", "fluffle_id": fluffle_id, "sid": p.sid, "name": self._member_name(p.sid), "brief": True}
        if await self._send(op) is None:
            return False
        row.state = ACCEPTED
        return True

    # A key waits in the queue while an accept runs, and the tagger's answer may land meanwhile. So an accept acts only
    # on proposals already on screen when its key was pressed: the key event's own time, not when it is handled.

    async def on_key(self, ev: events.Key) -> None:
        if ev.key not in ("enter", "Y", "c", "x"):
            return
        ev.stop()
        ev.prevent_default()
        if ev.key == "c":
            self.action_change(ev.time)
        elif ev.key == "x":
            self.action_skip(ev.time)
        elif ev.key == "Y":
            await self._accept_all(ev.time)
        else:
            await self._accept_highlighted(ev.time)

    async def _accept_highlighted(self, pressed: float) -> None:
        rows = self.query_one("#rows", RowList)
        if rows.moved_at > pressed:  # the highlight moved after enter was pressed: it may not be on that row now
            self.notify("proposal updated: check it and press again", markup=False)
            return
        i = rows.highlighted
        if i is not None and i < len(self._rows):
            await self._accept_row(i, pressed)

    async def on_option_list_option_selected(self, ev: OptionList.OptionSelected) -> None:
        # Only a click gets here (enter is handled in on_key). Its time is the click's own, recorded by RowList; a
        # selection with no matching click is refused, so the check fails closed.
        ev.stop()
        rows = self.query_one("#rows", RowList)
        clicked = rows.pending.popleft() if rows.pending else None
        i = ev.option_index
        if clicked is None or clicked[0] != i or i >= len(self._rows):
            self.notify("proposal updated: check it and press again", markup=False)
            return
        await self._accept_row(i, clicked[1])

    async def _accept_row(self, i: int, pressed: float) -> None:
        async with self._lock:
            row = self._rows[i]
            if row.state != OPEN:
                return
            if row.shown_at > pressed:
                self.notify("proposal updated: check it and press again", markup=False)
                return
            if row.proposal.kind == "none":
                self.notify("no match: c to choose a fluffle", markup=False)
                return
            done = await self._accept(i, row.proposal)
            self._safe_redraw()
        if done:
            self._advance(i)

    async def _accept_all(self, pressed: float) -> None:
        async with self._lock:
            open_rows = [(i, r) for i, r in enumerate(self._rows) if r.state == OPEN]
            shown = [(i, r.proposal) for i, r in open_rows if r.shown_at <= pressed and r.proposal.kind != "none"]
            if any(r.shown_at > pressed and r.proposal.kind != "none" for _, r in open_rows):
                self.notify("some proposals updated: check them and press Y again", markup=False)
            failed: set[str] = set()
            for i, p in shown:
                if not await self._accept(i, p, failed) and self._down():
                    break  # its error is posted; every other row would post it again
            self._safe_redraw()

    def _pressed_on(self, pressed: float, shown: bool = False) -> int | None:
        """The open row a key pressed at `pressed` was made on, or None. A key queued behind an accept is handled after
        the review advanced: if the highlight moved since the press (or, with `shown`, the row's proposal changed),
        it is refused with a notice."""
        rows = self.query_one("#rows", RowList)
        i = self._current()
        if i is None or self._rows[i].state != OPEN:
            return None
        if rows.moved_at > pressed or (shown and self._rows[i].shown_at > pressed):
            self.notify("proposal updated: check it and press again", markup=False)
            return None
        return i

    def action_skip(self, pressed: float) -> None:
        i = self._pressed_on(pressed)
        if i is None:
            return
        self._rows[i].state = SKIPPED
        self._redraw()
        self._advance(i)

    def _safe_redraw(self) -> None:
        try:
            self._redraw()
        except NoMatches:
            pass  # closed meanwhile

    def action_change(self, pressed: float) -> None:
        from .switchboard import AskText, Picker  # the switchboard imports this module

        i = self._pressed_on(pressed, shown=True)
        if i is None:
            return
        row = self._rows[i]
        sid = row.proposal.sid
        fluffles = [(f.get("id"), f.get("name")) for f in self._view.fluffles]
        fluffles += [(fid, name) for name, fid in self._created.items() if fid not in {f for f, _ in fluffles}]
        choices = [(Text(plain(name, 40)), ("existing", fid)) for fid, name in fluffles
                   if (fid, sid) not in self._view.removed]
        choices += [(Text("new fluffle…"), ("new", None)), (Text("skip"), ("skip", None))]

        def chosen(pick) -> None:
            if pick is None:
                return
            kind, fluffle_id = pick
            if kind == "skip":
                row.state = SKIPPED
                self._redraw()
                self._advance(i)
            elif kind == "existing":
                self._set(row, replace(row.proposal, kind="existing", fluffle_id=fluffle_id, new_name=None,
                                       group=(sid,), shared=()))
            else:
                default = row.proposal.new_name if row.proposal.kind == "new" else self._member_name(sid)
                self.app.push_screen(AskText("new fluffle name:", plain(default or "")), named)

        def named(name) -> None:
            if name:
                self._set(row, replace(row.proposal, kind="new", fluffle_id=None, new_name=name, group=(sid,),
                                       shared=()))
        self.app.push_screen(Picker(Text(f"send {self._session_name(sid)} where?"), choices), chosen)

    def _set(self, row: Row, proposal: Proposal) -> None:
        if row.state != OPEN:
            return  # accepted or skipped while the picker was up
        row.show(proposal)
        row.changed = True
        self._safe_redraw()
