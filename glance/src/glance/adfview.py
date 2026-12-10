"""Jira's description format (ADF) as readable rich Text, for the read-only description popup. (adf.py goes the other
way: plain text to ADF, for new tickets.)

Paragraphs, headings, bullet / numbered / task lists (nested), code blocks, quotes, panels, rules, tables (as pipe-
separated rows), links (text then a dim URL), mentions, emoji, status lozenges and dates. A node this does not know
falls back to its text, or its children's. Nothing is parsed as markup: every piece of text goes in as plain text
with hidden and control characters removed, so a description cannot style, link or move the terminal.

The lines are wrapped here, to the width given, so a wrapped line keeps its list or quote indent.
"""

import io
from datetime import datetime, timezone

from rich.cells import cell_len
from rich.console import Console
from rich.text import Text

from fluffle.common import strip_hidden

MAX_DEPTH = 40  # nesting past this shows "…": a hostile document can't recurse without end
CODE = "green"
DIM = "dim"
NO_DESCRIPTION = "no description"
_MARKS = {"strong": "bold", "em": "italic", "strike": "strike", "underline": "underline", "code": f"bold {CODE}"}


def safe(value) -> str:
    """One line of untrusted text: tabs as spaces, hidden and control characters (line breaks included) removed."""
    return strip_hidden(str(value).replace("\t", "    "))[0]


def safe_lines(value) -> list[str]:
    """Untrusted multi-line text as safe lines (\\r\\n and \\r count as line breaks)."""
    return [safe(line) for line in str(value).replace("\r\n", "\n").replace("\r", "\n").split("\n")]


def emit(out: list[Text], text: Text, first: str, rest: str, width: int, prefix_style: str = "") -> None:
    """Append `text` to `out` as lines: the first behind `first`, the others (its own line breaks and the wraps)
    behind `rest`, wrapped to what is left of `width`."""
    room = max(8, width - max(cell_len(first), cell_len(rest)))
    console = Console(width=room, file=io.StringIO(), color_system=None, legacy_windows=False)
    n = 0
    for part in text.split("\n", allow_blank=True):
        for line in part.wrap(console, room, overflow="fold") if part.plain else [Text("")]:
            row = Text(first if n == 0 else rest, style=prefix_style)
            row.append_text(line)
            out.append(row)
            n += 1


def _kind(node) -> str:
    kind = node.get("type") if isinstance(node, dict) else None
    return kind if isinstance(kind, str) else ""


def _content(node) -> list:
    content = node.get("content") if isinstance(node, dict) else None
    return [c for c in content if isinstance(c, dict)] if isinstance(content, list) else []


def _attrs(node) -> dict:
    attrs = node.get("attrs") if isinstance(node, dict) else None
    return attrs if isinstance(attrs, dict) else {}


def _date(stamp) -> str:
    try:
        return datetime.fromtimestamp(int(stamp) / 1000, tz=timezone.utc).date().isoformat()
    except (TypeError, ValueError, OverflowError, OSError):
        return "?"


def _inline(nodes: list, depth: int = 0) -> Text:
    out = Text()
    if depth > MAX_DEPTH:
        return Text("…", style=DIM)
    for node in nodes:
        kind, attrs = _kind(node), _attrs(node)
        if kind == "text":
            if not isinstance(node.get("text"), str):
                continue
            style, href = [], None
            for mark in node.get("marks") or []:
                mark_kind = _kind(mark)
                if mark_kind in _MARKS:
                    style.append(_MARKS[mark_kind])
                elif mark_kind == "link":
                    href = _attrs(mark).get("href")
            text = safe(node["text"])
            out.append(text, style=" ".join(style) or None)
            if isinstance(href, str) and safe(href) and safe(href) != text:
                out.append(f" ({safe(href)})", style=DIM)
        elif kind == "hardBreak":
            out.append("\n")
        elif kind == "mention":
            name = safe(attrs.get("text") or "someone").lstrip("@")
            out.append(f"@{name}", style="bold")
        elif kind == "emoji":
            out.append(safe(attrs.get("text") or attrs.get("shortName") or ""))
        elif kind in ("inlineCard", "blockCard", "embedCard"):
            out.append(safe(attrs.get("url") or "[link]"), style="underline")
        elif kind == "status":
            out.append(f"[{safe(attrs.get('text') or '')}]", style="bold")
        elif kind == "date":
            out.append(_date(attrs.get("timestamp")))
        elif kind == "mediaInline":
            out.append("[attachment]", style=DIM)
        elif _content(node):
            out.append_text(_inline(_content(node), depth + 1))
        elif isinstance(node.get("text"), str):
            out.append(safe(node["text"]))
    return out


