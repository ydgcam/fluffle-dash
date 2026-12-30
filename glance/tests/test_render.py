import dataclasses
import re
from datetime import datetime, timedelta, timezone

import pytest
from rich.cells import cell_len
from rich.console import Console
from rich.text import Text

from fluffle import state as session_state
from fluffle.state import SessionState
from glance.sorting import Sort
from glance import render
from glance.sources.ticket_repos import resolve
from glance.snapshot import Snapshot
from glance.sources.jira_sprint import Issue, Sprint, SprintGroup, SprintView
from glance.sources.sessions import Session, SessionRow, SessionsView
from glance.sources.worktrees import RepoTrees, TreeRow, TreeStatus, Worktree

NOW = datetime(2026, 12, 4, 12, 0, tzinfo=timezone.utc)


def issue(key="DEMO-1", summary="Fix the login redirect", category="indeterminate", status="In Progress",
          sprints=()):
    return Issue(key, summary, status, category, "Story", None, None, sprints)


def sprint_view(issues, end=NOW + timedelta(days=3)):
    sprint = Sprint(1, "Sprint 42", "active", end)
    counts = {"new": 0, "indeterminate": 0, "done": 0}
    for i in issues:
        counts[i.category] += 1
    return SprintView([SprintGroup(sprint, issues, counts, None, None)])


def lines(text: Text) -> list[str]:
    return text.plain.split("\n")


def rows_of(text: Text) -> list[str]:
    """Body lines without column-header lines."""
    def is_header(line: Text) -> bool:
        return any(str(s.style) == render.HEADER and s.start == 0 and s.end >= len(line.plain) for s in line.spans)

    return [line.plain for line in text.split("\n") if not is_header(line)]


def is_dim(line: Text) -> bool:
    console = Console(width=200, color_system="truecolor")
    segs = [s for s in line.render(console) if s.text.strip()]
    return bool(segs) and all(s.style and s.style.dim for s in segs)


def test_age():
    assert render.age(None, 100.0) == "—"
    assert render.age(98.0, 100.0) == "2s"
    assert render.age(60.0, 100.0) == "40s"
    assert render.age(100.0 - 300, 100.0) == "5m"
    assert render.age(100.0 - 7200, 100.0) == "2h"
    assert render.age(200.0, 100.0) == "0s"


def test_title_plain_and_error_style():
    t = render.title("Podman", "4 running", Snapshot("x", 90.0, None), 100.0)
    assert t.plain == " Podman · 4 running · 10s "
    err = render.title("Podman", "4 running", Snapshot("x", 90.0, "podman machine stopped"), 100.0)
    assert err.plain.startswith(" ⚠ Podman")
    assert any("yellow" in str(s.style) for s in err.spans) or "yellow" in str(err.style)


def test_render_markup_literal_and_truncated():
    """Review Focus 2: untrusted text is literal (no markup parsing) and fits the width."""
    view = sprint_view([issue(summary="[bold]x[/] " + "é" * 300)])
    out = render.sprint_body(view, None, 60, NOW)
    assert "[bold]x[/]" in out.plain
    assert all(cell_len(line) <= 60 for line in lines(out))
    assert out.plain.endswith("…")


def test_render_strips_control_characters():
    view = sprint_view([issue(summary="evil\x1b[31mred\x07‮ end")])
    out = render.sprint_body(view, None, 80, NOW)
    assert "\x1b" not in out.plain and "\x07" not in out.plain and "\u202e" not in out.plain
    assert "evil[31mred end" in out.plain


def test_render_reason_prefix_for_jira():
    out = render.sprint_body(None, "auth failed (run glance doctor)", 60, NOW)
    assert out.plain == "jira: auth failed (run glance doctor)"


def test_render_days_left_ended():
    out = render.sprint_body(sprint_view([issue()], end=NOW - timedelta(hours=1)), None, 80, NOW)
    assert "ended" in lines(out)[0]


def test_render_days_left_under_a_day():
    out = render.sprint_body(sprint_view([issue()], end=NOW + timedelta(hours=5)), None, 80, NOW)
    assert "<1d left" in lines(out)[0]
    assert "ended" not in out.plain


def test_render_days_left_days():
    out = render.sprint_body(sprint_view([issue()], end=NOW + timedelta(days=3, hours=2)), None, 80, NOW)
    assert "3d left" in lines(out)[0]


def test_sprint_summary_and_progress():
    view = sprint_view([issue("DEMO-1", category="done", status="Done"), issue("DEMO-2", category="new",
                                                                               status="To Do")])
    assert render.sprint_summary(view, NOW) == "Sprint 42 · 1/2 done · 3d left"
    out = render.sprint_body(view, None, 80, NOW)
    assert "50%" in out.plain
    assert "DEMO-1" in out.plain and "DEMO-2" in out.plain


def test_sprint_selected_row_highlighted():
    view = sprint_view([issue("DEMO-1"), issue("DEMO-2")])
    out = render.sprint_body(view, None, 80, NOW, selected="DEMO-2")
    row = next(p for p in out.split("\n") if p.plain.startswith("DEMO-2"))
    assert any("reverse" in str(s.style) for s in row.spans)


def session(name, sid, activity="busy", kind="interactive", cwd="/tmp/x"):
    return Session(sid, name, kind, activity, cwd, None, None)


def test_render_sessions_fluffle_note():
    view = SessionsView([SessionRow(session("scratch", "s1"), "—")], "fluffled offline")
    out = render.sessions_body(view, None, 80, 1000.0)
    assert "fluffled offline" in out.plain
    assert "scratch" in out.plain


def test_render_sessions_rows():
    view = SessionsView([SessionRow(session("tui", "s1"), "alpha/tui"),
                         SessionRow(session("bg", "s2", "done", "background"), "—")], None)
    out = render.sessions_body(view, None, 80, 1000.0)
    assert "alpha/tui" in out.plain and "busy" in out.plain and "done" in out.plain
    assert render.sessions_summary(view) == "2 live · 1 in fluffles"


def test_render_worktrees():
    main = Worktree("/repos/app", "abc", "main", False, False, None, None)
    feat = Worktree("/repos/app/.claude/worktrees/a07c", "def", "feat/x", False, False, None, None)
    gone = Worktree("/repos/app/old", None, "old", False, False, None, "gitdir file points to non-existent location")
    repos = [RepoTrees("/repos/app", [TreeRow(main, TreeStatus(3, 1, 0), None),
                                      TreeRow(feat, TreeStatus(0, 0, 0), None),
                                      TreeRow(gone, None, None)], None)]
    out = render.worktrees_body(repos, {feat.path: 2}, None, 80)
    text = out.plain
    assert "app" in rows_of(out)[0]
    assert "✎3" in text and "↑1" in text and "clean" in text and "●2" in text and "prunable" in text
    assert render.worktrees_summary(repos) == "1 repos · 3 trees"


def test_render_worktree_timeout_shows_question_mark():
    wt = Worktree("/repos/app", "abc", "main", False, False, None, None)
    out = render.worktrees_body([RepoTrees("/repos/app", [TreeRow(wt, None, "timed out")], None)], {}, None, 80)
    assert "?" in rows_of(out)[1]


def test_bodies_fit_narrow_width():
    view = SessionsView([SessionRow(session("a" * 80, "s1", cwd="/very/long/" + "p" * 80), "beta/" + "m" * 40)],
                        None)
    out = render.sessions_body(view, None, 30, 1000.0)
    assert all(cell_len(line) <= 30 for line in rows_of(out))


def test_sessions_fluffle_and_age_fit_width():
    s = Session("s1", "worker", "interactive", "busy", "/home/x/" + "deep/" * 20, 400_000.0, None)
    view = SessionsView([SessionRow(s, "alpha/worker")], None)
    out = render.sessions_body(view, None, 70, 1000.0)
    row = rows_of(out)[0]
    assert "alpha/worker" in row and row.rstrip().endswith("10m")
    assert cell_len(row) <= 70


def test_render_worktrees_untracked():
    wt = Worktree("/repos/app", "abc", "main", False, False, None, None)
    out = render.worktrees_body([RepoTrees("/repos/app", [TreeRow(wt, TreeStatus(2, 0, 0, 3), None)], None)],
                                {}, None, 80)
    assert "✎2" in out.plain and "?3" in out.plain and "clean" not in out.plain
    only_new = render.worktrees_body([RepoTrees("/repos/app", [TreeRow(wt, TreeStatus(0, 0, 0, 4), None)], None)],
                                     {}, None, 80)
    only_new_rows = "\n".join(rows_of(only_new))
    assert "?4" in only_new_rows and "clean" not in only_new_rows and "✎" not in only_new_rows
    none = render.worktrees_body([RepoTrees("/repos/app", [TreeRow(wt, TreeStatus(0, 0, 0, 0), None)], None)],
                                 {}, None, 80)
    assert "clean" in none.plain


def test_render_worktree_count_never_truncated():
    rows = [TreeRow(Worktree(f"/elsewhere/{'p' * 90}{n}", "a", "b" * 40, False, False, None, None),
                    TreeStatus(12, 3, 4, 5), None) for n in range(2)]
    counts = {rows[0].tree.path: 2, rows[1].tree.path: 11}
    out = render.worktrees_body([RepoTrees("/repos/app", rows, None)], counts, None, 70)
    body = rows_of(out)
    assert body[1].endswith("●2") and body[2].endswith("●11")
    assert "✎12 ?5 ↑3 ↓4" in body[1]
    assert all(cell_len(line) <= 70 for line in body)


def _repo_with_rows(path: str, n: int, **kwargs) -> RepoTrees:
    rows = [TreeRow(Worktree(f"{path}/t{i}", "abc", f"b{i}", False, False, None, None), TreeStatus(0, 0, 0), None)
            for i in range(n)]
    return RepoTrees(path, rows, None, **kwargs)


def test_worktrees_header_shows_branch_counts():
    repo = _repo_with_rows("/repos/repo-a", 1, local_branches=12, remote_branches=9)
    out = render.worktrees_body([repo], {}, None, 80)
    assert rows_of(out)[0].startswith("repo-a  local 12 · remote 9")


def test_worktrees_header_omits_unknown_counts():
    for kwargs in ({}, {"local_branches": 12}, {"remote_branches": 9}):
        out = render.worktrees_body([_repo_with_rows("/repos/repo-a", 1, **kwargs)], {}, None, 80)
        assert rows_of(out)[0].strip() == "repo-a"


def test_worktrees_selected_header_reversed():
    repos = [_repo_with_rows("/repos/repo-a", 1, local_branches=1, remote_branches=2),
             _repo_with_rows("/repos/repo-b", 1)]
    out = render.worktrees_body(repos, {}, None, 80, selected="/repos/repo-b")
    reversed_lines = {
        i for i, line in enumerate(out.split("\n"))
        if any("reverse" in str(span.style) for span in line.spans)
    }
    assert reversed_lines == {3}  # header, repo-a, its row, repo-b
    plain = render.worktrees_body(repos, {}, None, 80)
    assert not any("reverse" in str(span.style) for span in plain.spans)


