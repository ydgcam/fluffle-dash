"""A PR's comments as a threaded, read-only view for the reviews pane's comment popup.

Input is BitbucketClient.pr_thread's normalised (comments, tasks). Replies sit under their parent, oldest first. An
inline comment leads with a dim "path:line". A comment with tasks carries a marker in its header (☐ while any task
is open, ☑ when all are resolved) and lists each task under its body with its state. The operator's own unsent
(pending) comments and tasks are marked in the reviews pane's UNSENT orange, so they never read as posted. A deleted
comment stays as a dim "(deleted)" line, so its replies keep their place.

Bodies are Bitbucket markdown (content.raw), rendered by rich's Markdown with hyperlinks off, so links read as
"text (url)". Task text keeps a small inline reader (code, bold, links). Neither is ever parsed as rich markup: the
text is cleaned of hidden and control characters first.
"""

import io
import re

from rich.cells import cell_len
from rich.console import Console
from rich.markdown import Markdown
from rich.text import Text

from glance.adfview import CODE, DIM, emit, safe, safe_lines
from glance.render import DRAFT_REVIEW_STYLE, WARN

NO_COMMENTS = "no comments"
UNSENT = "✐ UNSENT"
INDENT = "  "
CODE_THEME = "ansi_dark"  # terminal colours, no fixed background behind code blocks
MAX_INDENT = 6  # deeper replies line up at this depth, so a long chain stays readable
OPEN, RESOLVED = "UNRESOLVED", "RESOLVED"

_INLINE_MD = re.compile(r"`([^`]+)`|\*\*([^*]+)\*\*|__([^_]+)__|\[([^\]]*)\]\(([^)\s]*)\)")
def _md_inline(line: str) -> Text:
    """One markdown line's inline marks: `code`, **bold** / __bold__, [text](url). The rest stays literal."""
    out, at = Text(), 0
    for m in _INLINE_MD.finditer(line):
        out.append(line[at:m.start()])
        code, bold, bold2, label, url = m.groups()
        if code is not None:
            out.append(code, style=f"bold {CODE}")
        elif bold is not None or bold2 is not None:
            out.append(bold if bold is not None else bold2, style="bold")
        else:
            out.append(label or url)
            if url and url != label:
                out.append(f" ({url})", style=DIM)
        at = m.end()
    out.append(line[at:])
    return out


def markdown(raw: str, out: list[Text], lead: str, width: int, *, style: str = "") -> None:
    """Bitbucket markdown rendered by rich (headings, emphasis, lists, quotes, code, tables, rules) as lines behind
    `lead`, at the width left after it. Each source line is cleaned first; links show as "text (url)" with no
    hyperlink, HTML tags are dropped, and nothing is read as rich markup. `style` (the unsent orange) goes over
    every line. Runs of blank lines collapse to one, and none lead or trail."""
    room = max(8, width - cell_len(lead))
    console = Console(width=room, file=io.StringIO(), color_system="truecolor", legacy_windows=False)
    doc = Markdown("\n".join(safe_lines(raw)), hyperlinks=False, code_theme=CODE_THEME)
    rows: list[Text] = []
    for segments in console.render_lines(doc, console.options.update(width=room), pad=False):
        row = Text()
        for seg in segments:
            if not seg.control:
                row.append(seg.text, seg.style)
        row.rstrip()
        if not row.plain and (not rows or not rows[-1].plain):
            continue
        rows.append(row)
    while rows and not rows[-1].plain:
        rows.pop()
    for row in rows:
        if not row.plain:
            out.append(row)  # a blank line carries no indent
            continue
        if style:
            row.stylize(style)
        line = Text(lead)
        line.append_text(row)
        out.append(line)


def _when(created: str) -> str:
    """'2026-12-08 14:03' from an ISO time; '' when it doesn't look like one."""
    m = re.match(r"(\d{4}-\d{2}-\d{2})T(\d{2}:\d{2})", created)
    return f"{m[1]} {m[2]}" if m else ""


