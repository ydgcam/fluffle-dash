"""Pure rendering: snapshots and views to rich Text. Untrusted text is never parsed as markup."""

import os
import re
from datetime import datetime, timedelta

from rich.cells import cell_len, set_cell_size
from rich.text import Text

from fluffle import state as session_state
from fluffle.common import clean, tilde  # noqa: F401 (re-exported)
from glance.priority import LABEL as PRIORITY_LABEL, rank as priority_rank
from glance.snapshot import Snapshot
from glance.sources.available import AvailableView
from glance.sources.jira_sprint import Issue, Sprint, SprintView, days_left
from glance.sorting import Column, Columns, Sort
from glance.sprint_order import DEFAULT as SPRINT_DEFAULT, Repos, arrange, columns as sprint_columns, key_order
from glance.sources.ticket_repos import project_of, repo_of
from glance.sprint_flags import Flag
from glance.config import ContainersConfig
from glance.sources.containers import (
    ENGINES,
    Container,
    Disk,
    EngineList,
    EngineTotals,
    Stack,
    Stats,
    find_stats,
    group,
    stack_state,
)
from glance.sources.reviews import (
    ACTIVE,
    APPROVED,
    DRAFT,
    DRAFT_REVIEW,
    IDLE,
    MINE,
    MY_PRS_ERROR,
    ON_AUTHOR,
    QUIET,
    REREVIEW,
    REVIEW,
    WAITING,
    YOU_APPROVED,
    Reviewer,
    ReviewItem,
    ReviewsView,
)
from glance.sources.sessions import NO_FLUFFLE, SessionsView
from glance.sources.worktrees import RepoTrees, TreeRow

WARN = "yellow"
OK = "green"
ACCENT = "cyan"
ERROR = "red"
ELLIPSIS = "…"
STATUS_FLAG_CAP = 26  # a flagged status cell, e.g. "In Progress→Ready"
GAP = "  "
HEADER = "bold dim"
TREE_LEGEND = "vs upstream (✎ changed · ? untracked · ↑ ahead · ↓ behind · ●n live sessions)"


def fit(value: str, width: int) -> str:
    """`value` cropped (with an ellipsis) or padded to exactly `width` cells."""
    if width <= 0:
        return ""
    if cell_len(value) <= width:
        return value + " " * (width - cell_len(value))
    return set_cell_size(value, width - 1) + ELLIPSIS


def _col(values: list[str], cap: int) -> int:
    return min(cap, max((cell_len(v) for v in values), default=0))


def _join(lines: list[Text], width: int) -> Text:
    for line in lines:
        line.truncate(max(width, 1), overflow="ellipsis")
    return Text("\n").join(lines)


def header(cells: list[tuple], width: int, lead: str = "", mark: tuple[str, str] | None = None) -> Text:
    """A column-header line: `lead`, then each `(label, width[, "right"])` cell padded or cut to its width and joined
    by GAP. A width of 0 means the rest of the line, unpadded. Cut to `width` with an ellipsis.

    `mark` is (label, arrow): the sort column's cell gets the arrow after its label, which is cut first so the arrow
    always shows (a one-cell column shows the arrow alone)."""
    parts = []
    for cell in cells:
        label, w = cell[0], cell[1]
        if mark is not None and label == mark[0]:
            label = (label if w == 0 or cell_len(label) < w else fit(label, w - 1)).rstrip() + mark[1]
            label = label.lstrip() or mark[1]
        if w == 0:
            parts.append(label)
        elif len(cell) > 2 and cell[2] == "right" and cell_len(label) <= w:
            parts.append(label.rjust(w))
        else:
            parts.append(fit(label, w))
    line = (lead + GAP.join(parts)).rstrip()
    if cell_len(line) > width:
        line = fit(line, width)
    return Text(line, style=HEADER)


def age(fetched_at: float | None, now: float) -> str:
    """Age of data as a short string: 2s, 40s, 5m, 3h, 2d; '—' when there is none."""
    if fetched_at is None:
        return "—"
    secs = max(0, int(now - fetched_at))
    for unit, size in (("d", 86400), ("h", 3600), ("m", 60)):
        if secs >= size:
            return f"{secs // size}{unit}"
    return f"{secs}s"


def title(name: str, summary: str, snap: Snapshot, now: float) -> Text:
    """Panel title: name · summary · age. An error state turns it warning-coloured."""
    out = Text(" ")
    if snap.error:
        out.append("⚠ ", style=f"bold {WARN}")
        out.append(name, style=f"bold {WARN}")
    else:
        out.append(name, style="bold")
    if summary:
        out.append(" · ")
        out.append(clean(summary))
    out.append(" · ")
    out.append(age(snap.fetched_at, now), style=WARN if snap.error else "dim")
    out.append(" ")
    return out


def _reason(prefix: str, error: str) -> str:
    error = clean(error)
    return error if error.lower().startswith(prefix) else f"{prefix}: {error}"


LINK_MARK = "▸"  # not "◆": a background session's glyph is already that, in the same cell
LINK_LEAD = len(LINK_MARK) + 1


def _link_first_cell(row: Text) -> Text:
    """`row` with its first cell (a lead blank or state glyph, never data) replaced by the link marker."""
    return Text(LINK_MARK, style=ACCENT) + row[1:]


def _with_lead(lines: list[Text], marked: set[int]) -> list[Text]:
    """Every line shifted right by the marker cell and a gap; the lines in `marked` carry the marker in it."""
    return [Text(LINK_MARK + " " if n in marked else " " * LINK_LEAD, style=ACCENT) + line
            for n, line in enumerate(lines)]


def _with_error(lines: list[Text], reason: str | None, width: int) -> Text:
    """Data lines, dimmed under a one-line reason when there is an error."""
    if reason is None:
        return _join(lines, width)
    head = Text(reason, style=WARN)
    if not lines:
        return _join([head], width)
    for line in lines:
        line.stylize_before("dim")
    return _join([head, *lines], width)


# ---- sprint

REPO_MIN_WIDTH = 60
REPO_CAP = 16
REPO_ELSEWHERE_EXTRA = 8  # room for "↗other-repo" when a branch sits outside the ticket's mapped repo

def _days(sprint: Sprint, now: datetime) -> str:
    if sprint.end is None:
        return ""
    if sprint.end <= now:
        return "ended"
    left = days_left(sprint, now)
    return "<1d left" if left == 0 else f"{left}d left"


def in_status(elapsed: timedelta | None) -> str:
    """Compact time in status: <1m, Nm, Nh, Nd; an em dash when unknown."""
    if elapsed is None:
        return "—"
    seconds = int(elapsed.total_seconds())
    if seconds < 60:
        return "<1m"
    if seconds < 3600:
        return f"{seconds // 60}m"
    if seconds < 86400:
        return f"{seconds // 3600}h"
    return f"{seconds // 86400}d"


def _repo_cell(key: str, repos: Repos) -> str:
    return clean(repo_of(key, repos).cell())


def unmapped_tag(issues: list[Issue], repos: Repos) -> list[str]:
    """The title's "N unmapped (PROJ, ...)": tickets neither [project_repos] nor a branch places."""
    lost = [i.key for i in issues if repo_of(i.key, repos).unmapped]
    if not lost:
        return []
    projects = sorted({project_of(k) for k in lost})
    return [f"{len(lost)} unmapped ({clean(', '.join(projects))})"]


def _mode_tags(sort: Sort, by_repo: bool, now: datetime) -> list[str]:
    tag = sprint_columns({}, now).tag(sort)
    return ([tag] if tag else []) + (["by repo"] if by_repo else [])