def test_worktrees_header_line_counts_rows_and_reason():
    repos = [_repo_with_rows("/repos/repo-a", 2), _repo_with_rows("/repos/repo-b", 1)]
    # Line 0 (or 1, under a reason) is the column header.
    assert render.worktrees_header_line(repos, "/repos/repo-a", None) == 1
    assert render.worktrees_header_line(repos, "/repos/repo-b", None) == 4
    assert render.worktrees_header_line(repos, "/repos/repo-a", "boom") == 2
    assert render.worktrees_header_line(repos, "/repos/repo-b", "boom") == 5
    assert render.worktrees_header_line(repos, "/repos/nope", None) is None


def test_render_session_id_fallback_is_cleaned():
    view = SessionsView([SessionRow(session("", "\x1b\x07ab\x1bcdefghij"), "—")], None)
    out = render.sessions_body(view, None, 80, 1000.0)
    assert "\x1b" not in out.plain and "\x07" not in out.plain
    assert "abcdefgh " in out.plain


# ---- reviews and available

from glance.sources.available import AvailableIssue, AvailableView  # noqa: E402
from glance.sources.reviews import REREVIEW, REVIEW, UNKNOWN, ReviewItem, ReviewsView  # noqa: E402

PR_URL = "https://bitbucket.org/example-workspace/repo-a/pull-requests/"


def pr(kind=REVIEW, repo="repo-a", pr_id=142, title="Fix the login redirect", days=1):
    return ReviewItem(kind, repo, pr_id, title, f"{PR_URL}{pr_id}", NOW - timedelta(days=days))


def style_of(text: Text, needle: str) -> str:
    """The style string of the span that covers the first occurrence of needle."""
    at = text.plain.index(needle)
    return " ".join(str(s.style) for s in text.spans if s.start <= at < s.end)


def test_reviews_render_kinds_distinct():
    view = ReviewsView([pr(REREVIEW, pr_id=1), pr(REVIEW, repo="repo-b", pr_id=2), pr(UNKNOWN, pr_id=3)], {})
    out = render.reviews_body(view, None, 80, NOW, 5)
    rows = rows_of(out)
    assert rows[0].startswith("↻ RE-REVIEW") and "#1" in rows[0]
    assert rows[1].startswith("● REVIEW") and "#2" in rows[1] and "repo-b" in rows[1]
    assert rows[2].startswith("? CHECK") and "#3" in rows[2]
    # Without colour the labels still differ; with colour the styles differ too.
    assert "RE-REVIEW" not in rows[1] and "RE-REVIEW" not in rows[2]
    rere, rev, unk = style_of(out, "↻ RE-REVIEW"), style_of(out, "● REVIEW"), style_of(out, "? CHECK")
    assert "bold" in rere and "green" in rere
    assert "yellow" in rev
    assert "dim" in unk
    assert len({rere, rev, unk}) == 3
    # Titles line up: every row's repo column starts at the same cell.
    assert len({r.index("repo-") for r in rows}) == 1


def test_reviews_render_markup_literal_80():
    """Review Focus 5: markup and control characters render literally and never break the 80-col layout."""
    title = "[bold red]boom[/]\x1b[31m\r\nnext\x07\u202e" + "é" * 200
    view = ReviewsView([pr(REREVIEW, repo="[b]x[/b]", pr_id=7, title=title, days=9),
                        pr(REVIEW, pr_id=8, title="Bump deps", days=2)], {"[i]y[/i]": "404: \x1b[2Jgone"})
    for width in (80, 60, 40):
        out = render.reviews_body(view, None, width, NOW, 5)
        rows = rows_of(out)
        assert len(rows) == 3
        assert all(cell_len(r) <= width for r in rows)
        assert "\x1b" not in out.plain and "\x07" not in out.plain and "\u202e" not in out.plain
        if width > 60:
            assert rows[0].startswith("↻ RE-REVIEW") and rows[1].startswith("● REVIEW")
        else:  # narrow: the marker stays, the label shrinks
            assert rows[0].startswith("↻ RR") and rows[1].startswith("● RV")
    out = render.reviews_body(view, None, 80, NOW, 5)
    rows = rows_of(out)
    assert "[b]x[/b]" in rows[0] and "[bold red]boom[/]" in rows[0]
    assert "#7" in rows[0] and rows[0].endswith("⚠")
    assert "[i]y[/i]" in rows[2] and is_dim(out.split("\n")[3])
    assert all(cell_len(r) == cell_len(rows[0]) for r in rows[:2])


def test_reviews_stale_marker():
    view = ReviewsView([pr(pr_id=1, days=6), pr(pr_id=2, days=4)], {})
    rows = rows_of(render.reviews_body(view, None, 80, NOW, 5))
    assert rows[0].rstrip().endswith("6d ⚠")
    assert rows[1].rstrip().endswith("4d") and "⚠" not in rows[1]
    rows = rows_of(render.reviews_body(view, None, 80, NOW, 3))
    assert "⚠" in rows[1]


def test_reviews_render_empty_error_and_selected():
    assert render.reviews_body(None, None, 80, NOW, 5).plain == "loading…"
    assert "no open pull requests" in render.reviews_body(ReviewsView([], {}), None, 80, NOW, 5).plain
    err = render.reviews_body(None, "bitbucket: auth failed (run glance doctor)", 80, NOW, 5)
    assert err.plain == "bitbucket: auth failed (run glance doctor)"
    view = ReviewsView([pr(pr_id=1), pr(pr_id=2)], {})
    out = render.reviews_body(view, None, 80, NOW, 5, selected=1)
    assert "reverse" in style_of(out, "#2") and "reverse" not in style_of(out, "#1")


def test_reviews_summary():
    view = ReviewsView([pr(REREVIEW), pr(REVIEW), pr(REVIEW)], {})
    assert render.reviews_summary(view) == "2 to review · 1 re-review"
    assert render.reviews_summary(ReviewsView([pr(UNKNOWN)], {})) == "0 to review · 0 re-review · 1 unchecked"
    assert render.reviews_summary(None) == ""


# ---- reviews: the operator's own PRs (YOURS)

from glance.sources.reviews import ACTIVE, APPROVED, DRAFT, IDLE, MINE, MY_PRS_ERROR, ON_AUTHOR, UNSURE  # noqa: E402
from glance.sources.reviews import WAITING, YOU_APPROVED, Reviewer  # noqa: E402

RILEY = (Reviewer("Riley Reviewer", IDLE),)


def mine(pr_id=50, title="Tidy the export job", tasks=0, changes=False, kind=MINE, days=1, repo="repo-a",
         reviewers=RILEY, draft=False):
    return ReviewItem(kind, repo, pr_id, title, f"{PR_URL}{pr_id}", NOW - timedelta(days=days),
                      others_open=tasks, changes_requested=changes, authored=True, reviewers=reviewers, draft=draft)


def mixed_view() -> ReviewsView:
    """The panel order the source produces: RE-REVIEW, REVIEW, YOURS, then unknown (reviewer, then authored)."""
    return ReviewsView([
        pr(REREVIEW, pr_id=1),
        pr(REVIEW, pr_id=2),
        mine(pr_id=3, tasks=2),
        mine(pr_id=4, changes=True),
        mine(pr_id=5, tasks=1, changes=True),
        pr(UNKNOWN, pr_id=6),
        mine(pr_id=7, kind=UNKNOWN),
    ], {})


def test_reviews_mine_rows_label_marker_style_and_order():
    out = render.reviews_body(mixed_view(), None, 100, NOW, 5)
    rows = rows_of(out)
    assert [r.split()[0] for r in rows] == ["↻", "●", "✎", "✎", "✎", "?", "?"]
    assert rows[2].startswith("✎ YOURS") and "#3" in rows[2]
    assert rows[5].startswith("? CHECK") and "#6" in rows[5]
    assert rows[6].startswith("? YOURS") and "#7" in rows[6]
    # Reads without colour: YOURS never carries another kind's label, and the two unknown rows differ.
    for row in rows[2:5]:
        assert "REVIEW" not in row.split("#")[0] and "CHECK" not in row
    assert "YOURS" not in rows[5]
    # With colour: YOURS has its own style, apart from REVIEW and RE-REVIEW. Both unknowns are plain dim (operator
    # decision: dim magenta read as red); their labels tell them apart.
    styles = {
        "rere": style_of(out, "↻ RE-REVIEW"), "rev": style_of(out, "● REVIEW"), "yours": style_of(out, "✎ YOURS"),
        "check": style_of(out, "? CHECK"), "unk_yours": style_of(out, "? YOURS"),
    }
    assert styles == {"rere": f"bold {render.OK}", "rev": render.WARN, "yours": "bold magenta", "check": "dim",
                      "unk_yours": "dim"}
    # The repo column still lines up across every kind.
    assert len({r.index("repo-a") for r in rows}) == 1


def test_reviews_mine_tail():
    rows = rows_of(render.reviews_body(mixed_view(), None, 100, NOW, 5))
    # Only "changes requested": the open-task count has its own column (operator decision), so a row waiting on
    # tasks alone has no tail.
    assert "changes" not in rows[2] and "task" not in rows[2]
    assert "changes requested" in rows[3] and "task" not in rows[3]
    assert "changes requested" in rows[4] and "task" not in rows[4]
    # Reviewer rows and the unknown authored row have no tail.
    for row in (rows[0], rows[1], rows[5], rows[6]):
        assert "task" not in row and "changes" not in row
    # The tail sits after the title and before the age.
    assert rows[3].index("Tidy the export job") < rows[3].index("changes requested") < rows[3].rindex("1d")


def test_reviews_mine_tail_style():
    out = render.reviews_body(mixed_view(), None, 100, NOW, 5)
    assert style_of(out, "changes requested") == render.TAIL_STYLE


def test_reviews_mine_narrow_labels():
    for width in (60, 40):
        rows = rows_of(render.reviews_body(mixed_view(), None, width, NOW, 5))
        assert [r[:4] for r in rows] == ["↻ RR", "● RV", "✎ YR", "✎ YR", "✎ YR", "? CK", "? YR"]
        assert all(cell_len(r) <= width for r in rows)
        assert "#3" in rows[2] and "#7" in rows[6]
        assert "task" not in rows[2] and "changes" in rows[3] and "changes requested" not in rows[3]


