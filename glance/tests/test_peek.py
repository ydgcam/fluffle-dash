"""`i`: the read-only peek popup (a ticket's description on sprint and available, a PR's comments on reviews)."""

import asyncio
from collections import Counter

from textual.widgets import Static

from glance.app import GlanceApp
from glance.jira_api import JiraError
from glance.peekmodal import PeekScreen
from glance.snapshot import SourceError
from test_app import (
    JIRA,
    FakeSprint,
    all_open_items,
    body,
    config,
    config6,
    FakeReviews,
    keybar,
    settle,
    sources6,
    sprint_sources,
)
from test_sort_columns import SortableAvailable

DOC = {"type": "doc", "version": 1, "content": [
    {"type": "paragraph", "content": [{"type": "text", "text": "Export every row as CSV."}]},
]}


class FakeJira:
    def __init__(self, error: Exception | None = None, gate: asyncio.Event | None = None):
        self.asked: list[str] = []
        self.error = error
        self.gate = gate

    async def issue(self, key: str, *, fresh: bool = False) -> dict:
        self.asked.append(key)
        if self.gate is not None:
            await self.gate.wait()
        if self.error is not None:
            raise self.error
        return {"key": key, "summary": "Fresh summary", "description": self.description}

    description = DOC
    writes: list = []

    async def update_description(self, key: str, description) -> None:
        self.writes = [*self.writes, (key, description)]
        self.description = description

    async def aclose(self) -> None:
        pass


class FakeBitbucket:
    def __init__(self, comments=(), error: Exception | None = None):
        self.asked: list[tuple[str, int]] = []
        self.comments = list(comments)
        self.error = error

    async def pr_thread(self, repo: str, pr_id: int):
        self.asked.append((repo, pr_id))
        if self.error is not None:
            raise self.error
        return self.comments, []

    async def aclose(self) -> None:
        pass


def popup_text(app: GlanceApp, part: str) -> str:
    return app.screen.query_one(f"#peek-{part}", Static).render().plain


def comment(cid: int, raw: str, parent=None) -> dict:
    return {"id": cid, "parent": parent, "author": "Sam Example", "created": "2026-12-01T10:00:00+00:00",
            "raw": raw, "deleted": False, "pending": False, "inline": None}


async def test_sprint_i_shows_the_description_and_i_closes():
    calls = Counter()
    srcs = sprint_sources(calls)
    jira = FakeJira()
    srcs.jira_client = jira
    app = GlanceApp(config(JIRA), sources=srcs)
    async with app.run_test(size=(140, 40)) as pilot:
        await settle(pilot, lambda: "DEMO-2" in body(app, "sprint"))
        await pilot.press("i")
        await settle(pilot, lambda: isinstance(app.screen, PeekScreen) and app.screen.state == "loaded")
        assert jira.asked == ["DEMO-2"]
        assert popup_text(app, "title") == "DEMO-2 · Fresh summary"
        assert "Export every row as CSV." in popup_text(app, "body")
        await pilot.press("i")
        await pilot.pause()
        assert not isinstance(app.screen, PeekScreen)
        assert "i details" in keybar(app)


async def test_loading_then_error_stay_inside_the_popup_and_escape_closes():
    calls = Counter()
    srcs = sprint_sources(calls)
    gate = asyncio.Event()
    srcs.jira_client = FakeJira(error=JiraError("404: Issue does not exist"), gate=gate)
    app = GlanceApp(config(JIRA), sources=srcs)
    async with app.run_test(size=(140, 40)) as pilot:
        await settle(pilot, lambda: "DEMO-2" in body(app, "sprint"))
        await pilot.press("i")
        await settle(pilot, lambda: isinstance(app.screen, PeekScreen))
        assert popup_text(app, "body") == "loading…"
        assert popup_text(app, "title") == "DEMO-2 · summary"  # the row's summary until the fetch returns
        gate.set()
        await settle(pilot, lambda: app.screen.state == "error")
        assert popup_text(app, "body") == "404: Issue does not exist"
        await pilot.press("escape")
        await pilot.pause()
        assert not isinstance(app.screen, PeekScreen)


async def test_an_unexpected_failure_shows_only_its_type():
    calls = Counter()
    srcs = sprint_sources(calls)
    srcs.jira_client = FakeJira(error=KeyError("secret-token-text"))
    app = GlanceApp(config(JIRA), sources=srcs)
    async with app.run_test(size=(140, 40)) as pilot:
        await settle(pilot, lambda: "DEMO-2" in body(app, "sprint"))
        await pilot.press("i")
        await settle(pilot, lambda: isinstance(app.screen, PeekScreen) and app.screen.state == "error")
        assert popup_text(app, "body") == "internal error: KeyError"