def _marked(label: str, mark: tuple[str, str] | None) -> str:
    """A header label as it shows with the sort arrow, for sizing a column so the arrow fits."""
    return label + mark[1] if mark is not None and mark[0] == label else label


SWIMLANES_UNKNOWN = "swimlanes: PR state unknown"


def swimlane_tag(flags: dict[str, Flag] | None) -> list[str]:
    """The title's swimlane part: "N to move", the unknown note (flags None), or nothing."""
    if flags is None:
        return [SWIMLANES_UNKNOWN]
    return [f"{len(flags)} to move"] if flags else []


def sprint_summary(view: SprintView | None, now: datetime, sort: Sort = SPRINT_DEFAULT, by_repo: bool = False,
                   swimlanes: list[str] | None = None) -> str:
    tags = _mode_tags(sort, by_repo, now) + (swimlanes or [])
    if view is None or not view.groups:
        return " · ".join(tags)
    g = view.groups[0]
    total = sum(g.counts.values())
    parts = [clean(g.sprint.name) if g.sprint else "no sprint", f"{g.counts.get('done', 0)}/{total} done"]
    if g.sprint and (d := _days(g.sprint, now)):
        parts.append(d)
    return " · ".join(parts + tags)


def _status_cell(i: Issue, flags: dict[str, Flag]) -> str:
    flag = flags.get(i.key)
    return clean(i.status) + (f"→{clean(flag.target)}" if flag else "")


def _fit_left(value: str, width: int) -> str:
    """`value` padded to `width`, or cut from the left (with an ellipsis) so its end, the suggested move, stays."""
    if cell_len(value) <= width:
        return fit(value, width)
    if width <= 1:
        return fit(value, width)
    tail = value
    while cell_len(tail) > width - 1:
        tail = tail[1:]
    return ELLIPSIS + tail + " " * (width - 1 - cell_len(tail))


def sprint_body(view: SprintView | None, error: str | None, width: int, now: datetime,
                selected: str | None = None, repos: Repos | None = None,
                sort: Sort = SPRINT_DEFAULT, by_repo: bool = False, flags: dict[str, Flag] | None = None,
                shown: list[str] | None = None, linked: frozenset[str] | None = None) -> Text:
    """Each open sprint: header, progress bar and its issues in display order (selected one reversed).

    A row is key, priority marker, status, time in status, repo (dropped below REPO_MIN_WIDTH), summary. Grouped by
    repo, each repo gets a dim `name · count` line. A flagged issue's status reads `current→suggested`; order is by the real status.
    The sort column's header carries the arrow. `shown`, when given, is filled with the ids of the columns drawn.
    `linked` None leaves the layout alone; any set (even empty) shifts every line right by LINK_LEAD, and rows whose key
    is in it carry LINK_MARK there.
    """
    repos = repos or {}
    flags = flags or {}
    reason = _reason("jira", error) if error else None
    if view is None:
        return _with_error([], reason, width) if reason else Text("loading…", style="dim")
    full_width = width
    if linked is not None:
        width -= LINK_LEAD
    lines: list[Text] = []
    marked: set[int] = set()
    issues = [i for g in view.groups for i in g.issues]
    cols = sprint_columns(repos, now)
    mark = (label, sort.arrow) if (label := cols.label(sort)) else None
    key_w = _col([clean(i.key) for i in issues] + [_marked("key", mark)], 14)
    status_w = _col([_status_cell(i, flags) for i in issues] + [_marked("status", mark)],
                    STATUS_FLAG_CAP if flags else 14)
    ages = {i.key: in_status(now - i.since if i.since else None) for i in issues}
    age_w = _col([*ages.values(), _marked("age", mark)], 5 if mark and mark[0] == "age" else 4)
    show_repo = width >= REPO_MIN_WIDTH
    cells = [_repo_cell(i.key, repos) for i in issues]
    cap = REPO_CAP + REPO_ELSEWHERE_EXTRA if any("↗" in c for c in cells) else REPO_CAP
    repo_w = _col(cells + [_marked("repo", mark)], cap) if show_repo else 0
    head_cells = [("key", key_w), (PRIORITY_LABEL, 1), ("status", status_w), ("age", age_w),
                  *([("repo", repo_w)] if repo_w else []), ("summary", 0)]
    if shown is not None:
        ids = {c.label: c.id for c in cols.columns}
        shown[:] = [ids[c[0]] for c in head_cells]
    for g in view.groups:
        if len(view.groups) > 1 or g.sprint is None:
            head = Text(clean(g.sprint.name) if g.sprint else "no sprint", style=f"bold {ACCENT}")
            if g.sprint and (d := _days(g.sprint, now)):
                head.append(f"  {d}", style="dim")
            lines.append(head)
        elif g.sprint and (d := _days(g.sprint, now)):
            lines.append(Text(f"{clean(g.sprint.name)} · {d}", style="dim"))
        total = sum(g.counts.values())
        done = g.counts.get("done", 0)
        pct = round(100 * done / total) if total else 0
        bar_w = max(5, min(24, width - 34))
        filled = round(bar_w * done / total) if total else 0
        bar = Text()
        bar.append("█" * filled, style=OK)
        bar.append("░" * (bar_w - filled), style="dim")
        bar.append(f" {pct:3d}%   ")
        bar.append(f"todo {g.counts.get('new', 0)} · doing {g.counts.get('indeterminate', 0)}", style="dim")
        if g.points_total is not None:
            bar.append(f" · pts {g.points_done:g}/{g.points_total:g}", style="dim")
        lines.append(bar)
        if g.issues:
            lines.append(header(head_cells, width, mark=mark))
        for section in arrange(g, repos, sort, by_repo, now):
            if section.title is not None:
                lines.append(Text(f"{clean(section.title)} · {len(section.issues)}", style="dim"))
            for i in section.issues:
                if linked and i.key in linked:
                    marked.add(len(lines))
                lines.append(_sprint_row(i, key_w, status_w, age_w, repo_w, ages[i.key], repos, selected, flags))
    if not issues:
        lines.append(Text("no issues in open sprints", style="dim"))
    if view.note:
        lines.append(Text(clean(view.note), style="dim"))
    if linked is not None:
        lines = _with_lead(lines, marked)
    return _with_error(lines, reason, full_width)


def _sprint_row(i: Issue, key_w: int, status_w: int, age_w: int, repo_w: int, age_text: str,
                repos: Repos, selected: str | None,
                flags: dict[str, Flag] | None = None) -> Text:
    key = clean(i.key)
    row = Text()
    row.append(fit(key, key_w), style=f"bold {ACCENT}")
    row.append(GAP)
    mark, mark_style = _priority(i.priority)
    row.append(mark, style=mark_style)
    row.append(GAP)
    done_mark = i.category == "done"
    status_style = {"done": OK, "indeterminate": WARN}.get(i.category, "")
    if flags and i.key in flags:
        row.append(_fit_left(_status_cell(i, flags), status_w), style=f"bold {ACCENT}")
    else:
        row.append(fit(clean(i.status), status_w), style=status_style)
    row.append(GAP)
    row.append(age_text.rjust(age_w), style="dim" if age_text == "—" else "")
    row.append(GAP)
    if repo_w:
        row.append(fit(_repo_cell(i.key, repos), repo_w), style="dim")
        row.append(GAP)
    row.append(clean(i.summary), style="dim" if done_mark else "")
    if key == selected:
        row.stylize("reverse")
    return row


# ---- sessions

_GLYPHS = {"busy": ("●", OK), "idle": ("○", "")}
# A session with a derived state: its colour (glyph and label) and its glyph.
STATE_STYLE = {session_state.ACTIVE: OK, session_state.SHELL: "blue", session_state.HELD: ERROR,
               session_state.WAITING: WARN, session_state.IDLE: "dim"}
