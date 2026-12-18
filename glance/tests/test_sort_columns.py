"""←/→ pick the sort column and s flips it, in the sprint, reviews and available panes."""

from collections import Counter

from glance.app import GlanceApp
from glance.sorting import Column, Columns, Sort, apply, flipped
from glance.sources.available import AvailableIssue, AvailableView
from test_app import (
    JIRA,
    UPDATED,
    FakeAvailable,
    FakeSprint,
    all_open_items,
    body,
    config,
    config6,
    keybar,
    reviews_with,
    settle,
    sources6,
    sprint_rows,
    sprint_sources,
)

# --- the pure rules

COLS = Columns((Column("name", "name", key=lambda r: r[0] or None), Column("order", "order"),
                Column("n", "n", desc=True, key=lambda r: r[1])), "order")


def test_ties_keep_the_default_order_and_missing_values_go_last_both_ways():
    rows = [("b", 1), ("", 2), ("a", 1), ("b", None)]
    assert apply(rows, COLS.find("name"), False) == [("a", 1), ("b", 1), ("b", None), ("", 2)]
    assert apply(rows, COLS.find("name"), True) == [("b", 1), ("b", None), ("a", 1), ("", 2)]
    assert apply(rows, COLS.find("n"), True) == [("", 2), ("b", 1), ("a", 1), ("b", None)]
    assert apply(rows, COLS.find("order"), True) == list(reversed(rows))


def test_moving_stops_at_the_ends_skips_hidden_columns_and_takes_each_columns_direction():
    start = COLS.default
    assert start == Sort("order")
    assert COLS.moved(start, ["name", "order", "n"], 1) == Sort("n", True)
    assert COLS.moved(start, ["name", "order"], 1) == start  # n not drawn: already at the right end
    assert COLS.moved(Sort("name"), ["name", "order", "n"], -1) == Sort("name")
    assert COLS.moved(Sort("n", True), ["name", "order"], -1) == Sort("name")  # from the default when hidden
    assert COLS.moved(start, [], 1) == start
    assert flipped(Sort("n", True)) == Sort("n")
    assert COLS.tag(start) is None and COLS.tag(Sort("order", True)) == "sort order ▼"


# --- the app


def header_line(app: GlanceApp, panel: str, starts: str) -> str:
    return next(line for line in body(app, panel).split("\n") if line.startswith(starts))


def title(app: GlanceApp, panel: str) -> str:
    return app.panel(panel).title_text.plain


async def test_sprint_arrows_walk_the_columns_and_s_flips():
    calls = Counter()
    app = GlanceApp(config(JIRA), sources=sprint_sources(calls))
    async with app.run_test(size=(140, 40)) as pilot:
        await settle(pilot, lambda: calls["branches"] and "api" in body(app, "sprint"))
        assert sprint_rows(app) == ["DEMO-2", "DEMO-3", "DEMO-1"]
        assert "status▲" in header_line(app, "sprint", "key")
        assert "sort" not in title(app, "sprint")
        await pilot.press("right")  # age, longest in status first
        await pilot.pause()
        assert sprint_rows(app) == ["DEMO-3", "DEMO-2", "DEMO-1"]
        assert "age▼" in header_line(app, "sprint", "key") and "status▲" not in header_line(app, "sprint", "key")
        assert "sort age ▼" in title(app, "sprint")
        await pilot.press("right")  # repo: api, web, then unmapped
        await pilot.pause()
        assert sprint_rows(app) == ["DEMO-3", "DEMO-1", "DEMO-2"]
        await pilot.press("s")
        await pilot.pause()
        assert sprint_rows(app) == ["DEMO-1", "DEMO-3", "DEMO-2"]  # web, api, and unmapped still last
        assert "repo▼" in header_line(app, "sprint", "key")
        await pilot.press("left", "left", "left")  # back past status to the priority marker
        await pilot.pause()
        assert app._sorts["sprint"] == Sort("priority", True)
        assert "sort priority ▼" in title(app, "sprint")
        await pilot.press("left", "left")  # on to key, and no further
        await pilot.pause()
        assert app._sorts["sprint"] == Sort("key")
        assert sprint_rows(app) == ["DEMO-1", "DEMO-2", "DEMO-3"]
        await pilot.press("down")  # the selection follows the shown order
        assert app._selected == "DEMO-3"
        await pilot.press("right", "right")
        await pilot.pause()
        assert app._sorts["sprint"] == Sort("status") and "sort" not in title(app, "sprint")


async def test_sprint_grouping_works_with_any_column():
    calls = Counter()
    app = GlanceApp(config(JIRA), sources=sprint_sources(calls))
    async with app.run_test(size=(140, 40)) as pilot:
        await settle(pilot, lambda: calls["branches"] and "api" in body(app, "sprint"))
        await pilot.press("left", "left", "s", "g")  # key, descending, grouped by repo
        await pilot.pause()
        assert sprint_rows(app) == ["DEMO-3", "DEMO-1", "DEMO-2"]
        assert "sort key ▼" in title(app, "sprint") and "by repo" in title(app, "sprint")