def test_reviews_mine_markup_literal_80_60_40():
    """Review Focus 5 for YOURS rows: markup titles render literally; labels, markers and columns hold."""
    title = "[bold red]boom[/]\x1b[31m\r\nnext\x07\u202e" + "é" * 200
    view = ReviewsView([
        pr(REVIEW, pr_id=8, title="Bump deps"),
        mine(pr_id=9, title=title, tasks=3, changes=True, repo="[b]x[/b]", days=9),
        mine(pr_id=10, title="[link=file:x]y[/link]", kind=UNKNOWN),
    ], {})
    for width in (80, 60, 40):
        out = render.reviews_body(view, None, width, NOW, 5)
        rows = rows_of(out)
        assert len(rows) == 3
        assert all(cell_len(r) <= width for r in rows)
        assert "\x1b" not in out.plain and "\x07" not in out.plain and "\u202e" not in out.plain
        assert rows[1].startswith("✎ YOURS" if width > 60 else "✎ YR")
        assert rows[2].startswith("? YOURS" if width > 60 else "? YR")
        assert "#9" in rows[1] and "#10" in rows[2]
        # Every row is padded to the same layout, so columns line up.
        assert len({cell_len(r) for r in rows}) == 1
        assert rows[1].index("#9") == rows[0].index("#8") == rows[2].index("#10")
    rows = rows_of(render.reviews_body(view, None, 120, NOW, 5))
    assert "[b]x[/b]" in rows[1] and "[bold red]boom[/]" in rows[1]
    assert "changes requested" in rows[1] and "task" not in rows[1] and rows[1].endswith("⚠")
    assert "[link=file:x]y[/link]" in rows[2]


def test_reviews_mine_tail_survives_long_title_at_60():
    view = ReviewsView([mine(pr_id=9, title="é" * 300, changes=True)], {})
    for width in (80, 60):
        row = rows_of(render.reviews_body(view, None, width, NOW, 5))[0]
        assert "changes" in row and cell_len(row) <= width


def test_reviews_mine_tail_short_form_when_long_one_does_not_fit():
    view = ReviewsView([mine(pr_id=5, tasks=2, changes=True), mine(pr_id=6, tasks=1)], {})
    rows = rows_of(render.reviews_body(view, None, 66, NOW, 5))
    assert rows[0].startswith("✎ YOURS")  # still wide labels
    assert rows[0].endswith("changes requested   1d")  # without a task part the long form fits at 66
    assert "task" not in rows[1] and "changes" not in rows[1]
    rows = rows_of(render.reviews_body(view, None, 60, NOW, 5))
    assert rows[0].endswith("changes   1d") and "changes requested" not in rows[0]  # narrow: the short form


def test_reviews_summary_counts_yours():
    assert render.reviews_summary(mixed_view()) == "1 to review · 1 re-review · 3 yours · 2 unchecked"
    assert render.reviews_summary(ReviewsView([mine()], {})) == "0 to review · 0 re-review · 1 yours"
    assert render.reviews_summary(ReviewsView([pr(REVIEW)], {})) == "1 to review · 0 re-review"


def test_reviews_my_prs_error_is_status_only():
    """The failed authored listing is shown by status only: Bitbucket's text can echo the workspace or the uuid."""
    errors = {
        MY_PRS_ERROR: "404: workspace example-workspace has no user {00000000-0000-0000-0000-000000000000}",
        "repo-b": "404: gone",
    }
    rows = lines(render.reviews_body(ReviewsView([], errors), None, 80, NOW, 5))
    assert "my PRs: status 404" in rows
    assert not any("example-workspace" in r or "00000000" in r for r in rows)
    assert "repo-b: 404: gone" in rows
    # glance's own fixed texts carry no Bitbucket text, so they are shown as they are.
    for fixed in ("bitbucket network: ConnectError", "bitbucket: unexpected response"):
        rows = lines(render.reviews_body(ReviewsView([], {MY_PRS_ERROR: fixed}), None, 80, NOW, 5))
        assert f"my PRs: {fixed}" in rows


def available_issue(key="DEMO-7", summary="Add export button", priority="High", days=2):
    return AvailableIssue(key, summary, "Story", priority, NOW - timedelta(days=days))


def test_available_render_rows_and_literal():
    view = AvailableView([available_issue(), available_issue("DEMO-8", "[b]x[/b]\x1b[31m" + "é" * 200, None, 0)])
    out = render.available_body(view, None, 80, NOW)
    rows = rows_of(out)
    assert rows[0].startswith("DEMO-7") and "Story" in rows[0] and "Add export button" in rows[0]
    assert rows[0].rstrip().endswith("2d")
    assert "[b]x[/b]" in rows[1] and "\x1b" not in out.plain
    assert all(cell_len(r) <= 80 for r in rows)
    sel = render.available_body(view, None, 80, NOW, selected=1)
    assert "reverse" in style_of(sel, "DEMO-8")
    assert "no unassigned" in render.available_body(AvailableView([]), None, 80, NOW).plain
    assert render.available_summary(view) == "2"


# ---- containers (both engines)

import json  # noqa: E402
from dataclasses import replace  # noqa: E402

from glance.config import ContainersConfig  # noqa: E402
from glance.sources.containers import Container, Disk, EngineList, EngineTotals, Stats, parse_podman_ps  # noqa: E402

KIB = 1024
MIB = 1024**2
GIB = 1024**3
CCFG = ContainersConfig()
DID = {"web": "d" * 64, "db": "e" * 64}  # docker ids (full; stats use the 12-char prefix)
PID = {"cache": "c" * 64}


def ctr(name, engine, cid, *, state="running", status="Up 2 hours", project="shop", created=1.0):
    return Container(name, "img", state, status, (), project, None, created, engine, cid)


def two_engines(docker_error=None, podman_error=None):
    docker = [] if docker_error else [ctr("web", "docker", DID["web"]), ctr("db", "docker", DID["db"])]
    podman = [] if podman_error else [ctr("cache", "podman", PID["cache"], project=None)]
    return [EngineList("podman", podman, podman_error), EngineList("docker", docker, docker_error)]


STATS = {
    ("docker", "d" * 12): Stats(1.5, 412 * MIB, 5.0),
    ("docker", "e" * 12): Stats(0.25, 30 * MIB, 0.4),
    ("podman", "c" * 64): Stats(12.0, 2 * GIB, 26.0),
}
DISK = {
    ("docker", DID["web"]): Disk(28 * MIB, round(1.2 * GIB), True),
    ("docker", DID["db"]): Disk(4 * KIB, 0, False),
    ("podman", PID["cache"]): Disk(512, None, False),
}
TOTALS = [
    EngineTotals("podman", round(4.1 * GIB), round(2.4 * GIB), 100 * GIB, None),
    EngineTotals("docker", 71 * GIB, round(6.1 * GIB), 128 * GIB, None),
]


def cbody(lists=None, stats=None, disk=None, totals=None, cfg=CCFG, error=None, width=120, **kwargs):
    return render.containers_body(lists, stats, disk, totals, cfg, error, width, **kwargs)


def row_of(text: Text, name: str) -> str:
    return next(line for line in lines(text) if f" {name} " in line or line.endswith(f" {name}"))


def styles(line: Text) -> set[str]:
    return {str(s.style) for s in line.spans} | ({str(line.style)} if line.style else set())


def test_bytes_text_binary_units():
    assert render.bytes_text(0) == "0 B"
    assert render.bytes_text(512) == "512 B"
    assert render.bytes_text(4 * KIB) == "4.0 KiB"
    assert render.bytes_text(412 * MIB) == "412 MiB"
    assert render.bytes_text(round(4.1 * GIB)) == "4.1 GiB"
    assert render.bytes_text(100 * GIB) == "100 GiB"
    assert render.bytes_text(None) == "—"


def test_containers_totals_lines_on_top():
    out = cbody(two_engines(), STATS, DISK, TOTALS)
    first = lines(out)[:2]
    assert first[0] == "podman  4.1 GiB / 100 GiB · 2.4 GiB reclaimable"
    assert first[1] == "docker   71 GiB / 128 GiB · 6.1 GiB reclaimable · prune?"


def test_containers_rows_tag_cpu_mem_disk():
    out = cbody(two_engines(), STATS, DISK, TOTALS)
    web = row_of(out, "web")
    assert web.startswith("  [docker]") or "[docker]" in web
    assert "1.5%" in web and "412 MiB  5%" in web and "28 MiB + 1.2 GiB*" in web
    db = row_of(out, "db")
    assert "4.0 KiB" in db and "+" not in db and "*" not in db  # no named volume: layer only
    cache = row_of(out, "cache")
    assert "[podman]" in cache and "12.0%" in cache and "2.0 GiB 26%" in cache and "512 B + vol ?" in cache
    assert "shop  running" in out.plain


def test_containers_running_grouped_by_engine_then_project_and_exited_last():
    lists = two_engines()
    lists[0] = EngineList("podman", [
        ctr("cache", "podman", PID["cache"], project=None),
        ctr("old-job", "podman", "f" * 64, state="exited", status="Exited (1) 3h ago", project=None, created=5.0),
    ], None)
    out = cbody(lists, STATS, DISK, TOTALS)
    names = [n for n in ("cache", "db", "web", "old-job") if n in out.plain]
    order = [out.plain.index(f" {n} ") for n in names]
    assert order == sorted(order)
    old = next(line for line in out.split("\n") if "old-job" in line.plain)
    assert is_dim(old)
    assert render.containers_summary(lists) == "3 running · 1 exited"
    assert render.containers_summary(None) == ""


def test_containers_exited_capped_across_engines():
    exited = [ctr(f"job-{n}", "docker", f"{n:064d}", state="exited", status="Exited (0)", project=None,
                  created=float(n)) for n in range(8)]
    out = cbody([EngineList("docker", exited, None)], {}, {}, TOTALS[1:])
    assert "job-7" in out.plain and "job-2" not in out.plain and "+3 more" in out.plain


def test_containers_dash_before_stats_and_disk_arrive():
    out = cbody(two_engines(), None, None, None)
    assert lines(out)[0].split() == ["podman", "—"]
    assert lines(out)[1].split() == ["docker", "—"]
    web = row_of(out, "web")
    assert web.split()[-3:] == ["—", "—", "—"]  # cpu, memory, disk
    # Fetched, but no row for this container: still unknown.
    web = row_of(cbody(two_engines(), {}, {}, TOTALS), "web")
    assert web.split()[-3:] == ["—", "—", "—"]


def test_containers_unknown_layer_and_empty_name():
    lists = [EngineList("docker", [ctr("", "docker", DID["web"], project=None)], None)]
    disk = {("docker", DID["web"]): Disk(None, 0, False)}
    out = cbody(lists, {}, disk, TOTALS[1:], ContainersConfig(podman=False))
    row = rows_of(out)[1]
    assert "[docker]  ?" in row and row.rstrip().endswith("—")


def test_containers_totals_warn_and_crit_colour():
    def totals_line(used_gib, cap_gib, cfg=CCFG):
        t = [EngineTotals("docker", used_gib * GIB, 0, cap_gib * GIB if cap_gib else None, None)]
        return cbody([EngineList("docker", [], None)], {}, {}, t, replace(cfg, podman=False)).split("\n")[0]

    assert not ({"yellow", "red"} & styles(totals_line(50, 100)))
    assert "yellow" in styles(totals_line(80, 100)) and "red" not in styles(totals_line(80, 100))
    assert "red" in styles(totals_line(90, 100))
    assert "red" in styles(totals_line(95, 100))
    unknown = totals_line(95, 0)
    assert "/" not in unknown.plain and not ({"yellow", "red"} & styles(unknown))
    # The thresholds come from config.
    assert "red" in styles(totals_line(60, 100, ContainersConfig(warn_pct=40, crit_pct=55)))