async def test_available_i_peeks_at_the_selected_issue():
    calls = Counter()
    srcs = sources6(calls, available=SortableAvailable(calls), sprint=FakeSprint(calls))
    jira = FakeJira()
    srcs.jira_client = jira
    app = GlanceApp(config6(JIRA), sources=srcs)
    async with app.run_test(size=(140, 40)) as pilot:
        await settle(pilot, lambda: "DEMO-11" in body(app, "available"))
        app.panel("available").focus()
        await pilot.press("down", "i")
        await settle(pilot, lambda: isinstance(app.screen, PeekScreen) and app.screen.state == "loaded")
        assert jira.asked == ["DEMO-9"]


async def test_reviews_i_shows_the_comment_thread():
    calls = Counter()
    bb = FakeBitbucket([comment(1, "Why this name?"), comment(2, "Matches the API.", parent=1)])
    srcs = sources6(calls, reviews=FakeReviews(calls, all_open_items()), bitbucket=bb)
    app = GlanceApp(config6(), sources=srcs)
    async with app.run_test(size=(160, 40)) as pilot:
        await settle(pilot, lambda: "#63" in body(app, "reviews"))
        app.panel("reviews").focus()
        await pilot.pause()
        await pilot.press("i")
        await settle(pilot, lambda: isinstance(app.screen, PeekScreen) and app.screen.state == "loaded")
        assert bb.asked == [("repo-b", 88)]
        assert popup_text(app, "title") == "repo-b #88 · Add export button"
        text = popup_text(app, "body")
        assert text.index("Why this name?") < text.index("Matches the API.")
        assert "edit" not in app.screen.query(Static)[-1].render().plain  # only a description popup edits
        await pilot.press("e")
        await pilot.pause()
        assert isinstance(app.screen, PeekScreen) and app.screen.state == "loaded"
        await pilot.press("escape")
        await pilot.pause()
        assert "i comments" in keybar(app)


async def test_reviews_error_and_no_comments():
    calls = Counter()
    bb = FakeBitbucket(error=SourceError("bitbucket: 500"))
    srcs = sources6(calls, reviews=FakeReviews(calls, all_open_items()), bitbucket=bb)
    app = GlanceApp(config6(), sources=srcs)
    async with app.run_test(size=(160, 40)) as pilot:
        await settle(pilot, lambda: "#63" in body(app, "reviews"))
        app.panel("reviews").focus()
        await pilot.press("i")
        await settle(pilot, lambda: isinstance(app.screen, PeekScreen) and app.screen.state == "error")
        assert popup_text(app, "body") == "bitbucket: 500"
        await pilot.press("escape")
        bb.error = None
        await pilot.press("i")
        await settle(pilot, lambda: isinstance(app.screen, PeekScreen) and app.screen.state == "loaded")
        assert "no comments" in popup_text(app, "body")


async def test_nothing_to_peek_at_is_a_notice_not_a_popup():
    calls = Counter()
    srcs = sources6(calls, reviews=FakeReviews(calls, []), sprint=FakeSprint(calls))
    app = GlanceApp(config6(), sources=srcs)  # no jira configured, no reviews rows
    notes: list[str] = []
    app.notify = lambda message, **kw: notes.append(message)
    async with app.run_test(size=(160, 40)) as pilot:
        await pilot.pause()
        app.panel("sprint").focus()
        await pilot.press("i")
        app.panel("reviews").focus()
        await pilot.press("i")
        await pilot.pause()
        assert not isinstance(app.screen, PeekScreen)
        assert notes == ["jira is not configured", "reviews not configured"]


async def test_e_in_the_description_popup_edits_confirms_and_redraws(monkeypatch):
    import functools

    from glance import app as app_module
    from glance.descedit import ConfirmScreen, DescriptionEditor

    seen = []

    def editor(text):
        seen.append(text)
        return "Export **every** row as CSV.\n"

    monkeypatch.setattr(app_module, "DescriptionEditor", functools.partial(DescriptionEditor, editor=editor))
    calls = Counter()
    srcs = sprint_sources(calls)
    jira = FakeJira()
    srcs.jira_client = jira
    app = GlanceApp(config(JIRA), sources=srcs)
    app.suspend = __import__("contextlib").nullcontext
    async with app.run_test(size=(140, 40)) as pilot:
        await settle(pilot, lambda: "DEMO-2" in body(app, "sprint"))
        await pilot.press("i")
        await settle(pilot, lambda: isinstance(app.screen, PeekScreen) and app.screen.state == "loaded")
        peek = app.screen
        assert "e edit as markdown" in app.screen.query(Static)[-1].render().plain
        await pilot.press("e")
        await settle(pilot, lambda: isinstance(app.screen, ConfirmScreen))
        assert seen == ["Export every row as CSV.\n"]
        diff = app.screen.query_one("#confirm-diff", Static).render().plain
        assert "+Export **every** row as CSV." in diff
        await pilot.press("y")
        await settle(pilot, lambda: jira.writes and app.screen is peek and peek.state == "loaded")
        key, written = jira.writes[0]
        assert key == "DEMO-2" and written["content"][0]["content"][1]["marks"] == [{"type": "strong"}]
        assert "Export every row as CSV." in popup_text(app, "body")  # redrawn from the written text
        assert popup_text(app, "body").count("every") == 1