_INLINE = {"text", "hardBreak", "mention", "emoji", "inlineCard", "status", "date", "mediaInline"}


def _list_mark(kind: str, item: dict, n: int, start: int) -> str:
    if kind == "orderedList":
        return f"{start + n}. "
    if kind == "taskList":
        return "☑ " if _attrs(item).get("state") == "DONE" else "☐ "
    if kind == "decisionList":
        return "◆ "
    return "• "


def _cells(row: dict, width: int, depth: int) -> Text:
    out = Text()
    for n, cell in enumerate(_content(row)):
        lines: list[Text] = []
        _blocks(_content(cell), lines, "", "", 10 ** 6, depth + 1, gap=False)  # one long line per paragraph
        text = Text(" ").join(lines)
        if _kind(cell) == "tableHeader":
            text.stylize("bold")
        if n:
            out.append(" │ ", style=DIM)
        out.append_text(text)
    return out


def _block(node: dict, out: list[Text], first: str, rest: str, width: int, depth: int) -> None:
    kind, attrs, content = _kind(node), _attrs(node), _content(node)
    if depth > MAX_DEPTH:
        emit(out, Text("…", style=DIM), first, rest, width)
    elif kind in ("paragraph",) or kind in _INLINE:
        emit(out, _inline(content if kind == "paragraph" else [node], depth), first, rest, width)
    elif kind == "heading":
        text = _inline(content, depth)
        text.stylize("bold underline" if attrs.get("level") == 1 else "bold")
        emit(out, text, first, rest, width)
    elif kind in ("bulletList", "orderedList", "taskList", "decisionList"):
        order = attrs.get("order")
        start = order if isinstance(order, int) and not isinstance(order, bool) else 1
        for n, item in enumerate(content):
            mark = _list_mark(kind, item, n, start)
            lead, pad = (first if n == 0 else rest) + mark, rest + " " * cell_len(mark)
            if _kind(item) in ("taskItem", "decisionItem"):
                emit(out, _inline(_content(item), depth + 1), lead, pad, width)
            else:
                _blocks(_content(item), out, lead, pad, width, depth + 1, gap=False)
    elif kind == "codeBlock":
        code = "".join(c.get("text", "") for c in content if isinstance(c.get("text"), str))
        for n, line in enumerate(safe_lines(code)):
            emit(out, Text(line, style=CODE), first if n == 0 else rest, rest, width)
    elif kind in ("blockquote", "panel"):
        bar = "▏ " if kind == "blockquote" else "▌ "
        _blocks(content, out, first + bar, rest + bar, width, depth + 1, gap=False)
    elif kind == "rule":
        emit(out, Text("─" * max(3, min(40, width - cell_len(rest))), style=DIM), first, rest, width)
    elif kind == "table":
        for n, row in enumerate(content):
            emit(out, _cells(row, width, depth), first if n == 0 else rest, rest, width)
    elif kind in ("mediaSingle", "mediaGroup", "media"):
        emit(out, Text("[attachment]", style=DIM), first, rest, width)
    elif kind in ("expand", "nestedExpand"):
        emit(out, Text(f"▸ {safe(attrs.get('title') or '')}", style="bold"), first, rest, width)
        _blocks(content, out, rest + "  ", rest + "  ", width, depth + 1, gap=False)
    elif content:
        _blocks(content, out, first, rest, width, depth + 1, gap=False)
    elif isinstance(node.get("text"), str):
        emit(out, Text(safe(node["text"])), first, rest, width)


def _blocks(nodes: list, out: list[Text], first: str, rest: str, width: int, depth: int, *, gap: bool) -> None:
    for n, node in enumerate(nodes):
        before = len(out)
        if gap and before:
            out.append(Text(""))
        _block(node, out, first if n == 0 else rest, rest, width, depth)
        if len(out) == before + (1 if gap and before else 0):
            del out[before:]  # the node showed nothing: no gap for it either


def render(doc, width: int) -> Text:
    """An ADF document as Text wrapped to `width`; a missing or empty one is a dim "no description"."""
    if not isinstance(doc, dict):
        return Text(NO_DESCRIPTION, style=DIM)
    out: list[Text] = []
    _blocks(_content(doc), out, "", "", width, 0, gap=True)
    if not any(line.plain.strip() for line in out):
        return Text(NO_DESCRIPTION, style=DIM)
    return Text("\n").join(out)