def test_containers_prune_hint_threshold():
    def line(recl):
        t = [EngineTotals("podman", 10 * GIB, recl, None, None)]
        return lines(cbody([EngineList("podman", [], None)], {}, {}, t))[0]

    assert line(5 * GIB).endswith("· prune?")
    assert "prune?" not in line(5 * GIB - 1)
    assert "prune?" in lines(cbody([EngineList("podman", [], None)], {}, {},
                                   [EngineTotals("podman", 10 * GIB, 2 * GIB, None, None)],
                                   ContainersConfig(prune_hint_gb=1)))[0]
    assert line(None).split() == ["podman", "10", "GiB", "·", "—", "reclaimable"]


def test_review_focus_1_docker_down_podman_intact():
    totals = [TOTALS[0], EngineTotals("docker", None, None, None, "docker: not running")]
    out = cbody(two_engines(docker_error="docker: not running"), STATS, DISK, totals)
    assert lines(out)[0].startswith("podman  4.1 GiB / 100 GiB")
    assert lines(out)[1] == "docker: not running"
    cache = row_of(out, "cache")
    assert "12.0%" in cache and "512 B + vol ?" in cache
    assert "web" not in out.plain
    assert not any(is_dim(line) for line in out.split("\n") if "cache" in line.plain)


def test_review_focus_1_podman_stopped_docker_intact():
    totals = [EngineTotals("podman", None, None, None, "podman system df exited 125"), TOTALS[1]]
    out = cbody(two_engines(podman_error="podman machine stopped"), STATS, DISK, totals)
    assert lines(out)[0] == "podman: machine stopped"
    assert lines(out)[1].startswith("docker  71 GiB / 128 GiB")
    assert "1.5%" in row_of(out, "web") and "28 MiB + 1.2 GiB*" in row_of(out, "web")
    assert "cache" not in out.plain
    # Totals failing alone (the list is fine) names the totals failure.
    totals = [EngineTotals("podman", None, None, None, "podman system df exited 125"), TOTALS[1]]
    assert lines(cbody(two_engines(), STATS, DISK, totals))[0] == "podman: system df exited 125"


def test_containers_missing_binary_is_a_dim_note():
    out = cbody([EngineList("podman", [], "podman not installed"), two_engines()[1]], STATS, DISK,
                [EngineTotals("podman", None, None, None, "podman not installed"), TOTALS[1]])
    first = out.split("\n")[0]
    assert first.plain == "podman: not installed" and is_dim(first)
    assert "web" in out.plain


def test_containers_poller_error_reason_over_dimmed_data():
    out = cbody(two_engines(), STATS, DISK, TOTALS, error="internal error: KeyError")
    parts = out.split("\n")
    assert parts[0].plain == "containers: internal error: KeyError" and not is_dim(parts[0])
    assert "web" in out.plain and all(is_dim(p) for p in parts[1:] if p.plain.strip())
    assert cbody(None, None, None, None, error="internal error: KeyError").plain.startswith("containers: internal")


def test_containers_loading_and_empty():
    out = cbody(None, None, None, None)
    assert lines(out)[-1] == "loading…" and lines(out)[0].startswith("podman")
    out = cbody([EngineList("podman", [], None), EngineList("docker", [], None)], {}, {}, TOTALS)
    assert lines(out)[-1] == "no containers"


MARKUP = "[bold red]web[/]"


def markup_lists():
    docker = [
        ctr(MARKUP, "docker", DID["web"], project="[link=x]shop[/link]"),
        ctr("db-" + "x" * 60, "docker", DID["db"], project="[link=x]shop[/link]"),
    ]
    return [EngineList("podman", [ctr("cache", "podman", PID["cache"], project=None)], None),
            EngineList("docker", docker, None)]


@pytest.mark.parametrize("width", [80, 60, 40])
def test_review_focus_5_markup_names_and_widths(width):
    out = cbody(markup_lists(), STATS, DISK, TOTALS, width=width)
    rows = lines(out)
    assert all(cell_len(line) <= width for line in rows)
    assert "[link=x]shop[/link]" in out.plain
    assert any("[bold red]" in line for line in rows)
    assert not any(str(s.style).startswith("link") for s in out.spans)
    # Totals survive with numbers and the prune hint.
    assert "4.1" in rows[0] and "100 GiB" in rows[0] and "2.4 GiB" in rows[0]
    assert "71" in rows[1] and "128 GiB" in rows[1] and rows[1].endswith("prune?")
    # Columns line up: the memory column ends at the same cell on every running row.
    running = [line for line in rows if "MiB" in line or "GiB" in line][2:]
    ends = {line.index("iB", line.index("%") + 1 if width >= 60 else 0) for line in running}
    assert len(running) == 3 and len(ends) == 1


def test_containers_columns_drop_in_order():
    wide = row_of(cbody(two_engines(), STATS, DISK, TOTALS, width=120), "web")
    assert "[docker]" in wide and "28 MiB" in wide and " 5%" in wide and "1.5%" in wide
    narrow = [row_of(cbody(two_engines(), STATS, DISK, TOTALS, width=w), "web") for w in range(119, 20, -1)]
    seen = []
    for row in narrow:
        state = ("[docker]" in row, "28 MiB" in row, " 5%" in row, "1.5%" in row)
        if state not in seen:
            seen.append(state)
    # Tag shortens first, then disk, memory %, CPU % go in that order; memory itself stays.
    assert seen[0] == (True, True, True, True)
    assert (False, True, True, True) in seen
    assert seen[-1] == (False, False, False, False)
    flags = [s[1:] for s in seen]
    assert flags.index((False, True, True)) < flags.index((False, False, True)) < flags.index((False, False, False))
    assert "412 MiB" in narrow[-1] or narrow[-1].endswith("…")
    tagged = row_of(cbody(two_engines(), STATS, DISK, TOTALS, width=40), "web")
    assert tagged.lstrip().startswith("D ") and "412 MiB" in tagged


NARROW_TOTALS = [
    EngineTotals("podman", round(4.1 * GIB), round(6.2 * GIB), 100 * GIB, None),
    EngineTotals("docker", 71 * GIB, round(6.1 * GIB), 128 * GIB, None),
]


@pytest.mark.parametrize("width", [36, 34, 30])
def test_totals_keep_numbers_and_prune_hint_at_panel_inner_widths(width):
    """A 40-column terminal leaves 36 cells inside the panel; the hint and used/capacity must survive."""
    rows = lines(cbody(two_engines(), STATS, DISK, NARROW_TOTALS, width=width))
    assert "4.1/100 GiB" in rows[0] and rows[0].endswith("· prune?") and "…" not in rows[0]
    assert "71/128 GiB" in rows[1] and rows[1].endswith("· prune?") and "…" not in rows[1]
    assert all(cell_len(r) <= width for r in rows[:2])


def test_narrow_totals_tier_keeps_warn_and_crit_colour():
    totals = [
        EngineTotals("podman", 95 * GIB, 6 * GIB, 100 * GIB, None),
        EngineTotals("docker", 82 * GIB, 6 * GIB, 100 * GIB, None),
    ]
    parts = cbody(two_engines(), STATS, DISK, totals, width=30).split("\n")
    assert parts[0].plain == "P 95/100 GiB · prune?" and "red" in styles(parts[0])
    assert parts[1].plain == "D 82/100 GiB · prune?" and "yellow" in styles(parts[1])


def test_prune_hint_zero_needs_something_reclaimable():
    def line(recl):
        t = [EngineTotals("podman", 10 * GIB, recl, None, None)]
        return lines(cbody([EngineList("podman", [], None)], {}, {}, t, ContainersConfig(prune_hint_gb=0)))[0]

    assert "prune?" not in line(0)
    assert line(1).endswith("· prune?")
    assert "prune?" not in line(None)


def test_narrow_totals_tier_with_unknown_capacity():
    totals = [
        EngineTotals("podman", round(4.1 * GIB), round(6.2 * GIB), None, None),
        EngineTotals("docker", 71 * GIB, 6 * GIB, None, None),
    ]
    parts = cbody(two_engines(), STATS, DISK, totals, width=30).split("\n")
    assert parts[1].plain == "D 71 GiB · prune?"
    assert parts[0].plain == "P 4.1 GiB · prune?"
    for part in parts[:2]:
        assert "/" not in part.plain and not ({"yellow", "red"} & styles(part))


def test_non_string_compose_label_does_not_blank_the_panel():
    rows = json.dumps([{
        "Id": PID["cache"], "Names": ["cache"], "Image": "img", "State": "running", "Status": "Up",
        "Labels": {"com.docker.compose.project": 5},
    }])
    podman = parse_podman_ps(rows)
    assert podman[0].project is None
    lists = [EngineList("podman", podman, None), two_engines()[1]]
    out = cbody(lists, STATS, DISK, TOTALS)
    assert "cache" in out.plain and "web" in out.plain and "db" in out.plain
    assert out.plain.count("  running") == 1  # only docker's "shop"; the podman row has no project heading
    assert "5  running" not in out.plain


def aged(key, days=None, hours=0, category="indeterminate", status="In Progress"):
    since = NOW - timedelta(days=days, hours=hours) if days is not None else None
    return Issue(key, "summary " + key, status, category, "Story", None, None, (), since=since)


@pytest.mark.parametrize("seconds,want", [
    (None, "—"), (-5, "<1m"), (30, "<1m"), (60 * 7, "7m"), (3600 * 5 + 59, "5h"), (86400 * 3 + 7200, "3d"),
])
def test_in_status_format(seconds, want):
    assert render.in_status(None if seconds is None else timedelta(seconds=seconds)) == want


def branch_repos(branches, project_repos=None):
    return {k: resolve(k, project_repos or {}, v) for k, v in branches.items()}


def test_sprint_rows_show_age_and_repo_in_order():
    view = sprint_view([aged("DEMO-1", 1), aged("DEMO-2", 4), aged("DEMO-3")])
    repos = branch_repos({"DEMO-2": ("web", "api"), "DEMO-1": ("api",)})
    out = lines(render.sprint_body(view, None, 100, NOW, repos=repos))
    rows = [l for l in out if l.startswith("DEMO-")]
    assert [r.split()[0] for r in rows] == ["DEMO-2", "DEMO-1", "DEMO-3"]
    assert "4d" in rows[0] and "api ↗web" in rows[0]
    assert "1d" in rows[1] and "api" in rows[1]
    assert "—" in rows[2]