STATE_GLYPH = {session_state.ACTIVE: "●", session_state.SHELL: "●", session_state.HELD: "●",
               session_state.WAITING: "○", session_state.IDLE: "○"}
_STATE_W = 26
_STATE_MIN, _FLUFFLE_MIN = 12, 10  # how far each shrinks so that the age still fits


def _time_in_state(state: session_state.SessionState | None, now: float) -> str:
    """The `for` cell: `4m`, `>4m` when that is only a lower bound, '—' when unknown; blank without a state."""
    if state is None:
        return ""
    return (">" if state.floor and state.since is not None else "") + age(state.since, now)


def sessions_summary(view: SessionsView | None) -> str:
    if view is None:
        return ""
    in_fluffles = sum(1 for r in view.rows if r.fluffle != NO_FLUFFLE)
    return f"{len(view.rows)} live · {in_fluffles} in fluffles"


def sessions_body(view: SessionsView | None, error: str | None, width: int, now: float,
                  selected: str | None = None, tickets: dict[str, str] | None = None,
                  linked: frozenset[str] = frozenset()) -> Text:
    """One row per session: state glyph, name, ticket, state, cwd, fluffle label, time in state, age. A session
    without a derived state shows its listed activity instead. `selected` (a session id) is reversed. `tickets` maps
    session id to ticket key; the ticket column shows only when some listed session has a key, and the time-in-state
    column only when some session has a state. When the cwd would get too narrow the ticket column is dropped first,
    then the time in state, then the state shrinks and after it the fluffle label, so that the age still fits. A session
    id in `linked` has its state glyph replaced by LINK_MARK (the state column still says it).

    Under the fluffle note (if any) and above the rows sits the column header; sessions_row_line mirrors this layout.
    """
    reason = None
    if error:
        reason = clean(error) if clean(error).startswith("claude") else _reason("sessions", error)
    if view is None:
        return _with_error([], reason, width) if reason else Text("loading…", style="dim")
    lines: list[Text] = []
    if view.fluffle_note:
        lines.append(Text(clean(view.fluffle_note), style=WARN))
    names = [clean(r.session.name) or clean(r.session.session_id)[:8] for r in view.rows]
    states = [r.session.state for r in view.rows]
    acts = [clean(st.label if st else r.session.activity) for r, st in zip(view.rows, states)]
    fluffles = [clean(r.fluffle) for r in view.rows]
    name_w = _col(names + ["name"], 20)
    act_w = max(_col([a for a, st in zip(acts, states) if st] + ["state"], _STATE_W),
                _col([a for a, st in zip(acts, states) if not st], 8))
    fluffle_w = _col(fluffles + ["fluffle"], 28)
    ages = [age(r.session.started_at / 1000, now) if r.session.started_at else "" for r in view.rows]
    age_w = max(_col(ages, 4), len("age")) if _col(ages, 4) else 0
    times = [_time_in_state(st, now) for st in states]
    for_w = max(_col(times, 6), len("for")) if any(times) else 0
    spare = width - 2 - name_w - act_w - fluffle_w - age_w - 4 * len(GAP)  # what is left for the cwd
    keys = [clean((tickets or {}).get(r.session.session_id, "")) or "—" for r in view.rows]
    tick_w = _col(keys + ["ticket"], 20) if any(k != "—" for k in keys) else 0
    if tick_w and spare - tick_w - len(GAP) - (for_w + len(GAP) if for_w else 0) < 8:
        tick_w = 0
    if for_w and spare - for_w - len(GAP) < 8:
        for_w = 0
    cwd_w = spare - sum(w + len(GAP) for w in (tick_w, for_w) if w)
    cut = max(0, min(8 - cwd_w, act_w - _STATE_MIN))
    act_w, cwd_w = act_w - cut, cwd_w + cut
    cut = max(0, min(8 - cwd_w, fluffle_w - _FLUFFLE_MIN))
    fluffle_w, cwd_w = fluffle_w - cut, max(8, cwd_w + cut)
    if view.rows:
        lines.append(header([("name", name_w), *([("ticket", tick_w)] if tick_w else []),
                             ("state", act_w), ("cwd", cwd_w), ("fluffle", fluffle_w),
                             *([("for", for_w, "right")] if for_w else []),
                             *([("age", age_w, "right")] if age_w else [])], width, lead="  "))
    for r, name, key, act, fluffle, spent, started in zip(view.rows, names, keys, acts, fluffles, times, ages):
        state = r.session.state
        if r.session.kind == "background":
            glyph, colour = "◆", ACCENT
        elif state:
            glyph, colour = STATE_GLYPH[state.kind], STATE_STYLE[state.kind]
        else:
            glyph, colour = _GLYPHS.get(act, ("○", "dim"))
        row = Text()
        row.append(glyph + " ", style=colour)
        row.append(fit(name, name_w), style="bold")
        row.append(GAP)
        if tick_w:
            row.append(fit(key, tick_w), style="dim" if key == "—" else ACCENT)
            row.append(GAP)
        row.append(fit(act, act_w), style=STATE_STYLE[state.kind] if state else OK if act == "busy" else "dim")
        row.append(GAP)
        row.append(fit(tilde(clean(r.session.cwd)), cwd_w), style="dim")
        row.append(GAP)
        row.append(fit(fluffle, fluffle_w), style=ACCENT if fluffle != NO_FLUFFLE else "dim")
        if for_w:
            row.append(GAP)
            row.append(spent.rjust(for_w), style="dim")
        if age_w:
            row.append(GAP)
            row.append(started.rjust(age_w), style="dim")
        if r.session.session_id in linked:
            row = _link_first_cell(row)
        if selected is not None and r.session.session_id == selected:
            row.stylize("reverse")
        lines.append(row)
    if not view.rows:
        lines.append(Text("no live sessions", style="dim"))
    return _with_error(lines, reason, width)


def sessions_row_line(view: SessionsView, error: str | None, session_id: str) -> int | None:
    """Body line of `session_id`'s row in sessions_body (reason, fluffle note, header, rows); None if it isn't listed."""
    ids = [r.session.session_id for r in view.rows]
    if session_id not in ids:
        return None
    return (1 if error else 0) + (1 if view.fluffle_note else 0) + 1 + ids.index(session_id)


# ---- worktrees

def worktrees_summary(repos: list[RepoTrees] | None) -> str:
    if repos is None:
        return ""
    return f"{len(repos)} repos · {sum(len(r.rows) for r in repos)} trees"


def _tree_path(row: TreeRow, repo: str) -> str:
    path = clean(row.tree.path)
    if path != repo and path.startswith(repo.rstrip("/") + "/"):
        return path[len(repo.rstrip("/")) + 1:]
    return tilde(path)


def _tree_state(row: TreeRow) -> Text:
    out = Text()
    if row.tree.prunable is not None:
        out.append("(prunable)", style=WARN)
        return out
    if row.tree.bare:
        out.append("(bare)", style="dim")
        return out
    if row.error or row.status is None:
        out.append("?", style=WARN)
        return out
    st = row.status
    bits = []
    if st.changed:
        bits.append((f"✎{st.changed}", WARN))
    if st.untracked:
        bits.append((f"?{st.untracked}", WARN))
    if st.ahead:
        bits.append((f"↑{st.ahead}", ACCENT))
    if st.behind:
        bits.append((f"↓{st.behind}", ACCENT))
    if not bits:
        bits.append(("clean", OK))
    for n, (s, style) in enumerate(bits):
        out.append((" " if n else "") + s, style=style)
    if row.tree.locked is not None:
        out.append(" locked", style="dim")
    return out


