from rich.cells import cell_len

from glance import prthread
from glance.render import DRAFT_REVIEW_STYLE

LINK = "https://bitbucket.org/example-workspace/repo-a"


def comment(cid, parent=None, *, raw="hi", author="Riley Reviewer", minute=None, deleted=False, pending=False,
            inline=None):
    minute = cid if minute is None else minute
    return {"id": cid, "parent": parent, "author": author, "created": f"2026-12-08T10:{minute:02d}:00+00:00",
            "raw": raw, "deleted": deleted, "pending": pending, "inline": inline}


def task(tid, cid, state="UNRESOLVED", *, pending=False, raw="fix it"):
    return {"id": tid, "comment": cid, "state": state, "pending": pending, "raw": raw, "author": "Riley Reviewer"}


def lines(comments, tasks=(), width=80):
    return prthread.render(list(comments), list(tasks), width).plain.split("\n")


def style_at(rendered, needle):
    at = rendered.plain.index(needle)
    return " ".join(str(s.style) for s in rendered.spans if s.start <= at < s.end)


def test_no_comments():
    out = prthread.render([], [], 80)
    assert out.plain == prthread.NO_COMMENTS and str(out.style) == "dim"


def test_replies_nest_under_their_parent_oldest_first():
    out = lines([
        comment(3, 1, raw="second reply", author="Kim"),
        comment(1, raw="root one"),
        comment(2, 1, raw="first reply", author="Sam"),
        comment(4, 2, raw="nested", author="Alex"),
        comment(5, raw="root two"),
    ])
    assert out == [
        "Riley Reviewer · 2026-12-08 10:01",
        "  root one",
        "  Sam · 2026-12-08 10:02",
        "    first reply",
        "    Alex · 2026-12-08 10:04",
        "      nested",
        "  Kim · 2026-12-08 10:03",
        "    second reply",
        "",
        "Riley Reviewer · 2026-12-08 10:05",
        "  root two",
    ]


def test_inline_comments_lead_with_a_dim_file_line():
    out = prthread.render([comment(1, inline={"path": "src/app.py", "line": 42}),
                           comment(2, inline={"path": "README.md", "line": None})], [], 80)
    rows = out.plain.split("\n")
    assert rows[0].startswith("src/app.py:42  Riley Reviewer") and rows[3].startswith("README.md  Riley")
    assert style_at(out, "src/app.py:42") == "dim"


def test_tasks_mark_their_comment_and_list_with_state():
    out = prthread.render(
        [comment(1), comment(2), comment(3)],
        [task(7, 1), task(8, 1, "RESOLVED", raw="done"), task(9, 2, "RESOLVED", raw="also done")],
        80,
    )
    rows = out.plain.split("\n")
    assert rows[0].endswith("☐1")  # one of its two tasks is still open
    assert "  ☐ open: fix it" in rows and "  ☑ resolved: done" in rows
    assert rows[rows.index("Riley Reviewer · 2026-12-08 10:02  ☑")]  # every task resolved
    assert "☐" not in rows[-2] and "☑" not in rows[-2]  # comment 3 has none
    assert "red" not in style_at(out, "☐1")


def test_unsent_comments_and_tasks_are_marked_in_the_unsent_style():
    out = prthread.render([comment(1, raw="draft words", pending=True)], [task(5, 1, pending=True, raw="later")], 80)
    rows = out.plain.split("\n")
    assert rows[0].endswith(prthread.UNSENT) and "  ✐ unsent task: later" in rows
    assert style_at(out, prthread.UNSENT) == DRAFT_REVIEW_STYLE
    assert DRAFT_REVIEW_STYLE in style_at(out, "draft words")
    assert "☐" not in rows[0]  # an unsent task is not an open one yet


def test_deleted_comments_stay_dim_so_replies_keep_their_place():
    out = prthread.render([comment(1, raw="gone", deleted=True), comment(2, 1, raw="reply")], [], 80)
    assert out.plain.split("\n") == ["(deleted)", "  Riley Reviewer · 2026-12-08 10:02", "    reply"]
    assert style_at(out, "(deleted)") == "dim" and "gone" not in out.plain