def test_sprint_repo_cell_shows_the_mapped_repo_and_a_branch_elsewhere():
    view = sprint_view([aged("DEMO-1", 1), aged("DEMO-2", 2), aged("O-1", 3)])
    repos = branch_repos({"DEMO-1": (), "DEMO-2": ("svc", "tools"), "O-1": ()}, {"DEMO": "web"})
    rows = {l.split()[0]: l for l in lines(render.sprint_body(view, None, 120, NOW, repos=repos))
            if l.startswith(("DEMO-", "O-"))}
    assert " web " in rows["DEMO-1"] and "↗" not in rows["DEMO-1"]
    assert "web ↗svc +1" in rows["DEMO-2"]
    assert "—" in rows["O-1"]


def test_unmapped_tag_counts_tickets_and_names_projects():
    issues = [aged("DEMO-1", 1), aged("O-1", 2), aged("O-2", 2), aged("Z-4", 1), aged("A-1", 1)]
    repos = branch_repos({"DEMO-1": (), "O-1": (), "O-2": (), "Z-4": ("tools",), "A-1": ()}, {"DEMO": "web"})
    assert render.unmapped_tag(issues, repos) == ["3 unmapped (A, O)"]
    assert render.unmapped_tag(issues[:1], repos) == []


def test_sprint_repo_column_dropped_when_narrow():
    view = sprint_view([aged("DEMO-1", 1)])
    out = render.sprint_body(view, None, 50, NOW, repos=branch_repos({"DEMO-1": ("webapp",)}))
    assert "webapp" not in out.plain
    assert "1d" in out.plain


def test_sprint_grouped_by_repo_has_section_titles():
    view = sprint_view([aged("DEMO-1", 1), aged("DEMO-2", 2), aged("DEMO-3", 3)])
    out = render.sprint_body(view, None, 100, NOW, repos=branch_repos({"DEMO-1": ("web",), "DEMO-3": ("web",)}),
                             by_repo=True)
    plain = lines(out)
    assert plain.index("web · 2") < plain.index("unmapped: DEMO · 1")
    section = next(p for p in out.split("\n") if p.plain == "web · 2")
    assert is_dim(section)


def test_sprint_summary_mode_tags_and_note():
    view = sprint_view([aged("DEMO-1", 1)])
    tagged = render.sprint_summary(view, NOW, sort=Sort("repo"), by_repo=True)
    assert tagged == "Sprint 42 · 0/1 done · 3d left · sort repo ▲ · by repo"
    assert render.sprint_summary(view, NOW) == "Sprint 42 · 0/1 done · 3d left"
    noted = SprintView(view.groups, note="time in status unavailable")
    assert "time in status unavailable" in render.sprint_body(noted, None, 80, NOW).plain


# ---- column headers

LEGEND = "state vs upstream (✎ changed · ? untracked · ↑ ahead · ↓ behind · ●n live sessions)"


def header_line(text: Text, first: str) -> tuple[int, Text]:
    for n, line in enumerate(text.split("\n")):
        if line.plain.startswith(first) or line.plain.lstrip().startswith(first):
            if all(render.HEADER in str(s.style) for s in line.spans if line.plain[s.start:s.end].strip()) and (
                    line.spans or line.style):
                return n, line
    raise AssertionError(f"no header starting {first!r} in {text.plain!r}")


def test_header_helper_fits_and_styles():
    line = render.header([("key", 5), ("rest", 0)], 40)
    assert line.plain == "key    rest"
    assert render.HEADER in str(line.style) or all(render.HEADER in str(s.style) for s in line.spans)
    cut = render.header([("a", 3), ("b" * 50, 0)], 10)
    assert cut.plain.endswith("…") and cell_len(cut.plain) == 10
    right = render.header([("cpu", 6, "right"), ("x", 0)], 40)
    assert right.plain == "   cpu  x"


def test_sprint_header_after_bar():
    out = render.sprint_body(sprint_view([issue("DEMO-1"), issue("DEMO-2")]), None, 80, NOW)
    n, line = header_line(out, "key")
    for label in ("key", "status", "age", "repo", "summary"):
        assert label in line.plain
    assert "%" in lines(out)[n - 1]
    assert lines(out)[n + 1].startswith("DEMO-1")
    narrow = render.sprint_body(sprint_view([issue()]), None, 50, NOW)
    _, line = header_line(narrow, "key")
    assert "repo" not in line.plain


def test_sprint_rows_show_the_priority_marker_after_the_key():
    view = sprint_view([
        Issue("DEMO-1", "a", "In Progress", "indeterminate", "Story", "Highest", None, ()),
        Issue("DEMO-2", "b", "In Progress", "indeterminate", "Story", "Low", None, ()),
        Issue("DEMO-3", "c", "In Progress", "indeterminate", "Story", None, None, ()),
    ])
    shown = []
    out = render.sprint_body(view, None, 100, NOW, shown=shown)
    rows = {r.plain.split()[0]: r for r in out.split("\n") if r.plain.startswith("DEMO-")}
    assert rows["DEMO-1"].plain.split()[1] == "▲"
    assert rows["DEMO-2"].plain.split()[1] == "▼"
    assert rows["DEMO-3"].plain.split()[1] == "·"
    high = rows["DEMO-1"]
    at = high.plain.index("▲")
    assert any(render.WARN in str(s.style) for s in high.spans if s.start <= at < s.end)
    assert shown == ["key", "priority", "status", "age", "repo", "summary"]
    _, head = header_line(out, "key")
    assert head.plain.index("status") == rows["DEMO-1"].plain.index("In Progress")


def test_sprint_priority_header_is_the_sort_arrow_alone():
    view = sprint_view([Issue("DEMO-1", "a", "To Do", "new", "Story", "High", None, ())])
    out = render.sprint_body(view, None, 100, NOW, sort=Sort("priority", True))
    _, head = header_line(out, "key")
    assert head.plain.split()[:3] == ["key", "▼", "status"]
    assert render.sprint_summary(view, NOW, sort=Sort("priority", True)).endswith("sort priority ▼")


def test_sprint_no_header_without_issues():
    out = render.sprint_body(sprint_view([]), None, 80, NOW)
    assert "summary" not in out.plain


def test_reviews_header():
    view = ReviewsView([pr(pr_id=1), pr(pr_id=2)], {})
    out = render.reviews_body(view, None, 80, NOW, 5)
    n, line = header_line(out, "kind")
    assert n == 0
    for label in ("kind", "repo", "pr", "title", "age"):
        assert label in line.plain
    assert "#1" in lines(out)[1]
    assert "kind" not in render.reviews_body(ReviewsView([], {}), None, 80, NOW, 5).plain


def test_available_header():
    view = AvailableView([available_issue(), available_issue("DEMO-8")])
    out = render.available_body(view, None, 80, NOW)
    n, line = header_line(out, "key")
    assert n == 0
    for label in ("key", "type", "summary", "age"):
        assert label in line.plain
    assert lines(out)[1].startswith("DEMO-7")
    assert "summary" not in render.available_body(AvailableView([]), None, 80, NOW).plain


def test_containers_header():
    out = cbody(two_engines(), STATS, DISK, TOTALS)
    n, line = header_line(out, "engine")
    for label in ("engine", "name", "status", "cpu", "mem", "disk"):
        assert label in line.plain
    assert n == 2  # after the two totals lines
    assert "name" not in cbody([EngineList("podman", [], None), EngineList("docker", [], None)], STATS, DISK,
                               TOTALS).plain.split("\n")[2:]


def test_worktrees_header_has_legend():
    repos = [_repo_with_rows("/repos/repo-a", 1)]
    out = render.worktrees_body(repos, {}, None, 200)
    n, line = header_line(out, "branch")
    assert n == 0
    assert line.plain.startswith("  branch")
    assert line.plain.rstrip().endswith(LEGEND)
    assert render.TREE_LEGEND in line.plain
    assert lines(out)[1].strip() == "repo-a"
    assert "branch" not in render.worktrees_body([], {}, None, 200).plain


def test_headers_fit_narrow_width():
    width = 30
    bodies = [
        render.sprint_body(sprint_view([issue()]), None, width, NOW),
        render.reviews_body(ReviewsView([pr()], {}), None, width, NOW, 5),
        render.available_body(AvailableView([available_issue()]), None, width, NOW),
        cbody(two_engines(), STATS, DISK, TOTALS, width=width),
    ]
    trees = render.worktrees_body([_repo_with_rows("/repos/repo-a", 1)], {}, None, width)
    for body in [*bodies, trees]:
        assert all(cell_len(line) <= width for line in lines(body))
    assert lines(trees)[0].endswith("…")


def test_worktrees_header_line_counts_header():
    repos = [_repo_with_rows("/repos/repo-a", 1), _repo_with_rows("/repos/repo-b", 2)]
    assert render.worktrees_header_line(repos, "/repos/repo-b", None) == 3
    assert render.worktrees_header_line(repos, "/repos/repo-b", "boom") == 4


def _sessions_view(note=None):
    return SessionsView([SessionRow(session("one", "s1"), "—"), SessionRow(session("two", "s2", "idle"), "a/two")],
                        note)


def test_sessions_header():
    out = render.sessions_body(_sessions_view(), None, 100, 1000.0)
    n, line = header_line(out, "name")
    assert n == 0 and line.plain.startswith("  name")
    for label in ("name", "state", "cwd", "fluffle"):
        assert label in line.plain
    assert "one" in lines(out)[1]
    noted = render.sessions_body(_sessions_view("fluffled offline"), None, 100, 1000.0)
    assert lines(noted)[0] == "fluffled offline"
    assert header_line(noted, "name")[0] == 1
    assert "state" not in render.sessions_body(SessionsView([], None), None, 100, 1000.0).plain


def test_sessions_body_ticket_column():
    out = render.sessions_body(_sessions_view(), None, 100, 1000.0, tickets={"s1": "DEMO-1"})
    rows = lines(out)
    assert "ticket" in header_line(out, "name")[1].plain
    assert re.match(r". one\s+DEMO-1\s", rows[1])
    assert re.match(r". two\s+—\s", rows[2])


def test_sessions_body_ticket_column_drops_first_when_narrow():
    tickets = {"s1": "DEMO-1"}
    widths = [w for w in range(30, 120)
              if "ticket" in render.sessions_body(_sessions_view(), None, w, 1000.0, tickets=tickets).plain]
    assert widths and min(widths) > 30
    narrow = min(widths) - 1
    assert (render.sessions_body(_sessions_view(), None, narrow, 1000.0, tickets=tickets).plain
            == render.sessions_body(_sessions_view(), None, narrow, 1000.0).plain)
    assert "ticket" not in render.sessions_body(_sessions_view(), None, narrow, 1000.0, tickets=tickets).plain


def test_sessions_body_no_ticket_column_when_no_row_has_one():
    assert (render.sessions_body(_sessions_view(), None, 100, 1000.0, tickets={"zz": "DEMO-1"}).plain
            == render.sessions_body(_sessions_view(), None, 100, 1000.0).plain)


