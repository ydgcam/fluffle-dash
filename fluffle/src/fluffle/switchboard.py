"""Operator's terminal UI for fluffled: fluffles, members, held requests, log."""
import asyncio
import os
import shutil
import subprocess
import time

from rich.text import Text
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.css.query import NoMatches
from textual.screen import ModalScreen
from textual.widgets import Input, Label, OptionList, Static
from textual.widgets.option_list import Option

from . import client, naming, orphans, spawn, workspace
from .autoassign import AutoAssign
from .modes import load as load_modes
from .worksite import Resolver
from .common import run_editor, tilde  # noqa: F401 (re-exported)
from .text import full_text, hidden_count, plain  # noqa: F401 (re-exported)


def _default_spawner(call) -> "spawn.Spawner":
    return spawn.Spawner(call=call)


def started_ago(started_at, now: float) -> str:
    """'5m ago' for a `claude agents` startedAt (ms since the epoch, often a
    string); '' when it is missing or unreadable."""
    try:
        ms = float(started_at)
    except (TypeError, ValueError):
        return ""
    if not ms > 0:
        return ""
    secs = max(0, int(now - ms / 1000))
    for unit, size in (("d", 86400), ("h", 3600), ("m", 60)):
        if secs >= size:
            return f"{secs // size}{unit} ago"
    return f"{secs}s ago"


def session_label(s: dict, branch: str | None, now: float) -> str:
    """A session in a list: name, status, age, directory and, when known, branch."""
    label = (f"{plain(s.get('name') or '(unnamed)', 20):<20}  {plain(s.get('status', ''), 6):<6}  "
             f"{started_ago(s.get('startedAt'), now):>8}  {plain(tilde(str(s.get('cwd', ''))), 50)}")
    if branch:
        label += f"  ⎇ {plain(branch, 30)}"
    return label


OLDER_FLUFFLED = "fluffled is older than the switchboard; restart it (fluffle --stop, then fluffle)"
PANE_COLUMNS = 26  # text columns in the unassigned list: #left less its border, the list's chrome and a scrollbar
BRANCH_TTL = 5.0  # seconds a session's branch is shown before where it works is resolved again (fluffle.worksite)


def pane_label(s: dict, branch: str | None, now: float) -> str:
    """A session in the narrow unassigned pane: name, status and age, then directory and branch."""
    top = (f"{plain(s.get('name') or '(unnamed)', 12):<12} {plain(s.get('status', ''), 4):<4} "
           f"{started_ago(s.get('startedAt'), now):>8}").rstrip()
    cwd = tilde(str(s.get("cwd", "")))
    if not branch:
        return f"{top}\n{plain(cwd, PANE_COLUMNS)}"
    sep = "  ⎇ "
    room = PANE_COLUMNS - len(sep)
    cwd = plain(cwd, room - min(len(plain(branch, room)), 10))  # a long branch keeps at least 10 columns
    return f"{top}\n{cwd}{sep}{plain(branch, room - len(cwd))}"


MAX_THREAD_DEPTH = 4


def thread(msgs: list[dict]) -> list[tuple[int, dict]]:
    """`msgs` in reading order: each reply right under the message it answers
    (depth = how far it is indented, at most MAX_THREAD_DEPTH). A reply whose
    parent is not in `msgs` stays where it is, at depth 0."""
    ids = {m["id"] for m in msgs}
    children: dict[int, list[dict]] = {}
    roots = []
    for m in sorted(msgs, key=lambda m: m["id"]):
        parent = m.get("reply_to")
        if parent is not None and parent in ids and parent != m["id"]:
            children.setdefault(parent, []).append(m)
        else:
            roots.append(m)
    out: list[tuple[int, dict]] = []
    seen: set[int] = set()

    def walk(m: dict, depth: int) -> None:
        if m["id"] in seen:
            return
        seen.add(m["id"])
        out.append((min(depth, MAX_THREAD_DEPTH), m))
        for c in children.get(m["id"], []):
            walk(c, depth + 1)
    for r in roots:
        walk(r, 0)
    # A reply cycle (A answers B answers A) leaves no root; show the rest as roots.
    for m in sorted(msgs, key=lambda m: m["id"]):
        walk(m, 0)
    return out


class AskText(ModalScreen):
    """One line of text, optionally pre-filled; Enter accepts, Escape cancels (None). A blank answer is None too,
    unless `optional`: then it is "", so the caller can tell "none" from "cancel"."""
    BINDINGS = [("escape", "dismiss(None)", "cancel")]

    def __init__(self, label: str, value: str = "", optional: bool = False):
        super().__init__()
        self._label, self._value, self._optional = label, value, optional

    def compose(self) -> ComposeResult:
        yield Label(self._label)
        yield Input(value=self._value, id="name")

    def on_input_submitted(self, ev: Input.Submitted) -> None:
        self.dismiss(ev.value.strip() or ("" if self._optional else None))


