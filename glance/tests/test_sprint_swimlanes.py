"""The swimlane check on the sprint panel: rendering and the app's PR poll."""

from collections import Counter
from dataclasses import replace
from datetime import datetime, timedelta, timezone

from glance.app import GlanceApp
from glance.config import SprintFlagsConfig
from glance.render import SWIMLANES_UNKNOWN, sprint_body, sprint_summary, swimlane_tag
from glance.snapshot import SourceError
from glance.sources.jira_sprint import Issue, Sprint, SprintGroup, SprintView
from glance.sorting import Sort
from glance.sprint_flags import UNSURE, Flag, PullRequest, TicketPrs
from test_app import JIRA, FakeSprint, body, config6, keybar, settle, sources6

NOW = datetime(2026, 12, 8, 12, 0, tzinfo=timezone.utc)
SPRINT = Sprint(1, "Sprint 42", "active", NOW + timedelta(days=3))


def issue(key, status, category, days=1):
    return Issue(key, "summary " + key, status, category, "Story", None, None, (SPRINT,),
                 since=NOW - timedelta(days=days))


def view(*issues):
    counts = Counter(i.category for i in issues)
    return SprintView([SprintGroup(SPRINT, list(issues), {k: counts.get(k, 0) for k in ("new", "indeterminate",
                                                                                          "done")}, None, None)])


def rows(text: str) -> list[str]:
    return [line for line in text.split("\n") if line.startswith("DEMO-")]


# --- rendering

def test_status_cell_reads_current_to_suggested():
    v = view(issue("DEMO-1", "Ready", "indeterminate"), issue("DEMO-2", "In Progress", "indeterminate"))
    out = sprint_body(v, None, 120, NOW, flags={"DEMO-1": Flag("Done", "PR merged")}).plain
    got = rows(out)
    assert any("Ready→Done" in r for r in got if r.startswith("DEMO-1"))
    assert not any("→" in r for r in got if r.startswith("DEMO-2"))


def test_flags_do_not_change_the_order():
    v = view(issue("DEMO-1", "Backlog", "new", days=1), issue("DEMO-2", "In Progress", "indeterminate", days=5),
             issue("DEMO-3", "Done", "done"))
    plain = [r.split()[0] for r in rows(sprint_body(v, None, 120, NOW).plain)]
    flagged = {"DEMO-1": Flag("Done", "PR merged"), "DEMO-3": Flag(UNSURE, "Done but a PR is still open")}
    assert [r.split()[0] for r in rows(sprint_body(v, None, 120, NOW, flags=flagged).plain)] == plain
    for sort, by_repo in ((Sort("repo"), False), (Sort("status"), True), (Sort("age", True), False)):
        a = sprint_body(v, None, 120, NOW, sort=sort, by_repo=by_repo).plain
        b = sprint_body(v, None, 120, NOW, sort=sort, by_repo=by_repo, flags=flagged).plain
        assert [r.split()[0] for r in rows(a)] == [r.split()[0] for r in rows(b)]


def test_a_long_cell_is_cut_from_the_left_so_the_suggestion_stays():
    long = "Waiting for Customer Feedback"
    v = view(issue("DEMO-1", long, "indeterminate"))
    out = rows(sprint_body(v, None, 120, NOW, flags={"DEMO-1": Flag("In Progress", "x")}).plain)[0]
    assert "→In Progress" in out and "…" in out and long not in out


def test_title_tags():
    assert swimlane_tag(None) == [SWIMLANES_UNKNOWN]
    assert swimlane_tag({}) == []
    assert swimlane_tag({"DEMO-1": Flag("Done", "x"), "DEMO-2": Flag("Ready", "y")}) == ["2 to move"]
    v = view(issue("DEMO-1", "Ready", "indeterminate"))
    assert sprint_summary(v, NOW, swimlanes=["1 to move"]).endswith(" · 1 to move")
    assert sprint_summary(None, NOW, swimlanes=[SWIMLANES_UNKNOWN]) == SWIMLANES_UNKNOWN