def test_sessions_selected_row_reversed():
    out = render.sessions_body(_sessions_view(), None, 100, 1000.0, selected="s2")
    marked = [n for n, line in enumerate(out.split("\n")) if any("reverse" in str(s.style) for s in line.spans)]
    assert marked == [2]
    assert not any("reverse" in str(s.style) for s in render.sessions_body(_sessions_view(), None, 100, 1000.0).spans)


def _stated(name, sid, state, activity="busy"):
    return dataclasses.replace(session(name, sid, activity), state=state)


def _state_view(*states):
    return SessionsView([SessionRow(_stated(f"w{n}", f"s{n}", st), "—") for n, st in enumerate(states)], None)


def _cell(line: Text, needle: str) -> tuple[str, str]:
    """(text, style) of the span covering `needle` in `line`."""
    at = line.plain.index(needle)
    span = next(s for s in line.spans if s.start <= at < s.end)
    return line.plain[span.start:span.end], str(span.style)


def _for_values(out: Text) -> list[str]:
    """Each row's `for` cell, read from under the header."""
    head, *rows = out.split("\n")
    end = head.plain.index("for") + len("for")
    return [row.plain[:end].split()[-1] for row in rows]


def test_sessions_state_labels_and_colours():
    cases = [(session_state.ACTIVE, "start·7 plan", "●", "green"), (session_state.SHELL, "shell pytest", "●", "blue"),
             (session_state.HELD, "(held) question", "●", "red"), (session_state.WAITING, "(waiting)", "○", "yellow"),
             (session_state.IDLE, "idle", "○", "dim")]
    view = _state_view(*[SessionState(kind, label, None) for kind, label, _, _ in cases])
    rows = lines(render.sessions_body(view, None, 100, 1000.0))[1:]
    styled = render.sessions_body(view, None, 100, 1000.0).split("\n")[1:]
    assert len(rows) == len(cases)
    for line, (kind, label, glyph, colour) in zip(styled, cases):
        text, style = _cell(line, label)
        assert (text.rstrip(), style) == (label, colour)
        assert _cell(line, glyph) == (glyph + " ", colour)
        assert render.STATE_STYLE[kind] == colour and render.STATE_GLYPH[kind] == glyph


def test_sessions_state_label_is_capped_and_cleaned():
    view = _state_view(SessionState(session_state.SHELL, "shell \x1b" + "x" * 60, None))
    line = render.sessions_body(view, None, 120, 1000.0).split("\n")[1]
    text, _ = _cell(line, "shell")
    assert cell_len(text) == 26 and text.endswith("…") and "\x1b" not in line.plain


def test_sessions_for_column():
    now = 1000.0
    view = _state_view(SessionState(session_state.ACTIVE, "active", now - 240),
                       SessionState(session_state.ACTIVE, "active", now - 240, floor=True),
                       SessionState(session_state.IDLE, "idle", None),
                       SessionState(session_state.ACTIVE, "active", None, floor=True))
    view = SessionsView([SessionRow(dataclasses.replace(r.session, started_at=(now - 7200) * 1000), r.fluffle)
                         for r in view.rows], None)
    out = render.sessions_body(view, None, 100, now)
    head = lines(out)[0]
    assert head.index("fluffle") < head.index("for") < head.index("age")
    assert _for_values(out) == ["4m", ">4m", "—", "—"]
    for line in lines(out)[1:]:  # right-aligned under its header
        assert line[head.index("for") + 2] in "m—"
        assert line.endswith("2h")


def test_sessions_background_row_unchanged():
    bg = SessionRow(session("bg", "s2", "done", "background"), "—")
    alone = render.sessions_body(SessionsView([bg], None), None, 100, 1000.0)
    assert "for" not in lines(alone)[0].split()
    row = alone.split("\n")[1]
    assert row.plain.startswith("◆ ") and _cell(row, "◆") == ("◆ ", "cyan")
    assert _cell(row, "done")[1] == "dim"
    stated = _state_view(SessionState(session_state.ACTIVE, "active", 760.0)).rows
    mixed = render.sessions_body(SessionsView([*stated, bg], None), None, 100, 1000.0).split("\n")[2]
    assert _cell(mixed, "◆") == ("◆ ", "cyan") and _cell(mixed, "done")[1] == "dim"
    assert "—" not in mixed.plain[:mixed.plain.index("/tmp/x")]


def test_sessions_narrow_drops_for_before_age():
    state = SessionState(session_state.HELD, "(held) permission " + "Tool" * 10, 760.0)
    s = dataclasses.replace(_stated("worker-two", "s1", state), started_at=400_000.0, cwd="/srv/" + "deep/" * 20)
    view = SessionsView([SessionRow(s, "alpha/worker")], None)
    wide = render.sessions_body(view, None, 120, 1000.0, tickets={"s1": "DEMO-1"})
    assert {"ticket", "for", "age"} <= set(lines(wide)[0].split())
    out = render.sessions_body(view, None, 70, 1000.0, tickets={"s1": "DEMO-1"})
    head, row = out.split("\n")
    assert all(cell_len(line) <= 70 for line in lines(out))
    assert "age" in head.plain.split() and not {"for", "ticket"} & set(head.plain.split())
    assert _cell(row, "(held)")[0].endswith("…") and row.plain.endswith("10m")


def test_sessions_ticket_drops_before_for():
    view = _state_view(SessionState(session_state.ACTIVE, "active", 760.0))
    heads = [lines(render.sessions_body(view, None, w, 1000.0, tickets={"s0": "DEMO-1"}))[0].split()
             for w in range(30, 100)]
    assert any("for" in h and "ticket" not in h for h in heads)
    assert not any("ticket" in h and "for" not in h for h in heads)


def test_sessions_narrow_shrinks_state_then_fluffle_and_keeps_age():
    name, fluffle = "worker-number-one", "alpha/worker-number-one"
    state = SessionState(session_state.HELD, "(held) permission mcp__server__tool", 900.0)
    s = dataclasses.replace(_stated(name, "s1", state), started_at=100_000.0, cwd="/srv/app")
    view = SessionsView([SessionRow(s, fluffle)], None)
    cells = {}
    for width in (70, 80):
        out = render.sessions_body(view, None, width, 1000.0)
        head, row = out.split("\n")
        assert all(cell_len(line) <= width for line in lines(out))
        assert head.plain.endswith("age") and row.plain.endswith("15m")
        assert "for" not in head.plain.split() and "/srv/app" in row.plain
        cells[width] = (_cell(row, "(held)")[0], _cell(row, "alpha/")[0])
    # The state gives way first; the fluffle only once the state is at its minimum.
    assert [cell_len(c) for c in cells[80]] == [19, 23]
    assert [cell_len(c) for c in cells[70]] == [12, 20]
    assert all(c.endswith("…") for c in cells[70]) and cells[80][1] == fluffle


def test_sessions_fluffle_shrinks_no_further_than_its_minimum():
    state = SessionState(session_state.HELD, "(held) permission mcp__server__tool", 900.0)
    view = SessionsView([SessionRow(_stated("w" * 20, "s1", state), "alpha/worker-number-one")], None)
    row = render.sessions_body(view, None, 60, 1000.0).split("\n")[1]
    assert cell_len(_cell(row, "(held)")[0]) == 12 and cell_len(_cell(row, "alpha/")[0]) == 10


def test_sessions_row_line():
    view = _sessions_view()
    assert render.sessions_row_line(view, None, "s1") == 1
    assert render.sessions_row_line(view, None, "s2") == 2
    noted = _sessions_view("fluffled offline")
    assert render.sessions_row_line(noted, "boom", "s2") == 4
    assert render.sessions_row_line(view, None, "nope") is None


# ---- containers: stack state, down stacks, selection

from glance.sources.containers import Stack  # noqa: E402


def stack_lists():
    """docker: "shop" fully stopped, "blog" partly running, a project-less running "solo" and an exited "job";
    podman: "cache" running in "shop"."""
    docker = [
        ctr("web", "docker", DID["web"], state="exited", status="Exited (0) 1h ago"),
        ctr("db", "docker", DID["db"], state="exited", status="Exited (0) 1h ago"),
        ctr("blog-app", "docker", "a" * 64, project="blog"),
        ctr("blog-db", "docker", "b" * 64, state="exited", status="Exited (1) 2h ago", project="blog"),
        ctr("solo", "docker", "9" * 64, project=None),
        ctr("job", "docker", "8" * 64, state="exited", status="Exited (0) 3h ago", project=None, created=3.0),
    ]
    podman = [ctr("cache", "podman", PID["cache"])]
    return [EngineList("podman", podman, None), EngineList("docker", docker, None)]


DOWN = [
    Stack("docker", "wiki", "/repos/wiki", ("compose.yaml",), None, "compose"),
    Stack("podman", "api", "/repos/api", ("compose.yaml",), None, "podman-compose"),
    Stack("docker", "admin", "/repos/admin", ("compose.yaml",), None, "compose"),
]


def reversed_lines(text: Text) -> list[int]:
    return [n for n, line in enumerate(text.split("\n")) if any("reverse" in str(s.style) for s in line.spans)]


def line_with(text: Text, needle: str) -> Text:
    return next(line for line in text.split("\n") if needle in line.plain)


def test_containers_stack_header_shows_state_and_dims_stopped_members():
    out = cbody(stack_lists(), STATS, DISK, TOTALS)
    assert "[docker]  shop  stopped" in lines(out)  # docker's shop; podman's shop is running
    assert "[docker]  blog  partly running" in lines(out)
    assert lines(out).count("[podman]  shop  running") == 1  # podman's shop
    assert is_dim(line_with(out, "blog-db")) and not is_dim(line_with(out, "blog-app"))
    assert is_dim(line_with(out, " web")) and is_dim(line_with(out, " db "))


def test_containers_down_stack_rows_dim_under_engine():
    out = cbody(stack_lists(), STATS, DISK, TOTALS, down=DOWN)
    api = line_with(out, "api (down)")
    assert api.plain == "[podman]  api (down)" and is_dim(api)
    assert line_with(out, "admin (down)").plain == "[docker]  admin (down)"
    plain = lines(out)
    # podman: shop, cache, api (down); docker: blog..., shop..., solo, admin (down), wiki (down); then exited job.
    order = [plain.index(x) for x in ("[podman]  api (down)", "[docker]  blog  partly running",
                                      "[docker]  admin (down)", "[docker]  wiki (down)")]
    assert order == sorted(order)
    assert plain.index("[docker]  wiki (down)") < next(n for n, line in enumerate(plain) if " job " in line)
    assert plain.index("[docker]  wiki (down)") > next(n for n, line in enumerate(plain) if " solo " in line)


def test_containers_live_stack_is_never_listed_down():
    down = [Stack("docker", "blog", "/repos/blog", (), None, "compose")]
    out = cbody(stack_lists(), STATS, DISK, TOTALS, down=down)
    assert "blog (down)" not in out.plain


