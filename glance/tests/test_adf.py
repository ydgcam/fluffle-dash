from glance.adf import to_adf


def p(*parts):
    content = []
    for i, part in enumerate(parts):
        if i:
            content.append({"type": "hardBreak"})
        content.append({"type": "text", "text": part})
    return {"type": "paragraph", "content": content}


def test_adf_paragraphs_lists_code():
    text = "first line\nsecond line\n\n- one\n- two\n\n```python\nx = 1\n\ny = 2\n```\n\nlast"
    assert to_adf(text) == {
        "type": "doc",
        "version": 1,
        "content": [
            p("first line", "second line"),
            {"type": "bulletList", "content": [
                {"type": "listItem", "content": [p("one")]},
                {"type": "listItem", "content": [p("two")]},
            ]},
            {"type": "codeBlock", "attrs": {"language": "python"},
             "content": [{"type": "text", "text": "x = 1\n\ny = 2"}]},
            p("last"),
        ],
    }


def test_adf_empty():
    assert to_adf("") == {"type": "doc", "version": 1, "content": []}
    assert to_adf("\n  \n")["content"] == []


def test_adf_code_without_language_and_unclosed():
    assert to_adf("```\nabc")["content"] == [{"type": "codeBlock", "content": [{"type": "text", "text": "abc"}]}]


def test_adf_list_directly_after_paragraph():
    out = to_adf("intro\n- a")["content"]
    assert [b["type"] for b in out] == ["paragraph", "bulletList"]


# ---- markdown (the `n` flow's description and the description editor)

def doc_of(text, **kw):
    return to_adf(text, **kw)["content"]


def t(s, *marks):
    node = {"type": "text", "text": s}
    if marks:
        node["marks"] = [{"type": m} if isinstance(m, str) else m for m in marks]
    return node


def link(href):
    return {"type": "link", "attrs": {"href": href}}


def test_adf_headings_and_inline_marks():
    out = doc_of("# Title\n\n### Small\n\nsome **bold**, *it*, ~~gone~~, `x = 1` and [docs](https://example.atlassian.net/a)")
    assert out[0] == {"type": "heading", "attrs": {"level": 1}, "content": [t("Title")]}
    assert out[1]["attrs"] == {"level": 3}
    assert out[2]["content"] == [
        t("some "), t("bold", "strong"), t(", "), t("it", "em"), t(", "), t("gone", "strike"), t(", "),
        t("x = 1", "code"), t(" and "), t("docs", link("https://example.atlassian.net/a")),
    ]


def test_adf_nested_marks_keep_outer_first():
    assert doc_of("**bold [and link](https://example.atlassian.net)**")[0]["content"] == [
        t("bold ", "strong"), t("and link", "strong", link("https://example.atlassian.net")),
    ]


def test_adf_ordered_nested_lists_quote_rule():
    out = doc_of("3. three\n4. four\n   - inner\n\n> quoted\n\n---\n\n1. one")
    assert out[0]["type"] == "orderedList" and out[0]["attrs"] == {"order": 3}
    second = out[0]["content"][1]["content"]
    assert second[0] == p("four") and second[1]["type"] == "bulletList"
    assert out[1] == {"type": "blockquote", "content": [p("quoted")]}
    assert out[2] == {"type": "rule"}
    assert out[3]["type"] == "orderedList" and "attrs" not in out[3]  # starting at 1 needs no order


def test_adf_html_and_unsafe_links_stay_literal_text():
    out = doc_of("<b>hi</b> [x](javascript:alert(1))")
    assert out[0]["content"] == [t("<b>hi</b> [x](javascript:alert(1))")]


def test_adf_link_href_is_kept_exactly():
    out = doc_of("[q](https://example.atlassian.net/a%20b?q=ü)")
    assert out[0]["content"] == [t("q", link("https://example.atlassian.net/a%20b?q=ü"))]


def test_adf_image_becomes_a_link():
    assert doc_of("![shot](https://example.atlassian.net/s.png)")[0]["content"] == [t("shot", link("https://example.atlassian.net/s.png"))]


def test_adf_mentions_new_and_known():
    assert doc_of("hi @[Ann Lee](accountId:abc-1)!")[0]["content"] == [
        t("hi "), {"type": "mention", "attrs": {"id": "abc-1", "text": "@Ann Lee", "accessLevel": ""}}, t("!"),
    ]
    known = {"abc-1": {"id": "abc-1", "text": "@Ann Lee", "accessLevel": "CONTAINER", "userType": "DEFAULT"}}
    assert doc_of("@[Ann Lee](accountId:abc-1)", mentions=known)[0]["content"] == [
        {"type": "mention", "attrs": known["abc-1"]},
    ]
    # A renamed mention of a known id is written as typed, not with the old attrs.
    assert doc_of("@[Ann](accountId:abc-1)", mentions=known)[0]["content"][0]["attrs"]["text"] == "@Ann"


def test_adf_merges_adjacent_plain_text():
    assert doc_of("a &amp; b")[0]["content"] == [t("a & b")]


def test_adf_link_with_account_scheme_but_no_at_stays_a_link():
    assert doc_of("[Ann](accountId:abc-1)")[0]["content"] == [t("Ann", link("accountId:abc-1"))]


def test_n_flow_description_is_formatted_not_literal():
    from glance.ticket import SEPARATOR, parse, render_template
    from glance.ticket import Resolved, build_payload
    text = render_template("DEMO", "Task").replace("Summary:", "Summary: Do it") + (
        "## Why\n\nThe **export** is *slow*.\n\n- one\n- two\n\n1. first\n2. second\n\n"
        "```sql\nselect 1;\n```\n\nSee [the doc](https://example.atlassian.net/doc) and `cfg.toml`.\n"
    )
    assert SEPARATOR in text
    draft = parse(text)
    resolved = Resolved(type_id="2", priority_id=None, account_id=None, sprint_choices=(), sprint_field_on_create=None)
    out = build_payload(draft, resolved, None)["fields"]["description"]["content"]
    assert [b["type"] for b in out] == ["heading", "paragraph", "bulletList", "orderedList", "codeBlock", "paragraph"]
    assert out[0] == {"type": "heading", "attrs": {"level": 2}, "content": [t("Why")]}
    assert out[1]["content"] == [t("The "), t("export", "strong"), t(" is "), t("slow", "em"), t(".")]
    assert out[4] == {"type": "codeBlock", "attrs": {"language": "sql"}, "content": [t("select 1;")]}
    assert out[5]["content"] == [t("See "), t("the doc", link("https://example.atlassian.net/doc")), t(" and "),
                                 t("cfg.toml", "code"), t(".")]