def _tree_tail(row: TreeRow, counts: dict[str, int]) -> Text:
    """State plus the live session count: the part of a row that is never cropped."""
    tail = _tree_state(row)
    if n := counts.get(row.tree.path):
        tail.append(f"  ●{n}", style=OK)
    return tail


def worktrees_body(
    repos: list[RepoTrees] | None,
    counts: dict[str, int],
    error: str | None,
    width: int,
    selected: str | None = None,
    linked: frozenset[str] = frozenset(),
) -> Text:
    """Each repo, then its worktrees: branch, path, change state, live session count. A worktree path in `linked` has
    LINK_MARK in its lead blank."""
    reason = _reason("worktrees", error) if error else None
    if repos is None:
        return _with_error([], reason, width) if reason else Text("loading…", style="dim")
    lines: list[Text] = []
    rows = [
        (r, clean(r.tree.branch or ("(bare)" if r.tree.bare else "(detached)")), _tree_path(r, clean(repo.repo)),
         _tree_tail(r, counts))
        for repo in repos for r in repo.rows
    ]
    tail_w = max((t.cell_len for *_, t in rows), default=0)
    room = width - 2 - 2 * len(GAP) - tail_w  # cells left for branch and path
    branch_w = min(_col([b for _, b, _, _ in rows] + ["branch"], 24), max(4, room - 8))
    path_w = min(_col([p for _, _, p, _ in rows] + ["path"], 1000), max(4, room - branch_w))
    cells = iter(rows)
    if rows:
        lines.append(header([("branch", branch_w), ("path", path_w), ("state " + TREE_LEGEND, 0)], width, lead="  "))
    for repo in repos:
        name = clean(os.path.basename(repo.repo.rstrip("/")) or repo.repo)
        head = Text(name, style="bold")
        if repo.local_branches is not None and repo.remote_branches is not None:
            head.append(f"  local {repo.local_branches} · remote {repo.remote_branches}", style="dim")
        if repo.error:
            head.append(f"  {clean(repo.error)}", style=WARN)
        if repo.repo == selected:
            head.stylize("reverse")
        lines.append(head)
        for tree_row in repo.rows:
            _, branch, path, tail = next(cells)
            row = Text("  ")
            row.append(fit(branch, branch_w), style=ACCENT)
            row.append(GAP)
            row.append(fit(path, path_w), style="dim")
            row.append(GAP)
            row.append_text(tail)
            lines.append(_link_first_cell(row) if tree_row.tree.path in linked else row)
    if not repos:
        lines.append(Text("no repos found", style="dim"))
    return _with_error(lines, reason, width)


def worktrees_header_line(repos: list[RepoTrees], repo: str, error: str | None) -> int | None:
    """Body line index of `repo`'s header, or None if it isn't listed; matches worktrees_body's layout."""
    line = (1 if error else 0) + (1 if any(r.rows for r in repos) else 0)
    for r in repos:
        if r.repo == repo:
            return line
        line += 1 + len(r.rows)
    return None


# ---- containers

DASH = "—"
_KI = 1024
_UNITS = ("KiB", "MiB", "GiB", "TiB")
_TAG_W = len("[docker]")
_CPU_W = len("100.0%")
_MEM_W = len("1023 MiB")
_MEMPCT_W = len("99%")
_NAME_MIN = 10
_STATUS_MIN = 10
# (full tag, CPU %, memory %, disk), richest first: the tag shortens first, then disk, memory % and CPU % drop.
_LAYOUTS = (
    (True, True, True, True),
    (False, True, True, True),
    (False, True, True, False),
    (False, True, False, False),
    (False, False, False, False),
)


def bytes_text(n: int | None) -> str:
    """Bytes in binary units: "512 B", "4.0 KiB", "412 MiB", "4.1 GiB"; "—" when unknown."""
    if n is None:
        return DASH
    if n < _KI:
        return f"{n} B"
    value = float(n)
    for unit in _UNITS:
        value /= _KI
        if value < _KI or unit == _UNITS[-1]:
            return f"{value:.1f} {unit}" if value < 10 else f"{value:.0f} {unit}"
    return DASH  # unreachable


def _engines(cfg: ContainersConfig) -> list[str]:
    return [e for e in ENGINES if getattr(cfg, e)]


def _engine_reason(engine: str, error: str) -> str:
    """"podman machine stopped" → "podman: machine stopped"; "docker: not running" stays as it is."""
    error = clean(error)
    if error.lower().startswith(engine + ":"):
        return error
    if error.lower().startswith(engine + " "):
        return f"{engine}: {error[len(engine) + 1:]}"
    return f"{engine}: {error}"


def containers_summary(lists: list[EngineList] | None) -> str:
    if lists is None:
        return ""
    every = [c for el in lists for c in el.containers]
    running = sum(1 for c in every if c.state == "running")
    return f"{running} running · {len(every) - running} exited"


def _used_cap(used: str, cap: str | None, merge_units: bool) -> str:
    """"4.1 GiB/100 GiB", or "4.1/100 GiB" when merging and both share a unit; just `used` with no capacity."""
    if cap is None:
        return used
    u, c = used.rpartition(" "), cap.rpartition(" ")
    if merge_units and u[1] and c[1] and u[2] == c[2]:
        return f"{u[0]}/{cap}"
    return f"{used}/{cap}"


def _totals_text(engine: str, t: EngineTotals, used_w: int, tier: int, prune: bool) -> str:
    used = bytes_text(t.used)
    cap = bytes_text(t.capacity) if t.capacity else None
    recl = bytes_text(t.reclaimable)
    if tier == 0:
        out = f"{engine}  {used.rjust(used_w)}"
        if cap:
            out += f" / {cap}"
        out += f" · {recl} reclaimable"
    elif tier == 1:
        out = f"{engine} {_used_cap(used, cap, False)} · {recl} recl"
    elif tier == 2:
        out = f"{engine[0].upper()} {_used_cap(used, cap, True)} · {recl} recl"
    else:  # narrowest: reclaimable goes before the prune hint does
        out = f"{engine[0].upper()} {_used_cap(used, cap, True)}"
    return out + (" · prune?" if prune else "")


def _totals_lines(lists: list[EngineList] | None, totals: list[EngineTotals] | None, cfg: ContainersConfig,
                  width: int) -> list[Text]:
    """One line per enabled engine: its totals, or the reason it has none. Every line uses the same (first) tier
    that fits the width: full, then "recl", then a one-letter engine tag with merged units, then without the
    reclaimable figure (the used/capacity numbers and the prune hint are the last to go)."""
    list_errors = {el.engine: el.error for el in lists or [] if el.error}
    by_engine = {t.engine: t for t in totals or []}
    plan: list[tuple[str, str | None, EngineTotals | None]] = []  # (engine, reason, totals)
    for engine in _engines(cfg):
        t = by_engine.get(engine)
        error = list_errors.get(engine) or (t.error if t else None)
        plan.append((engine, _engine_reason(engine, error) if error else None, None if error else t))
    used_w = max((len(bytes_text(t.used)) for _, _, t in plan if t is not None), default=0)
    texts: dict[int, list[str]] = {}
    for tier in (0, 1, 2, 3):
        texts[tier] = [
            _totals_text(e, t, used_w, tier, _prune(t, cfg)) if t is not None else ""
            for e, _, t in plan
        ]
        if all(cell_len(x) <= width for x in texts[tier]):
            break
    out = []
    for n, (engine, reason, t) in enumerate(plan):
        if reason is not None:
            out.append(Text(reason, style="dim" if reason.endswith("not installed") else WARN))
        elif t is None:
            out.append(Text(f"{engine}  {DASH}", style="dim"))
        else:
            out.append(Text(texts[tier][n], style=_fill_style(t, cfg)))
    return out


