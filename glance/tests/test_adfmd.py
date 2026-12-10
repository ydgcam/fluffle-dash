"""adfmd: a description as markdown to edit, and the checks that refuse an edit that would lose content."""

import random

from glance.adf import to_adf
from glance.adfmd import editable, mention_attrs, normalize, to_markdown, unsupported


def t(s, *marks):
    node = {"type": "text", "text": s}
    if marks:
        node["marks"] = [{"type": m} if isinstance(m, str) else m for m in marks]
    return node


def p(*content):
    return {"type": "paragraph", "content": list(content)}


def doc(*blocks):
    return {"type": "doc", "version": 1, "content": list(blocks)}


def li(*blocks):
    return {"type": "listItem", "content": list(blocks)}


BR = {"type": "hardBreak"}
LINK = {"type": "link", "attrs": {"href": "https://example.atlassian.net/a"}}
MENTION = {"type": "mention", "attrs": {"id": "5b10:ac8d", "text": "@Ann Lee", "accessLevel": "CONTAINER",
                                        "userType": "DEFAULT", "localId": "m-1"}}

RICH = doc(
    {"type": "heading", "attrs": {"level": 2}, "content": [t("Plan #2 #")]},
    p(t("plain *star* snake_case a_ <tag> [x] back\\slash ~ & &amp; 1 + 1 = 2")),
    p(t("bold", "strong"), t(" "), t("both", "strong", "em"), t(" "), t("link", LINK), t(" and "), t("co`de", "code"),
      BR, t("- not a list"), BR, t("2. nor this"), BR, t("# nor a heading")),
    p(t("hi "), MENTION, t(", see "), t("gone", "strike")),
    {"type": "bulletList", "content": [
        li(p(t("a")), {"type": "bulletList", "content": [li(p(t("b")))]}),
        li(p(t("c")), p(t("c, second paragraph"))),
    ]},
    {"type": "bulletList", "content": [li(p(t("a second list right after")))]},
    {"type": "orderedList", "attrs": {"order": 3}, "content": [
        li(p(t("three")), {"type": "codeBlock", "attrs": {"language": "py"}, "content": [t("x = 1\n```\ny")]}),
    ]},
    {"type": "orderedList", "content": [li(p(t("another ordered list")))]},
    {"type": "blockquote", "content": [p(t("q1")), p(t("q2"))]},
    {"type": "rule"},
    {"type": "codeBlock", "content": [t("plain code")]},
)


def test_rich_description_round_trips():
    md, why = editable(RICH)
    assert why is None
    assert normalize(to_adf(md, mentions=mention_attrs(RICH))) == normalize(RICH)


def test_markdown_reads_naturally():
    md = to_markdown(RICH)
    assert md.startswith("## Plan #2 \\#\n\nplain \\*star\\* snake_case a\\_ \\<tag> \\[x\\] back\\\\slash \\~ & \\&amp; ")
    assert "**bold** ***both*** [link](https://example.atlassian.net/a) and ``co`de``\n\\- not a list\n2\\. nor this\n" in md
    assert "hi @[Ann Lee](accountId:5b10:ac8d), see ~~gone~~" in md
    assert "- a\n  - b\n- c\n\n  c, second paragraph\n\n* a second list right after\n\n3. three\n\n   ````py\n" in md
    assert "1) another ordered list" in md
    assert "> q1\n>\n> q2\n\n---\n\n```\nplain code\n```\n" in md


def test_mentions_survive_an_edit_with_every_attr():
    md, _ = editable(RICH)
    edited = md.replace("see ~~gone~~", "see ~~gone~~ and @[Bo](accountId:77)")
    out = to_adf(edited, mentions=mention_attrs(RICH))
    para = out["content"][3]["content"]
    assert para[1] == {"type": "mention", "attrs": {k: v for k, v in MENTION["attrs"].items() if k != "localId"}}
    assert para[-1] == {"type": "mention", "attrs": {"id": "77", "text": "@Bo", "accessLevel": ""}}


def test_unsupported_nodes_marks_and_attrs_are_named():
    d = doc(
        {"type": "table", "content": []},
        {"type": "panel", "attrs": {"panelType": "info"}, "content": [p(t("x"))]},
        {"type": "panel", "content": []},
        p(t("u", "underline"), t("c", {"type": "textColor", "attrs": {"color": "#f00"}}),
          {"type": "emoji", "attrs": {"shortName": ":x:"}}),
        p(t("l", {"type": "link", "attrs": {"href": "h", "title": "T"}})),
        {"type": "heading", "attrs": {"level": 1, "id": "h"}, "content": []},
    )
    assert unsupported(d) == ["emoji", "heading id", "link title", "panel ×2", "table", "textColor formatting",
                              "underline formatting"]
    md, why = editable(d)
    assert md is None and why.startswith("emoji, heading id")


def test_local_ids_empty_paragraphs_and_edge_spaces_do_not_block():
    d = doc(p(), {"type": "bulletList", "attrs": {"localId": "l1"}, "content": [li(p(t("a ")))]},
            p(t("  lead"), BR, t(" mid "), BR), p(t("bold ", "strong"), t("tail")))
    md, why = editable(d)
    assert why is None
    assert md == "- a\n\nlead\nmid\n\n**bold** tail\n"


def test_round_trip_guard_blocks_what_markdown_cannot_say():
    heading_break = doc({"type": "heading", "attrs": {"level": 1}, "content": [t("a"), BR, t("b")]})
    assert editable(heading_break) == (None, "formatting markdown cannot reproduce exactly")
    flanking = doc(p(t("note: 3.5"), t("#12 fix", "strong")))  # `5**#` cannot open bold in markdown
    assert editable(flanking)[0] is None


def test_no_description_is_editable_as_empty():
    assert editable(None) == ("", None)
    assert editable(doc()) == ("", None)
    assert normalize(to_adf("")) == normalize(None)


def test_plain_text_always_round_trips():
    """Escaping is complete: any plain paragraph, however much markdown punctuation it holds, comes back as is."""
    rng = random.Random(7)
    alphabet = list("ab _*`[]()<>#-+=.!~&;\\12@:|") + ["&amp;", "https://example.atlassian.net", "\t", "accountId:"]
    for _ in range(3000):
        text = "".join(rng.choice(alphabet) for _ in range(rng.randint(1, 14))).strip()
        if text:
            d = doc(p(t(text)))
            assert editable(d)[1] is None, text
