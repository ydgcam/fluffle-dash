"""A Jira description (ADF) as markdown to edit, and the checks that say whether editing it is safe.

The markdown is what adf.to_adf reads back: CommonMark plus ~~strike~~ and mentions as
`@[Display Name](accountId:ID)`. Only the nodes, marks and attrs both sides support can be edited: paragraph,
heading, bullet / ordered lists, code block, quote, rule, hard break, mention, and strong / em / code / strike / link.

`editable` refuses a description with anything else (a table, panel, media, emoji, status, date, card, colour,
underline...) rather than drop it on save, and also refuses one that does not come back unchanged from
markdown -> ADF, which catches whatever the allowlist misses. The comparison is on `normalize`d documents: it
ignores what carries no content (localId attrs, empty paragraphs, line breaks or spaces at a paragraph's edges or
around a line break, whitespace at the edges of bold / italic / strike, how text is split into nodes, and mark
order), so those are the only things an edit can change besides the text itself.
"""

import re
from collections import Counter

from glance.adf import MENTION_SCHEME, to_adf

BLOCKS = {"paragraph", "heading", "bulletList", "orderedList", "listItem", "codeBlock", "blockquote", "rule"}
INLINE = {"text", "hardBreak", "mention"}
MARKS = {"strong", "em", "code", "strike", "link"}
ATTRS = {"heading": {"level"}, "orderedList": {"order"}, "codeBlock": {"language"},
         "mention": {"id", "text", "accessLevel", "userType"}}
MARK_ATTRS = {"link": {"href"}}
IGNORED_ATTRS = {"localId"}
MENTION_SYNTAX = f"@[Name]({MENTION_SCHEME}ID)"
_TRIMMED = {"strong", "em", "strike"}  # marks whose edge whitespace moves outside: `** a**` is not bold in markdown
_RANK = {"link": 0, "strong": 1, "em": 2, "strike": 3, "code": 4}
_DELIM = {"strong": "**", "em": "*", "strike": "~~"}
# Always: \ ` * [ ] < ~. An underscore only where it could start or end emphasis (not inside a word), and & only
# where it would read as an entity.
_ESCAPE = re.compile(r"([\\`*\[\]<~]|(?<![A-Za-z0-9])_|_(?![A-Za-z0-9]))|&(?=#?\w+;)")
_LINE_START = re.compile(r"^(\d*)([#>+=.)-])")


# ---- checks ----

def _attr_names(node: dict) -> set[str]:
    attrs = node.get("attrs")
    return set(attrs) - IGNORED_ATTRS if isinstance(attrs, dict) else set()


def _walk_unsupported(node, found: Counter, depth: int = 0) -> None:
    if depth > 60 or not isinstance(node, dict):
        found["unreadable content"] += 1
        return
    kind = node.get("type")
    if kind != "doc" and kind not in BLOCKS and kind not in INLINE:
        found[str(kind)] += 1
        return
    extra = _attr_names(node) - ATTRS.get(kind, set())
    for name in sorted(extra):
        found[f"{kind} {name}"] += 1
    for mark in node.get("marks") or []:
        mkind = mark.get("type") if isinstance(mark, dict) else None
        if mkind not in MARKS:
            found[f"{mkind} formatting"] += 1
        elif _attr_names(mark) - MARK_ATTRS.get(mkind, set()):
            found[f"{mkind} {', '.join(sorted(_attr_names(mark) - MARK_ATTRS.get(mkind, set())))}"] += 1
    content = node.get("content")
    if content is not None and not isinstance(content, list):
        found["unreadable content"] += 1
        return
    for child in content or []:
        _walk_unsupported(child, found, depth + 1)


def unsupported(doc) -> list[str]:
    """What in `doc` markdown here cannot carry, as "table" or "panel ×2"; empty when everything is supported."""
    if doc is None:
        return []
    found: Counter = Counter()
    _walk_unsupported(doc, found)
    return [name if n == 1 else f"{name} ×{n}" for name, n in sorted(found.items())]


def mention_attrs(doc) -> dict[str, dict]:
    """Account id -> the attrs of a mention of it in `doc`, so adf.to_adf can write an unchanged mention back as is."""
    out: dict[str, dict] = {}

    def walk(node) -> None:
        if not isinstance(node, dict):
            return
        attrs = node.get("attrs")
        if node.get("type") == "mention" and isinstance(attrs, dict) and isinstance(attrs.get("id"), str):
            out.setdefault(attrs["id"], {k: v for k, v in attrs.items() if k not in IGNORED_ATTRS})
        for child in node.get("content") or []:
            walk(child)

    walk(doc)
    return out