# --- the app

class FakeTicketPrs:
    def __init__(self, calls: Counter, prs=(), error: Exception | None = None):
        self.calls = calls
        self.prs = tuple(prs)
        self.error = error
        self.asked: list[list[str]] = []

    async def fetch(self, keys: list[str]) -> TicketPrs:
        self.calls["ticket_prs"] += 1
        self.asked.append(list(keys))
        if self.error is not None:
            raise self.error
        return TicketPrs(frozenset(keys), self.prs)


OPEN_PR = PullRequest("example-workspace/repo-a", 1, "DEMO-1/fix-login", "Fix login", "OPEN")


def flags_app(ticket_prs, *, flags_cfg=SprintFlagsConfig()):
    calls = ticket_prs.calls
    cfg = replace(config6(JIRA), sprint_flags=flags_cfg)
    srcs = sources6(calls, sprint=FakeSprint(calls))
    srcs.ticket_prs = ticket_prs
    return GlanceApp(cfg, sources=srcs), calls


def sprint_title(app: GlanceApp) -> str:
    return app.panel("sprint").title_text.plain


async def test_open_pr_on_an_in_progress_ticket_is_flagged():
    fake = FakeTicketPrs(Counter(), [OPEN_PR])
    app, calls = flags_app(fake)
    async with app.run_test(size=(160, 50)) as pilot:
        await settle(pilot, lambda: "In Progress→Ready" in body(app, "sprint"))
        assert "1 to move" in sprint_title(app)
        assert ["DEMO-1"] in fake.asked
        app.panel("sprint").focus()
        await pilot.pause()
        assert "DEMO-1: PR open for review" in keybar(app)


async def test_a_failed_pr_poll_flags_nothing_and_says_unknown():
    fake = FakeTicketPrs(Counter(), [OPEN_PR], error=SourceError("bitbucket: boom"))
    app, calls = flags_app(fake)
    async with app.run_test(size=(160, 50)) as pilot:
        await settle(pilot, lambda: SWIMLANES_UNKNOWN in sprint_title(app) and "DEMO-1" in body(app, "sprint"))
        assert "→" not in body(app, "sprint")
        assert "to move" not in sprint_title(app)


async def test_a_ticket_with_nothing_to_move_has_no_tag():
    fake = FakeTicketPrs(Counter(), [])  # In Progress and no PR: not flagged
    app, calls = flags_app(fake)
    async with app.run_test(size=(160, 50)) as pilot:
        await settle(pilot, lambda: ["DEMO-1"] in fake.asked and "DEMO-1" in body(app, "sprint"))
        await pilot.pause()
        assert "→" not in body(app, "sprint")
        assert "to move" not in sprint_title(app) and SWIMLANES_UNKNOWN not in sprint_title(app)


async def test_keys_the_pr_poll_has_not_covered_are_never_flagged():
    class Stale(FakeTicketPrs):
        async def fetch(self, keys):
            await super().fetch(keys)
            return TicketPrs(frozenset(), self.prs)  # answers for no key

    fake = Stale(Counter(), [OPEN_PR])
    app, calls = flags_app(fake)
    async with app.run_test(size=(160, 50)) as pilot:
        await settle(pilot, lambda: calls["ticket_prs"] >= 1 and "DEMO-1" in body(app, "sprint"))
        await pilot.pause()
        assert "→" not in body(app, "sprint")


async def test_check_off_without_the_config_table():
    fake = FakeTicketPrs(Counter(), [OPEN_PR])
    app, calls = flags_app(fake, flags_cfg=None)
    async with app.run_test(size=(160, 50)) as pilot:
        await settle(pilot, lambda: "DEMO-1" in body(app, "sprint"))
        await pilot.pause()
        assert calls["ticket_prs"] == 0
        assert "→" not in body(app, "sprint") and "to move" not in sprint_title(app)