def _prune(t: EngineTotals, cfg: ContainersConfig) -> bool:
    return t.reclaimable is not None and t.reclaimable > 0 and t.reclaimable >= cfg.prune_hint_gb * _KI**3


def _fill_style(t: EngineTotals, cfg: ContainersConfig) -> str:
    if not t.capacity or t.used is None:
        return ""
    pct = 100 * t.used / t.capacity
    if pct >= cfg.crit_pct:
        return ERROR
    if pct >= cfg.warn_pct:
        return WARN
    return ""


def _disk_text(d: Disk | None) -> str:
    if d is None:
        return DASH
    out = bytes_text(d.layer)
    if d.volumes is None:
        out += " + vol ?"
    elif d.volumes:
        out += f" + {bytes_text(d.volumes)}"
    return out + ("*" if d.shared else "")


def _cpu_text(s: Stats | None) -> str:
    return f"{s.cpu_pct:.1f}%" if s and s.cpu_pct is not None else DASH


def _mem_text(s: Stats | None, with_pct: bool) -> str:
    used = bytes_text(s.mem_bytes if s else None).rjust(_MEM_W)
    if not with_pct:
        return used
    pct = f"{s.mem_pct:.0f}%" if s and s.mem_pct is not None else DASH
    return f"{used} {pct.rjust(_MEMPCT_W)}"


def _layout(width: int, name_col: int, status_col: int, disk_w: int) -> tuple[bool, bool, bool, bool, int]:
    """The richest column set that leaves room for a short name and status; also returns the fixed cells."""
    need = min(name_col, _NAME_MIN) + min(status_col, _STATUS_MIN)
    for full_tag, cpu, mem_pct, disk in _LAYOUTS:
        fixed = 2 + (_TAG_W if full_tag else 1) + 2 * len(GAP) + len(GAP) + _MEM_W
        fixed += (len(GAP) + _CPU_W) if cpu else 0
        fixed += (1 + _MEMPCT_W) if mem_pct else 0
        fixed += (len(GAP) + disk_w) if disk else 0
        if fixed + need <= width:
            return full_tag, cpu, mem_pct, disk, fixed
    return *_LAYOUTS[-1], fixed


def _container_plan(lists: list[EngineList], cfg: ContainersConfig, down: list[Stack] | None
                    ) -> tuple[list[tuple], list[Container], int]:
    """The rows below the column header, in display order, as `(key, kind, payload)`: a live stack header
    ("head", (project, containers)), a container ("ctr", (container, lead, dim)) or a down stack ("down", project).
    Every row is selectable. One-off (`compose run`) containers stay under their stack, dimmed. Also returns the
    containers shown (for the column widths) and how many exited ones were cut."""
    enabled = _engines(cfg)
    by_engine = {el.engine: el for el in lists if el.engine in enabled}
    plan: list[tuple] = []
    shown: list[Container] = []
    for engine in enabled:
        el = by_engine.get(engine)
        if el is None:
            continue
        groups = group(el.containers).running
        for project, cs in groups:
            lead = ""
            if project:
                plan.append((("stack", engine, project), "head", (project, cs)))
                lead = "  "
            for c in cs:
                plan.append((("ctr", engine, c.id), "ctr", (c, lead, c.state != "running" or c.oneoff)))
            shown.extend(cs)
        if el.error:
            continue  # the engine's list failed: whether a stack is down isn't known
        live = {p for p, _ in groups}
        gone = sorted({s.project for s in down or [] if s.engine == engine and s.project not in live})
        plan.extend((("stack", engine, p), "down", p) for p in gone)
    exited = group([c for e in enabled if e in by_engine for c in by_engine[e].containers])
    plan.extend((("ctr", c.engine, c.id), "ctr", (c, "", True)) for c in exited.exited)
    shown.extend(exited.exited)
    return plan, shown, exited.more_exited


def containers_rows(lists: list[EngineList] | None, cfg: ContainersConfig, down: list[Stack] | None) -> list[tuple]:
    """The selectable row keys in display order: `("stack", engine, project)` and `("ctr", engine, id)`."""
    if lists is None:
        return []
    return [key for key, _, _ in _container_plan(lists, cfg, down)[0]]


def containers_row_line(lists: list[EngineList] | None, stats: dict | None, disk: dict | None,
                        totals: list[EngineTotals] | None, cfg: ContainersConfig, error: str | None, width: int,
                        down: list[Stack] | None, key: tuple) -> int | None:
    """Body line index of the row `key`, or None if it isn't listed; matches containers_body's layout."""
    if lists is None:
        return None
    plan, shown, _ = _container_plan(lists, cfg, down)
    keys = [k for k, _, _ in plan]
    if key not in keys:
        return None
    top = (1 if error else 0) + len(_totals_lines(lists, totals, cfg, width)) + (1 if shown else 0)
    return top + keys.index(key)