class Picker(ModalScreen):
    """Pick one of `rows` (list of (label Text, value)); optional extra key."""
    BINDINGS = [("escape", "dismiss(None)", "close")]

    def __init__(self, title: str, rows: list, on_x=None):
        super().__init__()
        self.title_text, self.rows, self.on_x = title, rows, on_x

    def compose(self) -> ComposeResult:
        yield Label(self.title_text)
        yield OptionList(*[Option(t, id=str(i)) for i, (t, _) in enumerate(self.rows)])

    def on_option_list_option_selected(self, ev: OptionList.OptionSelected) -> None:
        if self.on_x is None:
            self.dismiss(self.rows[int(ev.option_id)][1])

    def on_key(self, ev) -> None:
        opts = self.query_one(OptionList)
        if ev.key == "x" and self.on_x and opts.highlighted is not None:
            self.on_x(self.rows[opts.highlighted][1])


class Switchboard(App):
    CSS = """
    #banner { background: $error; color: $text; display: none; padding: 0 1; }
    #delegate { background: $error; color: $text; display: none; padding: 0 1; }
    #left { width: 34; border: round $primary; }
    #members { height: 1fr; }
    #unassigned { height: auto; max-height: 50%; text-wrap: nowrap; text-overflow: ellipsis; }
    #held { height: 30%; border: round $warning; }
    #detail-box { height: 30%; border: round $warning; padding: 0 1; }
    #detail-note { color: $warning; display: none; }
    #footer { height: 3; text-wrap: nowrap; text-overflow: ellipsis; }
    #log { border: round $primary; height: 1fr; overflow-y: auto; }
    Picker, AskText { align: center middle; }
    Picker OptionList, AskText Input { width: 80%; }
    """
    BINDINGS = [
        Binding("tab", "next_fluffle", "switch fluffle", priority=True),
        ("n", "new_fluffle", "new fluffle"), ("C", "rename_fluffle", "rename fluffle"),
        ("D", "delete_fluffle", "delete fluffle"), ("i", "invite", "invite"), ("S", "spawn", "spawn"),
        ("r", "remove", "remove"), ("s", "send", "send"), ("a", "decide('approve')", "approve"),
        ("A", "decide('approve_always')", "always"), ("e", "edit", "edit"),
        ("d", "decide('drop')", "drop"), ("R", "rules", "rules"),
        ("N", "rename", "rename"), ("j", "rejoin", "rejoin"), ("w", "restart_bigbun", "restart Big Bun"),
        ("B", "toggle_delegate", "delegate"), ("m", "focus_pane('members')", "members"),
        ("h", "focus_pane('held')", "held"), ("u", "focus_pane('unassigned')", "unassigned"),
        ("U", "auto_assign", "auto-assign"), ("q", "quit_app", "quit"),
    ]

    def __init__(self, call=client.call, editor=None, resolver=None,
                 tmux_run=subprocess.run, env=None, spawner=None, modes=None):
        super().__init__()
        self._spawner = spawner or _default_spawner
        self._launch_modes = modes or load_modes  # () -> fluffle.modes.ModeSet
        self._tmux_run = tmux_run
        # Set by fluffle.workspace when this switchboard runs next to the Big Bun (#12).
        self._sock = (os.environ if env is None else env).get("FLUFFLE_TMUX_SOCKET")
        self._bigbun: str | None = None  # "running" / "not running" / None
        self._call = call
        self._editor = editor or self._suspended_editor
        # (session id, launch cwd, name) -> fluffle.worksite.Worksite: where a session works now. Blocking (it reads
        # transcripts and .git files), so run in a thread.
        self._resolver = Resolver(env) if resolver is None else resolver
        self._branches: dict[str, tuple[str | None, float]] = {}  # session id -> (its worksite's branch, when)
        self._branches_pending: set[str] = set()
        self._clock = time.monotonic
        self.state: dict = {}
        self.fluffle_idx = 0
        self._held_count: int | None = None
        self._polling = False
        self._fluffled_down = False

    def compose(self) -> ComposeResult:
        yield Static(id="banner", markup=False)
        yield Static("Big Bun can approve requests  [B] to stop", id="delegate", markup=False)
        with Horizontal():
            with Vertical(id="left"):
                yield Static(id="bigbun", markup=False)
                yield Static(id="fluffles", markup=False)
                yield Label("members")
                yield OptionList(id="members")
                yield Label("unassigned (0)", id="unassigned-label")
                yield OptionList(id="unassigned")
            with Vertical():
                yield OptionList(id="held")
                with VerticalScroll(id="detail-box"):
                    yield Static(id="detail-note", markup=False)
                    yield Static(id="detail", markup=False)
                yield Static(id="log", markup=False)
        yield Static(id="footer", markup=False)

    async def on_mount(self) -> None:
        self.query_one("#held").focus()
        await self.poll()
        self.set_interval(1.0, self.poll)

    # ---- data

    def _fluffles(self) -> list[dict]:
        return self.state.get("fluffles", [])

    def _fluffle(self) -> dict | None:
        c = self._fluffles()
        return c[min(self.fluffle_idx, len(c) - 1)] if c else None

    def _members(self, fluffle_id=None) -> list[dict]:
        return [m for m in self.state.get("members", [])
                if fluffle_id is None or m["fluffle_id"] == fluffle_id]

    def _who(self, sid: str) -> str:
        if sid == "fluffled":
            return "fluffle"
        if naming.is_bigbun(sid, self.state.get("bigbun"), self.state.get("bigbun_past") or ()):
            return "Big Bun"
        for m in self._members():
            if m["session_id"] == sid:
                return m["name"]
        return "you" if sid == "operator" else sid[:8]

    def _held(self) -> list[dict]:
        return self.state.get("held", [])

    def _selected_held(self) -> dict | None:
        opts = self.query_one("#held", OptionList)
        i = opts.highlighted
        if i is None or i >= opts.option_count:
            return None
        mid = opts.get_option_at_index(i).id
        return next((h for h in self._held() if str(h["id"]) == mid), None)

    @staticmethod
    def _rebuild(opts: OptionList, options: list) -> None:
        """Replace options, keeping the highlight on the same option id."""
        i = opts.highlighted
        keep = opts.get_option_at_index(i).id if i is not None and i < opts.option_count else None
        opts.clear_options()
        opts.add_options(options)
        if options:
            ids = [o.id for o in options]
            opts.highlighted = ids.index(keep) if keep in ids else 0

    async def poll(self) -> None:
        if self._polling:
            return
        self._polling = True
        try:
            await self._poll()
        except NoMatches:
            pass  # the app is shutting down and its widgets are gone
        finally:
            self._polling = False

    async def _poll(self) -> None:
        banner = self.query_one("#banner", Static)
        try:
            resp = await asyncio.to_thread(self._call, {"op": "state"}, timeout=2.0)
        except client.NotRunning:
            banner.update("fluffled is not running (retrying every second)")
            banner.display = True
            self._fluffled_down = True
            self.query_one("#bigbun", Static).update(Text(self._bigbun_line()))
            return
        except client.DaemonError as e:
            banner.update(f"fluffled error: {e}")
            banner.display = True
            return
        banner.display = False
        self._fluffled_down = False
        if self._sock:
            try:
                self._bigbun = await asyncio.to_thread(
                    workspace.bigbun_status, run=self._tmux_run, sock=self._sock)
            except Exception:
                self._bigbun = "not running"
        self.state = resp
        # Keep the selection on a real fluffle when the last one in the list goes away.
        self.fluffle_idx = min(self.fluffle_idx, max(len(self._fluffles()) - 1, 0))
        n = len(self._held())
        if self._held_count is not None and n > self._held_count:
            self.bell()
        self._held_count = n
        self._refresh_view()

    def _delegate(self) -> bool:
        """Whether the Big Bun may approve or drop held requests (#15);
        off when an older fluffled does not say."""
        return bool(self.state.get("delegate"))

    def _bigbun_line(self) -> str:
        if self._fluffled_down:
            return "Big Bun: unknown (fluffled is not running)"
        if not self._sock:
            if shutil.which("tmux") is None:
                line = "Big Bun: install tmux to get the Big Bun pane"
            else:
                line = "Big Bun: run `fluffle` to open it next to the switchboard"
        elif self._bigbun == "running":
            line = "Big Bun: running"
        else:
            line = "Big Bun: not running  [w] restart"
        return line + (" · delegate ON" if self._delegate() else "")

    def _refresh_view(self) -> None:
        self.query_one("#delegate", Static).display = self._delegate()
        self.query_one("#bigbun", Static).update(Text(self._bigbun_line()))
        fluffles, fluffle = self._fluffles(), self._fluffle()
        held = self._held()
        lines = [f"{'▸' if c is fluffle else ' '} {plain(c['name'], 20)} "
                 f"({len(self._members(c['id']))})" for c in fluffles]
        self.query_one("#fluffles", Static).update(Text("fluffles\n" + "\n".join(lines)))
        status = {s.get("sessionId"): s.get("status") for s in self.state.get("sessions", [])}
        waiters = set(self.state.get("waiters", []))
        mlines = []
        for m in self._members(fluffle["id"]) if fluffle else []:
            if m.get("away") is not None:
                resumed, alike = self._rejoin_candidates(m)
                line = f"◌ {plain(m['name'], 14)} away"
                if resumed:
                    line += "  resumed, rejoin? [j]"
                elif alike:
                    line += "  looks like it, rejoin? [j]"
                mlines.append((line, m["session_id"]))
                continue
            busy = status.get(m["session_id"]) == "busy"
            line = f"{'●' if busy else '○'} {plain(m['name'], 14)} {'busy' if busy else 'idle'}"
            if not busy and m["session_id"] not in waiters:
                line += " ✕ no waiter"
            mlines.append((line, m["session_id"]))
        mem = self.query_one("#members", OptionList)
        self._rebuild(mem, [Option(Text(t), id=sid) for t, sid in mlines])
        self._refresh_unassigned()
        opts = self.query_one("#held", OptionList)
        self._rebuild(opts, [Option(Text(
            f"HELD {plain(self._fluffle_name(h['fluffle_id']), 16)}: {plain(self._who(h['sender']), 12)}"
            f" → {plain(self._who(h['recipient']), 12)} {plain(h['kind'], 12)}"
            f"{self._re(h.get('reply_to'))}  {plain(self._shown_body(h))}"),
            id=str(h["id"])) for h in held])
        self._show_detail()
        log = Text()
        window = self.state.get("log", {}).get(str(fluffle["id"]), [])[-100:] if fluffle else []
        shown = {m["id"] for m in window}
        for depth, m in thread(window):
            lead = "  " * depth + ("↳ " if depth else "")
            ref = m.get("reply_to")
            re_ = f" re #{ref}" if ref is not None and ref not in shown else ""
            edited = " (edited)" if m.get("edited_body") is not None else ""
            tag = naming.decided_tag(m.get("decided_by"))
            by = f", {tag}" if tag else ""
            log.append(f"{lead}#{m['id']} {plain(self._who(m['sender']), 14)} → "
                       f"{plain(self._who(m['recipient']), 14)} {plain(m['kind'], 12)} "
                       f"({plain(m['state'], 16)}{by}){re_}  {plain(self._shown_body(m))}{edited}\n")
        self.query_one("#log", Static).update(log)
        self.query_one("#held", OptionList).border_title = f"needs you: {len(held)}"
        self.query_one("#footer", Static).update(Text(
            # One line per subject (held requests and the Big Bun, members, fluffles), each at most 100 columns.
            "[a]pprove [A]lways [e]dit [d]rop  [s]end [R]ules  [B] delegate"
            f"{'  [w] restart Big Bun' if self._dead() else ''}\n"
            "member: [i]nvite [S]pawn [r]emove re[N]ame re[j]oin  [u] unassigned [U] auto-assign\n"
            "fluffle: [tab] next [n]ew [C] rename [D] delete"))

    def _orphans(self) -> list[dict]:
        return orphans.orphan_sessions(orphans.view_from_state(self.state))

    def _refresh_unassigned(self) -> None:
        """The sessions in no fluffle; the pane is hidden while there are none. Rows show the cached branch; missing
        or old ones are looked up in the background, which redraws the pane."""
        view = orphans.view_from_state(self.state)
        label = self.query_one("#unassigned-label", Label)
        opts = self.query_one("#unassigned", OptionList)
        if not view.sessions_fresh:  # fluffled's rows may name exited sessions: show none of them
            self._rebuild(opts, [])
            if opts.screen.focused is opts:
                opts.screen.set_focus(opts.screen.query_one("#held"))
            label.update("unassigned: session list unavailable")
            label.display, opts.display = True, False
            return
        loose = orphans.orphan_sessions(view)
        label.update(f"unassigned ({len(loose)})")
        now = time.time()
        self._rebuild(opts, [Option(Text(pane_label(s, self._cached_branch(s["sessionId"]), now)),
                                    id=s["sessionId"]) for s in loose])
        self._want_branches(loose)
        if not loose and opts.screen.focused is opts:
            opts.screen.set_focus(opts.screen.query_one("#held"))
        label.display = opts.display = bool(loose)

    def _cached_branch(self, sid: str) -> str | None:
        """The branch last resolved for session `sid`, if any. Never blocks: this runs on the UI loop."""
        return self._branches.get(sid, (None,))[0]

    def _want_branches(self, sessions: list[dict]) -> None:
        """Start resolving where the sessions whose branch is unknown or old (BRANCH_TTL) work now, unless already
        being resolved. Branches are read live from disk, so a branch switch shows within BRANCH_TTL."""
        now = self._clock()
        stale = [s for s in sessions if (sid := s.get("sessionId")) and sid not in self._branches_pending
                 and (sid not in self._branches or now - self._branches[sid][1] >= BRANCH_TTL)]
        if stale:
            self._branches_pending |= {s["sessionId"] for s in stale}
            live = {s.get("sessionId") for s in self.state.get("sessions", [])} - {None}
            self.run_worker(self._fetch_branches(stale, live))

    async def _fetch_branches(self, sessions: list[dict], live: set[str]) -> None:
        sids = [s["sessionId"] for s in sessions]
        try:
            found = await asyncio.gather(*(asyncio.to_thread(self._branch_of, s) for s in sessions))
            now = self._clock()
            self._branches.update({sid: (b, now) for sid, b in zip(sids, found)})
            for sid in self._branches.keys() - live - set(sids):
                del self._branches[sid]
            if keep := getattr(self._resolver, "keep", None):
                try:
                    await asyncio.to_thread(keep, live)  # forget the transcripts of sessions that are gone
                except Exception:
                    pass  # a cache that keeps a gone session a while longer is harmless
        finally:
            self._branches_pending.difference_update(sids)
        try:
            self._refresh_unassigned()
        except NoMatches:
            pass  # the app is shutting down and its widgets are gone

    @staticmethod
    def _shown_body(m: dict) -> str:
        """The body that was (or will be) delivered: the edited one when set."""
        return m["edited_body"] if m.get("edited_body") is not None else m["body"]

    @staticmethod
    def _re(ref) -> str:
        return f" re #{ref}" if ref is not None else ""

    def _show_detail(self) -> None:
        """Show the highlighted held message's whole body."""
        h = self._selected_held()
        body = self._shown_body(h) if h else ""
        n = hidden_count(body)
        note = self.query_one("#detail-note", Static)
        note.update(Text(f"⚠ {n} hidden character{'s' if n != 1 else ''} removed from display "
                         "(they are still in the stored message; fluffled strips them on delivery)"))
        note.display = n > 0
        edited = " (edited)" if h and h.get("edited_body") is not None else ""
        self.query_one("#detail", Static).update(Text(full_text(body) + edited))

    def on_option_list_option_highlighted(self, ev: OptionList.OptionHighlighted) -> None:
        if ev.option_list.id == "held":
            try:
                self._show_detail()
            except NoMatches:
                pass  # shutting down

    def _rejoin_candidates(self, m: dict) -> tuple[dict | None, list[dict]]:
        """For away member `m`: its own session if it is running again (resumed),
        and live sessions in no fluffle that ran in the same directory."""
        sessions = self.state.get("sessions", [])
        resumed = next((s for s in sessions if s.get("sessionId") == m["session_id"]), None)
        taken = {x["session_id"] for x in self._members()}
        alike = [s for s in sessions if m.get("cwd") and s.get("cwd") == m["cwd"]
                 and s.get("sessionId") not in taken]
        return resumed, alike

    def _fluffle_name(self, fluffle_id: int) -> str:
        return next((c["name"] for c in self._fluffles() if c["id"] == fluffle_id), "?")

    # ---- actions

    def _main(self) -> bool:
        return len(self.screen_stack) <= 1

    async def _mutate(self, op: dict) -> bool:
        return await self._mutate_reply(op) is not None

    async def _mutate_reply(self, op: dict) -> dict | None:
        """Send `op` and poll; its reply, or None once the error has been posted."""
        try:
            reply = await asyncio.to_thread(self._call, op)
        except client.DaemonError as e:
            self.notify(plain(str(e), 200), severity="error", markup=False)
            return None
        except client.NotRunning:
            self._fluffled_down = True  # until the next poll reaches it
            self.notify("fluffled is not running", severity="error", markup=False)
            return None
        await self.poll()
        return reply if isinstance(reply, dict) else {}

    def _dead(self) -> bool:
        return bool(self._sock) and self._bigbun != "running"

    def action_quit_app(self) -> None:
        if not self._main():
            return
        if not self._sock:
            self.exit()
            return
        rows = [(Text("cancel"), False),
                (Text("quit: close the switchboard and the Big Bun"), True)]

        def done(yes):
            if yes:
                # Ends this pane too; the Big Bun's conversation resumes next `fluffle`.
                workspace.kill(run=self._tmux_run, sock=self._sock)
                self.exit()
        self.push_screen(Picker(Text("quit the fluffle workspace?"), rows), done)

    async def action_toggle_delegate(self) -> None:
        """Let the Big Bun approve or drop held requests (#15). Turning it on
        asks first; turning it off does not."""
        if not self._main():
            return
        if not self.state.get("bigbun"):
            self.notify("no Big Bun is set up", markup=False)
            return
        if self._delegate():
            await self._mutate({"op": "set_delegate", "on": False})
            return
        # cancel first, so a stray Enter does nothing
        rows = [(Text("cancel"), False), (Text("let it approve safe requests"), True)]

        async def done(yes):
            if yes:
                await self._mutate({"op": "set_delegate", "on": True})
        self.push_screen(Picker(Text("let the Big Bun approve held requests it judges safe?"), rows), done)

    async def action_restart_bigbun(self) -> None:
        if self._main() and self._dead():
            try:
                await asyncio.to_thread(workspace.respawn_bigbun, run=self._tmux_run,
                                        sock=self._sock)
                # A new process: re-register so fluffled pins it, not a stranger (#13).
                await asyncio.to_thread(self._call, {"op": "set_bigbun",
                                                     "sid": workspace.bigbun.session_id()})
            except (client.NotRunning, client.DaemonError) as e:
                self.notify(f"Big Bun restarted, but fluffled did not take it: {plain(str(e), 200)}",
                            severity="warning", markup=False)
            except (OSError, subprocess.CalledProcessError) as e:
                detail = (getattr(e, "stderr", None) or str(e)).strip()
                self.notify(f"could not restart the Big Bun: {plain(detail, 200)}",
                            severity="error", markup=False)
            await self.poll()

    def action_focus_pane(self, pane: str) -> None:
        if self._main():
            widget = self.query_one(f"#{pane}")
            if widget.display:
                widget.focus()

    async def on_option_list_option_selected(self, ev: OptionList.OptionSelected) -> None:
        if ev.option_list.id == "unassigned":
            await self.action_assign_selected()

    async def action_assign_selected(self) -> None:
        """Add the highlighted unassigned session to a fluffle picked from a list, with a briefing."""
        opts = self.query_one("#unassigned", OptionList)
        i = opts.highlighted
        if not self._main() or i is None or i >= opts.option_count:
            return
        sid = opts.get_option_at_index(i).id
        s = next((x for x in self._orphans() if x["sessionId"] == sid), None)
        if s is None:
            return
        if not self._fluffles():
            self.notify("no fluffles yet: create one with n", markup=False)
            return
        branch = await asyncio.to_thread(self._branch_of, s)
        if not self._main():
            return  # another screen opened while the branch was resolved
        rows = [(Text(plain(c["name"], 40)), c["id"]) for c in self._fluffles()]

        async def named(fluffle_id, name):
            if name:
                await self._mutate({"op": "invite", "fluffle_id": fluffle_id, "sid": sid, "name": name,
                                    "brief": True})

        def picked(fluffle_id):
            if fluffle_id is not None:
                self.push_screen(AskText("member name:", naming.default_name(s, branch)),
                                 lambda n: named(fluffle_id, n))
        self.push_screen(Picker(Text(f"add {plain(s.get('name') or '(unnamed)', 30)} to which fluffle?"), rows), picked)

    async def action_auto_assign(self) -> None:
        """Review a proposed fluffle for every unassigned session (fluffle.autoassign). Structural proposals show at
        once; the tagging call refines them in the background unless the model is off."""
        if not self._main():
            return
        if self._fluffled_down:
            self.notify("fluffled is not running", severity="error", markup=False)
            return
        view = orphans.view_from_state(self.state)
        if not view.complete:
            self.notify(OLDER_FLUFFLED, markup=False)
            return
        if not view.sessions_fresh:
            self.notify(orphans.SESSIONS_UNAVAILABLE, markup=False)
            return
        if not orphans.orphan_sessions(view):
            self.notify("no unassigned sessions", markup=False)
            return
        try:
            digests, tags, proposals, _ = await asyncio.to_thread(orphans.collect, view, model=False)
        except Exception as e:
            self.notify(f"could not gather unassigned sessions: {plain(str(e), 200)}", severity="error",
                        markup=False)
            return
        if not self._main():
            return  # another screen opened while the digests were gathered
        if not proposals:
            self.notify("no unassigned sessions", markup=False)
            return

        async def refine() -> list[orphans.Proposal] | None:
            found = await asyncio.to_thread(orphans.topic_tags, list(digests.values()))
            if found is None:
                return None
            return orphans.rescore(view, digests, tags, found)[1]

        self.push_screen(AutoAssign(proposals, view, digests, self._mutate_reply,
                                    None if orphans.model_disabled() else refine, branch_of=self._cached_branch,
                                    down=lambda: self._fluffled_down))

    def action_next_fluffle(self) -> None:
        if self._main() and self._fluffles():
            self.fluffle_idx = (self.fluffle_idx + 1) % len(self._fluffles())
            self._refresh_view()

    async def action_decide(self, action: str) -> None:
        h = self._selected_held() if self._main() else None
        if h:
            await self._mutate({"op": "decide", "msg_id": h["id"], "action": action})

    def _suspended_editor(self, body: str) -> str | None:
        with self.suspend():
            return run_editor(body, prefix="fluffle-")

    async def action_edit(self) -> None:
        h = self._selected_held() if self._main() else None
        if not h:
            return
        new = self._editor(h["body"])
        if new is None or not new.strip() or new.strip() == h["body"].strip():
            return
        await self._mutate({"op": "decide", "msg_id": h["id"], "action": "edit", "body": new})

    async def action_rejoin(self) -> None:
        """Rejoin the highlighted away member: always the operator's call (#4)."""
        mem = self.query_one("#members", OptionList)
        i = mem.highlighted
        if not self._main() or i is None or i >= mem.option_count:
            return
        sid = mem.get_option_at_index(i).id
        m = next((x for x in self._members() if x["session_id"] == sid), None)
        if m is None or m.get("away") is None:
            return
        resumed, alike = self._rejoin_candidates(m)
        if not resumed and not alike:
            self.notify(f"{plain(m['name'], 30)} has no running session to rejoin as", markup=False)
            return
        found = await asyncio.gather(*(asyncio.to_thread(self._branch_of, s) for s in alike))
        if not self._main():
            return
        rows = [(Text("cancel"), None)]
        if resumed:
            rows.append((Text(f"resumed: {plain(resumed.get('name') or '(unnamed)', 20)}  "
                              f"{plain(tilde(str(resumed.get('cwd', ''))), 50)}"), resumed))
        for s, b in zip(alike, found):
            label = (f"looks like it: {plain(s.get('name') or '(unnamed)', 20)}  "
                     f"{plain(tilde(str(s.get('cwd', ''))), 50)}")
            if b:
                label += f"  ⎇ {plain(b, 30)}"
            rows.append((Text(label), s))

        async def done(s):
            if s:
                await self._mutate({"op": "rejoin", "sid": sid, "new_sid": s["sessionId"]})
        self.push_screen(Picker(Text(f"rejoin {plain(m['name'], 30)} as which session?"), rows), done)

    def action_rename_fluffle(self) -> None:
        fluffle = self._fluffle()
        if not self._main() or not fluffle:
            return

        async def done(name):
            if name and name != fluffle["name"]:
                await self._mutate({"op": "rename_fluffle", "fluffle_id": fluffle["id"], "name": name})
        self.push_screen(AskText("rename fluffle:", fluffle["name"]), done)

    def action_delete_fluffle(self) -> None:
        fluffle = self._fluffle()
        if not self._main() or not fluffle:
            return
        n = len(self._members(fluffle["id"]))
        # cancel first, so a stray Enter does nothing
        rows = [(Text("cancel"), False),
                (Text(f"delete fluffle {plain(fluffle['name'], 30)} ({n} member{'s' if n != 1 else ''})"),
                 True)]

        async def done(yes):
            if yes:
                await self._mutate({"op": "delete_fluffle", "fluffle_id": fluffle["id"]})
        self.push_screen(Picker(Text("delete this fluffle? members leave, held requests are dropped"),
                                rows), done)

    def action_new_fluffle(self) -> None:
        if not self._main():
            return

        async def done(name):
            if name:
                await self._mutate({"op": "new_fluffle", "name": name})
        self.push_screen(AskText("new fluffle name:"), done)

    def _branch_of(self, s: dict) -> str | None:
        """The live branch of where session row `s` works now (fluffle.worksite), not of the directory it launched
        in. Blocks: run it in a thread."""
        sid = str(s.get("sessionId") or "")
        if not sid:
            return None
        try:
            return self._resolver(sid, str(s.get("cwd") or "") or None, str(s.get("name") or "") or None).branch
        except Exception:
            return None  # a branch is a nicety; never let it block an invite

    def action_spawn(self) -> None:
        """Start a session in one of the launch modes in the operator's tmux and invite it into this fluffle
        (fluffle.spawn, fluffle.modes)."""
        fluffle = self._fluffle()
        if not self._main() or not fluffle:
            return
        modes = self._launch_modes()
        for problem in modes.problems[:3]:
            self.notify(f"modes: {plain(problem, 200)}", severity="warning", markup=False)
        width = max(len(m.name) for m in modes.modes)
        rows = [(Text(f"{m.name:<{width}} {tilde(str(m.root))}"), m) for m in modes.modes]

        def briefed(mode, cwd, name, prompt, choice):
            if choice is None:
                return
            self.notify(f"spawning {plain(name, 30)}…", markup=False)
            self.run_worker(self._spawn(fluffle["id"], mode, cwd, name, choice, prompt or None))

        def prompted(mode, cwd, name, prompt):
            if prompt is None:
                return
            rows = [(Text("brief it with the fluffle's history so far"), True), (Text("no briefing"), False)]
            self.push_screen(Picker("brief the new member?", rows), lambda c: briefed(mode, cwd, name, prompt, c))

        def named(mode, cwd, name):
            if name:
                self.push_screen(AskText("starter prompt (optional, delivered once it joins):", optional=True),
                                 lambda p: prompted(mode, cwd, name, p))

        def placed(mode, where):
            if not where:
                return
            try:
                if "/" in where or where.startswith("~"):
                    cwd = spawn.resolve_dir(mode, directory=where)
                else:
                    cwd = spawn.resolve_dir(mode, sub=where)
            except spawn.LaunchError as e:
                self.notify(plain(str(e), 200), severity="error", markup=False)
                return
            self.push_screen(AskText("member name:", naming.normalize_name(os.path.basename(cwd))),
                             lambda n: named(mode, cwd, n))

        def picked(mode):
            if mode:
                self.push_screen(AskText(f"{mode.name}: directory, or a subdirectory name:", tilde(str(mode.root))),
                                 lambda w: placed(mode, w))
        self.push_screen(Picker(f"spawn into {plain(fluffle['name'], 40)}: which mode?", rows), picked)

    async def _spawn(self, fluffle_id: int, mode, cwd: str, name: str, brief: bool = True,
                     prompt: str | None = None) -> None:
        try:
            outcome = await asyncio.to_thread(self._spawner(self._call).spawn, fluffle_id, mode, cwd, name, brief,
                                              prompt)
        except spawn.LaunchError as e:
            self.notify(plain(str(e), 200), severity="error", markup=False)
            return
        self.notify(outcome.notice(), severity="information" if outcome.joined else "warning",
                    markup=False, timeout=10)
        await self.poll()

    async def action_invite(self) -> None:
        fluffle = self._fluffle()
        if not self._main() or not fluffle:
            return
        taken = {m["session_id"] for m in self._members()}
        # No pid: a background session that can never call fluffle, so it can never act.
        sessions = [s for s in self.state.get("sessions", [])
                    if s.get("sessionId") not in taken and s.get("pid")]
        found = await asyncio.gather(*(asyncio.to_thread(self._branch_of, s) for s in sessions))
        if not self._main():
            return  # another screen opened while the branches were resolved
        now = time.time()
        rows = []
        for s, b in zip(sessions, found):
            rows.append((Text(session_label(s, b, now)), (s, naming.default_name(s, b))))

        async def named(s, name):
            if name:
                await self._mutate({"op": "invite", "fluffle_id": fluffle["id"],
                                    "sid": s["sessionId"], "name": name})

        def picked(pick):
            if pick:
                s, default = pick
                self.push_screen(AskText("member name:", default), lambda n: named(s, n))
        self.push_screen(Picker("invite which session?", rows), picked)

    def _selected_member(self) -> dict | None:
        mem = self.query_one("#members", OptionList)
        i = mem.highlighted
        if i is None or i >= mem.option_count:
            return None
        sid = mem.get_option_at_index(i).id
        return next((m for m in self._members() if m["session_id"] == sid), None)

    def action_rename(self) -> None:
        m = self._selected_member() if self._main() and self._fluffle() else None
        if not m:
            return

        async def done(name):
            if name and name != m["name"]:
                await self._mutate({"op": "rename_member", "sid": m["session_id"], "name": name})
        self.push_screen(AskText("rename member:", m["name"]), done)

    async def action_remove(self) -> None:
        fluffle = self._fluffle()
        mem = self.query_one("#members", OptionList)
        i = mem.highlighted
        if fluffle and self._main() and i is not None and i < mem.option_count:
            await self._mutate({"op": "remove", "sid": mem.get_option_at_index(i).id})

    def action_send(self) -> None:
        """Pick a member or the whole fluffle, then write the message in $EDITOR."""
        fluffle = self._fluffle()
        if not self._main() or not fluffle:
            return
        rows = [(Text("whole fluffle"), "fluffle")] + [
            (Text(plain(m["name"], 40)), m["name"]) for m in self._members(fluffle["id"])]

        async def done(to):
            if not to:
                return
            body = self._editor("")
            if body is None or not body.strip():
                return
            await self._mutate({"op": "operator_send", "fluffle_id": fluffle["id"], "to": to, "body": body})
        # Text, not a str: a Label renders a str as markup, and fluffle names are free text.
        self.push_screen(Picker(Text(f"send to whom in {plain(fluffle['name'], 20)}?"), rows), done)

    def action_rules(self) -> None:
        if not self._main():
            return

        def rows():
            return [(Text(f"{plain(self._fluffle_name(r['fluffle_id']), 20)}: "
                          f"{plain(self._who(r['sender']), 14)} → "
                          f"{plain(self._who(r['recipient']), 14)}   [x] revoke"), r)
                    for r in self.state.get("rules", [])]

        async def revoke(rule):
            if await self._mutate({"op": "revoke", "rule_id": rule["id"]}):
                self.pop_screen()
                self.push_screen(Picker("standing approvals", rows(), revoke_cb))

        def revoke_cb(rule):
            self.run_worker(revoke(rule))
        self.push_screen(Picker("standing approvals", rows(), revoke_cb))


if __name__ == "__main__":
    Switchboard().run()
