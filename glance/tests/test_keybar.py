from rich.text import Text
from textual.binding import Binding

from glance.keybar import keybar_text, pane_hints
from glance.widgets import AvailablePanel, Panel, ReviewsPanel, SprintPanel, WorktreesPanel


def _body(width: int) -> Text:
    return Text()


def _title(now: float) -> tuple[Text, bool]:
    return Text(), False


def make(cls, name: str) -> Panel:
    return cls(name, _body, _title, id=name)


WORKTREES = [("↑↓", "select repo"), ("c", "checkout"), ("p", "pull"), ("P", "push"), ("g", "gitclean"),
             ("G", "cleanup merged"), ("r", "refresh")]


def test_worktrees_hints_exact():
    assert pane_hints(make(WorktreesPanel, "worktrees")) == WORKTREES


def test_sprint_hints_exact():
    assert pane_hints(make(SprintPanel, "sprint")) == [
        ("↑↓", "select"), ("←→", "sort"), ("s", "flip"), ("g", "group by repo"), ("t", "start"), ("c", "resume"),
        ("a", "pr-assist"), ("m", "move"), ("i", "details"), ("o", "open"), ("r", "refresh"),
    ]


def test_reviews_and_available_hints():
    assert pane_hints(make(ReviewsPanel, "reviews")) == [
        ("↑↓", "select"), ("←→", "sort"), ("s", "flip"), ("g", "group mine / assigned"), ("a", "pr-assist"), ("v", "review"),
        ("e", "reviewers"), ("A", "approve"), ("C", "request changes"), ("i", "comments"), ("o", "open"), ("r", "refresh"),
    ]
    assert pane_hints(make(AvailablePanel, "available")) == [
        ("↑↓", "select"), ("←→", "sort"), ("s", "flip"), ("t", "start"), ("i", "details"), ("o", "open"), ("r", "refresh"),
    ]


def test_plain_panels_only_refresh():
    assert pane_hints(make(Panel, "sessions")) == [("r", "refresh")]
    assert pane_hints(make(Panel, "containers")) == [("r", "refresh")]


def test_hints_skip_empty_description():
    class Quiet(Panel):
        BINDINGS = [Binding("x", "noop", "", show=False), Binding("y", "noop", "why", show=False)]

    assert pane_hints(make(Quiet, "sessions")) == [("y", "why"), ("r", "refresh")]


def test_keybar_text_format_and_no_focus():
    assert keybar_text("reviews", [("↑↓", "select"), ("o", "open")], 200).plain == "reviews · ↑↓ select · o open"
    assert keybar_text(None, [], 200).plain == "tab to focus a pane"


def test_keybar_text_truncates():
    out = keybar_text("worktrees", WORKTREES, 30).plain
    assert len(out) <= 30 and out.endswith("…") and "\n" not in out


def test_keybar_text_is_dim():
    assert keybar_text("reviews", [("o", "open")], 200).style == "dim"


def test_sessions_pane_hints():
    from glance.widgets import SessionsPanel

    assert pane_hints(make(SessionsPanel, "sessions")) == [
        ("↑↓", "select"), ("enter", "go to"), ("x", "kill"), ("r", "refresh"),
    ]


def test_containers_pane_hints():
    from glance.widgets import ContainersPanel

    assert pane_hints(make(ContainersPanel, "containers")) == [
        ("↑↓", "select"), ("D", "down"), ("U", "up"), ("S", "restart"), ("b", "build"), ("B", "build no-cache"),
        ("X", "remove"), ("x", "prune"), ("l", "logs"), ("e", "shell"), ("o", "open"), ("r", "refresh"),
    ]


def test_keybar_text_appends_status_before_fitting():
    out = keybar_text("reviews", [("o", "open")], 200, "build shop… · L show log").plain
    assert out == "reviews · o open · build shop… · L show log"
    assert keybar_text(None, [], 200, "build shop… · L show log").plain == (
        "tab to focus a pane · build shop… · L show log"
    )
    narrow = keybar_text("reviews", [("o", "open")], 20, "build shop… · L show log").plain
    assert len(narrow) <= 20 and narrow.endswith("…")
    assert keybar_text("reviews", [("o", "open")], 200, None).plain == "reviews · o open"


def test_a_status_keeps_its_room_and_the_keys_are_cut_first():
    hints = [("↑↓", "select"), ("←→", "sort"), ("s", "flip"), ("g", "group by repo"), ("t", "start")]
    out = keybar_text("sprint", hints, 60, "DEMO-1: PR open for review").plain
    assert len(out) <= 60 and out.endswith(" · DEMO-1: PR open for review")
    assert "…" in out.split(" · DEMO-1")[0]