def containers_body(lists: list[EngineList] | None, stats: dict | None, disk: dict | None,
                    totals: list[EngineTotals] | None, cfg: ContainersConfig, error: str | None, width: int,
                    selected: tuple | None = None, down: list[Stack] | None = None,
                    linked: frozenset[tuple[str, str]] | None = None) -> Text:
    """Per-engine totals on top, then each engine's compose stacks (with their state) and project-less running
    containers, then its remembered stacks that are down, then recent exited containers. The `selected` row key
    (see containers_rows) is reversed.

    Stats and disk are joined by (engine, id); anything not fetched yet shows "—". One engine's failure only
    replaces that engine's totals line with a reason; the other engine's rows and totals stay. Containers whose
    (engine, id) is in `linked` carry LINK_MARK; `linked` None leaves the layout alone, any set (even empty) shifts every
    line right by LINK_LEAD, so the table never moves as the marks come and go.
    """
    reason = _reason("containers", error) if error else None
    full_width = width
    if linked is not None:
        width -= LINK_LEAD
    lines = _totals_lines(lists, totals, cfg, width)
    if lists is None:
        if reason is None:
            lines.append(Text("loading…", style="dim"))
        return _with_error(lines, reason, full_width)
    plan, shown, more_exited = _container_plan(lists, cfg, down)

    def cell(c: Container):
        found = find_stats(stats, c.engine, c.id) if stats is not None else None
        d = find_stats(disk, c.engine, c.id) if disk is not None else None
        return found, d

    cells = {id(c): cell(c) for c in shown}
    names = {id(c): (clean(c.name) or "?") + (" (run)" if c.oneoff else "") for c in shown}
    statuses = {id(c): clean(c.status) or clean(c.state) for c in shown}
    disks = {id(c): _disk_text(cells[id(c)][1]) for c in shown}
    name_col = _col([*names.values(), "name"], 24)
    status_col = _col(list(statuses.values()), 22)  # not widened for its label: it would take room from the name
    disk_w = _col(list(disks.values()), 24)  # not widened for its label: the name column needs the room more
    full_tag, cpu_on, pct_on, disk_on, fixed = _layout(width, name_col, status_col, disk_w)
    room = max(2, width - fixed)
    # The name gets the room first; status keeps its short minimum.
    name_w = min(name_col, max(4, room - min(status_col, _STATUS_MIN)))
    status_w = max(1, min(status_col, room - name_w))

    def row(c: Container, lead: str, dim: bool) -> Text:
        s, _ = cells[id(c)]
        out = Text(lead)
        tag = f"[{c.engine}]" if full_tag else c.engine[:1].upper()
        out.append(fit(tag, _TAG_W if full_tag else 1), style="dim" if dim else ACCENT)
        out.append(GAP)
        out.append(fit(names[id(c)], name_w + 2 - len(lead)), style="dim" if dim else "bold")
        out.append(GAP)
        status = statuses[id(c)]
        healthy = "healthy" in status and "unhealthy" not in status
        out.append(fit(status, status_w), style="dim" if dim else (OK if healthy else ""))
        if cpu_on:
            out.append(GAP)
            out.append(("" if dim else _cpu_text(s)).rjust(_CPU_W))
        out.append(GAP)
        mem_w = _MEM_W + ((1 + _MEMPCT_W) if pct_on else 0)
        out.append(("" if dim else _mem_text(s, pct_on)).rjust(mem_w))
        if disk_on:
            out.append(GAP)
            out.append(fit(disks[id(c)], disk_w), style="dim" if dim else "")
        ports = " ".join(clean(p) for p in c.ports)
        if ports and not dim and out.cell_len + len(GAP) + cell_len(ports) <= width:
            out.rstrip()
            out.append(GAP)
            out.append(ports, style=ACCENT)
        if dim:
            out.stylize("dim")
        out.rstrip()
        return out

    if shown:
        mem_w = _MEM_W + ((1 + _MEMPCT_W) if pct_on else 0)
        lines.append(header([
            ("engine" if full_tag else " ", _TAG_W if full_tag else 1),
            ("name", name_w + 2),
            ("status", status_w),
            *([("cpu", _CPU_W, "right")] if cpu_on else []),
            ("mem", mem_w, "right"),
            *([("disk", disk_w)] if disk_on else []),
        ], width))
    tagged = len(_engines(cfg)) > 1  # stack rows name their engine only when there is more than one

    def stack_tag(engine: str) -> Text:
        if not tagged:
            return Text()
        return Text(f"[{engine}]" if full_tag else engine[:1].upper(), style=ACCENT) + Text(GAP)

    marked: set[int] = set()
    for key, kind, payload in plan:
        if kind == "head":
            project, cs = payload
            line = stack_tag(key[1])
            line.append(clean(project), style="bold")
            line.append(f"  {stack_state(cs)}", style="dim")
        elif kind == "down":
            line = stack_tag(key[1])
            line.append(f"{clean(payload)} (down)")
            line.stylize("dim")
        else:
            line = row(*payload)
        if key == selected:
            line.stylize("reverse")
        if linked and key[0] == "ctr" and key[1:] in linked:
            marked.add(len(lines))
        lines.append(line)
    if more_exited:
        lines.append(Text(f"+{more_exited} more", style="dim"))
    if not plan:
        lines.append(Text("no containers", style="dim"))
    if linked is not None:
        lines = _with_lead(lines, marked)
    return _with_error(lines, reason, full_width)


# ---- reviews

# Marker and label differ per kind, so the kind reads without colour too: (wide label, narrow label, style).
# A started, unsent review: orange1 (214) falls back to bright yellow on a 16-colour terminal. dark_orange (208) would
# fall back to bright red, which is the NO REVIEWERS badge's alone.
DRAFT_REVIEW_STYLE = "bold orange1"
_KINDS = {
    # The label also carries the count of the operator's pending tasks (see _kind).
    DRAFT_REVIEW: ("✐ UNSENT", "✐", DRAFT_REVIEW_STYLE),
    REREVIEW: ("↻ RE-REVIEW", "↻ RR", f"bold {OK}"),
    REVIEW: ("● REVIEW", "● RV", WARN),
    MINE: ("✎ YOURS", "✎ YR", "bold magenta"),
    # Quiet rows: nothing for the operator to do now. Plain dim, never an alert colour: red is the NO REVIEWERS
    # badge's alone.
    WAITING: ("… WAITING", "… WT", "dim"),
    ON_AUTHOR: ("⋯ ON AUTHOR", "⋯ AU", "dim"),
    YOU_APPROVED: ("✓ APPROVED", "✓ AP", "dim"),
    DRAFT: ("◌ DRAFT", "◌ DR", "dim"),
}
_UNKNOWN_KIND = ("? CHECK", "? CK", "dim")
# An unknown row from the operator's own PRs reads apart from a reviewer-side one by its label; like it, plain dim.
_UNKNOWN_MINE = ("? YOURS", "? YR", "dim")
_ALL_KINDS = [*_KINDS.values(), _UNKNOWN_KIND, _UNKNOWN_MINE, ("✐ UNSENT 99", "✐ 99", "")]  # with a count
_KIND_W = max(cell_len(wide) for wide, _, _ in _ALL_KINDS)
_KIND_NARROW_W = max(cell_len(narrow) for _, narrow, _ in _ALL_KINDS)
NARROW_REVIEWS = 60  # at or below this width the label shrinks to two letters; the marker stays
STALE = " ⚠"
TAIL_STYLE = "magenta"
_STATUS = re.compile(r"(\d{3})\b")


def _kind(item: ReviewItem) -> tuple[str, str, str]:
    if item.kind == DRAFT_REVIEW:
        wide, narrow, style = _KINDS[DRAFT_REVIEW]
        n = min(item.my_pending, 99)
        return (f"{wide} {n}", f"{narrow} {n}", style) if n > 0 else (wide, f"{narrow} ?", style)
    if item.kind in _KINDS:
        return _KINDS[item.kind]
    return _UNKNOWN_MINE if item.authored else _UNKNOWN_KIND


def _tail(item: ReviewItem, short: bool = False) -> str:
    """What a YOURS row is waiting on besides its tasks: "changes requested" ("changes" when short). The open-task
    count has its own column."""
    if item.kind != MINE or not item.changes_requested:
        return ""
    return "changes" if short else "changes requested"


def _repo_error(repo: str, message: str) -> str:
    """A per-repo error line. The authored listing's line shows a status code only, never Bitbucket's text (which
    can echo the workspace or the operator's uuid); glance's own fixed texts have no status prefix and pass as is."""
    message = clean(message)
    if repo == MY_PRS_ERROR:
        status = _STATUS.match(message)
        if status:
            message = f"status {status[1]}"
    return f"{clean(repo)}: {message}"


def _since(when: datetime | None, now: datetime) -> str:
    """Age of a timestamp as 2s/5m/3h/2d; '' when it is missing (the epoch stands in for missing)."""
    if when is None or when.timestamp() <= 0:
        return ""
    return age(when.timestamp(), now.timestamp())


def _stale(item: ReviewItem, now: datetime, stale_days: int) -> bool:
    return item.updated.timestamp() > 0 and now - item.updated > timedelta(days=stale_days)


NO_REVIEWERS = "NO REVIEWERS"
NO_REVIEWERS_NARROW = "NO REV"
NO_REVIEWERS_STYLE = "bold reverse red"
GROUPS = ("mine", "assigned to me")
# Activity -> (marker, style). The marker keeps it readable without colour.
_ACTIVITY = {
    APPROVED: ("✓", OK),
    ACTIVE: ("●", WARN),
    IDLE: ("", ""),
}
_UNSURE = ("?", "dim")
# The open-task count: noticeable, never red (the NO REVIEWERS badge's alone), and kept on dimmed rows.
TASKS_MARK = "☐"
TASKS_STYLE = f"bold {ACCENT}"


def _tasks_cell(item: ReviewItem) -> tuple[str, str]:
    """(text, style): "☐N" for N open tasks, a dim "?" when unknown, nothing for none."""
    if item.open_tasks is None:
        return "?", "dim"
    return (f"{TASKS_MARK}{item.open_tasks}", TASKS_STYLE) if item.open_tasks > 0 else ("", "")