def _task_mark(tasks: list[dict]) -> tuple[str, str]:
    """(marker, style) for a comment's header: ☐N while N tasks are open, ☑ when every one is resolved."""
    sent = [t for t in tasks if t["pending"] is not True]
    open_n = sum(1 for t in sent if t["state"] != RESOLVED)
    if open_n:
        return f"☐{open_n}", f"bold {WARN}"
    if sent:
        return "☑", DIM
    return "", ""


def _header(c: dict, tasks: list[dict]) -> Text:
    head = Text()
    if c["inline"]:
        line = c["inline"]["line"]
        head.append(safe(c["inline"]["path"]) + (f":{line}" if line else ""), style=DIM)
        head.append("  ")
    if c["deleted"]:
        head.append("(deleted)", style=DIM)
        return head
    head.append(safe(c["author"]) or "someone", style="bold")
    if when := _when(c["created"]):
        head.append(f" · {when}", style=DIM)
    mark, style = _task_mark(tasks)
    if mark:
        head.append(f"  {mark}", style=style)
    if c["pending"] is True:
        head.append(f"  {UNSENT}", style=DRAFT_REVIEW_STYLE)
    return head


def _task_lines(tasks: list[dict], out: list[Text], lead: str, width: int) -> None:
    for t in tasks:
        if t["pending"] is True:
            mark, style, label = "✐ ", DRAFT_REVIEW_STYLE, "unsent task: "
        elif t["state"] == RESOLVED:
            mark, style, label = "☑ ", DIM, "resolved: "
        else:
            mark, style, label = "☐ ", WARN, "open: "
        text = Text(label, style=style)
        text.append_text(_md_inline(" ".join(safe_lines(t["raw"])).strip() or "(no text)"))
        if t["state"] == RESOLVED and t["pending"] is not True:
            text.stylize(DIM)
        emit(out, text, lead + mark, lead + "  ", width, prefix_style=style)


def _by_created(c: dict) -> tuple[str, int]:
    return c["created"], c["id"]


def render(comments: list[dict], tasks: list[dict], width: int) -> Text:
    """The PR's comments as threads, then any tasks that belong to no comment. "no comments" when there are none."""
    by_id = {c["id"]: c for c in comments}
    children: dict[int, list[dict]] = {}
    roots = []
    for c in sorted(comments, key=_by_created):
        if c["parent"] in by_id and c["parent"] != c["id"]:
            children.setdefault(c["parent"], []).append(c)
        else:
            roots.append(c)
    tasks_of: dict[int, list[dict]] = {}
    loose = []
    for t in sorted(tasks, key=lambda t: t["id"]):
        if t["comment"] in by_id:
            tasks_of.setdefault(t["comment"], []).append(t)
        else:
            loose.append(t)

    out: list[Text] = []
    seen: set[int] = set()

    def thread(c: dict, depth: int) -> None:
        stack = [(c, depth)]
        while stack:  # iterative, and each comment once: a parent loop in the data can't recurse or repeat
            node, level = stack.pop()
            if node["id"] in seen:
                continue
            seen.add(node["id"])
            lead = INDENT * min(level, MAX_INDENT)
            mine = tasks_of.get(node["id"], [])
            emit(out, _header(node, mine), lead, lead, width)
            if not node["deleted"]:
                markdown(node["raw"], out, lead + INDENT, width,
                         style=DRAFT_REVIEW_STYLE if node["pending"] is True else "")
            _task_lines(mine, out, lead + INDENT, width)
            stack.extend((child, level + 1) for child in reversed(children.get(node["id"], [])))

    for root in roots:
        if out:
            out.append(Text(""))
        thread(root, 0)
    # Comments only reachable through a parent loop never met a root: shown at the top level, not lost.
    for c in sorted(comments, key=_by_created):
        if c["id"] not in seen:
            if out:
                out.append(Text(""))
            thread(c, 0)
    if loose:
        if out:
            out.append(Text(""))
        out.append(Text("tasks", style="bold"))
        _task_lines(loose, out, INDENT, width)
    if not out:
        return Text(NO_COMMENTS, style=DIM)
    return Text("\n").join(out)