# ---- normalize ----

def _clean_attrs(node: dict) -> dict:
    out = {k: v for k, v in node.items() if k != "attrs"}
    attrs = {k: v for k, v in (node.get("attrs") or {}).items() if k not in IGNORED_ATTRS}
    if node.get("type") == "orderedList" and attrs.get("order") == 1:
        del attrs["order"]
    if attrs:
        out["attrs"] = attrs
    return out


def _marks(node: dict) -> list[dict]:
    marks = [_clean_attrs(m) for m in node.get("marks") or []]
    return sorted(marks, key=lambda m: (_RANK.get(m.get("type"), 9), repr(m)))


def _norm_inline(content: list[dict]) -> list[dict]:
    pieces: list[dict] = []
    for node in content:
        node = _clean_attrs(node)
        if node.get("type") != "text":
            node.pop("marks", None)  # ADF puts no marks on a break or a mention
            pieces.append(node)
            continue
        marks = _marks(node)
        text = node.get("text", "")
        if any(m["type"] in _TRIMMED for m in marks) and not any(m["type"] == "code" for m in marks):
            core = text.strip()
            lead, trail = text[:len(text) - len(text.lstrip())], text[len(text.rstrip()):]
            bare = [m for m in marks if m["type"] not in _TRIMMED]
            pieces += [_textnode(lead, bare), _textnode(core, marks), _textnode(trail, bare)]
        else:
            pieces.append(_textnode(text, marks))
    merged: list[dict] = []
    for node in pieces:
        if node["type"] == "text" and not node["text"]:
            continue
        last = merged[-1] if merged else None
        if last and last["type"] == node["type"] == "text" and last.get("marks") == node.get("marks"):
            last["text"] += node["text"]
        else:
            merged.append(node)
    # Spaces at a paragraph's edges and around a line break do not survive markdown, nor do leading/trailing breaks.
    for i, node in enumerate(merged):
        if node["type"] != "text":
            continue
        if i == 0 or merged[i - 1]["type"] == "hardBreak":
            node["text"] = node["text"].lstrip()
        if i == len(merged) - 1 or merged[i + 1]["type"] == "hardBreak":
            node["text"] = node["text"].rstrip()
    merged = [n for n in merged if n["type"] != "text" or n["text"]]
    while merged and merged[0]["type"] == "hardBreak":
        merged.pop(0)
    while merged and merged[-1]["type"] == "hardBreak":
        merged.pop()
    return merged


def _textnode(text: str, marks: list[dict]) -> dict:
    node: dict = {"type": "text", "text": text}
    if marks:
        node["marks"] = marks
    return node


def _norm_block(node: dict) -> dict | None:
    node = _clean_attrs(node)
    kind = node.get("type")
    content = node.get("content") or []
    if kind in ("paragraph", "heading"):
        node["content"] = _norm_inline(content)
        if kind == "paragraph" and not node["content"]:
            return None
    elif kind == "codeBlock":
        code = "".join(c.get("text", "") for c in content if isinstance(c, dict))
        node.pop("content", None)
        if code:
            node["content"] = [{"type": "text", "text": code}]
    elif kind == "listItem":
        node["content"] = [b for b in (_norm_block(c) for c in content) if b is not None] or \
            [{"type": "paragraph", "content": []}]
    elif "content" in node:
        node["content"] = [b for b in (_norm_block(c) for c in content) if b is not None]
    return node


def normalize(doc) -> dict:
    """`doc` with what carries no content taken out (see the module docstring); None counts as an empty doc."""
    if not isinstance(doc, dict):
        return {"type": "doc", "content": []}
    return {"type": "doc", "content": [b for b in (_norm_block(c) for c in doc.get("content") or []) if b]}


# ---- markdown ----

def _escape(text: str) -> str:
    return _ESCAPE.sub(lambda m: "\\" + (m.group(1) or "&"), text)


def _code_span(text: str) -> str:
    longest = max((len(run) for run in re.findall(r"`+", text)), default=0)
    fence = "`" * (longest + 1)
    pad = " " if text.startswith(("`", " ")) or text.endswith(("`", " ")) else ""
    return f"{fence}{pad}{text}{pad}{fence}"


def _href(href: str) -> str:
    return f"<{href}>" if not href or re.search(r"[\s()]", href) else href


def _open(mark: dict) -> str:
    return "[" if mark["type"] == "link" else _DELIM[mark["type"]]