def needs_reviewers(item: ReviewItem) -> bool:
    """One of the operator's own PRs, not a draft, with no reviewers at all."""
    return item.authored and not item.draft and not item.reviewers


def _updated_key(item: ReviewItem) -> float | None:
    if item.updated.timestamp() <= 0:
        return None
    return -item.updated.timestamp()  # bigger is older, so ▼ (the first direction) is the oldest update first


REVIEW_COLUMNS = Columns((
    Column("kind", "kind"),  # the source's order (kind, then oldest first): the default
    Column("repo", "repo", key=lambda i: clean(i.repo).casefold()),
    Column("pr", "pr", key=lambda i: i.pr_id),
    Column("title", "title", key=lambda i: clean(i.title).casefold()),
    Column("tasks", TASKS_MARK, desc=True, key=lambda i: i.open_tasks),
    Column("reviewers", "reviewers", key=lambda i: _reviewers_plain(i, False).casefold() or None),
    Column("waiting", "waiting on", key=lambda i: _tail(i) or None),
    Column("age", "age", desc=True, key=_updated_key),
), "kind")
REVIEW_DEFAULT = REVIEW_COLUMNS.default


def review_layout(view: ReviewsView | None, sort: Sort = REVIEW_DEFAULT,
                  grouped: bool = False) -> list[ReviewItem | str]:
    """The rows in display order; with `grouped`, each group is led by its name (a str). The default order is the
    source's (kind, then oldest first); a column sort keeps it between rows that tie, and grouping keeps the sort
    within each group."""
    items = REVIEW_COLUMNS.sort_rows(list(view.items) if view else [], sort)
    if not grouped:
        return list(items)
    out: list[ReviewItem | str] = []
    for name, members in zip(GROUPS, ([i for i in items if i.authored], [i for i in items if not i.authored])):
        if members:
            out += [name, *members]
    return out


def review_order(view: ReviewsView | None, sort: Sort = REVIEW_DEFAULT, grouped: bool = False) -> list[ReviewItem]:
    return [r for r in review_layout(view, sort, grouped) if not isinstance(r, str)]


def _reviewer_parts(r: Reviewer) -> tuple[str, str]:
    """(text, style) for one reviewer: their first name with the activity marker."""
    marker, style = _ACTIVITY.get(r.activity, _UNSURE)
    first = clean(r.name).split(" ")[0] or "?"
    return (f"{marker}{first}" if marker != "?" else f"{first}?"), style


def _reviewers_cell(item: ReviewItem, width: int, narrow: bool) -> Text:
    """The reviewers cell: coloured names cut with "+N", the no-reviewers badge, or nothing for a row without any
    reviewers data (a reviewer-side row whose PR lists no one else)."""
    out = Text()
    if needs_reviewers(item):
        out.append(fit(NO_REVIEWERS_NARROW if narrow else NO_REVIEWERS, width), style=NO_REVIEWERS_STYLE)
        return out
    if not item.reviewers:
        if item.authored:
            out.append(fit("no reviewers", width), style="dim")
        return out
    parts = [_reviewer_parts(r) for r in item.reviewers]
    for n, (text, style) in enumerate(parts):
        sep = ", " if n else ""
        rest = len(parts) - n - 1
        more = f" +{rest}" if rest else ""
        if cell_len(out.plain) + cell_len(sep + text + more) > width and n:
            left = f" +{len(parts) - n}"
            if cell_len(out.plain) + cell_len(left) <= width:
                out.append(left, style="dim")
            break
        out.append(sep)
        out.append(text, style=style)
    out.truncate(width, overflow="ellipsis")
    return out


def _reviewers_plain(item: ReviewItem, narrow: bool) -> str:
    if needs_reviewers(item):
        return NO_REVIEWERS_NARROW if narrow else NO_REVIEWERS
    if not item.reviewers:
        return "no reviewers" if item.authored else ""
    return ", ".join(_reviewer_parts(r)[0] for r in item.reviewers)


def reviews_summary(view: ReviewsView | None, sort: Sort = REVIEW_DEFAULT, grouped: bool = False) -> str:
    if view is None:
        return ""
    counts = {REVIEW: 0, REREVIEW: 0, MINE: 0, DRAFT_REVIEW: 0}
    unknown = quiet = 0
    for item in view.items:
        if item.kind in counts:
            counts[item.kind] += 1
        elif item.kind in QUIET:
            quiet += 1
        else:
            unknown += 1
    out = f"{counts[DRAFT_REVIEW]} unsent · " if counts[DRAFT_REVIEW] else ""
    out += f"{counts[REVIEW]} to review · {counts[REREVIEW]} re-review"
    out += f" · {counts[MINE]} yours" if counts[MINE] else ""
    out += f" · {unknown} unchecked" if unknown else ""
    out += f" · {quiet} quiet" if quiet else ""
    if lonely := sum(1 for i in view.items if needs_reviewers(i)):
        out += f" · ⚠ {lonely} without reviewers"
    tag = REVIEW_COLUMNS.tag(sort)
    out += f" · {tag}" if tag else ""
    return out + (" · grouped" if grouped else "")


