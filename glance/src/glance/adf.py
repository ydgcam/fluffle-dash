"""Markdown to Atlassian Document Format (ADF), for new tickets (the `n` flow) and edited descriptions.

The markdown is CommonMark (parsed by markdown-it-py) plus ~~strike~~ and one mention form,
`@[Display Name](accountId:ID)`. Raw HTML is never interpreted: it stays as literal text. A line break inside a
paragraph is kept as a line break (an ADF hardBreak), as Jira's own editor does.

ADF made here: paragraph, heading, bulletList / orderedList / listItem, codeBlock, blockquote, rule, text with the
strong / em / code / strike / link marks, hardBreak and mention. adfmd.py goes the other way, for the same set.
Content markdown can express but ADF has no node for here, such as an image, becomes a link to it.
"""

from markdown_it import MarkdownIt
from markdown_it.tree import SyntaxTreeNode

MENTION_SCHEME = "accountId:"
_MARKS = {"strong": "strong", "em": "em", "s": "strike"}


def _parser() -> MarkdownIt:
    md = MarkdownIt("commonmark", {"html": False}).enable("strikethrough")
    # Keep hrefs exactly as written: markdown-it would percent-encode them, so a link would not survive a round trip.
    # validateLink still refuses javascript:, vbscript:, file: and data: links; those stay as literal text.
    md.normalizeLink = lambda url: url
    md.normalizeLinkText = lambda url: url
    return md


_MD = _parser()


def _text(s: str, marks: list[dict]) -> dict:
    node: dict = {"type": "text", "text": s}
    if marks:
        node["marks"] = [dict(m) for m in marks]
    return node


def _plain(nodes: list[SyntaxTreeNode]) -> str:
    return "".join(n.content if n.type in ("text", "code_inline") else _plain(n.children) for n in nodes)


def _mention(name: str, account: str, mentions: dict[str, dict]) -> dict:
    known = mentions.get(account)
    if known is not None and known.get("text") in (f"@{name}", name):
        return {"type": "mention", "attrs": dict(known)}
    return {"type": "mention", "attrs": {"id": account, "text": f"@{name}", "accessLevel": ""}}


def _take_at(out: list[dict], marks: list[dict]) -> bool:
    """Remove the "@" that the text just before a mention link ends with; False if there is none."""
    last = out[-1] if out else None
    if last is None or last["type"] != "text" or not last["text"].endswith("@") or last.get("marks", []) != marks:
        return False
    last["text"] = last["text"][:-1]
    if not last["text"]:
        out.pop()
    return True


def _inline(nodes: list[SyntaxTreeNode], marks: list[dict], mentions: dict[str, dict], out: list[dict]) -> None:
    for node in nodes:
        kind = node.type
        if kind == "text":
            if node.content:
                out.append(_text(node.content, marks))
        elif kind in ("softbreak", "hardbreak"):
            out.append({"type": "hardBreak"})
        elif kind == "code_inline":
            out.append(_text(node.content, [*marks, {"type": "code"}]))
        elif kind in _MARKS:
            _inline(node.children, [*marks, {"type": _MARKS[kind]}], mentions, out)
        elif kind == "link":
            href = str(node.attrs.get("href", ""))
            account = href[len(MENTION_SCHEME):]
            if href.startswith(MENTION_SCHEME) and account and _take_at(out, marks):
                out.append(_mention(_plain(node.children), account, mentions))
                continue
            link = {"type": "link", "attrs": {"href": href}}
            _inline(node.children, [*marks, link], mentions, out)
        elif kind == "image":
            src = str(node.attrs.get("src", ""))
            link = {"type": "link", "attrs": {"href": src}}
            label = "".join(c.content for c in node.children if c.type == "text") or src
            out.append(_text(label, [*marks, link]))
        elif node.content:
            out.append(_text(node.content, marks))


def _trim(content: list[dict]) -> list[dict]:
    """Drop the line breaks a paragraph starts or ends with: markdown cannot express them."""
    while content and content[0]["type"] == "hardBreak":
        content.pop(0)
    while content and content[-1]["type"] == "hardBreak":
        content.pop()
    return content


def _inline_of(node: SyntaxTreeNode, mentions: dict[str, dict]) -> list[dict]:
    out: list[dict] = []
    for child in node.children:
        if child.type == "inline":
            _inline(child.children, [], mentions, out)
    merged: list[dict] = []
    for piece in out:
        last = merged[-1] if merged else None
        if last and last["type"] == piece["type"] == "text" and last.get("marks") == piece.get("marks"):
            last["text"] += piece["text"]
        else:
            merged.append(piece)
    return _trim(merged)


def _code(node: SyntaxTreeNode) -> dict:
    out: dict = {"type": "codeBlock"}
    language = (node.info or "").strip().split(" ")[0] if node.type == "fence" else ""
    if language:
        out["attrs"] = {"language": language}
    code = node.content[:-1] if node.content.endswith("\n") else node.content
    if code:
        out["content"] = [{"type": "text", "text": code}]
    return out


def _blocks(nodes: list[SyntaxTreeNode], mentions: dict[str, dict]) -> list[dict]:
    out: list[dict] = []
    for node in nodes:
        kind = node.type
        if kind == "paragraph":
            content = _inline_of(node, mentions)
            if content:
                out.append({"type": "paragraph", "content": content})
        elif kind == "heading":
            out.append({"type": "heading", "attrs": {"level": int(node.tag[1])},
                        "content": _inline_of(node, mentions)})
        elif kind in ("bullet_list", "ordered_list"):
            items = []
            for item in node.children:
                inner = _blocks(item.children, mentions)
                items.append({"type": "listItem", "content": inner or [{"type": "paragraph", "content": []}]})
            block: dict = {"type": "bulletList" if kind == "bullet_list" else "orderedList", "content": items}
            start = node.attrs.get("start")
            if kind == "ordered_list" and isinstance(start, int) and start != 1:
                block["attrs"] = {"order": start}
            out.append(block)
        elif kind in ("fence", "code_block"):
            out.append(_code(node))
        elif kind == "blockquote":
            out.append({"type": "blockquote", "content": _blocks(node.children, mentions)})
        elif kind == "hr":
            out.append({"type": "rule"})
    return out


def to_adf(text: str, *, mentions: dict[str, dict] | None = None) -> dict:
    """Convert markdown to an ADF doc. Empty or blank text gives no content.

    `mentions` maps account ids to the attrs of mentions already in the document being edited: a mention written
    back with the same id and name keeps those attrs exactly. Any other mention gets id, text and an empty
    accessLevel.
    """
    tree = SyntaxTreeNode(_MD.parse(text.replace("\r\n", "\n")))
    return {"type": "doc", "version": 1, "content": _blocks(tree.children, mentions or {})}
