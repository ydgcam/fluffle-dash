from rich.cells import cell_len

from glance import adfview as adf

LINK = "https://bitbucket.org/example-workspace/repo-a"


def text(value, *marks):
    return {"type": "text", "text": value, **({"marks": list(marks)} if marks else {})}


def para(*nodes):
    return {"type": "paragraph", "content": list(nodes)}


def doc(*blocks):
    return {"type": "doc", "version": 1, "content": list(blocks)}


def item(*blocks):
    return {"type": "listItem", "content": list(blocks)}


def lines(d, width=80):
    return adf.render(d, width).plain.split("\n")


def style_at(rendered, needle):
    at = rendered.plain.index(needle)
    return " ".join(str(s.style) for s in rendered.spans if s.start <= at < s.end)


def test_missing_or_empty_description():
    for d in (None, "x", {}, doc(), doc(para())):
        out = adf.render(d, 80)
        assert out.plain == adf.NO_DESCRIPTION and str(out.style) == "dim"


def test_paragraphs_are_separated_and_marks_styled():
    out = adf.render(doc(
        para(text("plain "), text("bold", {"type": "strong"}), text(" "), text("it", {"type": "em"}),
             text(" "), text("cmd", {"type": "code"})),
        para(text("second")),
    ), 80)
    assert out.plain.split("\n") == ["plain bold it cmd", "", "second"]
    assert style_at(out, "bold") == "bold" and style_at(out, "it") == "italic"
    assert "green" in style_at(out, "cmd")


def test_links_show_text_then_a_dim_url_and_bare_links_once():
    out = adf.render(doc(para(
        text("docs", {"type": "link", "attrs": {"href": LINK}}), text(" "),
        text(LINK, {"type": "link", "attrs": {"href": LINK}}),
    )), 200)
    assert out.plain == f"docs ({LINK}) {LINK}"
    assert style_at(out, f"({LINK})") == "dim"
    assert "link" not in " ".join(str(s.style) for s in out.spans)  # never a clickable terminal link


def test_headings_breaks_mentions_emoji_status_dates_cards():
    out = lines(doc(
        {"type": "heading", "attrs": {"level": 2}, "content": [text("Goal")]},
        para(text("a"), {"type": "hardBreak"}, {"type": "mention", "attrs": {"text": "@Sam Example"}},
             text(" "), {"type": "emoji", "attrs": {"shortName": ":tada:", "text": "🎉"}},
             text(" "), {"type": "status", "attrs": {"text": "BLOCKED"}},
             text(" "), {"type": "date", "attrs": {"timestamp": "1765152000000"}},
             text(" "), {"type": "inlineCard", "attrs": {"url": LINK}}),
    ), width=200)
    assert out == ["Goal", "", "a", f"@Sam Example 🎉 [BLOCKED] 2025-12-08 {LINK}"]


def test_nested_lists_keep_their_indent_when_wrapping():
    long = "one two three four five six seven eight nine ten"
    out = lines(doc(
        {"type": "bulletList", "content": [
            item(para(text(long)), {"type": "orderedList", "attrs": {"order": 3}, "content": [
                item(para(text("three"))), item(para(text("four"))),
            ]}),
            item(para(text("b"))),
        ]},
        {"type": "taskList", "content": [
            {"type": "taskItem", "attrs": {"state": "DONE"}, "content": [text("shipped")]},
            {"type": "taskItem", "attrs": {"state": "TODO"}, "content": [text("docs")]},
        ]},
    ), width=24)
    assert out[0].startswith("• one") and out[1].startswith("  ") and not out[1].startswith("   ")
    assert "  3. three" in out and "  4. four" in out and "• b" in out
    assert out[-2:] == ["☑ shipped", "☐ docs"]
    assert all(cell_len(line) <= 24 for line in out)


def test_code_blocks_keep_lines_and_indent_and_quotes_panels_rules_tables():
    out = lines(doc(
        {"type": "codeBlock", "attrs": {"language": "python"}, "content": [text("if x:\n\treturn 1\r\nend")]},
        {"type": "blockquote", "content": [para(text("quoted"))]},
        {"type": "panel", "attrs": {"panelType": "info"}, "content": [para(text("note"))]},
        {"type": "rule"},
        {"type": "table", "content": [
            {"type": "tableRow", "content": [
                {"type": "tableHeader", "content": [para(text("key"))]},
                {"type": "tableHeader", "content": [para(text("value"))]},
            ]},
            {"type": "tableRow", "content": [
                {"type": "tableCell", "content": [para(text("a"))]},
                {"type": "tableCell", "content": [para(text("b"))]},
            ]},
        ]},
        {"type": "mediaSingle", "content": [{"type": "media", "attrs": {"id": "x"}}]},
    ), width=30)
    assert out[:3] == ["if x:", "    return 1", "end"]
    assert "▏ quoted" in out and "▌ note" in out and "─" * 30 in out
    assert "key │ value" in out and "a │ b" in out and "[attachment]" in out


def test_unknown_nodes_fall_back_to_their_text():
    out = lines(doc(
        {"type": "someFutureBlock", "content": [para(text("inside"))]},
        {"type": "orphan", "text": "bare"},
        {"type": "expand", "attrs": {"title": "More"}, "content": [para(text("hidden"))]},
    ))
    assert out == ["inside", "", "bare", "", "▸ More", "  hidden"]


def test_no_markup_or_control_characters_get_through():
    out = adf.render(doc(
        para(text("[bold red]boom[/] \x1b[2J\x07\u202eevil")),
        {"type": "codeBlock", "content": [text("[link=file:x]y[/link]\x1b]8;;x\x07")]},
    ), 80)
    assert "[bold red]boom[/]" in out.plain and "[link=file:x]y[/link]" in out.plain
    assert not any(c in out.plain for c in ("\x1b", "\x07", "\u202e"))
    assert "red" not in " ".join(str(s.style) for s in out.spans)


def test_deep_nesting_stops_instead_of_recursing():
    node = para(text("bottom"))
    for _ in range(500):
        node = {"type": "blockquote", "content": [node]}
    out = adf.render(doc(node), 80)
    assert "…" in out.plain and "bottom" not in out.plain


def test_malformed_nodes_are_skipped():
    out = lines(doc(None, "x", 3, para(None, {"type": "text", "text": 5}, text("ok")), {"content": "nope"}))
    assert out == ["ok"]