async def test_a_narrow_sprint_skips_the_hidden_repo_column():
    calls = Counter()
    app = GlanceApp(config(JIRA), sources=sprint_sources(calls))
    async with app.run_test(size=(60, 40)) as pilot:
        await settle(pilot, lambda: calls["branches"] and "DEMO-1" in body(app, "sprint"))
        app.action_zoom("sprint")
        await pilot.pause()
        assert "repo" not in app._shown["sprint"]
        await pilot.press("right", "right")
        await pilot.pause()
        assert app._sorts["sprint"].column == "summary"


async def test_reviews_arrows_and_grouping():
    app = reviews_with(all_open_items())
    async with app.run_test(size=(160, 40)) as pilot:
        await settle(pilot, lambda: "#63" in body(app, "reviews"))
        app.panel("reviews").focus()
        await pilot.pause()
        assert app._review_keys() == [("repo-b", 88), ("repo-a", 61), ("repo-a", 62), ("repo-a", 63)]
        assert "kind▲" in header_line(app, "reviews", "kind")
        await pilot.press("right")  # repo
        await pilot.pause()
        assert app._review_keys() == [("repo-a", 61), ("repo-a", 62), ("repo-a", 63), ("repo-b", 88)]
        assert "sort repo ▲" in title(app, "reviews")
        await pilot.press("s")
        await pilot.pause()
        assert app._review_keys() == [("repo-b", 88), ("repo-a", 61), ("repo-a", 62), ("repo-a", 63)]
        await pilot.press("right", "s", "g")  # pr, descending, grouped
        await pilot.pause()
        assert app._review_keys() == [("repo-a", 62), ("repo-a", 61), ("repo-b", 88), ("repo-a", 63)]
        lines = [line.rstrip() for line in body(app, "reviews").split("\n")]
        assert lines[1] == "mine · 2" and lines[4] == "assigned to me · 2"
        assert "pr▼" in lines[0]


class SortableAvailable(FakeAvailable):
    async def fetch(self) -> AvailableView:
        self.calls["available"] += 1
        return AvailableView([
            AvailableIssue("DEMO-10", "Bravo", "Story", "Low", UPDATED),
            AvailableIssue("DEMO-9", "alpha", "Bug", "High", UPDATED),
            AvailableIssue("DEMO-11", "Charlie", "Task", None, UPDATED),
        ])


def available_rows(app: GlanceApp) -> list[str]:
    return [line.split()[0] for line in body(app, "available").split("\n") if line.startswith("DEMO-")]


async def test_available_starts_in_jql_order_and_sorts_by_columns():
    calls = Counter()
    srcs = sources6(calls, available=SortableAvailable(calls), sprint=FakeSprint(calls))
    app = GlanceApp(config6(JIRA), sources=srcs)
    async with app.run_test(size=(140, 40)) as pilot:
        await settle(pilot, lambda: "DEMO-11" in body(app, "available"))
        app.panel("available").focus()
        await pilot.pause()
        assert available_rows(app) == ["DEMO-10", "DEMO-9", "DEMO-11"]  # rank: no header arrow, no title tag
        assert not any(a in header_line(app, "available", "key") for a in "▲▼")
        await pilot.press("right")
        await pilot.pause()
        assert available_rows(app) == ["DEMO-9", "DEMO-10", "DEMO-11"]  # numeric, not text
        assert "sort key ▲" in title(app, "available")
        await pilot.press("right")  # priority, highest first; no priority last
        await pilot.pause()
        assert available_rows(app) == ["DEMO-9", "DEMO-10", "DEMO-11"]
        assert header_line(app, "available", "key").split()[1] == "▼"
        await pilot.press("s")
        await pilot.pause()
        assert available_rows(app) == ["DEMO-10", "DEMO-9", "DEMO-11"]
        await pilot.press("right", "right")  # summary, case ignored
        await pilot.pause()
        assert available_rows(app) == ["DEMO-9", "DEMO-10", "DEMO-11"]
        await pilot.press("down")
        assert app._available_sel == "DEMO-11"  # it was on DEMO-10, now second
        assert "←→ sort · s flip" in keybar(app)


async def test_arrows_do_nothing_to_sorts_in_other_panes():
    calls = Counter()
    app = GlanceApp(config(JIRA), sources=sprint_sources(calls))
    async with app.run_test(size=(140, 40)) as pilot:
        await settle(pilot, lambda: "DEMO-1" in body(app, "sprint"))
        app.panel("sessions").focus()
        await pilot.pause()
        await pilot.press("left", "right", "s")
        await pilot.pause()
        assert app._sorts == {"sprint": Sort("status"), "reviews": Sort("kind"), "available": Sort("rank")}


def test_header_arrow_never_cut_and_columns_make_room_for_it():
    from datetime import datetime, timezone

    from glance import render
    from glance.sources.reviews import ReviewsView

    head = render.header([("status", 4), (" ", 1), ("age", 4, "right")], 80, mark=("status", "▲"))
    assert head.plain.startswith("st…▲")  # the label is cut, never the arrow
    assert render.header([("key", 3), (" ", 1)], 80, mark=(" ", "▼")).plain == "key  ▼"
    view = ReviewsView(all_open_items(), {})
    out = render.reviews_body(view, None, 120, datetime.now(timezone.utc), 5, sort=Sort("age", True))
    assert "age▼" in out.plain.split("\n")[0]