def reviews_body(view: ReviewsView | None, error: str | None, width: int, now: datetime, stale_days: int,
                 selected: int | None = None, sort: Sort = REVIEW_DEFAULT, grouped: bool = False,
                 shown: list[str] | None = None, linked: frozenset[tuple[str, int]] = frozenset()) -> Text:
    """One row per PR (kind, repo, #id, title, open tasks, reviewers, tail, age, stale mark), then per-repo errors
    dimmed. A (repo, id) in `linked` has the glyph of its kind label replaced by LINK_MARK.

    Rows follow review_layout(view, sort, grouped): body line 1 + n (after the column header, and the one-line reason
    when there is an error) is layout row n, a group name or a PR; `selected` indexes the PRs in that order. Quiet
    rows (waiting, drafts, approved, on the author) are dimmed cell by cell, so the no-reviewers badge and the task
    count stay loud. The task count's few cells come off the title first: the reviewers' third is taken after it.
    The tail is only on YOURS rows. At or below NARROW_REVIEWS cells the kind label shrinks to two letters.
    """
    reason = _reason("bitbucket", error) if error else None
    if view is None:
        return _with_error([], reason, width) if reason else Text("loading…", style="dim")
    lines: list[Text] = []
    layout = review_layout(view, sort, grouped)
    items = [r for r in layout if not isinstance(r, str)]
    narrow = width <= NARROW_REVIEWS
    kind_w = _KIND_NARROW_W if narrow else _KIND_W
    ids = [f"#{i.pr_id}" for i in items]
    ages = [_since(i.updated, now) for i in items]
    label = REVIEW_COLUMNS.label(sort)
    mark = (label, sort.arrow) if label else None
    id_w = _col(ids + [_marked("pr", mark)], 8)
    age_w = max(_col(ages, 4), cell_len(_marked("age", mark))) if _col(ages, 4) else 0
    stale_w = cell_len(STALE) if any(_stale(i, now, stale_days) for i in items) else 0
    # The task count is a few cells wide and never cropped; it is dropped when no row has a count or an unknown.
    tasks_w = _col([_tasks_cell(i)[0] for i in items], 8)
    fixed = (kind_w + id_w + age_w + stale_w + 3 * len(GAP) + (len(GAP) if age_w else 0)
             + (tasks_w + len(GAP) if tasks_w else 0))
    room = max(0, width - fixed)  # cells left for repo, title, reviewers and tail; the task count came out first
    # The reviewers take at most a third of that, but always room for the badge when a row needs it.
    plain = [_reviewers_plain(i, narrow) for i in items]
    rev_w = min(_col(plain, 32), room // 3)
    if any(needs_reviewers(i) for i in items):
        rev_w = min(room, max(rev_w, cell_len(NO_REVIEWERS_NARROW if narrow else NO_REVIEWERS)))
    room = max(0, room - (rev_w + len(GAP) if rev_w else 0))
    # The tail takes at most half of what repo, title and tail share: short forms when the long ones don't fit, then
    # cropped as a last resort.
    tails = [_tail(i) for i in items]
    if narrow or _col(tails, room) > room // 2:
        tails = [_tail(i, short=True) for i in items]
    tail_w = _col(tails, room // 2)
    tail_of = {id(i): t for i, t in zip(items, tails)}
    room = max(0, room - (tail_w + len(GAP) if tail_w else 0))
    repo_w = min(_col([clean(i.repo) for i in items], 24), max(4, room // 3))
    title_w = max(1, room - repo_w)
    cells = [("kind", kind_w), ("repo", repo_w), ("pr", id_w), ("title", title_w),
             *([(TASKS_MARK, tasks_w, "right")] if tasks_w else []),
             *([("reviewers", rev_w)] if rev_w else []),
             *([("waiting on", tail_w)] if tail_w else []),
             *([("age", age_w, "right")] if age_w else [])]
    if shown is not None:  # the sortable columns drawn, for ←/→
        ids = {c.label: c.id for c in REVIEW_COLUMNS.columns}
        shown[:] = [ids[c[0]] for c in cells if c[0] in ids]  # a header with no sort column is skipped
    if items:
        lines.append(header(cells, width, mark=mark))
    n = 0
    for entry in layout:
        if isinstance(entry, str):
            count = sum(1 for i in items if i.authored == (entry == GROUPS[0]))
            lines.append(Text(fit(f"{entry} · {count}", width), style="bold"))
            continue
        item = entry
        hush = item.kind in QUIET
        wide_label, narrow_label, style = _kind(item)
        row = Text()
        row.append(fit(narrow_label if narrow else wide_label, kind_w), style=style)
        row.append(GAP)
        row.append(fit(clean(item.repo), repo_w), style="dim")
        row.append(GAP)
        row.append(fit(f"#{item.pr_id}", id_w), style="dim" if hush else ACCENT)
        row.append(GAP)
        row.append(fit(clean(item.title), title_w), style="dim" if hush else "")
        if tasks_w:
            row.append(GAP)
            text, tasks_style = _tasks_cell(item)
            row.append(text.rjust(tasks_w), style=tasks_style)  # its own style, dimmed row or not
        if rev_w:
            row.append(GAP)
            cell = _reviewers_cell(item, rev_w, narrow)
            if hush and not needs_reviewers(item):
                cell.stylize("dim")
            row.append(cell)
            row.append(" " * (rev_w - cell.cell_len))
        if tail_w:
            row.append(GAP)
            row.append(fit(tail_of[id(item)], tail_w), style=TAIL_STYLE)
        if age_w:
            row.append(GAP)
            row.append(_since(item.updated, now).rjust(age_w), style="dim")
        if stale_w:
            row.append(STALE if _stale(item, now, stale_days) else " " * stale_w, style=f"bold {WARN}")
        if (item.repo, item.pr_id) in linked:
            row = _link_first_cell(row)
        if n == selected:
            row.stylize("reverse")
        lines.append(row)
        n += 1
    if not items:
        lines.append(Text("no open pull requests", style="dim"))
    for repo, message in view.repo_errors.items():
        lines.append(Text(_repo_error(repo, message), style="dim"))
    return _with_error(lines, reason, width)


# ---- available

_HIGH = {"highest", "high", "blocker", "critical"}
_LOW = {"low", "lowest", "minor", "trivial"}


def _priority(name: str | None) -> tuple[str, str]:
    p = clean(name or "").lower()
    if p in _HIGH:
        return "▲", WARN
    if p in _LOW:
        return "▼", "dim"
    return "·", "dim"




def _created_key(issue) -> float | None:
    if issue.created is None or issue.created.timestamp() <= 0:
        return None
    return -issue.created.timestamp()  # bigger is older, so ▼ (the first direction) is oldest first


AVAILABLE_COLUMNS = Columns((
    Column("rank", ""),  # the JQL's own order (ORDER BY Rank): the default, with no header cell
    Column("key", "key", key=key_order),
    Column("priority", PRIORITY_LABEL, desc=True, key=lambda i: priority_rank(i.priority)),
    Column("type", "type", key=lambda i: clean(i.type).casefold()),
    Column("summary", "summary", key=lambda i: clean(i.summary).casefold()),
    Column("age", "age", desc=True, key=_created_key),
), "rank")
AVAILABLE_DEFAULT = AVAILABLE_COLUMNS.default


def available_order(view: AvailableView | None, sort: Sort = AVAILABLE_DEFAULT) -> list:
    return AVAILABLE_COLUMNS.sort_rows(view.issues, sort) if view else []


def available_summary(view: AvailableView | None, sort: Sort = AVAILABLE_DEFAULT) -> str:
    if view is None:
        return ""
    tag = AVAILABLE_COLUMNS.tag(sort)
    return str(len(view.issues)) + (f" · {tag}" if tag else "")


def available_body(view: AvailableView | None, error: str | None, width: int, now: datetime,
                   selected: int | None = None, sort: Sort = AVAILABLE_DEFAULT,
                   shown: list[str] | None = None) -> Text:
    """One row per unclaimed issue: key, priority marker, type, summary, age since creation; in the JQL's order
    unless sorted by a column, whose header carries the arrow. `shown` is filled with the sortable column ids."""
    reason = _reason("jira", error) if error else None
    if view is None:
        return _with_error([], reason, width) if reason else Text("loading…", style="dim")
    lines: list[Text] = []
    issues = available_order(view, sort)
    label = AVAILABLE_COLUMNS.label(sort)
    mark = (label, sort.arrow) if label else None
    keys = [clean(i.key) for i in issues]
    types = [clean(i.type) for i in issues]
    ages = [_since(i.created, now) for i in issues]
    key_w = _col(keys + [_marked("key", mark)], 14)
    type_w = _col(types + [_marked("type", mark)], 10)
    age_w = max(_col(ages, 4), cell_len(_marked("age", mark))) if _col(ages, 4) else 0
    fixed = key_w + 1 + type_w + 3 * len(GAP) + (age_w + len(GAP) if age_w else 0)
    summary_w = max(1, width - fixed)
    cells = [("key", key_w), (PRIORITY_LABEL, 1), ("type", type_w), ("summary", summary_w),
             *([("age", age_w, "right")] if age_w else [])]
    if shown is not None:
        ids = {c.label: c.id for c in AVAILABLE_COLUMNS.columns}
        shown[:] = ["rank", *(ids[c[0]] for c in cells)]
    if issues:
        lines.append(header(cells, width, mark=mark))
    for n, (issue, key, kind, ago) in enumerate(zip(issues, keys, types, ages)):
        mark, mark_style = _priority(issue.priority)
        row = Text()
        row.append(fit(key, key_w), style=f"bold {ACCENT}")
        row.append(GAP)
        row.append(mark, style=mark_style)
        row.append(GAP)
        row.append(fit(kind, type_w), style="dim")
        row.append(GAP)
        row.append(fit(clean(issue.summary), summary_w))
        if age_w:
            row.append(GAP)
            row.append(ago.rjust(age_w), style="dim")
        if n == selected:
            row.stylize("reverse")
        lines.append(row)
    if not issues:
        lines.append(Text("no unassigned issues", style="dim"))
    return _with_error(lines, reason, width)