def test_markdown_reads_cleanly_without_markup():
    raw = ("## Heading\nSee **this** and `code` at [the docs](" + LINK + ")\n"
           "- item one\n  - nested\n> quoted\n```\n[bold red]x[/]\n  indented\n```\nafter")
    out = prthread.render([comment(1, raw=raw)], [], 120)
    rows = out.plain.split("\n")[1:]
    assert rows == [
        "  Heading",
        "",
        f"  See this and code at the docs ({LINK})",
        "",
        "   • item one",
        "      • nested",
        "",
        "  ▌ quoted",
        "",
        "   [bold red]x[/]",
        "     indented",
        "",
        "  after",
    ]
    assert "bold" in style_at(out, "this and") and style_at(out, "code at") not in ("", "none")
    assert all(r == "" or r.startswith("  ") for r in rows)
    styles = " ".join(str(s.style) for s in out.spans)
    assert "link" not in styles and "#272822" not in styles  # no hyperlinks, no fixed code background


def test_markdown_covers_emphasis_ordered_lists_tables_and_rules():
    raw = "_it_ ~~gone~~ <b>tag</b>\n\n1. first\n2. second\n\n| a | b |\n|---|---|\n| 1 | 2 |\n\n---\nend"
    out = prthread.render([comment(1, raw=raw)], [], 40)
    rows = out.plain.split("\n")[1:]
    assert rows[0] == "  it gone tag"  # HTML tags dropped, never rendered as markup
    assert "italic" in style_at(out, "it gone") and "strike" in style_at(out, "gone")
    assert "   1 first" in rows and "   2 second" in rows
    assert any("a" in r and "b" in r for r in rows) and any(set(r.strip()) == {"─"} for r in rows)
    assert any(set(r.strip()) == {"-"} for r in rows) and rows[-1] == "  end"


def test_unsent_bodies_are_orange_on_every_rendered_line():
    out = prthread.render([comment(1, raw="# Title\n\n- one\n- two", pending=True)], [], 80)
    for word in ("Title", "one", "two"):
        assert DRAFT_REVIEW_STYLE in style_at(out, word)


def test_markdown_wraps_inside_the_thread_indent():
    words = " ".join(["word"] * 30)
    rows = lines([comment(1), comment(2, 1, raw=f"- {words}\n\n> {words}")], width=40)
    body = [r for r in rows if "word" in r]
    assert len(body) > 4 and all(r.startswith("    ") for r in body) and all(cell_len(r) <= 40 for r in rows)


def test_hostile_text_is_cleaned_everywhere():
    bad = "\x1b[2J\x07‮[link=file:x]y[/link]"
    out = prthread.render(
        [comment(1, raw=bad, author=bad, inline={"path": bad, "line": 1})], [task(2, 1, raw=bad)], 80)
    assert not any(c in out.plain for c in ("\x1b", "\x07", "‮"))
    assert "[link=file:x]y[/link]" in out.plain
    assert "link" not in " ".join(str(s.style) for s in out.spans)


def test_long_bodies_wrap_inside_their_indent():
    words = " ".join(["word"] * 40)
    rows = lines([comment(1), comment(2, 1, raw=words)], width=40)
    body = [r for r in rows if "word" in r]
    assert len(body) > 1 and all(r.startswith("    word") for r in body) and all(cell_len(r) <= 40 for r in rows)


def test_deep_chains_stop_indenting_and_parent_loops_still_show_once():
    chain = [comment(1)] + [comment(n, n - 1, raw=f"r{n}") for n in range(2, 13)]
    rows = lines(chain)
    deepest = next(r for r in rows if r.strip() == "r12")
    assert deepest.startswith(" " * (2 * prthread.MAX_INDENT + 2) + "r12")

    rows = lines([comment(1, 2, raw="a"), comment(2, 1, raw="b"), comment(3, 3, raw="self")])
    assert sum(r.strip() == "a" for r in rows) == 1 and sum(r.strip() == "b" for r in rows) == 1
    assert sum(r.strip() == "self" for r in rows) == 1


def test_tasks_without_a_comment_are_listed_at_the_end():
    rows = lines([comment(1)], [task(4, None, raw="general"), task(5, 99, raw="lost parent")])
    assert rows[-3:] == ["tasks", "  ☐ open: general", "  ☐ open: lost parent"]
    assert lines([], [task(4, None, raw="only")]) == ["tasks", "  ☐ open: only"]
