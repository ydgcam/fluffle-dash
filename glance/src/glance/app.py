"""glance Textual app: six panels fed by pollers, grid or stacked by width."""

import asyncio
import functools
import os
import re
import shlex
import shutil
import sys
import time
from collections import Counter
from collections.abc import Awaitable, Callable, Collection
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path

from rich.text import Text
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Container
from textual.widgets import Static

from fluffle import client as fluffle_client
from fluffle.state import HELD

from glance import containerpeek, debuglog, dockerops, gitops, keybar, launch, needs, render, sessionops, stacks
from glance import transitions
from glance import adfview, prthread, prwrites
from glance.bitbucket_api import NO_WRITE_SCOPE, BitbucketClient, BitbucketError
from glance.browser import REFUSED, browser_argv, open_url, safe_pr_url
from glance.config import Config
from glance.containermodals import (
    ActionLog,
    EnginePicker,
    LevelPicker,
    LogScreen,
    LogsScreen,
    NeedsPicker,
    PruneConfirmScreen,
    VolumeWarningScreen,
)
from glance.gitmodals import BranchPicker, ConfirmScreen, DirtyChoiceScreen, ErrorScreen
from glance.gitops import GitFailed, GitRunner
from glance.jira_api import JiraClient, JiraError
from glance.poller import Poller
from glance.run import Runner, Streamer, run, stream
from glance.secret import read_token
from glance.snapshot import Snapshot, SourceError
from glance.sources.available import AvailableSource, AvailableView
from glance.sources.jira_sprint import SprintSource, SprintView
from glance.sources.containers import (
    Container as EngineContainer,
    EngineList,
    EngineTotals,
    Stack,
    engine_off,
    fetch_disk,
    fetch_lists,
    fetch_stats,
    stacks_of,
)
from glance.launchmodal import LaunchConfirmScreen
from glance.peekmodal import PeekScreen
from glance.reviewmodals import ReviewerPicker
from glance.sources.reviews import ReviewItem, ReviewsSource, ReviewsView
from glance.sources.ticket_prs import TicketPrsSource
from glance.sprint_flags import Flag, TicketPrs, flags as swimlane_flags
from glance import ticketclean
from glance.cleanmodal import STEP_WORDS, CleanupPicker
from glance.ticketlink import EMPTY, TicketIndex, build as build_index, key_in_branch
from glance.sprint_flags import UNSURE  # a flag with no clear target status
from glance.sources.sessions import Session, SessionsView, fetch_sessions
from glance.sources.ticket_repos import fetch_branches, project_of, repo_paths_for, repos_for, resolve
from glance.sources.worktrees import RepoTrees, TreeRow, default_roots, discover_repos, fetch_worktrees, session_counts
from glance.sorting import Sort, flipped
from glance.sprint_order import DEFAULT as SPRINT_DEFAULT, Repos, columns as sprint_columns, ordered_keys
from glance.descedit import DescriptionEditor
from glance.ticket_flow import TicketFlow
from glance.widgets import (
    AvailablePanel,
    ContainersPanel,
    Panel,
    ReviewsPanel,
    SessionsPanel,
    SprintPanel,
    WorktreesPanel,
)

WIDE = 120
REDISCOVER = 300.0
CONTAINER_POLLERS = ("containers", "container_stats", "container_disk")
QUIT_WAIT = 5.0  # seconds a quit waits for a cancelled action to stop
JIRA_COOLDOWN = 15.0
BITBUCKET_COOLDOWN = 15.0
PLATFORM = sys.platform
KEY_RE = re.compile(r"[A-Z][A-Z0-9_]*-[0-9]+")
NOT_CONFIGURED = "not configured (see glance.example.toml)"
COOLDOWN_NOTICE = "jira: wait a few seconds before refreshing again"
# Poller -> the notice shown when a manual refresh hits its cooldown.
COOLDOWNS = {
    "jira": COOLDOWN_NOTICE,
    "available": COOLDOWN_NOTICE,
    "reviews": "bitbucket: wait a few seconds before refreshing again",
}
# A container outside any compose stack: panel kind -> container_command kind, and the success word for each.
STANDALONE_KINDS = {"up": "start", "down": "stop", "restart": "restart", "rm": "rm"}
STANDALONE_DONE = {"start": "started", "stop": "stopped", "restart": "restarted", "rm": "removed"}
STANDALONE_ONLY = frozenset({"restart", "rm"})
STANDALONE_ONLY_TEXT = "restart and remove are for containers outside a compose stack; use D / U here"
NO_BUILD_TEXT = "can't build a container outside a compose stack"
LOGS_TIMEOUT = 10
REVIEWERS_RACED = "the PR changed while you were editing; nothing was sent. press e again"
NO_WINDOW = "can't find that session's tmux window"
REVIEWERS_NEED_WRITE = "editing reviewers on someone else's PR needs write access to the repository"
SHELL_TIMEOUT = 5
FOOTER = " 1-6 zoom · 0 grid · tab focus · r refresh · R all · n new ticket · o open · ? help · q quit"
HELP = "\n".join([
    "1-6  zoom a panel (sprint, reviews, available, sessions, worktrees, containers)",
    "0 / esc  back to the grid",
    "tab  move focus · ↑↓ select a row (sprint, reviews, available)",
    "←→  sort by the column to the left / right · s  flip the sort (sprint, reviews, available)",
    "g  group sprint by repo, reviews by mine / assigned to me",
    "↑↓ select a repo · c checkout · p pull · P push · g gitclean (worktrees)",
    "G  clean up merged tickets: wt-serve container, idle session, worktree (worktrees, one confirm)",
    "↑↓ select a session · enter go to · x kill (sessions)",
    "↑↓ select a stack or container · D down · U up · b build · B build no-cache · x prune (containers)",
    "  outside a compose stack: D stop · U start · S restart · X remove (containers)",
    "  on a container: l logs (r reload · f follow) · e shell in a new tmux window · o open its URL (containers)",
    "!  what needs you (held sessions, held fluffle requests, others' activity on PRs); enter goes there",
    "e  edit reviewers (any open PR) · A approve / unapprove · C request changes / withdraw (reviews, confirmed)",
    "new claude session in a tmux pane, after a confirm: t start-ticket · c resume-ticket · a pr-assist (sprint)",
    "  a pr-assist on your own PR · v review-pr (reviews) · t start-ticket (available)",
    "i  peek: the selected ticket's description (sprint, available) or the PR's comments (reviews); esc or i closes",
    "   in a description, e edits it as markdown in $EDITOR, then shows a diff: y writes to Jira, e edits again, "
    "n discards; mention someone as @[Name](accountId:ID)",
    "m  move the selected sprint issue to another status (Jira's transitions for it, after a confirm)",
    "L  show the log of the running or last container action",
    "r  refresh the focused panel · R  refresh all",
    "n  new ticket · o  open the selected issue or pull request",
    "click a pull request to select it · shift+click or double-click opens it",
    "  (kitty or tmux may take shift+click for text selection; double-click and o always work)",
    "q  quit",
])


def _guarded(method):
    """Run an input handler so no exception reaches Textual's crash screen.

    That screen prints the frame locals (the reviews config: workspace, repos, email) to the terminal. The traceback
    goes to debug.log (GLANCE_DEBUG=1, redacted) and the notice names only the exception type.
    """

    @functools.wraps(method)
    def wrapper(self, *args, **kwargs):
        try:
            return method(self, *args, **kwargs)
        except Exception as e:
            debuglog.log_exception(e)
            self.notify(f"internal error: {type(e).__name__}", severity="warning", markup=False)
            return None

    return wrapper


def openers(platform: str | None = None) -> tuple[str, ...]:
    """URL openers to try, in order. On Linux/WSL `open` is often openvt, so it is never used there."""
    if (platform or PLATFORM) == "darwin":
        return ("open",)
    return ("wslview", "xdg-open")


def _engine_recovered(before: list[EngineList] | None, after: list[EngineList] | None) -> bool:
    """True when an engine whose list failed last time listed fine this time."""
    failed = {e.engine for e in before or [] if e.error}
    return any(e.engine in failed and e.error is None for e in after or [])


class RepoCache:
    """Repo discovery, rerun at most every `ttl` seconds."""

    def __init__(self, roots: list[Path] | None, exclude: list[str], *,
                 roots_fn: Callable[[], Awaitable[list[Path]]] = default_roots,
                 discover: Callable[[list[Path], list[str]], list[Path]] = discover_repos,
                 clock: Callable[[], float] = time.monotonic, ttl: float = REDISCOVER):
        self._roots = roots
        self._exclude = exclude
        self._roots_fn = roots_fn
        self._discover = discover
        self._clock = clock
        self._ttl = ttl
        self._repos: list[Path] | None = None
        self._at = 0.0
        self._lock = asyncio.Lock()

    async def get(self) -> list[Path]:
        async with self._lock:
            if self._repos is None or self._clock() - self._at >= self._ttl:
                roots = self._roots if self._roots is not None else await self._roots_fn()
                self._repos = await asyncio.to_thread(self._discover, roots, self._exclude)
                self._at = self._clock()
            return self._repos


@dataclass
class Sources:
    sessions: Callable[[], Awaitable[SessionsView]]
    worktrees: Callable[[bool], Awaitable[list[RepoTrees]]]
    containers: Callable[[], Awaitable[list[EngineList]]] | None  # None: both engines off in config
    sprint: SprintSource | None
    jira_client: JiraClient | None = None
    reviews: ReviewsSource | None = None
    available: AvailableSource | None = None
    bitbucket_client: BitbucketClient | None = None
    container_stats: Callable[[], Awaitable[dict]] | None = None
    container_disk: Callable[[], Awaitable[tuple[dict, list[EngineTotals]]]] | None = None
    branches: Callable[[], Awaitable[dict[str, list[str]]]] | None = None  # repo path -> local branch names
    git: GitRunner | None = None  # None: git actions off
    sessionops: Runner | None = None  # None: session go to / kill off
    engine_run: Runner | None = None  # None: container actions off (prune listings)
    engine_stream: Streamer | None = None  # None: container actions off (compose and prune)
    ticket_prs: TicketPrsSource | None = None  # None: the swimlane check is off
    needs: Callable[[], Awaitable["needs.Raw"]] | None = None  # None: the key bar's "needs you" badge is off

    @classmethod
    def default(cls, config: Config) -> "Sources":
        """The real sources. The Jira and Bitbucket tokens are only read per request, never here."""
        cache = RepoCache(config.roots, config.exclude)

        async def worktrees(untracked: bool) -> list[RepoTrees]:
            return await fetch_worktrees(await cache.get(), untracked=untracked)

        async def branches() -> dict[str, list[str]]:
            return await fetch_branches(await cache.get())

        client = sprint = available = None
        if config.jira:
            cfg = config.jira
            client = JiraClient(cfg, token=lambda: read_token(cfg.token_service, cfg.token_account))
            sprint = SprintSource(client, cfg)
            available = AvailableSource(client, cfg)
        bitbucket = reviews = None
        if config.reviews:
            rcfg = config.reviews
            bitbucket = BitbucketClient(rcfg, token=lambda: read_token(rcfg.token_service, rcfg.token_account))
            reviews = ReviewsSource(bitbucket, rcfg)
        ccfg = config.containers
        lists = stats = disk = None
        if ccfg.podman or ccfg.docker:
            lists = functools.partial(fetch_lists, ccfg)
            stats = functools.partial(fetch_stats, ccfg)
            disk = functools.partial(fetch_disk, ccfg)
        ticket_prs = None
        if bitbucket is not None and config.jira and config.sprint_flags:
            ticket_prs = TicketPrsSource(bitbucket, config.reviews)
        attention = functools.partial(needs.fetch, _roster)
        return cls(fetch_sessions, worktrees, lists, sprint, client, reviews, available, bitbucket, stats, disk,
                   branches, git=run, sessionops=run, engine_run=run, engine_stream=stream, ticket_prs=ticket_prs,
                   needs=attention)


def _roster() -> dict:
    """fluffled's slim roster reply, for the held-request count."""
    return fluffle_client.call({"op": "roster"}, timeout=3)