def test_containers_selected_header_and_container_reversed():
    out = cbody(stack_lists(), STATS, DISK, TOTALS, selected=("stack", "docker", "blog"))
    assert [lines(out)[n] for n in reversed_lines(out)] == ["[docker]  blog  partly running"]
    out = cbody(stack_lists(), STATS, DISK, TOTALS, selected=("ctr", "docker", "a" * 64))
    marked = reversed_lines(out)
    assert len(marked) == 1 and "blog-app" in lines(out)[marked[0]]
    assert reversed_lines(cbody(stack_lists(), STATS, DISK, TOTALS)) == []


def test_containers_rows_order_matches_display():
    rows = render.containers_rows(stack_lists(), CCFG, DOWN)
    assert rows == [
        ("stack", "podman", "shop"),
        ("ctr", "podman", PID["cache"]),
        ("stack", "podman", "api"),
        ("stack", "docker", "blog"),
        ("ctr", "docker", "a" * 64),
        ("ctr", "docker", "b" * 64),
        ("stack", "docker", "shop"),
        ("ctr", "docker", DID["db"]),
        ("ctr", "docker", DID["web"]),
        ("ctr", "docker", "9" * 64),
        ("stack", "docker", "admin"),
        ("stack", "docker", "wiki"),
        ("ctr", "docker", "8" * 64),
    ]
    assert render.containers_rows(None, CCFG, DOWN) == []
    # A disabled engine's rows and down stacks are left out.
    assert all(k[1] == "docker" for k in render.containers_rows(stack_lists(), ContainersConfig(podman=False), DOWN))


@pytest.mark.parametrize("width", [120, 50])
@pytest.mark.parametrize("cfg", [CCFG, ContainersConfig(podman=False)])
@pytest.mark.parametrize("error", [None, "internal error: KeyError"])
def test_containers_row_line_agrees_with_body(error, cfg, width):
    lists = oneoff_lists()
    keys = [("stack", "docker", "blog"), ("ctr", "docker", "a" * 64), ("stack", "docker", "wiki"),
            ("ctr", "docker", "8" * 64), ("ctr", "podman", PID["cache"]), ("ctr", "docker", "9" * 64),
            ("stack", "podman", "shop"), ("stack", "podman", "api"), ("stack", "docker", "admin"),
            ("ctr", "docker", "f" * 64)]
    rows = render.containers_rows(lists, cfg, DOWN)
    for key in keys:
        out = cbody(lists, STATS, DISK, TOTALS, cfg=cfg, error=error, width=width, down=DOWN, selected=key)
        n = render.containers_row_line(lists, STATS, DISK, TOTALS, cfg, error, width, DOWN, key)
        if key not in rows:
            assert n is None and reversed_lines(out) == [], key
            continue
        assert reversed_lines(out) == [n], key
    assert render.containers_row_line(lists, STATS, DISK, TOTALS, CCFG, None, 120, DOWN, ("ctr", "docker", "x")) is None
    assert render.containers_row_line(None, None, None, None, CCFG, None, 120, DOWN, keys[0]) is None


def oneoff_lists():
    """stack_lists plus a stopped `compose run` container in docker's "blog"."""
    lists = stack_lists()
    run = replace(ctr("blog-app-run-1", "docker", "f" * 64, state="exited", status="Exited (0) 1m ago",
                      project="blog"), oneoff=True)
    return [lists[0], EngineList("docker", [*lists[1].containers, run], None)]


def tag_of(line: str) -> str:
    return line.strip().split()[0]


@pytest.mark.parametrize("width", [120, 50])
def test_containers_stack_rows_carry_the_engine_tag_when_both_engines(width):
    out = cbody(stack_lists(), STATS, DISK, TOTALS, width=width, down=DOWN)
    plain = lines(out)
    tag = {e: tag_of(row_of(out, name)) for e, name in (("docker", "blog-app"), ("podman", "cache"))}
    assert tag["docker"] in ("[docker]", "D") and tag["podman"] in ("[podman]", "P")
    assert f"{tag['docker']}  blog  partly running" in plain
    assert f"{tag['podman']}  shop  running" in plain
    assert f"{tag['podman']}  api (down)" in plain
    assert f"{tag['docker']}  wiki (down)" in plain


def test_containers_stack_rows_untagged_with_one_engine():
    out = cbody(stack_lists(), STATS, DISK, TOTALS, cfg=ContainersConfig(podman=False), down=DOWN)
    plain = lines(out)
    assert "blog  partly running" in plain and "shop  stopped" in plain
    assert "wiki (down)" in plain and "admin (down)" in plain
    assert not any(line.startswith("[docker]  blog ") or line.startswith("[docker]  wiki") for line in plain)


def test_containers_oneoff_dimmed_with_run_suffix_and_state_ignores_it():
    lists = stack_lists()
    run_live = replace(ctr("blog-app-run-2", "docker", "f" * 64, project="blog"), oneoff=True)
    run_done = replace(ctr("shop-web-run-1", "docker", "7" * 64, state="exited", status="Exited (0) 1m ago",
                           project="shop"), oneoff=True)
    docker = [c for c in lists[1].containers if c.name != "blog-db"] + [run_live, run_done]
    out = cbody([lists[0], EngineList("docker", docker, None)], STATS, DISK, TOTALS)
    plain = lines(out)
    assert "[docker]  blog  running" in plain  # the running one-off doesn't make it partly running either
    assert "[docker]  shop  stopped" in plain
    live = line_with(out, "blog-app-run-2")
    assert "blog-app-run-2 (run)" in live.plain and is_dim(live)
    assert "shop-web-run-1 (run)" in line_with(out, "shop-web-run-1").plain
    # still listed under its stack
    assert plain.index("[docker]  blog  running") < plain.index(live.plain) < plain.index("[docker]  shop  stopped")


# ---- reviews: every open PR, reviewers coloured by activity, the no-reviewers badge, sort and grouping


def team(*pairs):
    return tuple(Reviewer(name, activity) for name, activity in pairs)


def test_reviewers_coloured_by_activity_with_markers():
    item = mine(pr_id=9, reviewers=team(("Alex Example", APPROVED), ("Sam Example", ACTIVE), ("Kim Example", IDLE),
                                        ("Lee Example", UNSURE)))
    out = render.reviews_body(ReviewsView([item], {}), None, 160, NOW, 5)
    assert "✓Alex, ●Sam, Kim, Lee?" in out.plain
    assert render.OK in style_of(out, "✓Alex") and render.WARN in style_of(out, "●Sam")
    assert style_of(out, "Kim,") == ""  # no activity: the normal text colour
    assert "dim" in style_of(out, "Lee?")  # unknown, never shown as idle


def test_no_reviewers_badge_is_loud_even_on_a_quiet_row():
    rows = [mine(pr_id=1, reviewers=()), mine(pr_id=2, kind=WAITING, reviewers=())]
    out = render.reviews_body(ReviewsView(rows, {}), None, 120, NOW, 5)
    lines = out.plain.split("\n")
    for n in (1, 2):
        assert "NO REVIEWERS" in lines[n]
    second = out.plain.index("NO REVIEWERS", out.plain.index("#2"))
    styles = " ".join(str(s.style) for s in out.spans if s.start <= second < s.end)
    assert "bold reverse red" in styles and "dim" not in styles
    assert "dim" in style_of(out, "#2")  # the rest of the waiting row is quiet


def test_draft_without_reviewers_is_exempt_from_the_badge():
    out = render.reviews_body(ReviewsView([mine(pr_id=3, kind=DRAFT, draft=True, reviewers=())], {}), None, 120, NOW, 5)
    assert "NO REVIEWERS" not in out.plain and "no reviewers" in out.plain
    assert "◌ DRAFT" in out.plain and "dim" in style_of(out, "no reviewers")
    assert render.reviews_summary(ReviewsView([mine(kind=DRAFT, draft=True, reviewers=())], {})) == \
        "0 to review · 0 re-review · 1 quiet"


def test_quiet_kinds_are_labelled_and_dimmed():
    rows = [mine(pr_id=1, kind=WAITING), pr(ON_AUTHOR, pr_id=2), pr(YOU_APPROVED, pr_id=3), pr(REVIEW, pr_id=4)]
    out = render.reviews_body(ReviewsView(rows, {}), None, 120, NOW, 5)
    for label in ("… WAITING", "⋯ ON AUTHOR", "✓ APPROVED"):
        assert label in out.plain
    for quiet_id in ("#1", "#2", "#3"):
        assert "dim" in style_of(out, quiet_id)
    assert "dim" not in style_of(out, "#4")


@pytest.mark.parametrize(("kind", "label", "item"), [
    (WAITING, "… WAITING", lambda: mine(pr_id=1, kind=WAITING)),
    (ON_AUTHOR, "⋯ ON AUTHOR", lambda: pr(ON_AUTHOR, pr_id=2)),
    (YOU_APPROVED, "✓ APPROVED", lambda: pr(YOU_APPROVED, pr_id=3)),
    (DRAFT, "◌ DRAFT", lambda: mine(pr_id=4, kind=DRAFT, draft=True)),
])
def test_quiet_kind_labels_are_plain_dim_never_an_alert_colour(kind, label, item):
    """Operator feedback: dim magenta read as a red alarm. Quiet labels carry no colour; red is the badge's alone."""
    out = render.reviews_body(ReviewsView([item()], {}), None, 120, NOW, 5)
    assert style_of(out, label) == "dim"
    assert render._kind(item())[2] == "dim"  # the narrow label shares the style


def test_reviewers_cut_with_plus_n_when_narrow():
    many = team(*((f"Reviewer{n} Example", IDLE) for n in range(8)))
    out = render.reviews_body(ReviewsView([mine(pr_id=5, reviewers=many)], {}), None, 90, NOW, 5)
    row = out.plain.split("\n")[1]
    assert re.search(r"Reviewer0(, Reviewer\d)* \+\d", row)  # names that don't fit become "+N"
    assert cell_len(row) <= 90


def test_summary_counts_quiet_lonely_and_modes():
    view = ReviewsView([mine(reviewers=()), mine(pr_id=2, kind=WAITING, reviewers=()), pr(REVIEW, pr_id=3)], {})
    assert render.reviews_summary(view) == "1 to review · 0 re-review · 1 yours · 1 quiet · ⚠ 2 without reviewers"
    assert render.reviews_summary(view, Sort("repo"), True).endswith(" · sort repo ▲ · grouped")


def test_review_layout_sorts_by_repo_stably_and_groups():
    a1, b2, a3 = pr(REVIEW, repo="repo-b", pr_id=1), mine(pr_id=2, repo="repo-a"), pr(ON_AUTHOR, repo="Repo-A", pr_id=3)
    view = ReviewsView([a1, b2, a3], {})
    assert render.review_layout(view) == [a1, b2, a3]
    assert render.review_layout(view, Sort("repo")) == [b2, a3, a1]  # case-insensitive, source order within a repo
    assert render.review_layout(view, Sort("kind"), True) == ["mine", b2, "assigned to me", a1, a3]
    assert render.review_order(view, Sort("repo"), True) == [b2, a3, a1]
    assert render.review_layout(ReviewsView([a1], {}), grouped=True) == ["assigned to me", a1]  # no empty group