def _close(mark: dict) -> str:
    return f"]({_href(str((mark.get('attrs') or {}).get('href', '')))})" if mark["type"] == "link" \
        else _DELIM[mark["type"]]


def _inline_md(content: list[dict]) -> str:
    out: list[str] = []
    stack: list[dict] = []

    def close_to(n: int) -> None:
        while len(stack) > n:
            out.append(_close(stack.pop()))

    for node in content:
        kind = node.get("type")
        if kind == "hardBreak":
            close_to(0)
            out.append("\n")
        elif kind == "mention":
            close_to(0)
            attrs = node.get("attrs") or {}
            name = str(attrs.get("text", ""))
            name = name[1:] if name.startswith("@") else name
            out.append(f"@[{name}]({MENTION_SCHEME}{attrs.get('id', '')})")
        elif kind == "text":
            marks = [m for m in node.get("marks") or [] if m.get("type") != "code"]
            code = any(m.get("type") == "code" for m in node.get("marks") or [])
            keep = 0
            while keep < len(stack) and keep < len(marks) and stack[keep] in marks:
                keep += 1
            close_to(keep)
            for mark in marks:
                if mark not in stack:
                    out.append(_open(mark))
                    stack.append(mark)
            text = node.get("text", "")
            out.append(_code_span(text) if code else _escape(text))
    close_to(0)
    lines = "".join(out).split("\n")
    return "\n".join(_line_start(line) for line in lines)


def _line_start(line: str) -> str:
    """Backslash the mark that would make a line a heading, quote, list item or setext underline (# - + = > 1.)."""
    m = _LINE_START.match(line)
    if m is None or (m.group(1) and m.group(2) not in ".)") or (not m.group(1) and m.group(2) in ".)"):
        return line
    return f"{m.group(1)}\\{m.group(2)}{line[m.end():]}"


def _indent(lines: list[str], first: str, rest: str) -> list[str]:
    return [(first if i == 0 else rest) + line if line else "" for i, line in enumerate(lines)]


def _block_md(node: dict, prev: dict | None) -> list[str]:
    kind = node.get("type")
    content = node.get("content") or []
    if kind == "paragraph":
        return _inline_md(content).split("\n")
    if kind == "heading":
        text = _inline_md(content)
        if text.endswith("#"):
            text = text[:-1] + "\\#"
        return [f"{'#' * int((node.get('attrs') or {}).get('level', 1))} {text}".rstrip()]
    if kind in ("bulletList", "orderedList"):
        # A list right after one of the same kind needs another marker, or markdown would join the two.
        again = prev is not None and prev.get("type") == kind
        start = int((node.get("attrs") or {}).get("order", 1))
        lines: list[str] = []
        for n, item in enumerate(content):
            marker = ("* " if again else "- ") if kind == "bulletList" else f"{start + n}{')' if again else '.'} "
            body = _blocks_md(item.get("content") or [], tight=True)
            lines += _indent(body or [""], marker, " " * len(marker)) if body else [marker.rstrip()]
        return lines
    if kind == "codeBlock":
        code = "".join(c.get("text", "") for c in content)
        longest = max((len(run) for run in re.findall(r"^\s*(`{3,})", code, re.M)), default=0)
        fence = "`" * max(3, longest + 1)
        language = (node.get("attrs") or {}).get("language") or ""
        return [f"{fence}{language}", *(code.split("\n") if code else []), fence]
    if kind == "blockquote":
        return [f"> {line}" if line else ">" for line in _blocks_md(content)]
    if kind == "rule":
        return ["---"]
    return []


def _blocks_md(nodes: list[dict], *, tight: bool = False) -> list[str]:
    lines: list[str] = []
    prev: dict | None = None
    for node in nodes:
        block = _block_md(node, prev)
        if lines and not (tight and node.get("type") in ("bulletList", "orderedList")):
            lines.append("")
        lines += block
        prev = node
    return lines


def to_markdown(doc) -> str:
    """`doc` as markdown, from its normalized form. None or an empty doc gives ""."""
    lines = _blocks_md(normalize(doc)["content"])
    return "\n".join(lines) + "\n" if lines else ""


def editable(doc) -> tuple[str | None, str | None]:
    """(markdown, None) when `doc` can be edited as markdown without losing anything, else (None, why not)."""
    missing = unsupported(doc)
    if missing:
        return None, ", ".join(missing)
    text = to_markdown(doc)
    if normalize(to_adf(text, mentions=mention_attrs(doc))) != normalize(doc):
        return None, "formatting markdown cannot reproduce exactly"
    return text, None