class GlanceApp(App):
    CSS = """
    #panels { height: 1fr; layout: vertical; overflow-y: auto; }
    #panels.wide { layout: grid; grid-size: 2 3; overflow-y: hidden; }
    Panel { border: round $primary; padding: 0 1; height: auto; max-height: 14; }
    Panel:focus { border: round $accent; }
    Panel.error { border: round $warning; }
    #panels.wide Panel, #panels.zoomed Panel { height: 1fr; max-height: 100%; }
    #footer { height: 1; color: $text-muted; }
    #keybar { height: 1; color: $text-muted; }
    """
    BINDINGS = [
        Binding("1", "zoom('sprint')", "sprint", show=False),
        Binding("2", "zoom('reviews')", "reviews", show=False),
        Binding("3", "zoom('available')", "available", show=False),
        Binding("4", "zoom('sessions')", "sessions", show=False),
        Binding("5", "zoom('worktrees')", "worktrees", show=False),
        Binding("6", "zoom('containers')", "containers", show=False),
        Binding("0", "zoom('')", "grid", show=False),
        Binding("escape", "zoom('')", "grid", show=False),
        Binding("tab", "focus_next", "focus", show=False),
        Binding("shift+tab", "focus_previous", "focus", show=False),
        Binding("r", "refresh_focused", "refresh"),
        Binding("R", "refresh_all", "refresh all"),
        Binding("n", "new_ticket", "new ticket"),
        Binding("o", "open_issue", "open"),
        Binding("question_mark", "help", "help"),
        Binding("exclamation_mark", "needs", "needs you", show=False),
        Binding("L", "show_log", "log"),
        Binding("q", "quit", "quit"),
    ]
    PANELS = ("sprint", "reviews", "available", "sessions", "worktrees", "containers")
    # Panel -> the pollers `r` wakes. Worktrees wakes the full (untracked) scan; containers wakes all three.
    WAKES = {"sprint": ("jira", "ticket_prs"), "reviews": ("reviews",), "available": ("available",),
             "sessions": ("sessions",),
             "worktrees": ("trees_full",), "containers": CONTAINER_POLLERS}

    def __init__(self, config: Config, *, dry_run: bool = False, sources: Sources | None = None):
        super().__init__()
        self.config = config
        self.dry_run = dry_run or bool(config.jira and config.jira.dry_run)
        redact: list[str] = []
        if config.jira:
            redact += [config.jira.api_base, config.jira.browse_base, config.jira.email]
        if config.reviews:
            # Bitbucket error text (a 404, say) can carry the workspace and repo slugs.
            redact += [config.reviews.workspace, *config.reviews.repos, config.reviews.email]
            if config.reviews.me_uuid:
                redact.append(config.reviews.me_uuid)
        # Project keys and repo names from [project_repos] are work identifiers too.
        redact += list(config.project_repos.values())
        if redact or config.project_repos:
            debuglog.configure(redact, projects=list(config.project_repos))
        self.sources = sources or Sources.default(config)
        self._snaps: dict[str, Snapshot] = {
            n: Snapshot()
            for n in ("sessions", *CONTAINER_POLLERS, "jira", "reviews", "available", "branches", "ticket_prs")
        }
        self._tree_snaps: dict[str, Snapshot] = {"trees_fast": Snapshot(), "trees_full": Snapshot()}
        self._tree_error: str | None = None
        self._index: TicketIndex = EMPTY  # tickets linked across worktrees, sessions, containers and reviews
        self._pr_keys_forced: frozenset[str] | None = None  # the key set the PR poll was last woken early for
        self._untracked: dict[str, int] = {}  # tree path -> untracked count from the latest full scan
        self._counts: dict[str, int] = {}
        self._selected: str | None = None  # sprint issue key
        # The sortable panes' sort (←/→ pick the column, s flips it) and the column ids each last drew.
        self._sorts: dict[str, Sort] = {"sprint": SPRINT_DEFAULT, "reviews": render.REVIEW_DEFAULT,
                                        "available": render.AVAILABLE_DEFAULT}
        self._shown: dict[str, list[str]] = {"sprint": [], "reviews": [], "available": []}
        self._sprint_by_repo = False
        self._repo_memo: tuple[object, object, Repos] | None = None
        self._review_sel: tuple[str, int] | None = None  # (repo, PR id)
        # What the Reviews body last rendered: the (repo, PR id) on each row, and the line of row 0. A click maps
        # through these, so a refresh between paint and click can't open a PR the operator never saw.
        self._review_rows: list[tuple[str, int] | None] = []  # per body line under the header; None: a group name
        self._review_row0 = 0
        self._review_grouped = False  # `g` on reviews: "mine" / "assigned to me" sections
        self._available_sel: str | None = None  # issue key
        self._tree_sel: str | None = None  # repo path
        self._session_sel: str | None = None  # session id
        self._session_running = False  # one session action (go to / kill) at a time
        self._launch_running = False  # one session launch (confirm, then tmux) at a time
        self._transition_running = False  # one Jira status change (pick, confirm, POST) at a time
        self.kill: Callable[[int, int], None] = os.kill  # tests replace it
        # The title of the git or container action running, if any. One at a time app-wide, so modals never stack.
        self._action_running: str | None = None
        self._review_write_running: str | None = None  # the reviews pane's write action in progress
        self._action_log: ActionLog | None = None  # the running or last container action's output
        self._action_worker = None  # the container action's worker; cancelling it kills the process group
        self._ctr_sel: tuple | None = None  # containers row key: ("stack", engine, project) or ("ctr", engine, id)
        self._known_stacks: dict[stacks.Key, Stack] = {}
        self._live_keys: set[stacks.Key] = set()  # stacks with containers, from the latest successful poll
        self._down: list[Stack] = []  # remembered stacks with no containers, shown as "(down)" rows
        self._save_error: str | None = None
        self._saved: tuple | None = None  # what the last successful save wrote, so an unchanged poll skips it
        # The key bar's "needs you" badge (needs.py): the last poll, the PR seen marks (loaded on first use), what
        # it counts now, and whether a poll has primed it (the bell never rings for what was already there).
        self._needs_raw: needs.Raw | None = None
        self._seen: dict[str, str] | None = None
        self.seen_path = needs.seen_path()
        self._needs: list[needs.Need] = []
        self._needs_primed = False
        self._seen_error = False
        self._git_worker = None  # the git action's worker, cancelled by a quit
        self._git_label: str | None = None  # "git <kind> <repo>", for the quit confirm
        self._zoom = ""
        self._pollers: dict[str, Poller] = {}
        self._live: set[str] = set()
        self._tasks: list[asyncio.Task] = []
        self._ticket: TicketFlow | None = None
        self._description_edit: DescriptionEditor | None = None

    # ---- layout

    def compose(self) -> ComposeResult:
        yield Static(id="keybar", markup=False)
        with Container(id="panels"):
            yield SprintPanel("sprint", self._sprint_body, self._sprint_title, id="sprint")
            yield ReviewsPanel("reviews", self._reviews_body, self._reviews_title, id="reviews")
            yield AvailablePanel("available", self._available_body, self._available_title, id="available")
            yield SessionsPanel("sessions", self._sessions_body, self._sessions_title, id="sessions")
            yield WorktreesPanel("worktrees", self._trees_body, self._trees_title, id="worktrees")
            yield ContainersPanel("containers", self._containers_body, self._containers_title, id="containers")
        footer = Text(FOOTER, style="dim")
        if self.dry_run:
            footer.append(" · dry run", style="bold yellow")
        yield Static(footer, id="footer", markup=False)

    def panel(self, name: str) -> Panel:
        return self.query_one(f"#{name}", Panel)

    def _apply_layout(self) -> None:
        box = self.query_one("#panels")
        box.set_class(self.size.width >= WIDE and not self._zoom, "wide")
        box.set_class(bool(self._zoom), "zoomed")
        for name in self.PANELS:
            self.panel(name).display = not self._zoom or name == self._zoom

    def on_resize(self) -> None:
        self._apply_layout()
        self.call_after_refresh(self._refresh_keybar)  # the app's size is only current once this event is done

    def on_descendant_focus(self) -> None:
        self.call_after_refresh(self._refresh_keybar)
        self.call_after_refresh(self._redraw_links)  # the markers follow the focused panel's selection

    def on_descendant_blur(self) -> None:
        self.call_after_refresh(self._refresh_keybar)
        self.call_after_refresh(self._redraw_links)

    def _refresh_keybar(self) -> None:
        """Show the focused pane's keys. Focus is read from the base screen, which keeps it while a modal (git
        confirm, picker) is up, so the bar keeps that pane's keys and still refits when the terminal resizes."""
        node = self.screen_stack[0].focused
        while node is not None and not isinstance(node, Panel):
            node = node.parent
        panel = node
        name = panel.panel_name if panel is not None else None
        hints = keybar.pane_hints(panel) if panel is not None else []
        if name == "reviews":
            hints = [h for h in hints if h[0] not in self._review_write_keys_off()]
        log = self._action_log
        if log is not None and panel is not None:
            hints.append(keybar.LOG)
        status = f"{log.title}… · L show log" if log is not None and log.state == "running" else None
        if status is None and name == "sprint" and self._selected is not None:
            flag = (self._swimlane_flags() or {}).get(self._selected)
            if flag is not None:
                status = f"{self._selected}: {render.clean(flag.reason)}"
        badge = needs.badge_text(self._needs)
        if badge:
            status = f"{status} · {badge}" if status else badge
        self.query_one("#keybar", Static).update(keybar.keybar_text(name, hints, self.size.width, status))

    async def on_mount(self) -> None:
        self._apply_layout()
        self.panel("sprint").focus()
        r = self.config.refresh
        self._add("sessions", self.sources.sessions, r.sessions)
        self._add("trees_fast", lambda: self.sources.worktrees(False), r.worktrees)
        self._add("trees_full", lambda: self.sources.worktrees(True), r.worktrees_full)
        if self.sources.containers:
            try:
                self._known_stacks = stacks.load()
            except OSError as e:
                self.notify(f"could not load stacks: {e.strerror or e}", severity="warning", markup=False)
        # Three independent pollers: the ~2 s docker stats call never holds up the list, and one failing keeps the
        # others' data.
        for name, fetch, interval in (
            ("containers", self.sources.containers, r.containers),
            ("container_stats", self.sources.container_stats, r.container_stats),
            ("container_disk", self.sources.container_disk, r.container_disk),
        ):
            if self.sources.containers and fetch:
                self._add(name, fetch, interval)
        if self.config.jira and self.sources.sprint:
            self._add("jira", self.sources.sprint.fetch, r.jira, backoff=True, manual_cooldown=JIRA_COOLDOWN)
            if self.sources.branches:
                self._add("branches", self.sources.branches, r.worktrees_full)
            if self._swimlanes_on():
                self._add("ticket_prs", lambda: self.sources.ticket_prs.fetch(self._ticket_pr_keys()), r.reviews,
                          backoff=True, manual_cooldown=BITBUCKET_COOLDOWN)
        if self._reviews_on():
            self._add("reviews", self.sources.reviews.fetch, r.reviews, backoff=True,
                      manual_cooldown=BITBUCKET_COOLDOWN)
        if self._available_on():
            self._add("available", self.sources.available.fetch, r.available, backoff=True,
                      manual_cooldown=JIRA_COOLDOWN)
        if self.sources.needs:
            self._add("needs", self.sources.needs, r.sessions)
        for name in self.PANELS:
            self.panel(name).redraw()
        self._tick()
        self.set_interval(1.0, self._tick)
        for warning in self.config.warnings:
            self.notify(f"config: {render.clean(warning)}", severity="warning", markup=False)

    async def on_unmount(self) -> None:
        if self._ticket is not None:
            await self._ticket.drain()
        for task in self._tasks:
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        # Each client is closed on its own, so one close failing never leaves the other open.
        for client in (self.sources.jira_client, self.sources.bitbucket_client):
            if client is None:
                continue
            try:
                await client.aclose()
            except Exception as e:
                debuglog.log_exception(e)

    # ---- pollers

    def _add(self, name: str, fetch, interval: float, **kw) -> None:
        poller = Poller(name, fetch, interval, lambda snap: self._on_snapshot(name, snap), **kw)
        self._pollers[name] = poller
        self._tasks.append(asyncio.create_task(self._run_poller(name, poller)))

    async def _run_poller(self, name: str, poller: Poller) -> None:
        self._live.add(name)
        try:
            await poller.run()
        finally:
            self._live.discard(name)

    def _on_snapshot(self, name: str, snap: Snapshot) -> None:
        if name == "needs":
            if snap.data is not None:
                self._needs_raw = snap.data
            self._update_needs()
            return
        if name in self._tree_snaps:
            self._tree_snaps[name] = snap
            self._rebuild_index()
            self._tree_error = snap.error
            if name == "trees_full" and snap.data is not None:
                self._untracked = {
                    row.tree.path: row.status.untracked
                    for repo in snap.data for row in repo.rows
                    if row.status is not None and row.status.untracked is not None
                }
            keys = self._tree_keys()
            if self._tree_sel not in keys:
                self._tree_sel = keys[0] if keys else None
            self._recount()
            self.panel("worktrees").redraw()
            if snap.data is not None:
                self._fetch_new_pr_keys()
        elif name == "sessions":
            self._snaps[name] = snap
            self._rebuild_index()
            keys = self._session_keys()
            if self._session_sel not in keys:
                self._session_sel = keys[0] if keys else None
                self.panel("sprint").redraw()  # the marked row follows the selection
            self.panel("sessions").redraw()
            self._recount()
        elif name in ("jira", "branches", "ticket_prs"):
            self._snaps[name] = snap
            if name == "ticket_prs":
                self._rebuild_index()
            keys = self._sprint_keys()
            if self._selected not in keys:
                self._selected = keys[0] if keys else None
                self._redraw_links()
            self.panel("sprint").redraw()
            self.panel("sprint").retitle(time.time())
            if name == "jira":
                self._fetch_new_pr_keys()
            self._refresh_keybar()
        elif name == "reviews":
            self._snaps[name] = snap
            self._rebuild_index()
            keys = self._review_keys()
            if self._review_sel not in keys:
                self._review_sel = keys[0] if keys else None
            self.panel("reviews").redraw()
            self._refresh_keybar()
        elif name == "available":
            self._snaps[name] = snap
            keys = self._available_keys()
            if self._available_sel not in keys:
                self._available_sel = keys[0] if keys else None
            self.panel("available").redraw()
        else:
            before = self._snaps[name].data if name == "containers" else None
            self._snaps[name] = snap
            if name == "containers":
                self._rebuild_index()
                if snap.error is None and snap.data is not None:
                    self._update_stacks(snap.data)
                keys = self._ctr_keys()
                if self._ctr_sel not in keys:
                    self._ctr_sel = keys[0] if keys else None
                    self.panel("sprint").redraw()  # the marked row follows the selection
            if name == "containers" and _engine_recovered(before, snap.data):
                # The list recovers within one interval; the totals and stats would lag up to theirs.
                self._wake("container_disk", force=True)
                self._wake("container_stats", force=True)
            self.panel("containers").redraw()
        self._tick()
        if name in ("sessions", "reviews"):
            self._update_needs()

    def _rebuild_index(self) -> None:
        """Re-link tickets from the latest snapshots; redraw the sessions panel if the links changed."""
        sessions = self._snaps["sessions"].data
        reviews = self._snaps["reviews"].data
        lists = self._snaps["containers"].data or []
        index = build_index(
            self._trees().data,
            [r.session for r in sessions.rows] if sessions else None,
            [c for engine in lists if engine.error is None for c in engine.containers],
            reviews.items if reviews else None,
            self._snaps["ticket_prs"].data,
        )
        if index != self._index:
            self._index = index
            self._redraw_links()

    def _reverse_link(self) -> bool:
        """True while the sessions or containers panel is focused: its selected row, not the sprint's, is the subject."""
        focused = self.screen_stack[0].focused
        return focused is not None and focused in (self.panel("sessions"), self.panel("containers"))

    def _linked_key(self) -> str | None:
        """The ticket the markers follow: the focused sessions/containers panel's selected row's key, else the sprint
        selection's."""
        if self._reverse_link():
            if self.screen_stack[0].focused is self.panel("sessions"):
                return self._index.of_session.get(self._session_sel)
            sel = self._ctr_sel
            return self._index.of_container.get((sel[1], sel[2])) if sel and sel[0] == "ctr" else None
        return self._selected

    def _redraw_links(self) -> None:
        """Redraw every panel that shows a link marker (after the subject or the index changed)."""
        for name in ("sprint", "worktrees", "reviews", "sessions", "containers"):
            self.panel(name).redraw()

    def _linked(self, of_key: dict[str, tuple]) -> frozenset:
        """What `of_key` (one of the index's key -> rows maps) links to the selected sprint ticket; the reverse direction
        marks only the sprint row, so this is empty while sessions or containers is focused."""
        key = None if self._reverse_link() else self._linked_key()
        return frozenset(of_key.get(key, ())) if key else frozenset()

    def _linked_sprint(self) -> frozenset[str] | None:
        """The sprint row marked: the focused sessions/containers row's ticket. None (no marker column) unless one of
        those panels is focused, so the sprint table shifts on a focus change only, never while navigating."""
        if not self._reverse_link():
            return None
        key = self._linked_key()
        return frozenset({key}) if key else frozenset()

    def _update_needs(self) -> None:
        """Recount what needs the operator from the latest needs poll, sessions and reviews; seed new PRs as seen."""
        if self.sources.needs is None:
            return
        if self._seen is None:
            self._seen = needs.load_seen(self.seen_path)
        snap = self._snaps["reviews"]
        items = snap.data.items if snap.data else []
        if snap.data is not None:
            complete = snap.error is None and not snap.data.repo_errors
            self._set_seen(needs.seed(self._seen, items, prune=complete))
        raw = self._needs_raw or needs.Raw(None)
        sessions = self._snaps["sessions"].data
        found = needs.collect(raw, sessions.rows if sessions else [], items, self._seen, self.config.needs)
        if self.config.needs.bell and self._needs_primed and len(found) > len(self._needs):
            self.bell()
        self._needs_primed = self._needs_primed or self._needs_raw is not None
        if found != self._needs:
            self._needs = found
            self._refresh_keybar()

    def _set_seen(self, seen: dict[str, str]) -> None:
        """Keep and save new PR seen marks; one warning if the file can't be written (glance keeps them in memory)."""
        if seen is self._seen or seen == self._seen:
            return
        self._seen = seen
        try:
            needs.save_seen(self.seen_path, seen)
            self._seen_error = False
        except OSError as e:
            if not self._seen_error:
                self.notify(f"could not save seen PRs: {e.strerror or type(e).__name__}", severity="warning",
                            markup=False)
            self._seen_error = True

    def _mark_seen(self, item: ReviewItem) -> None:
        """The operator opened or peeked a PR: its news is read."""
        if self.sources.needs is None or self._seen is None:
            return
        self._set_seen(needs.mark(self._seen, item))
        self._update_needs()

    def action_needs(self) -> None:
        """`!`: list what needs the operator; enter goes to it (the session's tmux window, the PR in the browser)."""
        if not self._needs:
            self.notify("nothing needs you", markup=False)
            return
        listed = list(self._needs)

        def picked(index: int | None) -> None:
            if index is not None:
                self._go_to_need(listed[index])

        self.push_screen(NeedsPicker([n.label for n in listed]), picked)

    def _go_to_need(self, need: needs.Need) -> None:
        if need.kind == "session" and need.target:
            runner = self.sources.sessionops
            if runner is None or not os.environ.get("TMUX"):
                self.notify("not inside tmux: can't switch windows", markup=False)
                return
            data = self._snaps["sessions"].data
            rows = data.rows if data else []
            pid = next((r.session.pid for r in rows if r.session.session_id == need.target), None)
            if pid is None:
                self.notify(NO_WINDOW, markup=False)
                return
            self.run_worker(self._switch_window(runner, pid), exit_on_error=False)
        elif need.kind == "pr":
            data = self._snaps["reviews"].data
            item = next((i for i in (data.items if data else []) if i.url == need.target), None)
            if item is None:
                self.notify("pull request no longer listed", markup=False)
                return
            self._open_review((item.repo, item.pr_id))
        else:
            self.notify("decide held requests in the fluffle switchboard", markup=False)

    async def _switch_window(self, runner: Runner, pid: int) -> None:
        """Switch the tmux client to the window session process `pid` runs in."""
        window_id = await needs.find_window(runner, pid)
        if window_id is None:
            self.notify(NO_WINDOW, markup=False)
            return
        try:
            done = await runner(["tmux", "switch-client", "-t", window_id], 3)
        except (SourceError, OSError) as e:
            self.notify(f"tmux failed ({type(e).__name__})", severity="warning", markup=False)
            return
        if done.rc != 0:
            self.notify("that window is gone", markup=False)

    def _trees(self) -> Snapshot:
        """The freshest worktree data of the two scans, with the latest-published error.

        Tracked changes and ahead/behind come from whichever scan is newer; untracked
        counts always come from the latest full scan, so they don't flicker.
        """
        best = max(self._tree_snaps.values(), key=lambda s: s.fetched_at or 0.0)
        data = best.data
        if data is not None:
            data = [replace(repo, rows=[self._with_untracked(row) for row in repo.rows]) for repo in data]
        return Snapshot(data, best.fetched_at, self._tree_error)

    def _with_untracked(self, row: TreeRow) -> TreeRow:
        if row.status is None or row.tree.path not in self._untracked:
            return row
        return replace(row, status=replace(row.status, untracked=self._untracked[row.tree.path]))

    def _recount(self) -> None:
        sessions = self._snaps["sessions"].data
        repos = self._trees().data
        counts = session_counts(repos, [r.session for r in sessions.rows]) if sessions and repos else {}
        if counts != self._counts:
            self._counts = counts
            self.panel("worktrees").redraw()

    def _tick(self) -> None:
        now = time.time()
        for name in self.PANELS:
            self.panel(name).retitle(now)

    def _wake(self, name: str, *, force: bool = False) -> bool | None:
        """Wake one poller; None when it does not exist or has not started yet."""
        poller = self._pollers.get(name)
        if poller is None or name not in self._live:
            return None
        return poller.wake(force=force)

    # ---- panel content

    def _sprint_body(self, width: int) -> Text:
        if not self.config.jira:
            return Text(NOT_CONFIGURED, style="dim")
        snap = self._snaps["jira"]
        # Screen focus, not has_focus: Panel.on_focus redraws before Textual sets has_focus.
        selected = self._selected if self.focused is self.panel("sprint") else None
        return render.sprint_body(snap.data, snap.error, width, datetime.now(timezone.utc), selected=selected,
                                  repos=self._sprint_repos(), sort=self._sorts["sprint"], by_repo=self._sprint_by_repo,
                                  flags=self._swimlane_flags() or {}, shown=self._shown["sprint"],
                                  linked=self._linked_sprint())

    def _sprint_title(self, now: float) -> tuple[Text, bool]:
        if not self.config.jira:
            return render.title("Sprint", "not configured", Snapshot(), now), False
        snap: Snapshot[SprintView] = self._snaps["jira"]
        swimlanes = render.swimlane_tag(self._swimlane_flags()) if self._swimlanes_on() else []
        if self.config.project_repos and snap.data is not None:
            swimlanes = swimlanes + render.unmapped_tag([i for g in snap.data.groups for i in g.issues],
                                                        self._sprint_repos())
        summary = render.sprint_summary(snap.data, datetime.fromtimestamp(now, timezone.utc), self._sorts["sprint"],
                                        self._sprint_by_repo, swimlanes)
        return render.title("Sprint", summary, snap, now), snap.error is not None

    def _sprint_repos(self) -> Repos:
        """Issue key -> its resolved repo (the [project_repos] map, then a local branch, then unmapped) for every
        sprint issue, recomputed only when the issues or branches change."""
        view, branches = self._snaps["jira"].data, self._snaps["branches"].data
        if self._repo_memo and self._repo_memo[0] is view and self._repo_memo[1] is branches:
            return self._repo_memo[2]
        found: Repos = {}
        if view is not None:
            for key in dict.fromkeys(i.key for g in view.groups for i in g.issues):
                found[key] = resolve(key, self.config.project_repos, repos_for(key, branches or {}))
        self._repo_memo = (view, branches, found)
        return found

    def _swimlanes_on(self) -> bool:
        return bool(self.config.jira and self.config.sprint_flags and self.sources.ticket_prs)

    def _swimlane_keys(self) -> list[str]:
        """Every sprint issue key, sorted: what the PR poll asks Bitbucket about."""
        view: SprintView | None = self._snaps["jira"].data
        return sorted({i.key for g in view.groups for i in g.issues}) if view else []

    def _ticket_pr_keys(self) -> list[str]:
        """Sprint keys plus the key in every worktree branch (past sprints' tickets too), sorted: what the PR poll
        asks Bitbucket about."""
        keys = set(self._swimlane_keys())
        for repo in self._trees().data or []:
            for row in repo.rows:
                key = key_in_branch(row.tree.branch)
                if key:
                    keys.add(key)
        return sorted(keys)

    def _fetch_new_pr_keys(self) -> None:
        """New sprint issues and new worktree branches have no PR state until the PR poll covers their keys: fetch
        it now, once per new set of keys (a failing poll must not be re-forced on every worktree refresh)."""
        if not self._swimlanes_on():
            return
        keys = frozenset(self._ticket_pr_keys())
        found = self._snaps["ticket_prs"].data
        if (found is None or not keys <= found.keys) and keys != self._pr_keys_forced:
            self._pr_keys_forced = keys
            self._wake("ticket_prs", force=True)

    def _swimlane_flags(self) -> dict[str, Flag] | None:
        """Issue key -> suggested move; None when the PR state is unknown (the last PR poll failed). Before the first
        PR poll lands, or with the check off, nothing is flagged."""
        if not self._swimlanes_on():
            return {}
        view: SprintView | None = self._snaps["jira"].data
        snap = self._snaps["ticket_prs"]
        if snap.error is not None:
            return None
        if view is None or snap.data is None:
            return {}
        issues = [i for g in view.groups for i in g.issues]
        # "Has a local branch", not the resolved repo: a mapped project says nothing about a branch existing.
        with_branch = {key for key, found in self._sprint_repos().items() if found.branches}
        return swimlane_flags(issues, snap.data, with_branch, self.config.sprint_flags)

    def _sprint_keys(self) -> list[str]:
        """Sprint issue keys in the order the panel shows them."""
        return ordered_keys(self._snaps["jira"].data, self._sprint_repos(), self._sorts["sprint"], self._sprint_by_repo,
                            datetime.now(timezone.utc))

    def _sort_columns(self, pane: str):
        if pane == "sprint":
            return sprint_columns({}, datetime.now(timezone.utc))
        return render.REVIEW_COLUMNS if pane == "reviews" else render.AVAILABLE_COLUMNS

    def move_sort(self, pane: str, step: int) -> None:
        """←/→ on a sortable pane: sort by the next column drawn to the left or right."""
        self._sorts[pane] = self._sort_columns(pane).moved(self._sorts[pane], self._shown[pane], step)
        self._sort_changed(pane)

    def flip_sort(self, pane: str) -> None:
        """`s` on a sortable pane: flip the sort column between ascending and descending."""
        self._sorts[pane] = flipped(self._sorts[pane])
        self._sort_changed(pane)

    def _sort_changed(self, pane: str) -> None:
        panel = self.panel(pane)
        panel.redraw()
        panel.retitle(time.time())

    def toggle_sprint_group(self) -> None:
        """`g` on the sprint panel: group its issues by repo, or stop."""
        self._sprint_by_repo = not self._sprint_by_repo
        self._sprint_mode_changed()

    def _sprint_mode_changed(self) -> None:
        panel = self.panel("sprint")
        panel.redraw()
        panel.retitle(time.time())

    def _reviews_on(self) -> bool:
        return bool(self.config.reviews and self.sources.reviews)

    def _available_on(self) -> bool:
        return bool(self.config.jira and self.sources.available)

    def _review_keys(self) -> list[tuple[str, int]]:
        """Review keys in the order the panel shows them (sort and grouping applied)."""
        order = render.review_order(self._snaps["reviews"].data, self._sorts["reviews"], self._review_grouped)
        return [(i.repo, i.pr_id) for i in order]

    def _review_index(self) -> int | None:
        keys = self._review_keys()
        return keys.index(self._review_sel) if self._review_sel in keys else None

    def _reviews_body(self, width: int) -> Text:
        if not self._reviews_on():
            self._review_rows = []
            return Text(NOT_CONFIGURED, style="dim")
        snap = self._snaps["reviews"]
        # Screen focus, not has_focus: Panel.on_focus redraws before Textual sets has_focus.
        selected = self._review_index() if self.focused is self.panel("reviews") else None
        # One entry per body line under the header: a PR's key, or None for a group name.
        layout = render.review_layout(snap.data, self._sorts["reviews"], self._review_grouped)
        self._review_rows = [None if isinstance(r, str) else (r.repo, r.pr_id) for r in layout]
        # An error puts a one-line reason above the rows; any rows put the column header above them.
        self._review_row0 = (1 if snap.error else 0) + (1 if self._review_rows else 0)
        return render.reviews_body(snap.data, snap.error, width, datetime.now(timezone.utc),
                                   self.config.reviews.stale_days, selected=selected, sort=self._sorts["reviews"],
                                   grouped=self._review_grouped, shown=self._shown["reviews"],
                                   linked=self._linked(self._index.reviews))

    def _reviews_title(self, now: float) -> tuple[Text, bool]:
        if not self._reviews_on():
            return render.title("Reviews", "not configured", Snapshot(), now), False
        snap: Snapshot[ReviewsView] = self._snaps["reviews"]
        summary = render.reviews_summary(snap.data, self._sorts["reviews"], self._review_grouped)
        text = render.title("Reviews", summary, snap, now)
        # PRs of the operator's with no reviewers at all: the count is loud in the title too.
        text.highlight_regex(r"⚠ \d+ without reviewers", render.NO_REVIEWERS_STYLE)
        return text, snap.error is not None

    def toggle_reviews_group(self) -> None:
        """`g` on the reviews panel: group into "mine" and "assigned to me", or stop."""
        self._review_grouped = not self._review_grouped
        self._reviews_mode_changed()

    def _reviews_mode_changed(self) -> None:
        panel = self.panel("reviews")
        panel.redraw()
        panel.retitle(time.time())

    def _available_off(self) -> bool:
        """Off in config: no Jira, or no available_jql and no default project (the source says so once)."""
        snap = self._snaps["available"]
        return not self._available_on() or (snap.data is None and snap.error == NOT_CONFIGURED)

    def _available_keys(self) -> list[str]:
        data: AvailableView | None = self._snaps["available"].data
        return [i.key for i in render.available_order(data, self._sorts["available"])]

    def _available_body(self, width: int) -> Text:
        if self._available_off():
            return Text(NOT_CONFIGURED, style="dim")
        snap = self._snaps["available"]
        keys = self._available_keys()
        selected = None
        # Screen focus, not has_focus: Panel.on_focus redraws before Textual sets has_focus.
        if self.focused is self.panel("available") and self._available_sel in keys:
            selected = keys.index(self._available_sel)
        return render.available_body(snap.data, snap.error, width, datetime.now(timezone.utc), selected=selected,
                                     sort=self._sorts["available"], shown=self._shown["available"])

    def _available_title(self, now: float) -> tuple[Text, bool]:
        if self._available_off():
            return render.title("Available", "not configured", Snapshot(), now), False
        snap: Snapshot[AvailableView] = self._snaps["available"]
        return render.title("Available", render.available_summary(snap.data, self._sorts["available"]), snap, now), snap.error is not None

    def _session_keys(self) -> list[str]:
        data: SessionsView | None = self._snaps["sessions"].data
        return [r.session.session_id for r in data.rows] if data else []

    def selected_session(self) -> Session | None:
        data: SessionsView | None = self._snaps["sessions"].data
        rows = data.rows if data else []
        return next((r.session for r in rows if r.session.session_id == self._session_sel), None)

    def _sessions_body(self, width: int) -> Text:
        snap = self._snaps["sessions"]
        # Screen focus, not has_focus: Panel.on_focus redraws before Textual sets has_focus.
        selected = self._session_sel if self.focused is self.panel("sessions") else None
        return render.sessions_body(snap.data, snap.error, width, time.time(), selected=selected,
                                    tickets=self._index.of_session, linked=self._linked(self._index.sessions))

    def _sessions_title(self, now: float) -> tuple[Text, bool]:
        snap = self._snaps["sessions"]
        return render.title("Sessions", render.sessions_summary(snap.data), snap, now), snap.error is not None

    def _tree_keys(self) -> list[str]:
        return [repo.repo for repo in self._trees().data or []]

    def selected_repo(self) -> RepoTrees | None:
        return next((repo for repo in self._trees().data or [] if repo.repo == self._tree_sel), None)

    def _trees_body(self, width: int) -> Text:
        snap = self._trees()
        # Screen focus, not has_focus: Panel.on_focus redraws before Textual sets has_focus.
        selected = self._tree_sel if self.focused is self.panel("worktrees") else None
        return render.worktrees_body(snap.data, self._counts, snap.error, width, selected=selected,
                                     linked=self._linked(self._index.worktrees))

    def _trees_title(self, now: float) -> tuple[Text, bool]:
        snap = self._trees()
        return render.title("Worktrees", render.worktrees_summary(snap.data), snap, now), snap.error is not None

    def _containers_error(self) -> str | None:
        """The first poller error, named by poller (the list's is unnamed)."""
        for name, label in zip(CONTAINER_POLLERS, ("", "stats: ", "disk: ")):
            if error := self._snaps[name].error:
                return label + error
        return None

    def _containers_body(self, width: int) -> Text:
        if not self.sources.containers:
            return Text("disabled in config", style="dim")
        lists = self._snaps["containers"].data
        disk = self._snaps["container_disk"].data
        return render.containers_body(
            lists,
            self._snaps["container_stats"].data,
            disk[0] if disk else None,
            disk[1] if disk else None,
            self.config.containers,
            self._containers_error(),
            width,
            # The base screen's focus, so the row stays highlighted under a confirm.
            selected=self._ctr_sel if self.screen_stack[0].focused is self.panel("containers") else None,
            down=self._down,
            linked=self._linked(self._index.containers),
        )

    def _containers_title(self, now: float) -> tuple[Text, bool]:
        if not self.sources.containers:
            return render.title("Containers", "disabled", Snapshot(), now), False
        snap = self._snaps["containers"]
        error = self._containers_error()
        if error is None and snap.data:
            # An engine failure flags the panel too, unless the engine is simply off (not running, machine stopped,
            # not installed): the totals line already says so, and a permanent flag would teach the operator to
            # ignore it.
            error = next((e.error for e in snap.data if e.error and not engine_off(e.error)), None)
        shown = Snapshot(snap.data, snap.fetched_at, error)
        return render.title("Containers", render.containers_summary(snap.data), shown, now), error is not None

    # ---- actions

    def action_zoom(self, name: str) -> None:
        self._zoom = name
        self._apply_layout()
        if name:
            self.panel(name).focus()
        self.call_after_refresh(self._refresh_keybar)

    def _focused_panel(self) -> Panel | None:
        node = self.focused
        while node is not None and not isinstance(node, Panel):
            node = node.parent
        return node

    def action_refresh_focused(self) -> None:
        panel = self._focused_panel()
        if panel is None:
            self.notify("focus a panel with tab first", markup=False)
            return
        for name in self.WAKES[panel.panel_name]:
            if self._wake(name) is False and name in COOLDOWNS:
                self.notify(COOLDOWNS[name], severity="warning", markup=False)

    def action_refresh_all(self) -> None:
        notices = []
        for name in list(self._pollers):
            if self._wake(name) is False and name in COOLDOWNS and COOLDOWNS[name] not in notices:
                notices.append(COOLDOWNS[name])
        for notice in notices:
            self.notify(notice, severity="warning", markup=False)

    def action_new_ticket(self) -> None:
        client = self.sources.jira_client
        if not self.config.jira or client is None:
            self.notify("jira not configured", markup=False)
            return
        self.run_worker(self._ticket_flow().start(), group="ticket", exit_on_error=False)

    def _ticket_flow(self) -> TicketFlow:
        """The ticket flow, built once. A create forces a Jira refresh past the manual cooldown."""
        if self._ticket is None:
            sprint = self.sources.sprint
            self._ticket = TicketFlow(
                self, self.sources.jira_client, self.config.jira,
                lambda: list(sprint.latest_sprints) if sprint else [],
                dry_run=self.dry_run,
                sprint_field=getattr(sprint, "_field", None),  # SprintSource's cached field id
                on_created=lambda: self._wake("jira", force=True),
            )
        return self._ticket

    def action_help(self) -> None:
        self.notify(HELP, title="glance keys", timeout=10, markup=False)

    def move_selection(self, step: int, panel: str = "sprint") -> None:
        """Move a panel's selection (sprint, reviews, available or worktrees) up or down one row."""
        if panel == "worktrees":
            self._move_tree_selection(step)
            return
        if panel == "sessions":
            self._move_session_selection(step)
            return
        if panel == "containers":
            self._move_ctr_selection(step)
            return
        if panel == "reviews":
            keys, current = self._review_keys(), self._review_sel
        elif panel == "available":
            keys, current = self._available_keys(), self._available_sel
        else:
            keys = self._sprint_keys()
            current = self._selected
        if not keys:
            return
        at = keys.index(current) if current in keys else 0
        chosen = keys[max(0, min(len(keys) - 1, at + step))]
        if panel == "reviews":
            self._review_sel = chosen
        elif panel == "available":
            self._available_sel = chosen
        else:
            self._selected = chosen
        self._refresh_keybar()
        widget = self.panel(panel)
        widget.redraw()
        if panel == "sprint":
            self._redraw_links()
        if panel in ("reviews", "available"):
            # One body line per row, under the column header and, when there is an error, a one-line reason.
            # (Sprint's group headers break that mapping, so it keeps its v1 behaviour.) Reviews' group names are
            # lines too: the redraw above recorded where each PR landed.
            snap = self._snaps[panel]
            at = keys.index(chosen)
            if panel == "reviews" and chosen in self._review_rows:
                line = self._review_row0 + self._review_rows.index(chosen)
            else:
                line = at + 1 + (1 if snap.error else 0)
            # The first row scrolls back to the top, so its column header (and first group name) shows too.
            self._scroll_into_view(widget, line if at else 0)

    def _move_tree_selection(self, step: int) -> None:
        keys = self._tree_keys()
        if not keys:
            return
        at = keys.index(self._tree_sel) if self._tree_sel in keys else 0
        self._tree_sel = keys[max(0, min(len(keys) - 1, at + step))]
        widget = self.panel("worktrees")
        widget.redraw()
        snap = self._trees()
        line = render.worktrees_header_line(snap.data or [], self._tree_sel, snap.error)
        if line is not None and self._tree_sel == keys[0]:
            line = 0  # the first repo scrolls back to the top, so the column header shows too
        if line is not None:
            self._scroll_into_view(widget, line)

    def _move_session_selection(self, step: int) -> None:
        keys = self._session_keys()
        if not keys:
            return
        at = keys.index(self._session_sel) if self._session_sel in keys else 0
        self._session_sel = keys[max(0, min(len(keys) - 1, at + step))]
        widget = self.panel("sessions")
        widget.redraw()
        self.panel("sprint").redraw()
        snap = self._snaps["sessions"]
        line = render.sessions_row_line(snap.data, snap.error, self._session_sel)
        if line is not None:
            # The first row scrolls back to the top, so the column header (and fluffle note) show too.
            self._scroll_into_view(widget, 0 if self._session_sel == keys[0] else line)

    def action_session(self, kind: str) -> None:
        """enter / x on the sessions panel: go to the selected session, or kill it after a confirm."""
        runner = self.sources.sessionops
        if runner is None:
            self.notify("session actions unavailable", markup=False)
            return
        session = self.selected_session()
        if session is None:
            self.notify("no session selected", markup=False)
            return
        if self._session_running:
            self.notify("session action busy", markup=False)
            return
        self._session_running = True
        self.run_worker(self._session_job(kind, runner, session), group="session", exit_on_error=False)

    async def _session_job(self, kind: str, runner: Runner, session: Session) -> None:
        try:
            if kind == "go":
                notice = await sessionops.go_to(runner, session, bool(os.environ.get("TMUX")))
            else:
                if not await self._confirmed(ConfirmScreen("kill session", self._kill_body(session),
                                                           enter_confirms=False)):
                    return
                notice = await sessionops.kill(runner, session, self.kill)
                self._wake("sessions", force=True)
            self.notify(notice, markup=False)
        except sessionops.SessionOpError as e:
            self.notify(str(e), severity="warning", markup=False)
        except Exception as e:
            debuglog.log_exception(e)
            self.notify(f"internal error: {type(e).__name__}", severity="warning", markup=False)
        finally:
            self._session_running = False

    @staticmethod
    def _kill_body(session: Session) -> str:
        action = (f"claude stop {sessionops.ref(session)}" if session.kind == "background"
                  else f"SIGTERM to pid {session.pid}")
        return "\n".join([
            f"end {sessionops.label(session)}?",
            "",
            f"{session.kind or 'session'} · {render.tilde(render.clean(session.cwd))}",
            action,
        ])

    # ---- session launch (t / c / a / v on sprint, reviews and available)

    def action_launch(self, kind: str, pane: str) -> None:
        """Start a Claude session on the selected row in a new tmux pane, after a confirm."""
        runner = self.sources.sessionops
        if runner is None:
            self.notify("session launch unavailable", markup=False)
            return
        own_pane = os.environ.get("TMUX_PANE")
        if not os.environ.get("TMUX") or not own_pane:
            self.notify("not inside tmux: can't start a session pane", markup=False)
            return
        if self._launch_running:
            self.notify("session launch busy", markup=False)
            return
        try:
            first, cwd, why, name = self._launch_target(kind, pane)
        except launch.LaunchError as e:
            self.notify(str(e), severity="warning", markup=False)
            return
        modes = launch.load_modes()
        for problem in modes.problems[:3]:
            self.notify(f"launch modes: {problem}", severity="warning", markup=False)
        self._launch_running = True
        self.run_worker(self._launch_job(runner, own_pane, first, cwd, why, name, modes),
                        group="launch", exit_on_error=False)

    def _launch_target(self, kind: str, pane: str) -> tuple[str, str | None, str, str]:
        """(first prompt, cwd, why that cwd, new-window name) for the selected row; LaunchError when it can't.

        cwd: the one repo with a branch for the issue, else the local clone of its [project_repos] repo, else None
        (the launch mode's own default directory)."""
        if pane == "reviews":
            return self._review_launch_target(kind)
        key = self._available_sel if pane == "available" else self._selected
        if not key:
            raise launch.LaunchError("no issue selected")
        first = launch.prompt(kind, key, self.config.launch.prompts)
        branches = self._snaps["branches"].data or {}
        repos = tuple(r for r in repo_paths_for(key, branches) if os.path.isdir(r))
        if len(repos) == 1:
            return first, repos[0], f"the one repo with a branch for {key}", key
        why = f"{len(repos)} repos have a branch for {key}" if repos else f"no local branch for {key}"
        mapped = self.config.project_repos.get(project_of(key))
        if mapped:
            clones = [r for r in branches if Path(r).name == mapped and os.path.isdir(r)]
            if len(clones) == 1:
                return first, clones[0], f"{why}; {project_of(key)} maps to {mapped}", key
            why += f"; {project_of(key)} maps to {mapped}, " + \
                ("which is not checked out here" if not clones else f"found in {len(clones)} places")
        return first, None, f"{why}; the skill picks the repo", key

    def _review_launch_target(self, kind: str) -> tuple[str, str | None, str, str]:
        cfg = self.config.reviews
        data: ReviewsView | None = self._snaps["reviews"].data
        item = next((i for i in (data.items if data else []) if (i.repo, i.pr_id) == self._review_sel), None)
        if cfg is None or item is None:
            raise launch.LaunchError("no pull request selected")
        if kind == "assist":
            if not item.authored:
                raise launch.LaunchError("pr-assist is for your own pull requests")
            key = launch.key_of(item.branch, item.title)
            if key is None:
                raise launch.LaunchError("no ticket key in this pull request's branch or title")
            first, name = launch.prompt("assist", key, self.config.launch.prompts), key
        else:
            url = safe_pr_url(item.url, cfg.workspace, item.repo, item.pr_id)
            if url is None:
                raise launch.LaunchError(REFUSED)  # never echo the refused URL
            first, name = launch.prompt("review", url, self.config.launch.prompts), f"{item.repo}#{item.pr_id}"
        clones = [r for r in (self._snaps["branches"].data or {})
                  if Path(r).name.lower() == item.repo.lower() and os.path.isdir(r)]
        if len(clones) == 1:
            return first, clones[0], f"the local clone of {item.repo}", name
        why = f"{len(clones)} local clones of {item.repo}" if clones else f"no local clone of {item.repo}"
        return first, None, why, name

    async def _launch_job(self, runner: Runner, own_pane: str, first: str, cwd: str | None, why: str, name: str,
                          modes: launch.ModeSet) -> None:
        """Confirm, then start the session. `cwd` None: the session starts in the chosen mode's root."""
        try:
            where = await launch.placement(runner, own_pane, os.getpid())
            shell = os.environ.get("SHELL")
            preview = await launch.check_trust(cwd, dry_run=True)

            def body(m: launch.Mode) -> str:
                return "\n".join([
                    "start a claude session?",
                    "",
                    first,
                    f"mode: {m.name}",
                    f"where: {where.describe(name)}",
                    f"cwd: {launch.cwd_label(m, cwd)}  ({why})",
                    f"trust: {launch.trust_label(preview)}",
                    "",
                    shlex.join(launch.command(shell, m, cwd, first)),
                ])

            mode = await self.push_screen_wait(LaunchConfirmScreen("start session", body, modes.modes, modes.default))
            if mode is None:
                self.notify("cancelled", markup=False)
                return
            if await launch.placement(runner, own_pane, os.getpid()) != where:
                self.notify("tmux windows changed since the confirm; press the key again", severity="warning",
                            markup=False)
                return
            argv = launch.command(shell, mode, cwd, first)
            trusted = await launch.check_trust(cwd, dry_run=False)
            notice = await launch.launch(runner, where, cwd, argv, name, mode)
            self.notify(f"{notice} · trust: {launch.trust_label(trusted)}", markup=False,
                        severity="information" if trusted is not None and trusted.ok else "warning")
            self._wake("sessions", force=True)
        except (launch.LaunchError, sessionops.SessionOpError) as e:
            self.notify(str(e), severity="warning", markup=False)
        except Exception as e:
            debuglog.log_exception(e)
            self.notify(f"internal error: {type(e).__name__}", severity="warning", markup=False)
        finally:
            self._launch_running = False

    # ---- jira transition (m on sprint): move the selected issue to another status

    def action_transition(self) -> None:
        """`m` on the sprint panel: pick one of the issue's Jira transitions, confirm, then run it."""
        client = self.sources.jira_client
        if not self.config.jira or client is None:
            self.notify("jira not configured", markup=False)
            return
        view: SprintView | None = self._snaps["jira"].data
        key = self._selected
        issue = next((i for g in (view.groups if view else []) for i in g.issues if i.key == key), None)
        if issue is None or not KEY_RE.fullmatch(issue.key):
            self.notify("no issue selected", markup=False)
            return
        if self._transition_running:
            self.notify("a status change is already running", markup=False)
            return
        flag = (self._swimlane_flags() or {}).get(issue.key)
        suggested = flag.target if flag is not None and flag.target != UNSURE else None
        self._transition_running = True
        self.run_worker(self._transition_job(client, issue.key, issue.status, suggested), group="transition",
                        exit_on_error=False)

    async def _transition_job(self, client: JiraClient, key: str, current: str, suggested: str | None) -> None:
        try:
            options = transitions.parse(await client.transitions(key))
            if not options:
                self.notify(transitions.NO_TRANSITIONS.format(key=key), severity="warning", markup=False)
                return
            start = transitions.preselect(options, suggested)
            chosen = await self.push_screen_wait(transitions.TransitionPicker(key, current, options, start))
            if chosen is None:
                return
            if chosen.blocked:
                self.notify(f"{key} → {chosen.to}: {chosen.blocked}", severity="warning", markup=False)
                return
            body = transitions.confirm_body(key, current, chosen)
            if not await self._confirmed(ConfirmScreen("move issue", body, enter_confirms=False)):
                return
            if self.dry_run:
                self.notify(f"dry run: would move {key} to {chosen.to}", markup=False)
                return
            await client.transition(key, chosen.id)
            self.notify(f"moved {key}: {render.clean(current)} → {chosen.to}", markup=False)
            for name in self.WAKES["sprint"]:  # the sprint and the swimlane flags read the new status
                self._wake(name, force=True)
        except JiraError as e:
            text = transitions.DENIED if e.status == 403 else str(e)
            self.notify(f"jira: {text}", severity="warning", markup=False)
        except Exception as e:
            debuglog.log_exception(e)
            self.notify(f"internal error: {type(e).__name__}", severity="warning", markup=False)
        finally:
            self._transition_running = False

    def action_git(self, kind: str) -> None:
        """c/p/P/g on the worktrees panel: checkout, pull, push or clean on the selected repo, one action at a time."""
        runner = self.sources.git
        if runner is None:
            self.notify("git actions unavailable", markup=False)
            return
        repo = self.selected_repo()
        if repo is None:
            self.notify("select a repo first", markup=False)
            return
        if self._action_running is not None:
            self.notify(f"busy: {self._action_running}", markup=False)
            return
        job = _GitJob(kind, runner, repo, os.path.basename(os.path.normpath(repo.repo)))
        self._action_running = job.name
        self._git_label = f"git {kind} {job.name}"
        self._git_worker = self.run_worker(self._git_job(job), group="git", exit_on_error=False)

    async def _git_job(self, job: "_GitJob") -> None:
        try:
            step = {"checkout": self._git_checkout, "pull": self._git_pull, "push": self._git_push,
                    "clean": self._git_clean}[job.kind]
            await step(job)
        except GitFailed as e:
            self.push_screen(ErrorScreen(f"{job.kind} failed", e.text))
        except Exception as e:
            debuglog.log_exception(e)
            self.notify(f"internal error: {type(e).__name__}", severity="warning", markup=False)
        finally:
            self._action_running = None
            if job.ran:
                # Checkout and clean change local branches, so the sprint panel's branch poller is woken too.
                self._wake("trees_full", force=True)
                self._wake("branches", force=True)

    def _git_done(self, job: "_GitJob", line: str, extra: str = "") -> None:
        self.notify(f"{job.name}: {line or f'{job.kind} done'}{extra}", markup=False)

    async def _git_pull(self, job: "_GitJob") -> None:
        path = gitops.main_checkout(job.repo)
        self.notify(f"pulling {job.name}…", markup=False)
        job.ran = True
        self._git_done(job, await gitops.pull(job.runner, path))

    async def _confirmed(self, screen: ConfirmScreen) -> bool:
        if await self.push_screen_wait(screen):
            return True
        self.notify("cancelled", markup=False)
        return False

    async def _git_push(self, job: "_GitJob") -> None:
        path = gitops.main_checkout(job.repo)
        plan = await gitops.plan_push(job.runner, path)
        body = f"{plan.describe()}\n\ngit {' '.join(plan.command())}"
        renamed = plan.remote_branch != plan.branch
        if renamed:
            # e.g. `git switch -c feat origin/main`: the push lands on main, so Enter alone must not confirm it.
            body = (f"warning: upstream is {plan.remote}/{plan.remote_branch}, not {plan.remote}/{plan.branch}. "
                    f"plain git push would refuse this.\n\n{body}")
        if not await self._confirmed(ConfirmScreen("push", body, enter_confirms=not renamed)):
            return
        self.notify(f"pushing {job.name}…", markup=False)
        job.ran = True
        self._git_done(job, await gitops.push(job.runner, path, plan))

    async def _git_checkout(self, job: "_GitJob") -> None:
        path = gitops.main_checkout(job.repo)
        choices = await gitops.branch_choices(job.runner, path)
        choice = await self.push_screen_wait(BranchPicker(f"checkout in {job.name}", choices))
        if choice is None:
            return
        stashed: str | None = None
        files = await gitops.dirty_files(job.runner, path)
        if files:
            answer = await self.push_screen_wait(DirtyChoiceScreen(job.name, files, choice.name))
            if answer == "stash":
                job.ran = True
                stashed = await gitops.stash(job.runner, path, choice.name)
            elif answer == "reset":
                body = (f"discard changes to these {len(files)} files? This cannot be undone.\n\n"
                        + "\n".join(files))
                if not await self._confirmed(ConfirmScreen("discard changes", body, enter_confirms=False)):
                    return
                # The list was read before two human-paced modals; discard only if it is still what was shown.
                if set(await gitops.dirty_files(job.runner, path)) != set(files):
                    raise GitFailed("the uncommitted changes changed while you were deciding; nothing was discarded. "
                                    "Try again.")
                job.ran = True
                await gitops.reset_hard(job.runner, path)
            elif answer != "carry":
                self.notify("cancelled", markup=False)
                return
        self.notify(f"switching {job.name} to {choice.name}…", markup=False)
        job.ran = True
        try:
            line = await gitops.checkout(job.runner, path, choice)
        except GitFailed as e:
            if stashed is None:
                raise
            raise GitFailed(f'{e.text}\n\nyour changes were stashed as "{stashed}" (see git stash list); '
                            "they are not lost.", e.rc) from e
        self._git_done(job, line, f" · stashed: {stashed}" if stashed else "")

    async def _git_clean(self, job: "_GitJob") -> None:
        self.notify(f"fetching {job.name}…", markup=False)
        job.ran = True  # fetch --prune updates the remote refs
        plan = await gitops.plan_clean(job.runner, job.repo.repo)
        skipped = [f"{name}  skipped: {reason}" for name, reason in plan.skipped]
        if not plan.delete:
            self.notify("\n".join([f"nothing to clean in {job.name}", *skipped]), markup=False)
            return
        count = len(plan.delete)
        body = "\n".join([f"delete {count} branch{'' if count == 1 else 'es'} in {job.name}?", "",
                          *(branch.describe() for branch in plan.delete), *skipped])
        if not await self._confirmed(ConfirmScreen("gitclean", body, enter_confirms=False)):
            return
        failures = await gitops.clean(job.runner, job.repo.repo, plan.delete)
        deleted = count - len(failures)
        if deleted:
            self.notify(f"deleted {deleted} branch{'' if deleted == 1 else 'es'} in {job.name}", markup=False)
        if failures:
            self.push_screen(ErrorScreen(f"{job.kind} failed", "\n".join(failures)))

    # ---- done-ticket cleanup (G on worktrees)

    CLEANUP_TITLE = "clean up merged"
    CLEANUP_GIT_CONCURRENCY = 8  # the worktrees scan's bound
    CLEANUP_IGNORED_SHOWN = 3  # ignored paths named per worktree besides `.claude/` and `.env*`, before "+N more"

    def action_cleanup(self) -> None:
        """G on the worktrees panel: for merged tickets, remove their wt-serve containers, kill their idle sessions
        and remove their worktrees, after a picker and one confirm. Unknown PR state or an unloaded list offers
        nothing; ticketclean skips or blocks anything unsafe."""
        if self.sources.git is None:
            self.notify("git actions unavailable", markup=False)
            return
        if self._action_running is not None:
            self.notify(f"busy: {self._action_running}", markup=False)
            return
        found = self._cleanup_inputs()
        if isinstance(found, str):
            self.notify(found, markup=False)
            return
        self._action_running = self.CLEANUP_TITLE
        self.call_after_refresh(self._refresh_keybar)
        self._start_action(self._cleanup_job(*found))

    def _cleanup_inputs(self) -> "str | tuple[dict[str, list[tuple[str, str]]], TicketPrs, list[RepoTrees]]":
        """(candidates, PRs, repos) for a cleanup, or why there is none. Every list a plan reads must be loaded."""
        if not self._swimlanes_on():
            return "needs the PR check ([sprint_flags]) on"
        prs = self._snaps["ticket_prs"]
        if prs.error:
            return f"PR state unknown: {prs.error}"
        if prs.data is None:
            return "PR state not loaded yet"
        trees = self._trees()
        if trees.error:
            return f"worktree list unknown: {trees.error}"
        repos = trees.data
        if repos is None:
            return "worktrees not loaded yet"
        sessions = self._snaps["sessions"]
        if sessions.error:
            return f"session list unavailable: {sessions.error}"
        if sessions.data is None:
            return "sessions not loaded yet"
        if self.sources.containers and self._snaps["containers"].data is None:
            return "containers not loaded yet"
        cands = ticketclean.candidates(self._index, prs.data, repos)
        if not cands:
            return "no merged tickets with worktrees"
        return cands, prs.data, repos

    async def _cleanup_job(self, cands: dict[str, list[tuple[str, str]]], prs: TicketPrs,
                           repos: list[RepoTrees]) -> None:
        ran: list[bool] = []
        try:
            await self._guard_action(self._cleanup_steps(cands, prs, repos, ran))
        finally:
            if ran:
                for name in ("trees_full", "sessions", *CONTAINER_POLLERS):
                    self._wake(name, force=True)

    async def _cleanup_statuses(self, paths: list[str]) -> dict[str, ticketclean.WorktreeStatus]:
        sem = asyncio.Semaphore(self.CLEANUP_GIT_CONCURRENCY)

        async def one(path: str) -> tuple[str, ticketclean.WorktreeStatus]:
            async with sem:
                return path, await gitops.worktree_status(self.sources.git, path)

        return dict(await asyncio.gather(*(one(path) for path in paths)))

    def _cleanup_plan(self, cands: dict[str, list[tuple[str, str]]], statuses: dict[str, ticketclean.WorktreeStatus],
                      prs: TicketPrs, repos: list[RepoTrees]) -> list[ticketclean.TicketPlan]:
        """ticketclean.plan over the latest sessions and containers. While either list is unknown (a poll error, or
        an engine whose list failed), a wt-serve container or a session in a worktree could be missing from the plan,
        so every worktree step is blocked; container and session steps stay as planned."""
        sessions = self._snaps["sessions"].data
        lists = self._snaps["containers"].data or []
        plans = ticketclean.plan(
            cands, statuses, self._index,
            [row.session for row in sessions.rows] if sessions else [],
            [c for engine in lists if engine.error is None for c in engine.containers],
            prs, repos,
        )
        unknown = self._cleanup_unknown()
        if unknown is None:
            return plans
        return [replace(plan, steps=tuple(
            replace(step, blocked=unknown) if step.kind == "worktree" and step.blocked is None else step
            for step in plan.steps
        )) for plan in plans]

    def _cleanup_unknown(self) -> str | None:
        """Why the sessions or containers in a worktree can't be known right now, or None."""
        sessions = self._snaps["sessions"]
        if sessions.error or sessions.data is None:
            return f"session list unknown: {sessions.error or 'not loaded'}"
        if not self.sources.containers:
            return None
        containers = self._snaps["containers"]
        if containers.error or containers.data is None:
            return f"container list unknown ({containers.error or 'not loaded'})"
        failed = next((engine for engine in containers.data if engine.error), None)
        if failed is not None:
            return f"container list unknown ({failed.engine}: {failed.error})"
        return None

    async def _cleanup_steps(self, cands: dict[str, list[tuple[str, str]]], prs: TicketPrs, repos: list[RepoTrees],
                             ran: list[bool]) -> None:
        statuses = await self._cleanup_statuses([path for trees in cands.values() for _, path in trees])
        plans = self._cleanup_plan(cands, statuses, prs, repos)
        chosen = await self.push_screen_wait(CleanupPicker(plans))
        if chosen is None:
            self.notify("cancelled", markup=False)
            return
        if not chosen:
            self.notify("nothing ticked; nothing cleaned", markup=False)
            return
        if not await self._confirmed(ConfirmScreen("clean up", self._cleanup_body(chosen), enter_confirms=False)):
            return
        ran.append(True)
        planned = {plan.key: plan for plan in plans}
        outcomes: Counter[str] = Counter()
        finished = False
        try:
            for ticket in chosen:
                outcomes[await self._cleanup_ticket(ticket, planned[ticket.key], cands[ticket.key], prs, repos)] += 1
            finished = True
        finally:
            # Also after an unexpected error, so the tickets already handled are reported.
            cleaned = outcomes["cleaned"]
            parts = [f"cleaned {cleaned} ticket{'' if cleaned == 1 else 's'}"]
            parts += [f"{outcomes[word]} {word}" for word in ("partly cleaned", "failed", "skipped") if outcomes[word]]
            if not finished:
                left = len(chosen) - sum(outcomes.values())
                parts.append(f"stopped with {left} not done")
            self.notify(" · ".join(parts), markup=False)

    def _cleanup_body(self, chosen: list[ticketclean.TicketPlan]) -> str:
        """Exactly the ticked steps' commands per ticket, and what each worktree's removal also deletes."""
        count = len(chosen)
        lines = [f"clean up {count} merged ticket{'' if count == 1 else 's'}? branches are kept; nothing is forced."]
        for ticket in chosen:
            lines += ["", f"{ticket.key} · {ticket.pr}" if ticket.pr else ticket.key]
            lines += [f"  {step.argv_text}" for step in ticket.steps]
            for path, paths in ticket.ignored.items():
                lines.append(f"  also deleted from {os.path.basename(path)}: {self._ignored_text(paths)}")
        if not self.sources.containers and any(s.kind == "worktree" for t in chosen for s in t.steps):
            lines += ["", "⚠ containers not checked (containers off)"]
        return "\n".join(lines)

    def _ignored_text(self, paths: tuple[str, ...]) -> str:
        """`.claude/` and `.env*` paths first, each marked ⚠ and always named; the rest summarized."""
        ordered = ticketclean.ordered_ignored(paths)
        precious = [p for p in ordered if any(part == ".claude" or part.startswith(".env") for part in p.split("/"))]
        rest = [p for p in ordered if p not in precious]
        shown = [f"⚠ {p}" for p in precious] + rest[:self.CLEANUP_IGNORED_SHOWN]
        more = len(rest) - self.CLEANUP_IGNORED_SHOWN
        return ", ".join(shown) + (f" … +{more} more" if more > 0 else "")

    @staticmethod
    def _step_id(step: ticketclean.Step) -> tuple:
        ref = step.ref
        if step.kind == "container":
            return step.kind, ref.engine, ref.id
        if step.kind == "session":
            return step.kind, ref.session_id, ref.pid
        return step.kind, ref

    async def _cleanup_ticket(self, ticket: ticketclean.TicketPlan, original: ticketclean.TicketPlan,
                              trees: list[tuple[str, str]], prs: TicketPrs, repos: list[RepoTrees]) -> str:
        """Re-check one ticket against fresh worktree status and the latest sessions and containers, then run its
        steps in order. A failed step stops the ticket. Returns "cleaned"; "partly cleaned" when some steps ran but
        not all; else "failed" (a step failed) or "skipped"."""
        statuses = await self._cleanup_statuses([path for _, path in trees])
        latest = self._trees()
        if latest.error:
            # A worktree made since the list could sit inside one of these, with a session in it.
            self.notify(f"{ticket.key} skipped: worktree list unknown: {latest.error}", severity="warning",
                        markup=False)
            return "skipped"
        fresh = self._cleanup_plan({ticket.key: trees}, statuses, prs, latest.data or repos)[0]
        if fresh.skipped:
            self.notify(f"{ticket.key} skipped: {fresh.skipped}", severity="warning", markup=False)
            return "skipped"
        now = {self._step_id(step): step for step in fresh.steps}
        before = {self._step_id(step) for step in original.steps}
        new = [step for step in fresh.steps if self._step_id(step) not in before]
        done = 0
        for at, step in enumerate(ticket.steps):
            what = f"{STEP_WORDS[step.kind]} {step.label}"
            current = now.get(self._step_id(step))
            if current is None and step.kind == "session":
                # Ended (or left the worktree) on its own since the list: nothing to kill. A different session in
                # the worktree shows up as new below and keeps the worktree.
                self.notify(f"{ticket.key}: {step.label} already gone from the worktree; nothing to kill",
                            markup=False)
                done += 1
                continue
            blocked = current.blocked if current is not None else None
            if blocked is None and step.kind == "worktree" and new:
                blocked = f"new {STEP_WORDS[new[0].kind].split()[-1]} {new[0].label} since the list"
            if blocked:
                self.notify(f"{ticket.key} skipped {what}: {blocked}", severity="warning", markup=False)
                continue
            error = await self._cleanup_step(step)
            if error is not None:
                kept = "; worktree kept" if any(s.kind == "worktree" for s in ticket.steps[at:]) else ""
                self.notify(f"{ticket.key}: {what} failed: {error}{kept}", severity="warning", markup=False)
                return "partly cleaned" if done else "failed"
            done += 1
        if done == len(ticket.steps):
            return "cleaned"
        return "partly cleaned" if done else "skipped"

    async def _cleanup_step(self, step: ticketclean.Step) -> str | None:
        """Run one cleanup step; None when it worked, else why not."""
        if step.kind == "container":
            rc = await self._container_op_steps("rm", step.ref)
            if rc is None:
                return "did not run"
            return None if rc == 0 else f"exit {rc}"
        if step.kind == "session":
            session = step.ref
            held = session.state is not None and session.state.kind == HELD
            if session.kind != "interactive" or session.activity != "idle" or held:
                return "not an idle interactive session"  # ticketclean never plans one; never stop anything else
            if self.sources.sessionops is None:
                return "session actions unavailable"
            try:
                notice = await sessionops.kill(self.sources.sessionops, session, self.kill)
            except sessionops.SessionOpError as e:
                return str(e)
            self.notify(notice, markup=False)
            return None
        if step.kind == "worktree":
            main, path = step.ref
            try:
                await gitops.worktree_remove(self.sources.git, main, path)
            except GitFailed as e:
                return e.text
            self.notify(f"removed worktree {os.path.basename(path)}", markup=False)
            return None
        return f"unknown step {step.kind}"

    # ---- reviews write actions (e / A / C)

    REVIEW_WRITE_KEYS = {"reviewers": "e", prwrites.APPROVE: "A", prwrites.REQUEST_CHANGES: "C"}

    def _selected_review(self) -> ReviewItem | None:
        data: ReviewsView | None = self._snaps["reviews"].data
        return next((i for i in (data.items if data else []) if (i.repo, i.pr_id) == self._review_sel), None)

    def _review_write_keys_off(self) -> set[str]:
        """The write keys that don't apply to the selected reviews row: e on every row, A and C only on others' PRs.
        All three are off with nothing selected."""
        item = self._selected_review()
        if item is None:
            return set(self.REVIEW_WRITE_KEYS.values())
        return {"A", "C"} if item.authored else set()

    def action_review_write(self, kind: str) -> None:
        """e / A / C on the reviews panel. Each reads the PR fresh, checks, confirms (y only), then writes."""
        client = self.sources.bitbucket_client
        if not self._reviews_on() or client is None:
            self.notify("reviews not configured", markup=False)
            return
        if self._review_write_running is not None:
            self.notify(f"busy: {self._review_write_running}", markup=False)
            return
        item = self._selected_review()
        if item is None:
            self.notify("select a pull request first", markup=False)
            return
        if kind != "reviewers" and item.authored:
            self.notify("that's your own PR: only reviewers approve or request changes", markup=False)
            return
        self._review_write_running = f"{kind.replace('_', ' ')} {item.repo}#{item.pr_id}"
        self.run_worker(self._review_write_job(kind, item, client), group="review_write", exit_on_error=False)

    async def _review_write_job(self, kind: str, item: ReviewItem, client: BitbucketClient) -> None:
        try:
            await self._review_write_steps(kind, item, client)
        except asyncio.CancelledError:
            raise
        except BitbucketError as e:
            self.push_screen(ErrorScreen("bitbucket refused", str(e)))
        except Exception as e:
            debuglog.log_exception(e)
            self.notify(f"internal error: {type(e).__name__}", severity="warning", markup=False)
        finally:
            self._review_write_running = None

    async def _review_me(self, client: BitbucketClient) -> str:
        me = self.config.reviews.me_uuid if self.config.reviews else ""
        if me:
            return me
        found = prwrites.person(await client.me())
        if found is None:
            raise BitbucketError("bitbucket: unexpected response")
        return found.uuid

    async def _review_write_steps(self, kind: str, item: ReviewItem, client: BitbucketClient) -> None:
        me = await self._review_me(client)
        pr = await client.pull_request(item.repo, item.pr_id)
        if client.can_write() is False:
            self.push_screen(ErrorScreen("can't write to bitbucket", NO_WRITE_SCOPE))
            return
        where = f"{item.repo}#{item.pr_id}  {render.clean(pr.get('title') or item.title)}"
        if kind == "reviewers":
            await self._edit_reviewers(item, client, pr, me, where)
        else:
            await self._review_verdict(kind, item, client, pr, me, where)
        self._wake("reviews", force=True)

    async def _edit_reviewers(self, item: ReviewItem, client: BitbucketClient, pr: dict, me: str, where: str) -> None:
        refusal = prwrites.reviewers_refusal(pr)
        if refusal is None and not (isinstance(pr.get("title"), str) and isinstance(pr.get("description"), str)):
            # Both go back unchanged in the PUT; without them a write could blank one.
            refusal = "couldn't read the PR's title and description; reviewers not changed"
        if refusal is not None:
            self.notify(refusal, severity="warning", markup=False)
            return
        current = prwrites.reviewers(pr)
        defaults = [p for p in map(prwrites.person, await client.default_reviewers(item.repo)) if p is not None]
        try:
            members = [p for p in map(prwrites.person, await client.members()) if p is not None]
        except BitbucketError as e:
            # The current and default reviewers are still offered; only the wider list is missing.
            self.notify(f"workspace members unavailable ({e}); showing current and default reviewers",
                        severity="warning", markup=False)
            members = []
        offered = prwrites.candidates(defaults, members, current, prwrites.author(pr))
        picker = ReviewerPicker(f"reviewers · {where}", offered, {p.uuid for p in current},
                                {p.uuid for p in defaults})
        chosen = await self.push_screen_wait(picker)
        if chosen is None:
            self.notify("cancelled", markup=False)
            return
        after = prwrites.new_reviewers(current, chosen, offered)
        if [p.uuid for p in after] == [p.uuid for p in current]:
            self.notify("reviewers unchanged", markup=False)
            return
        mine = prwrites.author(pr) == me
        pr_author = prwrites.person(pr.get("author"))
        author_name = render.clean(pr_author.name) if pr_author else "?"
        added, removed = prwrites.reviewer_diff(current, after)
        lines = [where]
        if not mine:
            lines.append(f"author: {author_name}")
        lines.append("")
        if added:
            lines.append(f"add:    {prwrites.names(added)}")
        if removed:
            lines.append(f"remove: {prwrites.names(removed)}")
        lines += ["", f"before: {prwrites.names(current)}", f"after:  {prwrites.names(after)}"]
        title = "edit reviewers" if mine else f"edit reviewers on {author_name}'s PR"
        if not await self._confirmed(ConfirmScreen(title, "\n".join(lines), enter_confirms=False)):
            return
        # The PUT sends the title and description back: if anything it depends on moved while the picker and the
        # confirm were open (the author editing their PR, someone else changing reviewers), send nothing.
        fresh = await client.pull_request(item.repo, item.pr_id)
        if prwrites.edit_snapshot(fresh) != prwrites.edit_snapshot(pr):
            self.notify(REVIEWERS_RACED, severity="warning", markup=False)
            return
        try:
            await client.set_reviewers(item.repo, item.pr_id, title=pr["title"], description=pr["description"],
                                       reviewers=[p.uuid for p in after])
        except BitbucketError as e:
            if e.status != 403 or mine:
                raise
            self.push_screen(ErrorScreen("bitbucket refused", f"{e}\n\n{REVIEWERS_NEED_WRITE}"))
            return
        self.notify(f"reviewers updated on {item.repo}#{item.pr_id}", markup=False)

    async def _review_verdict(self, kind: str, item: ReviewItem, client: BitbucketClient, pr: dict, me: str,
                              where: str) -> None:
        refusal = prwrites.review_refusal(pr, me)
        if refusal is not None:
            self.notify(refusal, severity="warning", markup=False)
            return
        verb, undo = prwrites.review_action(kind, pr, me)
        try:
            comments = await client.pr_comments(item.repo, item.pr_id)
            tasks = await client.pr_tasks(item.repo, item.pr_id)
        except BitbucketError as e:
            self.push_screen(ErrorScreen(f"not sent: {verb}",
                                         f"couldn't check for pending comments or tasks ({e}); nothing was sent"))
            return
        pending = prwrites.pending_refusal(comments, tasks, me)
        if pending is not None:
            self.push_screen(ErrorScreen(f"not sent: {verb}", pending))
            return
        if not await self._confirmed(ConfirmScreen(verb, f"{verb}?\n\n{where}", enter_confirms=False)):
            return
        if kind == prwrites.APPROVE:
            await client.approve(item.repo, item.pr_id, undo=undo)
        else:
            await client.request_changes(item.repo, item.pr_id, undo=undo)
        self.notify(f"{verb}: {item.repo}#{item.pr_id}", markup=False)

    # ---- containers: selection, remembered stacks, compose actions, prune, the action log

    def _update_stacks(self, lists: list[EngineList]) -> None:
        """Remember every live stack and work out which remembered ones are down, from a successful poll only.

        An engine whose list failed can't say which of its stacks are down, so its previous down rows stay.
        """
        failed = {el.engine for el in lists if el.error is not None}
        live = stacks_of([c for el in lists if el.error is None for c in el.containers])
        self._live_keys = {(s.engine, s.project) for s in live}
        known = stacks.remember(self._known_stacks, live)
        kept = stacks.prune_missing(known)
        dropped = {key for key in known if key not in kept and key not in self._live_keys}
        self._known_stacks = {key: s for key, s in known.items() if key not in dropped}
        down = [s for s in stacks.down_stacks(self._known_stacks, live) if s.engine not in failed]
        self._down = down + [s for s in self._down if s.engine in failed]
        if dropped or self._stacks_state() != self._saved:
            self._save_stacks(forgotten=dropped)

    def _stacks_state(self) -> tuple:
        return (frozenset(self._live_keys), frozenset(self._known_stacks.items()),
                frozenset((s.engine, s.project) for s in self._down))

    def _save_stacks(self, forgotten: Collection[stacks.Key] = frozenset(), *, always_notify: bool = False) -> None:
        try:
            stacks.save(self._known_stacks, seen=self._live_keys, forgotten=forgotten)
        except OSError as e:
            reason = e.strerror or str(e)
            if always_notify or reason != self._save_error:  # a poll's failure shows once per reason
                self.notify(f"could not save stacks: {reason}", severity="warning", markup=False)
            self._save_error = reason
            return
        self._save_error = None
        self._saved = self._stacks_state()

    def _ctr_keys(self) -> list[tuple]:
        return render.containers_rows(self._snaps["containers"].data, self.config.containers, self._down)

    def selected_container_row(self) -> tuple[Stack | EngineContainer, bool] | None:
        """The selected row as (stack or container, whether it is a down stack); None when nothing is selected."""
        key = self._ctr_sel
        lists = self._snaps["containers"].data or []
        if key is None or key not in self._ctr_keys():
            return None
        kind, engine, ident = key
        if kind == "ctr":
            found = next((c for el in lists for c in el.containers if c.engine == engine and c.id == ident), None)
            return (found, False) if found is not None else None
        every = [c for el in lists if el.engine == engine and el.error is None for c in el.containers]
        live = next((s for s in stacks_of(every) if s.project == ident), None)
        if live is not None:
            return live, False
        down = next((s for s in self._down if s.engine == engine and s.project == ident), None)
        return (down, True) if down is not None else None

    def _move_ctr_selection(self, step: int) -> None:
        keys = self._ctr_keys()
        if not keys:
            return
        at = keys.index(self._ctr_sel) if self._ctr_sel in keys else 0
        self._ctr_sel = keys[max(0, min(len(keys) - 1, at + step))]
        widget = self.panel("containers")
        widget.redraw()
        self.panel("sprint").redraw()
        disk = self._snaps["container_disk"].data
        line = render.containers_row_line(
            self._snaps["containers"].data,
            self._snaps["container_stats"].data,
            disk[0] if disk else None,
            disk[1] if disk else None,
            self.config.containers,
            self._containers_error(),
            widget._width(),
            self._down,
            self._ctr_sel,
        )
        if line is not None:
            # The first row scrolls back to the top, so the totals and the column header show too.
            self._scroll_into_view(widget, 0 if self._ctr_sel == keys[0] else line)

    def action_container(self, kind: str) -> None:
        """D/U/b/B/x on the containers panel: compose down, up -d, build, build --no-cache, or prune. On a container
        outside any compose stack D/U/S/X stop, start, restart or remove it instead."""
        if self.sources.engine_run is None or self.sources.engine_stream is None:
            self.notify("container actions unavailable", markup=False)
            return
        if self._action_running is not None:
            self.notify(f"busy: {self._action_running}", markup=False)
            return
        if kind == "prune":
            self._action_running = "prune"
            self._start_action(self._prune_job())
            return
        found = self.selected_container_row()
        if found is None:
            self.notify("select a stack or container first", markup=False)
            return
        row, down = found
        if isinstance(row, EngineContainer) and not row.project:
            self._standalone_action(kind, row)
            return
        if kind in STANDALONE_ONLY:
            self.notify(STANDALONE_ONLY_TEXT, severity="information", markup=False)
            return
        try:
            cmd = dockerops.compose_command(kind, row, down=down)
        except dockerops.OpError as e:
            if e.text == dockerops.FORGET:
                self._action_running = f"forget {row.project}"
                self._start_action(self._forget_job(row))
                return
            self.notify(e.text, severity="information" if e.text == dockerops.NOT_COMPOSE else "warning",
                        markup=False)
            return
        self._action_running = cmd.title
        self._start_action(self._compose_job(kind, row, cmd))

    def _standalone_action(self, kind: str, row: EngineContainer) -> None:
        """D/U/S/X on a container outside any compose stack: stop, start, restart, or remove (after a confirm)."""
        op = STANDALONE_KINDS.get(kind)
        if op is None:
            self.notify(NO_BUILD_TEXT, severity="information", markup=False)
            return
        try:
            cmd = dockerops.container_command(op, row)
        except dockerops.OpError as e:
            self.notify(e.text, severity="warning", markup=False)
            return
        self._action_running = cmd.title
        self._start_action(self._standalone_job(op, row, cmd))

    async def _standalone_job(self, op: str, row: EngineContainer, cmd: dockerops.Command) -> None:
        await self._guard_action(self._standalone_steps(op, row, cmd))

    async def _standalone_steps(self, op: str, row: EngineContainer, cmd: dockerops.Command) -> None:
        if op == "rm" and not await self._confirmed(
            ConfirmScreen("remove", self._rm_body(row, cmd), enter_confirms=False),
        ):
            return
        await self._run_container_cmd(op, row, cmd)

    async def _run_container_cmd(self, op: str, row: EngineContainer, cmd: dockerops.Command) -> int:
        async def go(log: ActionLog, streamer: Streamer) -> int:
            return await streamer(cmd.argv, log.append, env=cmd.env, cwd=cmd.cwd)

        return await self._run_logged(cmd.title, go, f"{row.name} {STANDALONE_DONE[op]}")

    async def run_container_op(self, op: str, row: EngineContainer) -> int | None:
        """start, stop, restart or rm on a container outside any compose stack, with no confirm: the entry point for
        callers other than the panel keys (done-ticket cleanup shows its own confirm first). It holds the action busy
        slot, streams into the action log and notifies like a key would. Returns the exit code, or None when it did
        not run: container actions unavailable, another action running, or the command refused (a notice says
        which). A compose container is refused (dockerops.COMPOSE_ROW)."""
        if self._action_running is not None:
            self.notify(f"busy: {self._action_running}", markup=False)
            return None
        self._action_running = f"{op} {row.name}"
        self.call_after_refresh(self._refresh_keybar)
        try:
            return await self._container_op_steps(op, row)
        finally:
            self._action_running = None
            self.call_after_refresh(self._refresh_keybar)

    async def _container_op_steps(self, op: str, row: EngineContainer) -> int | None:
        """run_container_op without the busy check or slot, for a job that already holds the slot across several
        steps (done-ticket cleanup). Same returns and notices otherwise."""
        if self.sources.engine_run is None or self.sources.engine_stream is None:
            self.notify("container actions unavailable", markup=False)
            return None
        try:
            cmd = dockerops.container_command(op, row)
        except dockerops.OpError as e:
            self.notify(e.text, severity="warning", markup=False)
            return None
        return await self._run_container_cmd(op, row, cmd)

    @staticmethod
    def _rm_body(row: EngineContainer, cmd: dockerops.Command) -> str:
        """The remove confirm: what goes, that volumes stay, the worktree a wt-serve container serves, the command."""
        lines = [f"remove {row.name}? the container is deleted.", "volumes are kept."]
        if cmd.argv[0] == "wt-serve":
            lines.append(f"served by wt-serve: {row.wt_worktree} (its placeholder stubs and state go too)")
        return "\n".join([*lines, "", shlex.join(cmd.argv)])

    def action_container_look(self, kind: str) -> None:
        """l / e / o on the containers panel: the selected container's logs, a shell in it, or the URL it serves.
        Compose or not, since all three go by container id."""
        found = self.selected_container_row()
        if found is None or not isinstance(found[0], EngineContainer):
            self.notify("select a container first", markup=False)
            return
        c = found[0]
        if kind == "logs":
            self._container_logs(c)
        elif kind == "shell":
            self._container_shell(c)
        else:
            self._container_open(c)

    def _container_logs(self, c: EngineContainer) -> None:
        runner = self.sources.engine_run
        if runner is None:
            self.notify("container actions unavailable", markup=False)
            return
        argv = containerpeek.logs_argv(c)

        async def fetch():
            done = await runner(argv, LOGS_TIMEOUT)
            if done.rc != 0:
                last = done.stderr.strip().splitlines()[-1:] or [f"exit {done.rc}"]
                raise SourceError(f"{c.engine} logs failed: {render.clean(last[0])}")
            lines = containerpeek.merge_logs(done.stdout, done.stderr)
            body = Text("\n".join(lines)) if lines else Text("(no output)", style="dim")
            return None, (lambda width: body)

        self.push_screen(LogsScreen(f"logs · {c.name}", fetch))

    def _container_shell(self, c: EngineContainer) -> None:
        runner = self.sources.sessionops
        own_pane = os.environ.get("TMUX_PANE")
        if not os.environ.get("TMUX") or not own_pane:
            self.notify("not inside tmux: can't open a shell pane", markup=False)
            return
        if runner is None:
            self.notify("shell unavailable", markup=False)
            return
        if c.state != "running":
            self.notify(f"{c.name} is not running", markup=False)
            return
        self.run_worker(self._shell_job(runner, own_pane, c), group="shell", exit_on_error=False)

    async def _shell_job(self, runner: Runner, own_pane: str, c: EngineContainer) -> None:
        try:
            done = await runner(containerpeek.own_window_argv(own_pane), SHELL_TIMEOUT)
            if done.rc == 0:
                argv = containerpeek.shell_window_argv(c, done.stdout.strip(), os.path.expanduser("~"))
                done = await runner(argv, SHELL_TIMEOUT)
        except (SourceError, OSError) as e:
            self.notify(f"shell: tmux failed ({type(e).__name__})", severity="warning", markup=False)
            return
        if done.rc != 0:
            last = done.stderr.strip().splitlines()[-1:]
            why = f": {render.clean(last[0])}" if last else ""
            self.notify(f"shell: tmux exited {done.rc}{why}", severity="warning", markup=False)
            return
        self.notify(f"shell in {c.name}", markup=False)

    def _container_open(self, c: EngineContainer) -> None:
        url = containerpeek.url_of(c)
        if url is None:
            self.notify(f"{c.name} publishes no port", markup=False)
            return
        candidates = openers()
        opener = next((path for name in candidates if (path := shutil.which(name))), None)
        if opener is None:
            self.notify(f"no browser opener found ({', '.join(candidates)})", severity="warning", markup=False)
            return
        self.run_worker(self._open([opener, url]), exit_on_error=False)

    def _start_action(self, coro) -> None:
        self._action_worker = self.run_worker(coro, group="action", exit_on_error=False)

    def _cancel_action(self) -> None:
        worker = self._action_worker
        if worker is not None and not worker.is_finished:
            worker.cancel()

    async def _guard_action(self, coro) -> None:
        """Run one container action's steps; always frees the busy slot. Cancellation passes through."""
        try:
            await coro
        except asyncio.CancelledError:
            raise
        except Exception as e:
            debuglog.log_exception(e)
            self.notify(f"internal error: {type(e).__name__}", severity="warning", markup=False)
        finally:
            self._action_running = None
            self.call_after_refresh(self._refresh_keybar)

    async def _compose_job(self, kind: str, row: Stack | EngineContainer, cmd: dockerops.Command) -> None:
        await self._guard_action(self._compose_steps(kind, row, cmd))

    async def _compose_steps(self, kind: str, row: Stack | EngineContainer, cmd: dockerops.Command) -> None:
        if kind == "down" and not await self._confirmed(
            ConfirmScreen("down", self._down_body(row, cmd), enter_confirms=False),
        ):
            return
        what = row.project if isinstance(row, Stack) else f"{row.project}/{row.service}"
        if kind == "down":
            success = f"{what} is down"
        elif kind == "up":
            success = f"{what} is up"
        else:
            success = f"built {what}"

        async def go(log: ActionLog, streamer: Streamer) -> int:
            return await streamer(cmd.argv, log.append, env=cmd.env, cwd=cmd.cwd)

        await self._run_logged(cmd.title, go, success)

    def _down_body(self, row: Stack | EngineContainer, cmd: dockerops.Command) -> str:
        """The down confirm: what goes, that volumes stay, the containers it takes, and the exact command."""
        lists = self._snaps["containers"].data or []
        mine = [c for el in lists for c in el.containers if c.engine == row.engine and c.project == row.project]
        if isinstance(row, EngineContainer):
            # Compose takes the whole service down: every replica, not only the selected container.
            mine = [c for c in mine if c.service == row.service]
            head = (f"take {row.project}/{row.service} down? every container of that service is removed, "
                    "replicas included.")
        else:
            head = f"bring {row.project} down? its containers and networks are removed."
        members = [c.name for c in mine]
        return "\n".join([head, "volumes are kept.", "", *members, "", shlex.join(cmd.argv)])

    async def _forget_job(self, stack: Stack) -> None:
        await self._guard_action(self._forget_steps(stack))

    async def _forget_steps(self, stack: Stack) -> None:
        where = render.tilde(stack.working_dir) if stack.working_dir else "(no working dir recorded)"
        body = f"forget {stack.project}?\n\n{stack.engine} · {where}\nit is down; glance stops listing it."
        if not await self._confirmed(ConfirmScreen("forget", body, enter_confirms=False)):
            return
        key = (stack.engine, stack.project)
        self._known_stacks = stacks.forget(self._known_stacks, stack)
        self._down = [s for s in self._down if (s.engine, s.project) != key]
        self._save_stacks(forgotten={key}, always_notify=True)
        keys = self._ctr_keys()
        if self._ctr_sel not in keys:
            self._ctr_sel = keys[0] if keys else None
            self.panel("sprint").redraw()  # the marked row follows the selection
        self.panel("containers").redraw()
        self.notify(f"forgot {stack.project}", markup=False)

    async def _prune_job(self) -> None:
        await self._guard_action(self._prune_steps())

    def _prune_engine_choices(self) -> list[str]:
        """Engines enabled and reachable (their last list had no error), the selected row's engine first."""
        lists = self._snaps["containers"].data or []
        engines = [el.engine for el in lists if el.error is None]
        found = self.selected_container_row()
        first = found[0].engine if found is not None else None
        return sorted(engines, key=lambda e: e != first)

    async def _prune_steps(self) -> None:
        engines = self._prune_engine_choices()
        if not engines:
            self.notify("no container engine is running", markup=False)
            return
        engine = engines[0] if len(engines) == 1 else await self.push_screen_wait(EnginePicker(engines))
        if engine is None:
            self.notify("cancelled", markup=False)
            return
        title = f"prune {engine}"
        self._action_running = title
        level = await self.push_screen_wait(LevelPicker())
        if level is None:
            self.notify("cancelled", markup=False)
            return
        runner = self.sources.engine_run
        self.notify("planning prune…", markup=False)
        # The remembered down stacks still offer U: their volumes are kept and listed, never pruned. Every remembered
        # stack is passed, not only the polled down rows: one brought down since the last poll is not among those yet,
        # and plan_prune keeps only the ones with no container in its own listing.
        remembered = [*stacks.prune_missing(self._known_stacks).values(), *self._down]
        protected = frozenset(s.project for s in remembered if s.engine == engine)
        try:
            plan = await dockerops.plan_prune(runner, engine, level, protected_projects=protected)
        except dockerops.OpError as e:
            self.push_screen(ErrorScreen("prune failed", e.text))
            return
        warning = VolumeWarningScreen(plan.volumes, kept=plan.kept_volumes)
        if level >= 3 and plan.volumes and not await self.push_screen_wait(warning):
            self.notify("cancelled", markup=False)
            return
        body = self._prune_body(plan)
        if body is None:
            self.notify(f"nothing to prune on {engine}", markup=False)
            return
        if not await self._confirmed(PruneConfirmScreen(body, plan.kept_volumes)):
            return

        async def go(log: ActionLog, streamer: Streamer) -> int:
            failures = await dockerops.run_prune(streamer, plan, log.append, runner=runner)
            shown = set(log.lines)
            for line in failures:
                if line not in shown:  # a failure already streamed into the log isn't repeated
                    log.append(f"failed: {line}")
            return 1 if failures else 0

        freed = self._prune_freed(plan)
        await self._run_logged(title, go, "pruned" if freed is None else f"pruned, freed {render.bytes_text(freed)}")

    @staticmethod
    def _prune_freed(plan: dockerops.PrunePlan) -> int | None:
        """The previewed reclaimable size: every known item size plus the build cache; None when none is known."""
        items = [*plan.containers, *plan.images, *plan.networks, *(plan.volumes if plan.level >= 3 else [])]
        sizes = [i.size for i in items if i.size is not None]
        if plan.cache_bytes and plan.engine == "docker":
            sizes.append(plan.cache_bytes)
        return sum(sizes) if sizes else None

    @staticmethod
    def _prune_body(plan: dockerops.PrunePlan) -> str | None:
        """Every item the prune removes, by category, with sizes; None when there is nothing."""

        def size(item: dockerops.Item) -> str:
            return "" if item.size is None else f"  {render.bytes_text(item.size)}"

        lines = [f"prune {plan.engine}: {dockerops.LEVELS[plan.level]}", ""]
        sections = (("stopped containers", plan.containers), ("images", plan.images), ("networks", plan.networks),
                    ("volumes", plan.volumes if plan.level >= 3 else []))
        empty = True
        for name, items in sections:
            if not items:
                continue
            empty = False
            lines.append(f"{name} ({len(items)})")
            lines += [f"  {item.label}{size(item)}" for item in items]
        if plan.cache_bytes and plan.engine == "docker":
            empty = False
            lines.append(f"build cache  {render.bytes_text(plan.cache_bytes)}")
        return None if empty else "\n".join(lines)

    async def _run_logged(self, title: str, go, success: str) -> int:
        """Stream one action into a fresh ActionLog; notify the outcome, then wake the container pollers. Returns
        the exit code."""
        log = ActionLog(title)
        self._action_log = log
        log.add_listener(lambda line: self._refresh_keybar() if line is None else None)
        streamer = self.sources.engine_stream

        async def logged(argv: list[str], on_line, **kw) -> int:
            log.append("$ " + shlex.join(argv))
            return await streamer(argv, on_line, **kw)

        self.notify(f"{title}…", markup=False)
        self.call_after_refresh(self._refresh_keybar)
        try:
            try:
                rc = await go(log, logged)
            except SourceError as e:
                log.append(str(e))
                rc = 127
            except OSError as e:  # e.g. the working dir vanished; strerror carries no path
                log.append(f"could not start: {e.strerror or type(e).__name__}")
                rc = 127
            except Exception as e:
                debuglog.log_exception(e)
                log.append(f"internal error: {type(e).__name__}")
                rc = 1
            if rc == 0:
                log.finish("done", rc)
                self.notify(success, markup=False)
            else:
                log.finish("failed", rc)
                self.notify(f"{title} failed, L for log", severity="warning", markup=False)
            return rc
        except asyncio.CancelledError:
            log.finish("cancelled")
            self.notify(f"{title} cancelled", markup=False)
            raise
        finally:
            if log.state == "running":  # never leave a log (and the key bar status) running
                log.finish("failed", 1)
            for name in CONTAINER_POLLERS:
                self._wake(name, force=True)

    def action_show_log(self) -> None:
        if self._action_log is None:
            self.notify("no log yet", markup=False)
            return
        if isinstance(self.screen, LogScreen):
            return
        self.push_screen(LogScreen(self._action_log, self._cancel_action))

    async def action_quit(self) -> None:
        """q: quit at once, or, while an action runs, only after a y confirm that also cancels it."""
        if self._action_running is None:
            self.exit()
            return
        if isinstance(self.screen, ConfirmScreen) and self.screen._title == "quit":
            return
        git = self._git_worker
        label = self._git_label if git is not None and not git.is_finished else self._action_running
        body = f"an action is running ({label}). Quit and cancel it?"

        def answered(yes: bool | None) -> None:
            if yes:
                self.run_worker(self._cancel_and_exit(), group="quit", exit_on_error=False)

        self.push_screen(ConfirmScreen("quit", body, enter_confirms=False), answered)

    async def _cancel_and_exit(self) -> None:
        """Cancel the running container or git action, wait up to QUIT_WAIT seconds for it to stop, then exit."""
        running = [w for w in (self._action_worker, self._git_worker) if w is not None and not w.is_finished]
        for worker in running:
            worker.cancel()
        try:
            await asyncio.wait_for(asyncio.gather(*(w.wait() for w in running), return_exceptions=True), QUIT_WAIT)
        except asyncio.TimeoutError:
            pass
        self.exit()

    @staticmethod
    def _scroll_into_view(widget: Panel, line: int) -> None:
        """Scroll just enough that body line `line` is visible, so `o` never opens a row the operator can't see."""
        top = int(widget.scroll_offset.y)
        height = widget.scrollable_content_region.height
        if height <= 0:
            return
        if line < top:
            widget.scroll_to(y=line, animate=False)
        elif line >= top + height:
            widget.scroll_to(y=line - height + 1, animate=False)

    @_guarded
    def click_review(self, line: int, *, shift: bool = False, chain: int = 1) -> None:
        """A click on Reviews body line `line`: select the PR rendered there; shift+click or a double-click opens it.

        The line maps through the rows as last rendered, not the live data. The second click of a double-click opens
        only the PR the first click selected, so a refresh between the two clicks can't open a different one.
        """
        if not self._reviews_on():
            return
        index = line - self._review_row0
        if not 0 <= index < len(self._review_rows):
            return
        key = self._review_rows[index]
        if key is None:
            return  # a group name
        before = self._review_sel
        self._review_sel = key
        self.panel("reviews").redraw()
        self._refresh_keybar()
        if shift or (chain >= 2 and key == before):
            self._open_review(key)

    @_guarded
    def _open_review(self, key: tuple[str, int] | None) -> None:
        """Open one PR's own URL in the configured browser, only after safe_pr_url accepts it."""
        cfg = self.config.reviews
        data = self._snaps["reviews"].data
        if cfg is None:
            return
        item = next((i for i in (data.items if data else []) if (i.repo, i.pr_id) == key), None)
        if item is None:
            self.notify("pull request no longer listed", markup=False)
            return
        url = safe_pr_url(item.url, cfg.workspace, item.repo, item.pr_id)
        if url is None:
            self.notify(REFUSED, severity="warning", markup=False)  # never echo the refused URL
            return
        if cfg.browser:
            argv = browser_argv(cfg.browser, url)
        else:
            candidates = openers()
            opener = next((path for name in candidates if (path := shutil.which(name))), None)
            if opener is None:
                self.notify(f"no browser opener found ({', '.join(candidates)})", severity="warning", markup=False)
                return
            argv = [opener, url]
        self._mark_seen(item)
        self.run_worker(self._open_pr(argv), exit_on_error=False)

    async def _open_pr(self, argv: list[str]) -> None:
        problem = await open_url(argv, runner=run)
        if problem is not None:
            self.notify(problem, severity="warning", markup=False)
        else:
            self.notify("opened in browser", markup=False)

    @_guarded
    # ---- i: peek at the selected row (read-only, fetched when the popup opens)

    def action_peek(self, pane: str) -> None:
        """`i`: the ticket's description (sprint, available) or the PR's comment thread (reviews), in a popup."""
        if pane == "reviews":
            self._peek_review()
            return
        client = self.sources.jira_client
        if not self.config.jira or client is None:
            self.notify("jira is not configured", markup=False)
            return
        key = self._available_sel if pane == "available" else self._selected
        if not key or not KEY_RE.fullmatch(key):
            self.notify("no issue selected", markup=False)
            return
        summary = self._row_summary(pane, key)

        async def fetch():
            issue = await client.issue(key)
            got = issue.get("summary") if isinstance(issue.get("summary"), str) else summary
            return (f"{key} · {got}" if got else key), \
                (lambda width: adfview.render(issue.get("description"), width))

        screen = PeekScreen(f"{key} · {summary}" if summary else key, fetch,
                            edit=lambda: self._edit_description(key, screen))
        self.push_screen(screen)

    def _edit_description(self, key: str, peek: PeekScreen) -> None:
        """`e` in the description popup: edit it as markdown (descedit), then redraw the popup once written."""
        if self._description_edit is not None and self._description_edit.busy:
            self.notify("a description is already being edited", markup=False)
            return
        client = self.sources.jira_client
        if client is None:
            self.notify("jira is not configured", markup=False)
            return

        def written() -> None:
            if peek.is_attached:
                peek.reload()

        self._description_edit = DescriptionEditor(self, client, key, dry_run=self.dry_run, on_written=written)
        self.run_worker(self._description_edit.run(), group="description", exit_on_error=False)

    def _row_summary(self, pane: str, key: str) -> str:
        """The summary the pane already shows for `key`: the popup's title until the fetch returns."""
        if pane == "available":
            data: AvailableView | None = self._snaps["available"].data
            issues = data.issues if data else []
        else:
            view: SprintView | None = self._snaps["jira"].data
            issues = [i for g in view.groups for i in g.issues] if view else []
        return next((i.summary for i in issues if i.key == key), "")

    def _peek_review(self) -> None:
        client = self.sources.bitbucket_client
        if not self._reviews_on() or client is None:
            self.notify("reviews not configured", markup=False)
            return
        data: ReviewsView | None = self._snaps["reviews"].data
        item = next((i for i in (data.items if data else []) if (i.repo, i.pr_id) == self._review_sel), None)
        if item is None:
            self.notify("no pull request selected", markup=False)
            return
        repo, pr_id = item.repo, item.pr_id

        async def fetch():
            comments, tasks = await client.pr_thread(repo, pr_id)
            return None, (lambda width: prthread.render(comments, tasks, width))

        self._mark_seen(item)
        self.push_screen(PeekScreen(f"{repo} #{pr_id} · {item.title}", fetch))

    def action_open_issue(self) -> None:
        """`o`: the selected PR on Reviews, the selected issue on Available, otherwise the sprint issue."""
        panel = self._focused_panel()
        name = panel.panel_name if panel is not None else ""
        if name == "reviews":
            if not self._reviews_on():
                self.notify("reviews not configured", markup=False)
                return
            if self._review_sel is None:
                self.notify("no pull request selected", markup=False)
                return
            self._open_review(self._review_sel)
            return
        if not self.config.jira:
            self.notify("jira is not configured", markup=False)
            return
        key = self._available_sel if name == "available" else self._selected
        if not key or not KEY_RE.fullmatch(key):
            self.notify("no issue selected", markup=False)
            return
        candidates = openers()
        opener = next((path for name in candidates if (path := shutil.which(name))), None)
        if opener is None:
            self.notify(f"no browser opener found ({', '.join(candidates)})", severity="warning", markup=False)
            return
        self.run_worker(self._open([opener, self.config.jira.browse_base + key]), exit_on_error=False)

    async def _open(self, argv: list[str]) -> None:
        try:
            done = await run(argv, 5)
        except SourceError as e:
            self.notify(f"open: {e}", severity="warning", markup=False)
            return
        except OSError as e:
            self.notify(f"open: {argv[0]} failed ({type(e).__name__})", severity="warning", markup=False)
            return
        if done is not None and done.rc != 0:
            self.notify(f"open: {argv[0]} exited {done.rc}", severity="warning", markup=False)


@dataclass
class _GitJob:
    """One git action on one repo. `ran` turns True once a git call that changes something has started."""

    kind: str
    runner: GitRunner
    repo: RepoTrees
    name: str
    ran: bool = False