def test_grouped_body_has_group_lines_and_selection_skips_them():
    view = ReviewsView([pr(REVIEW, pr_id=1), mine(pr_id=2)], {})
    out = render.reviews_body(view, None, 120, NOW, 5, selected=1, grouped=True)
    lines = [line.rstrip() for line in out.plain.split("\n")]
    assert lines[1] == "mine · 1" and lines[3] == "assigned to me · 1"
    reversed_at = [n for n, line in enumerate(out.split("\n")) if any("reverse" in str(s.style) for s in line.spans)]
    assert reversed_at == [4] and "#1" in lines[4]  # PR order: mine (#2) is 0, then #1


# ---- reviews: the open-task count


def counted(item: ReviewItem, n: int | None) -> ReviewItem:
    return dataclasses.replace(item, open_tasks=n)


def task_view() -> ReviewsView:
    return ReviewsView([
        counted(pr(REVIEW, pr_id=1), 3),
        counted(pr(REVIEW, pr_id=2), 0),
        counted(pr(UNKNOWN, pr_id=3), None),
        counted(mine(pr_id=4, kind=WAITING), 12),  # a quiet (dimmed) row
        counted(mine(pr_id=5, reviewers=()), 1),  # needs reviewers: the badge and the count side by side
    ], {})


def test_reviews_task_count_column():
    out = render.reviews_body(task_view(), None, 120, NOW, 5)
    rows = rows_of(out)
    assert "☐3" in rows[0] and "☐" not in rows[1] and "☐12" in rows[3] and "☐1" in rows[4]
    # Unknown is a dim "?", never a number.
    assert "☐" not in rows[2] and rows[2][rows[0].index("☐3"):].lstrip().startswith("?")
    unknown_at = rows[0].index("☐3") + 1
    line = out.split("\n")[3]  # header, then rows 0..2
    assert [str(s.style) for s in line.spans if s.start <= unknown_at < s.end] == ["dim"]
    # One right-aligned column, after the title and before the reviewers, under a "☐" header.
    head = lines(out)[0]
    ends = {r.index(c) + len(c) for r, c in ((rows[0], "☐3"), (rows[3], "☐12"), (rows[4], "☐1"))}
    assert len(ends) == 1 and head.index("☐") == ends.pop() - 1
    assert rows[0].index("Fix the login") < rows[0].index("☐3")
    assert rows[4].index("☐1") < rows[4].index(render.NO_REVIEWERS)


def test_reviews_task_count_style_is_loud_on_dimmed_rows_and_never_red():
    out = render.reviews_body(task_view(), None, 120, NOW, 5)
    for needle in ("☐3", "☐12", "☐1 "):
        assert style_of(out, needle) == render.TASKS_STYLE
    assert "red" not in render.TASKS_STYLE and "dim" not in render.TASKS_STYLE
    assert style_of(out, render.NO_REVIEWERS) == render.NO_REVIEWERS_STYLE  # the badge is untouched


def test_reviews_task_count_column_dropped_when_every_count_is_zero():
    view = ReviewsView([counted(pr(REVIEW, pr_id=1), 0), counted(mine(pr_id=2), 0)], {})
    out = render.reviews_body(view, None, 120, NOW, 5)
    assert "☐" not in out.plain and "?" not in "".join(rows_of(out))


def test_reviews_task_count_fits_narrow_and_crops_the_title_first():
    long_title = "Rework the nightly export so it resumes"
    view = ReviewsView([
        counted(pr(REVIEW, pr_id=1, title=long_title), 7),
        counted(mine(pr_id=2, reviewers=()), None),
    ], {})
    for width in (80, 60, 40):
        with_count = rows_of(render.reviews_body(view, None, width, NOW, 5))
        without = rows_of(render.reviews_body(
            ReviewsView([counted(i, 0) for i in view.items], {}), None, width, NOW, 5))
        assert all(cell_len(r) <= width for r in with_count)
        assert "☐7" in with_count[0]
        # The badge keeps its cells; the column's cells came off the title.
        badge = render.NO_REVIEWERS_NARROW if width <= render.NARROW_REVIEWS else render.NO_REVIEWERS
        assert badge in with_count[1] and badge in without[1]
        title_cells = lambda r: len(r.split("#1", 1)[1].split("☐")[0].rstrip())  # noqa: E731
        assert title_cells(with_count[0]) < title_cells(without[0])


# ---- reviews: the operator's unsent review

from glance.sources.reviews import DRAFT_REVIEW  # noqa: E402


def unsent(pr_id=20, n=2, **kw) -> ReviewItem:
    return dataclasses.replace(pr(REVIEW, pr_id=pr_id, **kw), kind=DRAFT_REVIEW, my_pending=n)


def test_draft_review_label_count_and_style():
    view = ReviewsView([unsent(n=2), pr(REVIEW, pr_id=21), mine(pr_id=22, kind=WAITING)], {})
    out = render.reviews_body(view, None, 120, NOW, 5)
    rows = rows_of(out)
    assert rows[0].startswith("✐ UNSENT 2 ")
    assert style_of(out, "✐ UNSENT 2") == render.DRAFT_REVIEW_STYLE == "bold orange1"
    # Apart from REVIEW's plain yellow, never red, and never dimmed (it asks for the operator).
    assert style_of(out, "● REVIEW") == render.WARN != render.DRAFT_REVIEW_STYLE
    assert "red" not in render.DRAFT_REVIEW_STYLE and "dim" not in render.DRAFT_REVIEW_STYLE
    assert style_of(out, "#20") != "dim"
    # On a 16-colour terminal orange1 falls back to bright yellow, not red.
    from rich.color import Color, ColorSystem
    assert Color.parse("orange1").downgrade(ColorSystem.STANDARD).number == 11
    # The kind column is not widened by it: the other labels line up as before.
    assert rows[1].index("repo-a") == rows[0].index("repo-a")


def test_draft_review_narrow_label_and_summary():
    view = ReviewsView([unsent(n=12), pr(REVIEW, pr_id=21)], {})
    for width in (60, 40):
        rows = rows_of(render.reviews_body(view, None, width, NOW, 5))
        assert rows[0].startswith("✐ 12") and rows[1].startswith("● RV")
        assert all(cell_len(r) <= width for r in rows)
    assert render.reviews_summary(view).startswith("1 unsent · 1 to review · 0 re-review")
    assert "unsent" not in render.reviews_summary(ReviewsView([pr(REVIEW)], {}))


# ---- cross-panel link marker


def _starts_with_mark(text: Text, needle: str) -> bool:
    return next(line for line in lines(text) if needle in line).startswith(render.LINK_MARK)


def test_link_mark_is_not_the_background_session_glyph():
    assert render.LINK_MARK != "◆"


def test_sprint_linked_row_starts_with_mark_and_rest_aligned():
    view = sprint_view([issue("DEMO-1"), issue("DEMO-2", "Other")])
    plain = render.sprint_body(view, None, 100, NOW)
    out = render.sprint_body(view, None, 100, NOW, linked=frozenset({"DEMO-2"}))
    assert _starts_with_mark(out, "DEMO-2")
    assert not _starts_with_mark(out, "DEMO-1")
    assert all(cell_len(line) <= 100 for line in lines(out))
    # Every line shifts by the same two cells, so the columns stay aligned.
    assert [line[2:] for line in lines(out)] == lines(plain)
    assert render.sprint_body(view, None, 100, NOW, linked=None) == plain
    # A set, even an empty one, reserves the marker column so the table does not move as marks come and go.
    empty = render.sprint_body(view, None, 100, NOW, linked=frozenset())
    assert [line[2:] for line in lines(empty)] == lines(plain) and not _starts_with_mark(empty, "DEMO-2")


def test_sessions_linked_row_starts_with_mark():
    view = SessionsView([SessionRow(session("tui", "s1"), "—"),
                         SessionRow(session("bg", "s2", "done", "background"), "—")], None)
    plain = render.sessions_body(view, None, 80, 1000.0)
    out = render.sessions_body(view, None, 80, 1000.0, linked=frozenset({"s2"}))
    assert _starts_with_mark(out, "bg")
    assert not _starts_with_mark(out, "tui")
    assert [cell_len(a) for a in lines(out)] == [cell_len(b) for b in lines(plain)]
    assert render.sessions_body(view, None, 80, 1000.0, linked=frozenset()) == plain


def test_worktrees_linked_row_starts_with_mark():
    feat = Worktree("/repos/app/.claude/worktrees/a07c", "def", "feat/x", False, False, None, None)
    main = Worktree("/repos/app", "abc", "main", False, False, None, None)
    repos = [RepoTrees("/repos/app", [TreeRow(main, TreeStatus(0, 0, 0), None),
                                      TreeRow(feat, TreeStatus(0, 0, 0), None)], None)]
    plain = render.worktrees_body(repos, {}, None, 80)
    out = render.worktrees_body(repos, {}, None, 80, linked=frozenset({feat.path}))
    assert _starts_with_mark(out, "feat/x")
    assert not _starts_with_mark(out, "main")
    assert [cell_len(a) for a in lines(out)] == [cell_len(b) for b in lines(plain)]
    assert render.worktrees_body(repos, {}, None, 80, linked=frozenset()) == plain


def test_reviews_linked_row_starts_with_mark():
    view = ReviewsView([pr(REVIEW, pr_id=21), pr(REVIEW, pr_id=22)], {})
    plain = render.reviews_body(view, None, 100, NOW, 5)
    out = render.reviews_body(view, None, 100, NOW, 5, linked=frozenset({("repo-a", 22)}))
    assert _starts_with_mark(out, "#22")
    assert not _starts_with_mark(out, "#21")
    assert "REVIEW" in next(line for line in lines(out) if "#22" in line)  # the kind still reads by its label
    assert [cell_len(a) for a in lines(out)] == [cell_len(b) for b in lines(plain)]
    assert render.reviews_body(view, None, 100, NOW, 5, linked=frozenset()) == plain


def test_containers_linked_row_starts_with_mark_and_rest_aligned():
    lists = two_engines()
    plain = cbody(lists, STATS, DISK, TOTALS)
    out = cbody(lists, STATS, DISK, TOTALS, linked=frozenset({("docker", DID["db"])}))
    marked = [line for line in lines(out) if line.startswith(render.LINK_MARK)]
    assert len(marked) == 1 and " db " in marked[0]
    assert all(cell_len(line) <= 120 for line in lines(out))
    assert [line[2:] for line in lines(out)] == lines(plain)
    assert cbody(lists, STATS, DISK, TOTALS, linked=None) == plain
    empty = cbody(lists, STATS, DISK, TOTALS, linked=frozenset())
    assert [line[2:] for line in lines(empty)] == lines(plain) and render.LINK_MARK not in empty.plain
