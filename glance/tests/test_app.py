import dataclasses
import os
import shlex
import shutil
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from fluffle.worksite import Worksite
from rich.cells import cell_len

import glance.__main__ as glance_main
from glance.sorting import Sort
from glance import app as app_module
from glance import render
from glance.app import GlanceApp, RepoCache, Sources
from glance.config import Config, ContainersConfig, JiraConfig, Refresh
from glance.snapshot import SourceError
from glance.sources.jira_sprint import Issue, Sprint, SprintGroup, SprintView
from glance.sources.containers import Container, Disk, EngineList, EngineTotals, Stats
from glance.sources.sessions import Session, SessionRow, SessionsView
from glance.sources.worktrees import RepoTrees, TreeRow, TreeStatus, Worktree

SLOW = Refresh(sessions=3600, containers=3600, worktrees=3600, worktrees_full=3600, jira=3600)
JIRA = JiraConfig(
    api_base="https://api.atlassian.com/ex/jira/00000000-0000-0000-0000-000000000000",
    browse_base="https://example.atlassian.net/browse/",
    email="you@example.com",
)
TREE = "/repos/shop/.claude/worktrees/a07c"


def config(jira: JiraConfig | None = None, containers: bool = True) -> Config:
    return Config(SLOW, None, [], jira, [], Path("/nonexistent/glance.toml"), False,
                  containers=ContainersConfig(podman=containers, docker=containers))


class FakeSprint:
    def __init__(self, calls: Counter):
        self.calls = calls
        self.latest_sprints: list[Sprint] = []

    async def fetch(self) -> SprintView:
        self.calls["jira"] += 1
        sprint = Sprint(1, "Sprint 42", "active", datetime.now(timezone.utc) + timedelta(days=3))
        issues = [Issue("DEMO-1", "Fix the login redirect", "In Progress", "indeterminate", "Story", None, None,
                        (sprint,))]
        return SprintView([SprintGroup(sprint, issues, {"new": 0, "indeterminate": 1, "done": 0}, None, None)])


class FakeClient:
    closed = False

    async def aclose(self) -> None:
        self.closed = True


WEB_ID = "d" * 64
GIB = 1024**3


def web_container(name: str = "web-container") -> Container:
    return Container(name, "img", "running", "Up 2h", ("8080→80",), "myapp", 1.0, 1.0, "podman", WEB_ID)


def sources(calls: Counter, *, containers=None, stats=None, disk=None, sprint=None, client=None) -> Sources:
    async def sessions() -> SessionsView:
        calls["sessions"] += 1
        s = Session("s1", "scratch-session", "interactive", "busy", TREE + "/src", None, None)
        return SessionsView([SessionRow(s, "alpha/tui")], None)

    async def worktrees(untracked: bool) -> list[RepoTrees]:
        calls["full" if untracked else "fast"] += 1
        main = Worktree("/repos/shop", "abc", "main", False, False, None, None)
        wt = Worktree(TREE, "def", "feat/x", False, False, None, None)
        tools = Worktree("/repos/tools", "123", "main", False, False, None, None)
        return [RepoTrees("/repos/shop", [TreeRow(main, TreeStatus(0, 0, 0), None),
                                          TreeRow(wt, TreeStatus(2, 1, 0), None)], None),
                RepoTrees("/repos/tools", [TreeRow(tools, TreeStatus(0, 0, 0), None)], None)]

    async def containers_ok() -> list[EngineList]:
        calls["containers"] += 1
        return [EngineList("podman", [web_container()], None), EngineList("docker", [], None)]

    async def stats_ok() -> dict:
        calls["stats"] += 1
        return {("podman", WEB_ID[:12]): Stats(1.5, 412 * 1024**2, 5.0)}

    async def disk_ok() -> tuple[dict, list[EngineTotals]]:
        calls["disk"] += 1
        return ({("podman", WEB_ID): Disk(28 * 1024**2, 0, False)},
                [EngineTotals("podman", 4 * GIB, GIB, 100 * GIB, None),
                 EngineTotals("docker", 71 * GIB, 6 * GIB, None, None)])

    return Sources(sessions, worktrees, containers or containers_ok, sprint, jira_client=client,
                   container_stats=stats or stats_ok, container_disk=disk or disk_ok)


async def settle(pilot, cond, tries: int = 60) -> None:
    for _ in range(tries):
        if cond():
            return
        await pilot.pause(0.01)
    assert cond()


def body(app: GlanceApp, panel: str) -> str:
    return app.panel(panel).body_text.plain


def loaded(app: GlanceApp, calls: Counter):
    return lambda: all(calls[k] >= 1 for k in ("sessions", "fast", "full", "containers", "stats", "disk")) and \
        "web-container" in body(
        app, "containers") and "feat/x" in body(app, "worktrees")


async def test_app_grid_vs_stacked():
    calls = Counter()
    app = GlanceApp(config(), sources=sources(calls))
    async with app.run_test(size=(140, 40)) as pilot:
        await settle(pilot, loaded(app, calls))
        assert app.query_one("#panels").has_class("wide")
        assert app.panel("sprint").region.y == app.panel("reviews").region.y
        assert app.panel("sprint").region.x < app.panel("reviews").region.x
    calls = Counter()
    app = GlanceApp(config(), sources=sources(calls))
    async with app.run_test(size=(80, 24)) as pilot:
        await settle(pilot, loaded(app, calls))
        assert not app.query_one("#panels").has_class("wide")
        assert app.panel("sessions").region.y > app.panel("sprint").region.y
        assert app.panel("sprint").region.x == app.panel("sessions").region.x


async def test_app_zoom_keys():
    calls = Counter()
    app = GlanceApp(config(), sources=sources(calls))
    async with app.run_test(size=(140, 40)) as pilot:
        await settle(pilot, loaded(app, calls))
        await pilot.press("4")
        await pilot.pause()
        shown = [n for n in app.PANELS if app.panel(n).display]
        assert shown == ["sessions"]
        assert app.panel("sessions").region.height > 30
        await pilot.press("0")
        await pilot.pause()
        assert all(app.panel(n).display for n in app.PANELS)
        await pilot.press("6", "escape")
        await pilot.pause()
        assert all(app.panel(n).display for n in app.PANELS)


async def test_app_one_source_failing():
    calls = Counter()

    async def broken() -> list[EngineList]:
        calls["containers"] += 1
        raise SourceError("boom")

    app = GlanceApp(config(), sources=sources(calls, containers=broken))
    async with app.run_test(size=(140, 40)) as pilot:
        await settle(pilot, lambda: "containers: boom" in body(app, "containers")
                     and "scratch-session" in body(app, "sessions") and "feat/x" in body(app, "worktrees"))
        assert "Fix" not in body(app, "containers")
        assert "⚠" in app.panel("containers").title_text.plain
        assert "⚠" not in app.panel("sessions").title_text.plain
        assert "●1" in body(app, "worktrees")


async def test_app_jira_not_configured():
    calls = Counter()
    app = GlanceApp(config(), sources=sources(calls))
    async with app.run_test(size=(140, 40)) as pilot:
        await settle(pilot, loaded(app, calls))
        assert body(app, "sprint") == "not configured (see glance.example.toml)"
        assert calls["jira"] == 0


async def test_app_containers_disabled():
    calls = Counter()
    srcs = sources(calls)
    srcs.containers = srcs.container_stats = srcs.container_disk = None
    app = GlanceApp(config(containers=False), sources=srcs)
    async with app.run_test(size=(140, 40)) as pilot:
        await settle(pilot, lambda: "scratch-session" in body(app, "sessions"))
        assert body(app, "containers") == "disabled in config"


async def test_app_r_wakes_focused_only():
    calls = Counter()
    app = GlanceApp(config(), sources=sources(calls))
    async with app.run_test(size=(140, 40)) as pilot:
        await settle(pilot, loaded(app, calls))
        app.panel("sessions").focus()
        await pilot.press("r")
        await settle(pilot, lambda: calls["sessions"] == 2)
        await pilot.pause(0.05)
        assert calls == Counter(sessions=2, fast=1, full=1, containers=1, stats=1, disk=1)
        app.panel("worktrees").focus()
        await pilot.press("r")
        await settle(pilot, lambda: calls["full"] == 2)
        await pilot.pause(0.05)
        assert calls == Counter(sessions=2, fast=1, full=2, containers=1, stats=1, disk=1)
        await pilot.press("R")
        await settle(pilot, lambda: calls == Counter(sessions=3, fast=2, full=3, containers=2, stats=2, disk=2))


async def test_app_jira_cooldown_notice_and_open(monkeypatch, tmp_path):
    monkeypatch.setenv("GLANCE_STATE_DIR", str(tmp_path / "state"))
    calls = Counter()
    client = FakeClient()
    app = GlanceApp(config(JIRA), sources=sources(calls, sprint=FakeSprint(calls), client=client))
    notes: list[str] = []
    opened: list[list[str]] = []

    async def fake_run(argv, timeout):
        opened.append(argv)

    monkeypatch.setattr(app_module, "PLATFORM", "linux")
    monkeypatch.setattr(app_module.shutil, "which", lambda name: "/usr/bin/xdg-open" if name == "xdg-open" else None)
    monkeypatch.setattr(app_module, "run", fake_run)
    async with app.run_test(size=(140, 40)) as pilot:
        app.notify = lambda message, **kw: notes.append(str(message))
        await settle(pilot, lambda: "DEMO-1" in body(app, "sprint"))
        assert "Sprint 42" in app.panel("sprint").title_text.plain
        app.panel("sprint").focus()
        await pilot.press("r")
        await settle(pilot, lambda: calls["jira"] == 2)
        await pilot.press("r")
        await pilot.pause()
        assert "jira: wait a few seconds before refreshing again" in notes
        await pilot.press("o")
        await settle(pilot, lambda: opened)
        assert opened == [["/usr/bin/xdg-open", "https://example.atlassian.net/browse/DEMO-1"]]
        await pilot.press("n")  # headless: the terminal cannot be suspended for $EDITOR
        await settle(pilot, lambda: any("cannot open an editor" in n for n in notes))
        await pilot.press("question_mark")
        await pilot.pause()
        assert any("zoom a panel" in n for n in notes)
    assert client.closed
    assert all(t.done() for t in app._tasks)


async def test_app_open_rejects_odd_key(monkeypatch):
    calls = Counter()
    app = GlanceApp(config(JIRA), sources=sources(calls, sprint=FakeSprint(calls)))
    opened: list = []

    async def fake_run(argv, timeout):
        opened.append(argv)

    monkeypatch.setattr(app_module, "run", fake_run)
    monkeypatch.setattr(app_module, "PLATFORM", "darwin")
    monkeypatch.setattr(app_module.shutil, "which", lambda name: "/usr/bin/open")
    async with app.run_test(size=(140, 40)) as pilot:
        await settle(pilot, lambda: "DEMO-1" in body(app, "sprint"))
        app._selected = "-oProxyCommand=x"
        app.panel("sprint").focus()
        await pilot.press("o")
        await pilot.pause()
        assert opened == []


async def test_repo_cache_rediscovers_after_ttl():
    now = [1000.0]
    discovered: list = []
    rooted = Counter()

    async def roots():
        rooted["n"] += 1
        return [Path("/repos")]

    def discover(r, exclude):
        discovered.append((tuple(r), tuple(exclude)))
        return [Path("/repos/shop")]

    cache = RepoCache(None, ["*/skip"], roots_fn=roots, discover=discover, clock=lambda: now[0])
    assert await cache.get() == [Path("/repos/shop")]
    now[0] += 299
    await cache.get()
    assert len(discovered) == 1
    now[0] += 1
    await cache.get()
    assert len(discovered) == 2 and rooted["n"] == 2
    assert discovered[0] == ((Path("/repos"),), ("*/skip",))
    fixed = RepoCache([Path("/code")], [], roots_fn=roots, discover=discover, clock=lambda: now[0])
    await fixed.get()
    assert discovered[-1][0] == (Path("/code"),) and rooted["n"] == 2


def test_main_config_error(tmp_path, capsys):
    bad = tmp_path / "glance.toml"
    bad.write_text("[refresh\n")
    assert glance_main.main(["--config", str(bad)]) == 2
    err = capsys.readouterr().err
    assert err.startswith("glance: ") and str(bad) in err


def test_main_runs_app(tmp_path, monkeypatch):
    seen = {}

    def fake_run(self):
        seen["dry_run"] = self.dry_run
        seen["jira"] = self.config.jira

    monkeypatch.setattr(GlanceApp, "run", fake_run)
    assert glance_main.main(["--dry-run", "--config", str(tmp_path / "missing.toml")]) == 0
    assert seen == {"dry_run": True, "jira": None}


async def test_app_untracked_kept_across_fast_scans():
    calls = Counter()
    srcs = sources(calls)

    async def worktrees(untracked: bool) -> list[RepoTrees]:
        calls["full" if untracked else "fast"] += 1
        changed = calls["fast"] if not untracked else 1
        wt = Worktree(TREE, "def", "feat/x", False, False, None, None)
        status = TreeStatus(changed, 0, 0, 3 if untracked else None)
        return [RepoTrees("/repos/shop", [TreeRow(wt, status, None)], None)]

    srcs.worktrees = worktrees
    app = GlanceApp(config(), sources=srcs)
    async with app.run_test(size=(140, 40)) as pilot:
        await settle(pilot, lambda: calls["fast"] >= 1 and calls["full"] >= 1 and "?3" in body(app, "worktrees"))
        app._wake("trees_fast")
        await settle(pilot, lambda: calls["fast"] == 2 and "✎2" in body(app, "worktrees"))
        assert "?3" in body(app, "worktrees")


async def test_app_opener_oserror_keeps_running(monkeypatch):
    calls = Counter()
    app = GlanceApp(config(JIRA), sources=sources(calls, sprint=FakeSprint(calls)))
    notes: list[str] = []

    async def denied(argv, timeout):
        raise PermissionError(13, "Permission denied")

    monkeypatch.setattr(app_module, "run", denied)
    monkeypatch.setattr(app_module, "PLATFORM", "darwin")
    monkeypatch.setattr(app_module.shutil, "which", lambda name: "/usr/bin/open")
    async with app.run_test(size=(140, 40)) as pilot:
        app.notify = lambda message, **kw: notes.append(str(message))
        await settle(pilot, lambda: "DEMO-1" in body(app, "sprint"))
        await pilot.press("o")
        await settle(pilot, lambda: any(n.startswith("open:") for n in notes))
        await pilot.pause(0.05)
        assert app.return_code is None
        await pilot.press("4")
        await pilot.pause()
        assert [n for n in app.PANELS if app.panel(n).display] == ["sessions"]


async def test_app_render_error_stays_in_panel():
    calls = Counter()
    app = GlanceApp(config(), sources=sources(calls))
    async with app.run_test(size=(140, 40)) as pilot:
        await settle(pilot, loaded(app, calls))

        def boom(width):
            raise RuntimeError("bad render")

        def boom_title(now):
            raise ValueError("bad title")

        app.panel("containers")._body = boom
        app.panel("worktrees")._titler = boom_title
        await pilot.resize_terminal(150, 40)
        await pilot.pause(1.2)
        assert app.return_code is None
        assert body(app, "containers") == "internal error: RuntimeError"
        assert "internal error: ValueError" in app.panel("worktrees").title_text.plain
        assert "scratch-session" in body(app, "sessions")


def test_main_returns_app_return_code(tmp_path, monkeypatch):
    def fake_run(self):
        self._return_code = 3

    monkeypatch.setattr(GlanceApp, "run", fake_run)
    assert glance_main.main(["--config", str(tmp_path / "missing.toml")]) == 3


def test_openers_by_platform():
    assert app_module.openers("darwin") == ("open",)
    assert app_module.openers("linux") == ("wslview", "xdg-open")
    assert "open" not in app_module.openers("linux")


@pytest.mark.parametrize("platform, found, expected", [
    ("darwin", {"open", "wslview", "xdg-open"}, "/bin/open"),
    ("linux", {"open", "wslview", "xdg-open"}, "/bin/wslview"),
    ("linux", {"open", "xdg-open"}, "/bin/xdg-open"),
])
async def test_app_open_picks_platform_opener(monkeypatch, platform, found, expected):
    calls = Counter()
    app = GlanceApp(config(JIRA), sources=sources(calls, sprint=FakeSprint(calls)))
    opened: list = []
    tried: list[str] = []

    async def fake_run(argv, timeout):
        opened.append(argv)

    def which(name):
        tried.append(name)
        return f"/bin/{name}" if name in found else None

    monkeypatch.setattr(app_module, "run", fake_run)
    monkeypatch.setattr(app_module, "PLATFORM", platform)
    monkeypatch.setattr(app_module.shutil, "which", which)
    async with app.run_test(size=(140, 40)) as pilot:
        await settle(pilot, lambda: "DEMO-1" in body(app, "sprint"))
        await pilot.press("o")
        await settle(pilot, lambda: opened)
    assert opened[0][0] == expected
    if platform == "linux":
        assert "open" not in tried


async def test_app_no_opener_names_platform_candidates(monkeypatch):
    calls = Counter()
    app = GlanceApp(config(JIRA), sources=sources(calls, sprint=FakeSprint(calls)))
    notes: list[str] = []
    monkeypatch.setattr(app_module, "PLATFORM", "linux")
    monkeypatch.setattr(app_module.shutil, "which", lambda name: None)
    async with app.run_test(size=(140, 40)) as pilot:
        app.notify = lambda message, **kw: notes.append(str(message))
        await settle(pilot, lambda: "DEMO-1" in body(app, "sprint"))
        await pilot.press("o")
        await pilot.pause()
    assert "no browser opener found (wslview, xdg-open)" in notes


async def test_app_created_refresh_skips_cooldown(monkeypatch):
    calls = Counter()
    app = GlanceApp(config(JIRA), sources=sources(calls, sprint=FakeSprint(calls), client=FakeClient()))
    async with app.run_test(size=(140, 40)) as pilot:
        await settle(pilot, lambda: "DEMO-1" in body(app, "sprint"))
        app.panel("sprint").focus()
        await pilot.press("r")
        await settle(pilot, lambda: calls["jira"] == 2)
        await pilot.pause(0.05)
        flow = app._ticket_flow()
        assert flow._on_created() is True
        await settle(pilot, lambda: calls["jira"] == 3)


async def test_app_config_warning_is_cleaned():
    calls = Counter()
    warning = "unknown key refresh.\x1b[31mred"
    cfg = Config(SLOW, None, [], None, [warning], Path("/nonexistent/glance.toml"), True)
    app = GlanceApp(cfg, sources=sources(calls))
    notes: list[str] = []
    app.notify = lambda message, **kw: notes.append(str(message))
    async with app.run_test(size=(140, 40)) as pilot:
        await settle(pilot, loaded(app, calls))
    assert notes and all("\x1b" not in n for n in notes)
    assert any("unknown key refresh." in n for n in notes)


async def test_app_configures_debuglog_redaction(monkeypatch):
    from glance import debuglog

    seen: list[list[str]] = []
    monkeypatch.setattr(debuglog, "configure", lambda redact, projects=None: seen.append(list(redact)))
    GlanceApp(config(JIRA), sources=sources(Counter(), sprint=FakeSprint(Counter())))
    assert seen and set(seen[-1]) >= {JIRA.api_base, JIRA.browse_base, JIRA.email}


# ---- six panels: Reviews and Available

from glance import browser  # noqa: E402
from glance import config as config_module  # noqa: E402
from glance.config import ReviewsConfig  # noqa: E402
from glance.sources.available import AvailableIssue, AvailableView  # noqa: E402
from glance.sources.reviews import REREVIEW, REVIEW, UNKNOWN, ReviewItem, ReviewsView  # noqa: E402

REVIEWS = ReviewsConfig(workspace="example-workspace", repos=("repo-a", "repo-b"), email="you@example.com",
                        browser=("open", "-a", "Firefox", "{url}"))
PR = "https://bitbucket.org/example-workspace/repo-a/pull-requests/"
UPDATED = datetime.now(timezone.utc) - timedelta(days=1)


def config6(jira: JiraConfig | None = None, reviews: ReviewsConfig | None = REVIEWS) -> Config:
    return Config(SLOW, None, [], jira, [], Path("/nonexistent/glance.toml"), False, reviews)


class FakeReviews:
    def __init__(self, calls: Counter, items: list[ReviewItem] | None = None, error: Exception | None = None):
        self.calls = calls
        self.items = items if items is not None else [
            ReviewItem(REREVIEW, "repo-a", 142, "Fix the login redirect", f"{PR}142", UPDATED),
            ReviewItem(REVIEW, "repo-b", 88, "Add export button",
                       "https://bitbucket.org/example-workspace/repo-b/pull-requests/88", UPDATED),
        ]
        self.error = error

    async def fetch(self) -> ReviewsView:
        self.calls["reviews"] += 1
        if self.error is not None:
            raise self.error
        return ReviewsView(list(self.items), {})


class FakeAvailable:
    def __init__(self, calls: Counter, error: Exception | None = None):
        self.calls = calls
        self.error = error

    async def fetch(self) -> AvailableView:
        self.calls["available"] += 1
        if self.error is not None:
            raise self.error
        return AvailableView([AvailableIssue("DEMO-7", "Add export button", "Story", "High", UPDATED)])


class Runner:
    """A fake subprocess runner that records every argv."""

    def __init__(self, rc: int = 0):
        self.calls: list[list[str]] = []
        self.rc = rc

    async def __call__(self, argv, timeout):
        from glance.run import Completed

        self.calls.append(list(argv))
        return Completed(self.rc, "", "")


def sources6(calls: Counter, *, reviews=None, available=None, bitbucket=None, sprint=None) -> Sources:
    srcs = sources(calls, sprint=sprint)
    srcs.reviews = reviews if reviews is not None else FakeReviews(calls)
    srcs.available = available
    srcs.bitbucket_client = bitbucket
    return srcs


def reviews_loaded(app: GlanceApp):
    return lambda: "#142" in body(app, "reviews") and "web-container" in body(app, "containers")


async def test_app_six_panels_grid_and_stacked():
    calls = Counter()
    app = GlanceApp(config6(), sources=sources6(calls))
    async with app.run_test(size=(140, 40)) as pilot:
        await settle(pilot, reviews_loaded(app))
        assert app.PANELS == ("sprint", "reviews", "available", "sessions", "worktrees", "containers")
        assert app.query_one("#panels").has_class("wide")
        r = {n: app.panel(n).region for n in app.PANELS}
        assert r["sprint"].y == r["reviews"].y < r["available"].y == r["sessions"].y < r["worktrees"].y
        assert r["worktrees"].y == r["containers"].y
        assert r["sprint"].x == r["available"].x == r["worktrees"].x
        assert r["reviews"].x == r["sessions"].x == r["containers"].x > r["sprint"].x
    calls = Counter()
    app = GlanceApp(config6(), sources=sources6(calls))
    async with app.run_test(size=(80, 24)) as pilot:
        await settle(pilot, reviews_loaded(app))
        assert not app.query_one("#panels").has_class("wide")
        ys = [app.panel(n).virtual_region.y for n in app.PANELS]
        assert ys == sorted(ys) and len(set(ys)) == 6
        assert len({app.panel(n).region.x for n in app.PANELS}) == 1
        # Review Focus 5 in the real widget: every reviews line fits the stacked panel at 80 columns.
        width = app.panel("reviews").scrollable_content_region.width
        assert all(cell_len(line) <= width for line in body(app, "reviews").split("\n"))
        assert "RE-REVIEW" in body(app, "reviews")


async def test_zoom_5_6():
    calls = Counter()
    app = GlanceApp(config6(), sources=sources6(calls))
    async with app.run_test(size=(140, 40)) as pilot:
        await settle(pilot, reviews_loaded(app))
        for key, name in zip("123456", app.PANELS):
            await pilot.press(key)
            await pilot.pause()
            assert [n for n in app.PANELS if app.panel(n).display] == [name]
            assert app.focused is app.panel(name)
        await pilot.press("0")
        await pilot.pause()
        assert all(app.panel(n).display for n in app.PANELS)
    assert "1-6" in app_module.FOOTER and "1-6" in app_module.HELP


async def test_o_on_reviews_opens_validated_url(monkeypatch):
    calls = Counter()
    runner = Runner()
    monkeypatch.setattr(app_module, "run", runner)
    app = GlanceApp(config6(), sources=sources6(calls))
    notes: list[str] = []
    async with app.run_test(size=(140, 40)) as pilot:
        app.notify = lambda message, **kw: notes.append(str(message))
        await settle(pilot, reviews_loaded(app))
        app.panel("reviews").focus()
        await pilot.press("o")
        await settle(pilot, lambda: runner.calls)
        assert runner.calls == [["open", "-a", "Firefox", f"{PR}142"]]
        await pilot.press("down", "o")
        await settle(pilot, lambda: len(runner.calls) == 2)
        assert runner.calls[1][-1].endswith("/repo-b/pull-requests/88")
        await settle(pilot, lambda: notes)
        assert all(browser.REFUSED not in n for n in notes)


async def test_o_on_reviews_refuses_bad_url(monkeypatch):
    calls = Counter()
    runner = Runner()
    monkeypatch.setattr(app_module, "run", runner)
    host = "bitbucket.org" + ".evil" + ".example"  # split so the privacy scan does not read it as a real host
    evil = "https:" + "//" + host + "/example-workspace/repo-a/pull-requests/1"
    items = [ReviewItem(REVIEW, "repo-a", 1, "Looks fine", evil, UPDATED)]
    app = GlanceApp(config6(), sources=sources6(calls, reviews=FakeReviews(calls, items)))
    notes: list[str] = []
    async with app.run_test(size=(140, 40)) as pilot:
        app.notify = lambda message, **kw: notes.append(str(message))
        await settle(pilot, lambda: "#1" in body(app, "reviews"))
        app.panel("reviews").focus()
        await pilot.press("o")
        await settle(pilot, lambda: notes)
        await pilot.click("#reviews", offset=(4, 2), shift=True)
        await pilot.pause(0.05)
    assert runner.calls == []
    assert notes == [browser.REFUSED, browser.REFUSED]
    assert all("evil" not in n for n in notes)


async def test_shift_click_opens_plain_click_selects(monkeypatch):
    calls = Counter()
    runner = Runner()
    monkeypatch.setattr(app_module, "run", runner)
    app = GlanceApp(config6(), sources=sources6(calls))
    async with app.run_test(size=(140, 40)) as pilot:
        await settle(pilot, reviews_loaded(app))
        await pilot.click("#reviews", offset=(4, 3))  # plain click on the second row
        await pilot.pause(0.05)
        assert runner.calls == []
        assert app.focused is app.panel("reviews")
        assert app._review_index() == 1
        await pilot.click("#reviews", offset=(4, 2), shift=True)
        await settle(pilot, lambda: runner.calls)
        assert runner.calls == [["open", "-a", "Firefox", f"{PR}142"]]
        assert app._review_index() == 0
        await pilot.click("#reviews", offset=(4, 7), shift=True)  # below the rows: nothing
        await pilot.pause(0.05)
        assert len(runner.calls) == 1


async def test_double_click_opens(monkeypatch):
    calls = Counter()
    runner = Runner()
    monkeypatch.setattr(app_module, "run", runner)
    app = GlanceApp(config6(), sources=sources6(calls))
    async with app.run_test(size=(140, 40)) as pilot:
        await settle(pilot, reviews_loaded(app))
        await pilot.double_click("#reviews", offset=(4, 3))
        await settle(pilot, lambda: runner.calls)
        await pilot.pause(0.05)
        assert runner.calls == [["open", "-a", "Firefox", "https://bitbucket.org/example-workspace/repo-b/pull-requests/88"]]


async def test_browser_missing_notice(monkeypatch):
    calls = Counter()

    async def missing(argv, timeout):
        raise SourceError(f"{argv[0]} not installed", stop=True)

    monkeypatch.setattr(app_module, "run", missing)
    app = GlanceApp(config6(), sources=sources6(calls))
    notes: list[str] = []
    async with app.run_test(size=(140, 40)) as pilot:
        app.notify = lambda message, **kw: notes.append(str(message))
        await settle(pilot, reviews_loaded(app))
        app.panel("reviews").focus()
        await pilot.press("o")
        await settle(pilot, lambda: notes)
    assert notes == ["browser not found: open"]


async def test_reviews_not_configured(monkeypatch, tmp_path):
    monkeypatch.setenv("GLANCE_CONFIG", str(tmp_path / "missing.toml"))
    cfg = config_module.load()
    assert cfg.reviews is None and cfg.jira is None
    calls = Counter()
    srcs = sources(calls)
    app = GlanceApp(cfg, sources=srcs)
    async with app.run_test(size=(140, 40)) as pilot:
        await settle(pilot, loaded(app, calls))
        assert body(app, "reviews") == app_module.NOT_CONFIGURED
        assert body(app, "available") == app_module.NOT_CONFIGURED
        assert "not configured" in app.panel("reviews").title_text.plain
        assert "not configured" in app.panel("available").title_text.plain
        assert "reviews" not in app._pollers and "available" not in app._pollers
        app.panel("reviews").focus()
        await pilot.press("o", "r")
        await pilot.pause()
        assert app.return_code is None


async def test_available_not_configured_and_reviews_error_sanitized():
    calls = Counter()
    available = FakeAvailable(calls, SourceError(app_module.NOT_CONFIGURED, stop=True))
    reviews = FakeReviews(calls, error=SourceError("bitbucket: 500: [b]bad[/b]\x1b[2J user lookup"))
    app = GlanceApp(config6(JIRA), sources=sources6(calls, reviews=reviews, available=available,
                                                    sprint=FakeSprint(calls)))
    async with app.run_test(size=(140, 40)) as pilot:
        await settle(pilot, lambda: calls["available"] and calls["reviews"] and "500" in body(app, "reviews"))
        assert body(app, "available") == app_module.NOT_CONFIGURED
        assert "⚠" not in app.panel("available").title_text.plain
        # The escape byte is stripped; what is left renders as literal text, never as markup.
        assert body(app, "reviews") == "bitbucket: 500: [b]bad[/b][2J user lookup"
        assert "⚠" in app.panel("reviews").title_text.plain


async def test_available_rows_and_o_opens_issue(monkeypatch):
    calls = Counter()
    opened: list = []

    async def fake_run(argv, timeout):
        opened.append(argv)

    monkeypatch.setattr(app_module, "run", fake_run)
    monkeypatch.setattr(app_module, "PLATFORM", "darwin")
    monkeypatch.setattr(app_module.shutil, "which", lambda name: "/usr/bin/open")
    app = GlanceApp(config6(JIRA), sources=sources6(calls, available=FakeAvailable(calls), sprint=FakeSprint(calls)))
    async with app.run_test(size=(140, 40)) as pilot:
        await settle(pilot, lambda: "DEMO-7" in body(app, "available") and "DEMO-1" in body(app, "sprint"))
        assert "Available · 1" in app.panel("available").title_text.plain
        assert "Reviews · 1 to review · 1 re-review" in app.panel("reviews").title_text.plain
        app.panel("available").focus()
        await pilot.press("o")
        await settle(pilot, lambda: opened)
        assert opened == [["/usr/bin/open", "https://example.atlassian.net/browse/DEMO-7"]]
        app.panel("sprint").focus()
        await pilot.press("o")
        await settle(pilot, lambda: len(opened) == 2)
        assert opened[1][-1].endswith("/DEMO-1")


async def test_reviews_and_available_wake_with_cooldown():
    calls = Counter()
    app = GlanceApp(config6(JIRA), sources=sources6(calls, available=FakeAvailable(calls), sprint=FakeSprint(calls)))
    notes: list[str] = []
    async with app.run_test(size=(140, 40)) as pilot:
        app.notify = lambda message, **kw: notes.append(str(message))
        await settle(pilot, lambda: calls["reviews"] == 1 and calls["available"] == 1)
        assert app.WAKES["reviews"] == ("reviews",) and app.WAKES["available"] == ("available",)
        app.panel("reviews").focus()
        await pilot.press("r")
        await settle(pilot, lambda: calls["reviews"] == 2)
        await pilot.press("r")
        await pilot.pause()
        assert any("wait a few seconds" in n for n in notes)
        app.panel("available").focus()
        await pilot.press("r")
        await settle(pilot, lambda: calls["available"] == 2)
        assert app._pollers["reviews"]._backoff and app._pollers["available"]._backoff
        assert app._pollers["reviews"]._cooldown == 15 and app._pollers["available"]._cooldown == 15


async def test_bitbucket_client_closed_on_exit():
    calls = Counter()
    jira, bitbucket = FakeClient(), FakeClient()
    app = GlanceApp(config6(), sources=sources6(calls, bitbucket=bitbucket))
    app.sources.jira_client = jira
    async with app.run_test(size=(140, 40)) as pilot:
        await settle(pilot, reviews_loaded(app))
    assert bitbucket.closed and jira.closed


async def test_app_redacts_bitbucket_workspace_and_repos(monkeypatch):
    from glance import debuglog

    seen: list[list[str]] = []
    monkeypatch.setattr(debuglog, "configure", lambda redact, projects=None: seen.append(list(redact)))
    GlanceApp(config6(JIRA), sources=sources6(Counter()))
    assert set(seen[-1]) >= {JIRA.api_base, JIRA.email, "example-workspace", "repo-a", "repo-b", "you@example.com"}
    seen.clear()
    GlanceApp(config6(None), sources=sources6(Counter()))
    assert set(seen[-1]) >= {"example-workspace", "repo-a", "repo-b"}


async def test_app_redacts_me_uuid_when_set(monkeypatch):
    from dataclasses import replace

    from glance import debuglog

    uuid = "{00000000-0000-0000-0000-000000000000}"
    seen: list[list[str]] = []
    monkeypatch.setattr(debuglog, "configure", lambda redact, projects=None: seen.append(list(redact)))
    GlanceApp(config6(None, replace(REVIEWS, me_uuid=uuid)), sources=sources6(Counter()))
    assert uuid in seen[-1]
    GlanceApp(config6(None), sources=sources6(Counter()))
    assert "" not in seen[-1]


async def test_sources_default_wires_new_panels_without_reading_tokens(monkeypatch):
    read: list = []
    monkeypatch.setattr(app_module, "read_token", lambda *a: read.append(a) or "x")
    srcs = Sources.default(config6(JIRA))
    try:
        assert srcs.reviews is not None and srcs.available is not None and srcs.bitbucket_client is not None
        assert read == []
    finally:
        await srcs.bitbucket_client.aclose()
        await srcs.jira_client.aclose()
    srcs = Sources.default(config6(None, None))
    assert srcs.reviews is None and srcs.available is None and srcs.bitbucket_client is None


async def test_click_maps_rows_below_an_error_line(monkeypatch):
    """With stale data under an error reason, line 0 is the reason and line 1 is the first PR."""
    import time as _time

    from glance.snapshot import Snapshot

    calls = Counter()
    runner = Runner()
    monkeypatch.setattr(app_module, "run", runner)
    app = GlanceApp(config6(), sources=sources6(calls))
    async with app.run_test(size=(140, 40)) as pilot:
        await settle(pilot, reviews_loaded(app))
        view = app._snaps["reviews"].data
        app._on_snapshot("reviews", Snapshot(view, _time.time(), "bitbucket: 503: busy"))
        await pilot.pause()
        assert body(app, "reviews").split("\n")[0] == "bitbucket: 503: busy"
        await pilot.click("#reviews", offset=(4, 1))  # the reason line: nothing selected changes
        await pilot.pause(0.05)
        assert app._review_index() == 0 and runner.calls == []
        await pilot.click("#reviews", offset=(4, 4), shift=True)  # second PR
        await settle(pilot, lambda: runner.calls)
        assert runner.calls[0][-1].endswith("/repo-b/pull-requests/88")
        assert app._review_index() == 1


async def test_o_on_unconfigured_reviews_notifies():
    calls = Counter()
    app = GlanceApp(config6(reviews=None), sources=sources(calls))
    notes: list[str] = []
    async with app.run_test(size=(140, 40)) as pilot:
        app.notify = lambda message, **kw: notes.append(str(message))
        await settle(pilot, loaded(app, calls))
        app.panel("reviews").focus()
        await pilot.press("o")
        await pilot.pause()
    assert notes == ["reviews not configured"]


# ---- stale rows: a click opens only the PR that was on screen (final review, finding 2)


def _items(*ids: int) -> list[ReviewItem]:
    return [ReviewItem(REVIEW, "repo-a", n, f"Change {n}", f"{PR}{n}", UPDATED) for n in ids]


async def test_double_click_across_a_refresh_opens_nothing(monkeypatch):
    from glance.snapshot import Snapshot
    import time as _time

    calls = Counter()
    runner = Runner()
    monkeypatch.setattr(app_module, "run", runner)
    app = GlanceApp(config6(), sources=sources6(calls))
    async with app.run_test(size=(140, 40)) as pilot:
        await settle(pilot, reviews_loaded(app))
        app.click_review(2, chain=1)  # first click of a double-click (line 2: header, #142, #88): selects repo-b #88
        assert app._review_sel == ("repo-b", 88)
        # A refresh lands between the two clicks: row 1 is now a different, still-valid PR.
        app._on_snapshot("reviews", Snapshot(ReviewsView(_items(142, 7), {}), _time.time(), None))
        await pilot.pause()
        app.click_review(2, chain=2)
        await pilot.pause(0.05)
        assert runner.calls == []
        assert app._review_sel == ("repo-a", 7)  # the second click only selects


async def test_shift_click_on_a_row_whose_pr_is_gone(monkeypatch):
    from glance.snapshot import Snapshot
    import time as _time

    calls = Counter()
    runner = Runner()
    monkeypatch.setattr(app_module, "run", runner)
    app = GlanceApp(config6(), sources=sources6(calls))
    notes: list[str] = []
    async with app.run_test(size=(140, 40)) as pilot:
        app.notify = lambda message, **kw: notes.append(str(message))
        await settle(pilot, reviews_loaded(app))
        # New data arrives but the click was aimed at the old paint (no redraw in between).
        app._snaps["reviews"] = Snapshot(ReviewsView(_items(7), {}), _time.time(), None)
        app.click_review(2, shift=True)  # row 1 was repo-b #88, which is gone now
        await pilot.pause(0.05)
        assert runner.calls == []
        assert notes == ["pull request no longer listed"]


async def test_o_on_a_selection_that_is_gone(monkeypatch):
    from glance.snapshot import Snapshot
    import time as _time

    calls = Counter()
    runner = Runner()
    monkeypatch.setattr(app_module, "run", runner)
    app = GlanceApp(config6(), sources=sources6(calls))
    notes: list[str] = []
    async with app.run_test(size=(140, 40)) as pilot:
        app.notify = lambda message, **kw: notes.append(str(message))
        await settle(pilot, reviews_loaded(app))
        app.panel("reviews").focus()
        app._snaps["reviews"] = Snapshot(ReviewsView(_items(7), {}), _time.time(), None)
        await pilot.press("o")
        await pilot.pause(0.05)
    assert runner.calls == [] and notes == ["pull request no longer listed"]


async def test_click_after_scrolling_maps_to_the_right_row(monkeypatch):
    calls = Counter()
    runner = Runner()
    monkeypatch.setattr(app_module, "run", runner)
    items = _items(*range(1, 31))
    app = GlanceApp(config6(), sources=sources6(calls, reviews=FakeReviews(calls, items)))
    async with app.run_test(size=(140, 40)) as pilot:
        await settle(pilot, lambda: "#30" in body(app, "reviews"))
        panel = app.panel("reviews")
        panel.scroll_to(y=10, animate=False)
        await pilot.pause()
        assert panel.scroll_offset.y == 10
        await pilot.click("#reviews", offset=(4, 3))  # screen row 3 = body line 2 + 10 scrolled away (row 11, under the header)
        await pilot.pause(0.05)
        assert app._review_sel == ("repo-a", 12)
        await pilot.click("#reviews", offset=(4, 3), shift=True)
        await settle(pilot, lambda: runner.calls)
        assert runner.calls == [["open", "-a", "Firefox", f"{PR}12"]]


# ---- keyboard selection stays on screen (final review, finding 9)


class ManyAvailable(FakeAvailable):
    async def fetch(self) -> AvailableView:
        self.calls["available"] += 1
        return AvailableView([AvailableIssue(f"DEMO-{n}", f"Task {n}", "Story", "High", UPDATED) for n in range(1, 31)])


@pytest.mark.parametrize("name", ["available", "reviews"])
async def test_arrow_keys_scroll_the_selection_into_view(name):
    calls = Counter()
    srcs = sources6(calls, available=ManyAvailable(calls), sprint=FakeSprint(calls),
                    reviews=FakeReviews(calls, _items(*range(1, 31))))
    app = GlanceApp(config6(JIRA), sources=srcs)
    async with app.run_test(size=(140, 40)) as pilot:
        await settle(pilot, lambda: "DEMO-30" in body(app, "available") and "#30" in body(app, "reviews"))
        panel = app.panel(name)
        panel.focus()
        await pilot.pause()
        height = panel.scrollable_content_region.height
        assert height < 21
        for _ in range(20):
            await pilot.press("down")
        await pilot.pause()
        assert panel.scroll_offset.y > 0
        assert panel.scroll_offset.y <= 20 < panel.scroll_offset.y + height  # the selected line is visible
        for _ in range(20):
            await pilot.press("up")
        await pilot.pause()
        assert panel.scroll_offset.y == 0


# ---- archritect B6: open/click handlers never let an exception reach Textual's crash screen


async def test_open_handlers_log_and_notify_type_only(monkeypatch):
    from glance import debuglog

    calls = Counter()
    runner = Runner()
    monkeypatch.setattr(app_module, "run", runner)
    logged: list[BaseException] = []
    monkeypatch.setattr(debuglog, "log_exception", logged.append)

    def boom(*a, **kw):
        raise RuntimeError("example-workspace you@example.com")

    monkeypatch.setattr(app_module, "safe_pr_url", boom)
    app = GlanceApp(config6(), sources=sources6(calls))
    notes: list[str] = []
    async with app.run_test(size=(140, 40)) as pilot:
        app.notify = lambda message, **kw: notes.append(str(message))
        await settle(pilot, reviews_loaded(app))
        app.panel("reviews").focus()
        await pilot.press("o")  # action_open_issue -> _open_review -> boom
        await pilot.pause(0.05)
        await pilot.click("#reviews", offset=(4, 2), shift=True)  # click_review -> _open_review -> boom
        await pilot.pause(0.05)
        app._review_rows = None  # click_review itself fails
        app.click_review(1, shift=True)
        await pilot.pause(0.05)
        assert app.is_running
    assert runner.calls == []
    assert notes == ["internal error: RuntimeError", "internal error: RuntimeError", "internal error: TypeError"]
    assert len(logged) == 3
    assert all("example" not in n for n in notes)


# ---- archritect C1: one client's close failing never skips the other's


class FailingClose(FakeClient):
    async def aclose(self) -> None:
        self.closed = True
        raise RuntimeError("close failed")


@pytest.mark.parametrize("failing", ["jira", "bitbucket"])
async def test_both_clients_closed_even_if_one_close_raises(monkeypatch, failing):
    from glance import debuglog

    logged: list[BaseException] = []
    monkeypatch.setattr(debuglog, "log_exception", logged.append)
    calls = Counter()
    jira = FailingClose() if failing == "jira" else FakeClient()
    bitbucket = FailingClose() if failing == "bitbucket" else FakeClient()
    app = GlanceApp(config6(), sources=sources6(calls, bitbucket=bitbucket))
    app.sources.jira_client = jira
    async with app.run_test(size=(140, 40)) as pilot:
        await settle(pilot, reviews_loaded(app))
    assert jira.closed and bitbucket.closed
    assert [type(e).__name__ for e in logged] == ["RuntimeError"]



# ---- every open path opens only the row's own PR (archritect B4)


@pytest.mark.parametrize("how", ["o", "shift", "double"])
async def test_open_paths_refuse_a_url_for_another_pr(monkeypatch, how):
    calls = Counter()
    runner = Runner()
    monkeypatch.setattr(app_module, "run", runner)
    # The row is repo-a #142, but its link points at repo-b #88 (valid on its own, just not this row's).
    items = [ReviewItem(REVIEW, "repo-a", 142, "Fix", "https://bitbucket.org/example-workspace/repo-b/pull-requests/88",
                        UPDATED)]
    app = GlanceApp(config6(), sources=sources6(calls, reviews=FakeReviews(calls, items)))
    notes: list[str] = []
    async with app.run_test(size=(140, 40)) as pilot:
        app.notify = lambda message, **kw: notes.append(str(message))
        await settle(pilot, lambda: "#142" in body(app, "reviews"))
        app.panel("reviews").focus()
        await pilot.pause()
        if how == "o":
            await pilot.press("o")
        elif how == "shift":
            await pilot.click("#reviews", offset=(4, 2), shift=True)
        else:
            await pilot.double_click("#reviews", offset=(4, 2))
        await settle(pilot, lambda: notes)
        await pilot.pause(0.05)
    assert runner.calls == []
    assert browser.REFUSED in notes


# ---- containers: three pollers, both engines

import asyncio  # noqa: E402
import functools  # noqa: E402

from glance.sources.containers import fetch_disk, fetch_lists, fetch_stats  # noqa: E402


def db_container() -> Container:
    return Container("db", "img", "running", "Up 1h", (), "shop", 1.0, 1.0, "docker", "e" * 64)


async def test_containers_panel_rows_totals_stats_and_disk():
    calls = Counter()
    app = GlanceApp(config(), sources=sources(calls))
    async with app.run_test(size=(140, 40)) as pilot:
        await settle(pilot, lambda: loaded(app, calls)() and "1.5%" in body(app, "containers")
                     and "28 MiB" in body(app, "containers"))
        lines = body(app, "containers").split("\n")
        assert lines[0].startswith("  podman") and "4.0 GiB / 100 GiB" in lines[0]
        assert lines[1].startswith("  docker") and "71 GiB · 6.0 GiB reclaimable · prune?" in lines[1]
        assert "412 MiB" in body(app, "containers")
        assert "1 running · 0 exited" in app.panel("containers").title_text.plain
        assert "⚠" not in app.panel("containers").title_text.plain
        r = app.config.refresh
        assert {n: app._pollers[n]._interval for n in ("containers", "container_stats", "container_disk")} == {
            "containers": r.containers, "container_stats": r.container_stats, "container_disk": r.container_disk,
        }


async def test_review_focus_1_docker_down_podman_rows_and_totals_stay():
    calls = Counter()

    async def lists() -> list[EngineList]:
        calls["containers"] += 1
        return [EngineList("podman", [web_container()], None), EngineList("docker", [], "docker: not running")]

    async def disk() -> tuple[dict, list[EngineTotals]]:
        calls["disk"] += 1
        return ({("podman", WEB_ID): Disk(28 * 1024**2, 0, False)},
                [EngineTotals("podman", 4 * GIB, GIB, 100 * GIB, None),
                 EngineTotals("docker", None, None, None, "docker: not running")])

    app = GlanceApp(config(), sources=sources(calls, containers=lists, disk=disk))
    async with app.run_test(size=(140, 40)) as pilot:
        await settle(pilot, lambda: "docker: not running" in body(app, "containers")
                     and "28 MiB" in body(app, "containers") and "1.5%" in body(app, "containers"))
        lines = body(app, "containers").split("\n")
        assert lines[0].startswith("  podman") and "4.0 GiB / 100 GiB" in lines[0]
        assert lines[1] == "  docker: not running"
        assert "web-container" in body(app, "containers")


async def test_review_focus_1_podman_stopped_docker_rows_and_totals_stay():
    calls = Counter()

    async def lists() -> list[EngineList]:
        calls["containers"] += 1
        return [EngineList("podman", [], "podman machine stopped"), EngineList("docker", [db_container()], None)]

    async def stats() -> dict:
        calls["stats"] += 1
        return {("docker", "e" * 12): Stats(0.5, 30 * 1024**2, 1.0)}

    async def disk() -> tuple[dict, list[EngineTotals]]:
        calls["disk"] += 1
        return ({}, [EngineTotals("podman", None, None, None, "podman system df exited 125"),
                     EngineTotals("docker", 71 * GIB, 6 * GIB, None, None)])

    app = GlanceApp(config(), sources=sources(calls, containers=lists, stats=stats, disk=disk))
    async with app.run_test(size=(140, 40)) as pilot:
        await settle(pilot, lambda: "podman: machine stopped" in body(app, "containers")
                     and "0.5%" in body(app, "containers") and "71 GiB" in body(app, "containers"))
        lines = body(app, "containers").split("\n")
        assert lines[0] == "  podman: machine stopped"
        assert lines[1].startswith("  docker") and "prune?" in lines[1]
        assert "db" in body(app, "containers") and "exited 125" not in body(app, "containers")


async def test_r_on_containers_wakes_all_three_pollers():
    calls = Counter()
    app = GlanceApp(config(), sources=sources(calls))
    async with app.run_test(size=(140, 40)) as pilot:
        await settle(pilot, loaded(app, calls))
        app.panel("containers").focus()
        await pilot.press("r")
        await settle(pilot, lambda: calls["containers"] == calls["stats"] == calls["disk"] == 2)
        await pilot.pause(0.05)
        assert calls == Counter(sessions=1, fast=1, full=1, containers=2, stats=2, disk=2)


async def test_slow_stats_never_block_the_list():
    calls = Counter()
    never = asyncio.Event()

    async def hanging_stats() -> dict:
        calls["stats"] += 1
        await never.wait()  # docker stats can take seconds; the list must not wait for it
        return {}

    app = GlanceApp(config(), sources=sources(calls, stats=hanging_stats))
    async with app.run_test(size=(140, 40)) as pilot:
        await settle(pilot, lambda: "web-container" in body(app, "containers") and "28 MiB" in body(app, "containers"))
        row = next(line for line in body(app, "containers").split("\n") if "web-container" in line)
        assert "—" in row and "1.5%" not in row
        app.panel("containers").focus()
        await pilot.press("r")
        await settle(pilot, lambda: calls["containers"] == 2)
        assert app.return_code is None


@pytest.mark.parametrize("failing", ["stats", "disk"])
async def test_one_container_poller_failing_keeps_the_others(failing):
    calls = Counter()

    async def broken():
        calls[failing] += 1
        raise RuntimeError("bad")

    srcs = sources(calls, **{failing: broken})
    app = GlanceApp(config(), sources=srcs)
    async with app.run_test(size=(140, 40)) as pilot:
        label = "stats" if failing == "stats" else "disk"
        await settle(pilot, lambda: f"containers: {label}: internal error: RuntimeError" in body(app, "containers")
                     and ("1.5%" in body(app, "containers") or "28 MiB" in body(app, "containers")))
        text = body(app, "containers")
        assert "web-container" in text
        if failing == "stats":
            assert "28 MiB" in text and "4.0 GiB / 100 GiB" in text
        else:
            assert "1.5%" in text and "podman  —" in text


async def test_sources_default_wires_three_container_sources():
    cfg = config()
    srcs = Sources.default(cfg)
    for fn, target in ((srcs.containers, fetch_lists), (srcs.container_stats, fetch_stats),
                       (srcs.container_disk, fetch_disk)):
        assert isinstance(fn, functools.partial) and fn.func is target and fn.args == (cfg.containers,)
    off = Sources.default(config(containers=False))
    assert off.containers is None and off.container_stats is None and off.container_disk is None


@pytest.mark.parametrize("width", [80, 60, 40])
async def test_review_focus_5_markup_names_in_the_real_panel(width):
    calls = Counter()

    async def lists() -> list[EngineList]:
        calls["containers"] += 1
        return [EngineList("podman", [web_container("[bold red]web[/]" + "x" * 40)], None),
                EngineList("docker", [], None)]

    app = GlanceApp(config(), sources=sources(calls, containers=lists))
    async with app.run_test(size=(width, 40)) as pilot:
        await pilot.press("6")
        await settle(pilot, lambda: "[bold red]" in body(app, "containers") and "prune?" in body(app, "containers"))
        panel_w = app.panel("containers").scrollable_content_region.width
        lines = body(app, "containers").split("\n")
        assert all(cell_len(line) <= panel_w for line in lines)
        assert "100 GiB" in lines[0] and "prune?" in lines[1]


async def test_prune_hint_and_capacity_survive_a_40_column_terminal():
    calls = Counter()

    async def disk() -> tuple[dict, list[EngineTotals]]:
        calls["disk"] += 1
        return ({("podman", WEB_ID): Disk(28 * 1024**2, 0, False)},
                [EngineTotals("podman", round(4.1 * GIB), round(6.2 * GIB), 100 * GIB, None),
                 EngineTotals("docker", 71 * GIB, round(6.1 * GIB), 128 * GIB, None)])

    app = GlanceApp(config(), sources=sources(calls, disk=disk))
    async with app.run_test(size=(40, 40)) as pilot:
        await pilot.press("6")
        await settle(pilot, lambda: "71" in body(app, "containers"))
        panel_w = app.panel("containers").scrollable_content_region.width
        assert panel_w <= 36
        lines = body(app, "containers").split("\n")
        assert "4.1/100 GiB" in lines[0] and lines[0].endswith("· prune?")
        assert "71/128 GiB" in lines[1] and lines[1].endswith("· prune?")
        assert all(cell_len(line) <= panel_w for line in lines[:2])


# ---- Reviews: the operator's own PRs (YOURS)

from glance.sources.reviews import ACTIVE, MINE, Reviewer  # noqa: E402

PR_B = "https://bitbucket.org/example-workspace/repo-b/pull-requests/"


RILEY = (Reviewer("Riley Reviewer", ACTIVE),)


def mine_items() -> list[ReviewItem]:
    """The source's order: RE-REVIEW, REVIEW, YOURS, then unknown (reviewer, then authored)."""
    return [
        ReviewItem(REREVIEW, "repo-a", 142, "Fix the login redirect", f"{PR}142", UPDATED),
        ReviewItem(REVIEW, "repo-b", 88, "Add export button", f"{PR_B}88", UPDATED),
        ReviewItem(MINE, "repo-b", 61, "[b]Tidy[/b] the export job", f"{PR_B}61", UPDATED,
                   others_open=2, changes_requested=True, authored=True, reviewers=RILEY),
        ReviewItem(UNKNOWN, "repo-a", 70, "Rename a column", f"{PR}70", UPDATED),
        ReviewItem(UNKNOWN, "repo-a", 71, "Split the poller", f"{PR}71", UPDATED, authored=True, reviewers=RILEY),
    ]


def mine_loaded(app: GlanceApp):
    # "web-c": at 60 columns the containers' marker lead leaves the name cropped.
    return lambda: "#71" in body(app, "reviews") and "web-c" in body(app, "containers")


async def test_reviews_panel_shows_yours_rows_and_count():
    calls = Counter()
    app = GlanceApp(config6(), sources=sources6(calls, reviews=FakeReviews(calls, mine_items())))
    async with app.run_test(size=(140, 40)) as pilot:
        await settle(pilot, mine_loaded(app))
        head, *rows = body(app, "reviews").split("\n")
        assert head.startswith("kind")
        assert [r.split()[0] for r in rows] == ["↻", "●", "✎", "?", "?"]
        # The title's markup shows as literal text (the reviewers column leaves it less room, so it is cropped).
        assert rows[2].startswith("✎ YOURS") and "#61" in rows[2] and "[b]Tidy[/" in rows[2]
        assert "●Riley" in rows[2] and "chang" in rows[2] and "task" not in rows[2]  # the ☐ column has the count
        assert rows[3].startswith("? CHECK") and rows[4].startswith("? YOURS")
        assert "1 to review · 1 re-review · 1 yours · 2 unchecked" in app.panel("reviews").title_text.plain
    calls = Counter()
    app = GlanceApp(config6(), sources=sources6(calls, reviews=FakeReviews(calls, mine_items())))
    # Tall enough that the stacked panes (each with a column header) need no outer scrollbar, which would take two
    # columns from every pane and crop the container name mine_loaded waits for.
    async with app.run_test(size=(60, 60)) as pilot:
        await settle(pilot, mine_loaded(app))
        width = app.panel("reviews").scrollable_content_region.width
        head, *rows = body(app, "reviews").split("\n")
        assert cell_len(head) <= width
        assert all(cell_len(r) <= width for r in rows)
        assert rows[2].startswith("✎ YR") and rows[4].startswith("? YR") and "#61" in rows[2]


async def test_o_shift_click_double_click_open_a_yours_row_by_key(monkeypatch):
    calls = Counter()
    runner = Runner()
    monkeypatch.setattr(app_module, "run", runner)
    app = GlanceApp(config6(), sources=sources6(calls, reviews=FakeReviews(calls, mine_items())))
    notes: list[str] = []
    async with app.run_test(size=(140, 40)) as pilot:
        app.notify = lambda message, **kw: notes.append(str(message))
        await settle(pilot, mine_loaded(app))
        # o on the selected YOURS row
        app.panel("reviews").focus()
        await pilot.press("down", "down")
        assert app._review_sel == ("repo-b", 61)
        await pilot.press("o")
        await settle(pilot, lambda: runner.calls)
        assert runner.calls == [["open", "-a", "Firefox", f"{PR_B}61"]]
        # shift+click on the YOURS row (line 3 of the body, under the header, is row index 2)
        await pilot.click("#reviews", offset=(4, 4), shift=True)
        await settle(pilot, lambda: len(runner.calls) == 2)
        assert runner.calls[1][-1] == f"{PR_B}61"
        # double-click on the unknown authored row
        await pilot.double_click("#reviews", offset=(4, 6))
        await settle(pilot, lambda: len(runner.calls) == 3)
        assert runner.calls[2][-1] == f"{PR}71"
        assert all(browser.REFUSED not in n for n in notes)


async def test_yours_row_url_is_pinned_to_its_own_repo_and_id(monkeypatch):
    """A YOURS row whose link names another repo or PR is refused, by o and by shift+click."""
    calls = Counter()
    runner = Runner()
    monkeypatch.setattr(app_module, "run", runner)
    items = [
        ReviewItem(MINE, "repo-b", 61, "Tidy the export job", f"{PR}61", UPDATED, others_open=1, authored=True),
        ReviewItem(MINE, "repo-b", 62, "Split the poller", f"{PR_B}63", UPDATED, changes_requested=True,
                   authored=True),
    ]
    app = GlanceApp(config6(), sources=sources6(calls, reviews=FakeReviews(calls, items)))
    notes: list[str] = []
    async with app.run_test(size=(140, 40)) as pilot:
        app.notify = lambda message, **kw: notes.append(str(message))
        await settle(pilot, lambda: "#62" in body(app, "reviews"))
        app.panel("reviews").focus()
        await pilot.press("o")
        await settle(pilot, lambda: notes)
        await pilot.click("#reviews", offset=(4, 3), shift=True)
        await settle(pilot, lambda: len(notes) == 2)
        await pilot.pause(0.05)
    assert runner.calls == []
    assert notes == [browser.REFUSED, browser.REFUSED]


# ---- final review: the title flags real failures only; a recovered engine refreshes its totals; same id, two repos


@pytest.mark.parametrize("error,flagged", [
    ("docker: not running", False),
    ("podman machine stopped", False),
    ("podman: not running", False),
    ("docker not installed", False),
    ("podman not installed", False),
    ("docker exited 1", True),
    ("docker exited 3", True),
    ("docker timed out", True),
    ("docker not runnable", True),
    ("docker: no permission", True),
    ("podman exited 125", True),
])
async def test_containers_title_flags_only_real_engine_failures(error, flagged):
    calls = Counter()
    engine = error.split(":")[0].split()[0]

    async def lists() -> list[EngineList]:
        calls["containers"] += 1
        if engine == "docker":
            return [EngineList("podman", [web_container()], None), EngineList("docker", [], error)]
        return [EngineList("podman", [], error), EngineList("docker", [db_container()], None)]

    app = GlanceApp(config(), sources=sources(calls, containers=lists))
    async with app.run_test(size=(140, 40)) as pilot:
        await settle(pilot, lambda: calls["containers"] >= 1 and calls["disk"] >= 1
                     and ("web-container" in body(app, "containers") or " db" in body(app, "containers")))
        assert ("⚠" in app.panel("containers").title_text.plain) is flagged


def test_engine_off_names_the_off_states():
    from glance.sources.containers import (
        DOCKER_NOT_RUNNING, PODMAN_NOT_RUNNING, PODMAN_STOPPED, engine_off,
    )

    assert (DOCKER_NOT_RUNNING, PODMAN_NOT_RUNNING, PODMAN_STOPPED) == (
        "docker: not running", "podman: not running", "podman machine stopped",
    )
    assert all(engine_off(e) for e in (DOCKER_NOT_RUNNING, PODMAN_NOT_RUNNING, PODMAN_STOPPED, "docker not installed"))
    assert not any(engine_off(e) for e in (None, "", "docker exited 1", "docker: no permission", "boom"))


async def test_engine_recovering_wakes_disk_and_stats_pollers():
    calls = Counter()
    state = {"docker": "docker: not running"}

    async def lists() -> list[EngineList]:
        calls["containers"] += 1
        docker = [] if state["docker"] else [db_container()]
        return [EngineList("podman", [web_container()], None), EngineList("docker", docker, state["docker"])]

    app = GlanceApp(config(), sources=sources(calls, containers=lists))
    async with app.run_test(size=(140, 40)) as pilot:
        await settle(pilot, loaded(app, calls))
        await pilot.pause(0.05)
        assert (calls["disk"], calls["stats"]) == (1, 1)
        # Still down: a new list does not wake the slower pollers.
        app._wake("containers", force=True)
        await settle(pilot, lambda: calls["containers"] == 2)
        await pilot.pause(0.05)
        assert (calls["disk"], calls["stats"]) == (1, 1)
        # Docker comes back: the disk and stats pollers run now, long before their intervals.
        state["docker"] = None
        app._wake("containers", force=True)
        await settle(pilot, lambda: calls["containers"] == 3 and calls["disk"] == 2 and calls["stats"] == 2)
        # Up and staying up: no further wakes.
        app._wake("containers", force=True)
        await settle(pilot, lambda: calls["containers"] == 4)
        await pilot.pause(0.05)
        assert (calls["disk"], calls["stats"]) == (2, 2)


async def test_same_pr_id_in_two_repos_opens_each_rows_own_url(monkeypatch):
    calls = Counter()
    runner = Runner()
    monkeypatch.setattr(app_module, "run", runner)
    items = [
        ReviewItem(REVIEW, "repo-b", 7, "Add export button", f"{PR_B}7", UPDATED),
        ReviewItem(MINE, "repo-a", 7, "Tidy the export job", f"{PR}7", UPDATED, others_open=1, authored=True),
    ]
    app = GlanceApp(config6(), sources=sources6(calls, reviews=FakeReviews(calls, items)))
    notes: list[str] = []
    async with app.run_test(size=(140, 40)) as pilot:
        app.notify = lambda message, **kw: notes.append(str(message))
        await settle(pilot, lambda: body(app, "reviews").count("#7") == 2
                     and "web-container" in body(app, "containers"))
        # o on each row
        app.panel("reviews").focus()
        assert app._review_sel == ("repo-b", 7)
        await pilot.press("o")
        await settle(pilot, lambda: len(runner.calls) == 1)
        await pilot.press("down")
        assert app._review_sel == ("repo-a", 7)
        await pilot.press("o")
        await settle(pilot, lambda: len(runner.calls) == 2)
        # shift+click on each row
        await pilot.click("#reviews", offset=(4, 2), shift=True)
        await settle(pilot, lambda: len(runner.calls) == 3)
        await pilot.click("#reviews", offset=(4, 3), shift=True)
        await settle(pilot, lambda: len(runner.calls) == 4)
        # double-click on each row
        await pilot.double_click("#reviews", offset=(4, 2))
        await settle(pilot, lambda: len(runner.calls) == 5)
        await pilot.double_click("#reviews", offset=(4, 3))
        await settle(pilot, lambda: len(runner.calls) == 6)
    assert [c[-1] for c in runner.calls] == [f"{PR_B}7", f"{PR}7"] * 3
    assert all(browser.REFUSED not in n for n in notes)


# ---- sprint sort / group by repo / time in status


class AgedSprint(FakeSprint):
    async def fetch(self) -> SprintView:
        self.calls["jira"] += 1
        now = datetime.now(timezone.utc)
        sprint = Sprint(1, "Sprint 42", "active", now + timedelta(days=3))

        def it(key, status, category, days):
            return Issue(key, "summary", status, category, "Story", None, None, (sprint,),
                         since=now - timedelta(days=days))

        issues = [it("DEMO-1", "In Progress", "indeterminate", 1), it("DEMO-2", "To Do", "new", 2),
                  it("DEMO-3", "In Progress", "indeterminate", 5)]
        return SprintView([SprintGroup(sprint, issues, {"new": 1, "indeterminate": 2, "done": 0}, None, None)])


def sprint_sources(calls: Counter) -> Sources:
    srcs = sources(calls, sprint=AgedSprint(calls), client=FakeClient())

    async def branches() -> dict[str, list[str]]:
        calls["branches"] += 1
        return {"/repos/web": ["DEMO-1-x"], "/repos/api": ["demo-3-fix"]}

    srcs.branches = branches
    return srcs


def sprint_rows(app: GlanceApp) -> list[str]:
    return [line.split()[0] for line in body(app, "sprint").split("\n") if line.startswith("DEMO-")]


async def test_sprint_default_order_and_s_g_keys():
    calls = Counter()
    app = GlanceApp(config(JIRA), sources=sprint_sources(calls))
    async with app.run_test(size=(140, 40)) as pilot:
        await settle(pilot, lambda: calls["branches"] and "api" in body(app, "sprint"))
        assert sprint_rows(app) == ["DEMO-2", "DEMO-3", "DEMO-1"]
        assert app._selected == "DEMO-2"
        await pilot.press("right", "right")  # status -> age -> repo
        await pilot.pause()
        assert sprint_rows(app) == ["DEMO-3", "DEMO-1", "DEMO-2"]
        assert "sort repo ▲" in app.panel("sprint").title_text.plain
        await pilot.press("g")
        await pilot.pause()
        plain = body(app, "sprint").split("\n")
        assert plain.index("api · 1") < plain.index("web · 1") < plain.index("unmapped: DEMO · 1")
        assert "by repo" in app.panel("sprint").title_text.plain
        await pilot.press("left", "left")
        await pilot.press("g")
        await pilot.pause()
        assert "sort" not in app.panel("sprint").title_text.plain
        assert "by repo" not in app.panel("sprint").title_text.plain


async def test_sprint_arrows_follow_display_order():
    calls = Counter()
    app = GlanceApp(config(JIRA), sources=sprint_sources(calls))
    async with app.run_test(size=(140, 40)) as pilot:
        await settle(pilot, lambda: calls["branches"] and "api" in body(app, "sprint"))
        await pilot.press("down")
        assert app._selected == "DEMO-3"
        await pilot.press("right", "right")  # sorted by repo: DEMO-3, DEMO-1, DEMO-2
        await pilot.press("down")
        assert app._selected == "DEMO-1"


async def test_sprint_keys_only_act_with_sprint_focused():
    calls = Counter()
    app = GlanceApp(config(JIRA), sources=sprint_sources(calls))
    async with app.run_test(size=(140, 40)) as pilot:
        await settle(pilot, lambda: "DEMO-1" in body(app, "sprint"))
        app.panel("sessions").focus()
        await pilot.pause()
        await pilot.press("s", "right")
        await pilot.press("g")
        await pilot.pause()
        assert app._sorts["sprint"] == Sort("status") and app._sprint_by_repo is False


# ---- worktrees panel: a selected repo


def reversed_lines(text) -> list[int]:
    """Indexes of the body lines that carry a reverse style."""
    return [i for i, line in enumerate(text.split("\n", allow_blank=True))
            if any("reverse" in str(span.style) for span in line.spans)]


def trees_loaded(app: GlanceApp, calls: Counter):
    return lambda: calls["fast"] >= 1 and calls["full"] >= 1 and "tools" in body(app, "worktrees")


def wrapped_trees(calls: Counter, scan) -> Sources:
    """sources() whose worktrees scan runs through `scan(untracked, original)`."""
    srcs = sources(calls)
    original = srcs.worktrees

    async def worktrees(untracked: bool) -> list[RepoTrees]:
        return await scan(untracked, original)

    srcs.worktrees = worktrees
    return srcs


async def focus_trees(pilot, app: GlanceApp) -> None:
    app.panel("worktrees").focus()
    await pilot.pause()


async def test_tree_selection_moves_between_repos():
    calls = Counter()
    app = GlanceApp(config(), sources=sources(calls))
    async with app.run_test(size=(140, 40)) as pilot:
        await settle(pilot, trees_loaded(app, calls))
        assert app._tree_sel == "/repos/shop"
        await focus_trees(pilot, app)
        await pilot.press("down")
        assert app._tree_sel == "/repos/tools"
        assert app.selected_repo().repo == "/repos/tools"
        await pilot.press("down")
        assert app._tree_sel == "/repos/tools"
        await pilot.press("up")
        assert app._tree_sel == "/repos/shop"


async def test_tree_selection_survives_refresh():
    calls = Counter()
    app = GlanceApp(config(), sources=sources(calls))
    async with app.run_test(size=(140, 40)) as pilot:
        await settle(pilot, trees_loaded(app, calls))
        await focus_trees(pilot, app)
        await pilot.press("down")
        app._wake("trees_full", force=True)
        await settle(pilot, lambda: calls["full"] == 2)
        await pilot.pause()
        assert app._tree_sel == "/repos/tools"


async def test_tree_selection_resets_when_repo_gone():
    calls = Counter()

    async def scan(untracked: bool, original) -> list[RepoTrees]:
        repos = await original(untracked)
        return repos if calls["full"] < 2 else repos[:1]

    app = GlanceApp(config(), sources=wrapped_trees(calls, scan))
    async with app.run_test(size=(140, 40)) as pilot:
        await settle(pilot, trees_loaded(app, calls))
        await focus_trees(pilot, app)
        await pilot.press("down")
        assert app._tree_sel == "/repos/tools"
        app._wake("trees_full", force=True)
        await settle(pilot, lambda: "tools" not in body(app, "worktrees"))
        assert app._tree_sel == "/repos/shop"
        assert app.selected_repo().repo == "/repos/shop"


async def test_tree_selected_header_highlighted_only_when_focused():
    calls = Counter()
    app = GlanceApp(config(), sources=sources(calls))
    async with app.run_test(size=(140, 40)) as pilot:
        await settle(pilot, trees_loaded(app, calls))
        assert reversed_lines(app.panel("worktrees").body_text) == []
        await focus_trees(pilot, app)
        lines = body(app, "worktrees").split("\n")
        assert [lines[i] for i in reversed_lines(app.panel("worktrees").body_text)] == ["shop"]
        await pilot.press("down")
        await pilot.pause()
        lines = body(app, "worktrees").split("\n")
        assert [lines[i] for i in reversed_lines(app.panel("worktrees").body_text)] == ["tools"]
        app.panel("sessions").focus()
        await pilot.pause()
        assert reversed_lines(app.panel("worktrees").body_text) == []


@pytest.mark.parametrize("failing", [False, True])
async def test_tree_scroll_target_is_the_highlighted_header(failing, monkeypatch):
    """The line move_selection scrolls to is the line worktrees_body reverses, with or without an error line."""
    calls = Counter()
    scrolled: list[int] = []
    monkeypatch.setattr(GlanceApp, "_scroll_into_view", staticmethod(lambda widget, line: scrolled.append(line)))

    async def scan(untracked: bool, original) -> list[RepoTrees]:
        if failing and calls["full"] >= 1 and untracked:
            calls["full"] += 1
            raise SourceError("scan failed")
        return await original(untracked)

    app = GlanceApp(config(), sources=wrapped_trees(calls, scan))
    async with app.run_test(size=(140, 40)) as pilot:
        await settle(pilot, trees_loaded(app, calls))
        if failing:
            app._wake("trees_full", force=True)
            await settle(pilot, lambda: app._trees().error is not None)
        await focus_trees(pilot, app)
        scrolled.clear()
        await pilot.press("down")
        await pilot.pause()
        assert app._tree_sel == "/repos/tools"
        # The column header is line 0 (line 1 under a reason).
        assert scrolled == reversed_lines(app.panel("worktrees").body_text) == [5 if failing else 4]


async def test_tree_git_keys_reach_the_app_only_on_worktrees(monkeypatch):
    calls = Counter()
    seen: list[str] = []
    monkeypatch.setattr(GlanceApp, "action_git", lambda self, kind: seen.append(kind))
    app = GlanceApp(config(), sources=sources(calls))
    async with app.run_test(size=(140, 40)) as pilot:
        await settle(pilot, trees_loaded(app, calls))
        app.panel("sessions").focus()
        await pilot.pause()
        for key in ("c", "p", "P"):
            await pilot.press(key)
        await pilot.pause()
        assert seen == []
        await focus_trees(pilot, app)
        for key in ("c", "p", "P", "g"):
            await pilot.press(key)
        await pilot.pause()
        assert seen == ["checkout", "pull", "push", "clean"]


# ---- worktrees panel: git actions on the selected repo

# Imports for this section stay here, local to it, so the file's top (shared with the sprint tests) is untouched.
from dataclasses import replace  # noqa: E402

from glance.gitmodals import BranchPicker, ConfirmScreen, DirtyChoiceScreen, ErrorScreen  # noqa: E402
from glance.run import Completed  # noqa: E402

FOR_EACH = ("for-each-ref", "--format=%(refname)", "refs/heads", "refs/remotes")
STATUS = ("status", "--porcelain=v2", "-uno")
SWITCH = ("switch", "--", "feat-y")
STASH = ("stash", "push", "-m", "glance: before switching to feat-y")
RESET = ("reset", "--hard")
PULL = ("pull", "--ff-only")
FETCH = ("fetch", "--prune")
DIRTY = ("1 .M N... 100644 100644 100644 aaa bbb src/a.py\n"
         "1 M. N... 100644 100644 100644 ccc ddd src/b.py\n")


def ok(stdout: str = "", stderr: str = "") -> Completed:
    return Completed(0, stdout, stderr)


class FakeGit:
    """A git runner for the app: maps an argv tail (after `git -C <path>`) to a Completed; records every call.

    An unknown tail fails like git would, so a stray call shows up in `tails` and in an error screen. A tail in
    `gates` waits on its event first. A list of Completed is served in order, its last one repeating.
    """

    def __init__(self, responses: dict[tuple[str, ...], Completed | list[Completed]] | None = None):
        self.responses = dict(responses or {})
        self.gates: dict[tuple[str, ...], asyncio.Event] = {}
        self.calls: list[tuple[list[str], float, dict]] = []

    def tails(self) -> list[tuple[str, ...]]:
        return [tuple(argv[3:]) for argv, _, _ in self.calls]

    def paths(self) -> set[str]:
        return {argv[2] for argv, _, _ in self.calls}

    async def __call__(self, argv: list[str], timeout: float, **kwargs) -> Completed:
        self.calls.append((list(argv), timeout, kwargs))
        tail = tuple(argv[3:])
        if tail in self.gates:
            await self.gates[tail].wait()
        result = self.responses.get(tail, Completed(1, "", f"unexpected git call: {list(tail)}"))
        if isinstance(result, list):
            return result.pop(0) if len(result) > 1 else result[0]
        return result


def git_app(calls: Counter, fake: FakeGit | None, srcs: Sources | None = None, jira=None) -> tuple[GlanceApp, list]:
    srcs = srcs or sources(calls)
    srcs.git = fake
    app = GlanceApp(config(jira), sources=srcs)
    notes: list[str] = []
    app.notify = lambda message, **kw: notes.append(str(message))
    return app, notes


def checkout_git(status: str = DIRTY) -> FakeGit:
    return FakeGit({
        FOR_EACH: ok("refs/heads/feat-y\nrefs/heads/main\nrefs/remotes/origin/main\n"),
        STATUS: ok(status),
        SWITCH: ok(stderr="Switched to branch 'feat-y'\n"),
        STASH: ok("Saved working directory and index state On main: glance: before switching to feat-y\n"),
        RESET: ok("HEAD is now at abc fix\n"),
    })


def idle(app: GlanceApp):
    return lambda: app._action_running is None


async def start_checkout(pilot, app: GlanceApp, calls: Counter) -> None:
    await settle(pilot, trees_loaded(app, calls))
    await focus_trees(pilot, app)
    await pilot.press("c")
    await settle(pilot, lambda: isinstance(app.screen, BranchPicker))
    await pilot.press("enter")  # the first branch: feat-y


async def test_git_unavailable_without_runner():
    calls = Counter()
    app, notes = git_app(calls, None)
    async with app.run_test(size=(140, 40)) as pilot:
        await settle(pilot, trees_loaded(app, calls))
        await focus_trees(pilot, app)
        await pilot.press("p")
        await pilot.pause()
        assert notes == ["git actions unavailable"]


async def test_git_needs_a_selected_repo():
    calls = Counter()
    fake = FakeGit()
    app, notes = git_app(calls, fake)
    async with app.run_test(size=(140, 40)) as pilot:
        await settle(pilot, trees_loaded(app, calls))
        app._tree_sel = None
        app.action_git("pull")
        await pilot.pause()
        assert notes == ["select a repo first"] and fake.calls == []


async def test_pull_runs_on_selected_repo_and_wakes():
    calls = Counter()
    fake = FakeGit({PULL: ok("Updating abc..def\nFast-forward\n src/a.py | 2 +-\n")})
    app, notes = git_app(calls, fake)
    async with app.run_test(size=(140, 40)) as pilot:
        await settle(pilot, trees_loaded(app, calls))
        await focus_trees(pilot, app)
        await pilot.press("p")
        await settle(pilot, lambda: calls["full"] >= 2)
        assert fake.tails() == [PULL] and fake.paths() == {"/repos/shop"}
        assert notes == ["pulling shop…", "shop: src/a.py | 2 +-"]
        assert app._action_running is None


async def test_pull_on_the_second_repo_uses_its_path():
    calls = Counter()
    fake = FakeGit({PULL: ok("Already up to date.\n")})
    app, notes = git_app(calls, fake)
    async with app.run_test(size=(140, 40)) as pilot:
        await settle(pilot, trees_loaded(app, calls))
        await focus_trees(pilot, app)
        await pilot.press("down")
        await pilot.press("p")
        await settle(pilot, lambda: "tools: Already up to date." in notes)
        assert fake.paths() == {"/repos/tools"}


def push_git() -> FakeGit:
    return FakeGit({
        ("symbolic-ref", "--quiet", "--short", "HEAD"): ok("main\n"),
        ("config", "--get", "branch.main.remote"): ok("origin\n"),
        ("config", "--get", "branch.main.merge"): ok("refs/heads/main\n"),
        ("rev-list", "--count", "@{u}..HEAD"): ok("2\n"),
        ("push", "origin", "--", "main:main"): ok(stderr="To example.com:repo-a.git\n   abc..def  main -> main\n"),
    })


async def test_push_confirm_yes_pushes_no_cancels():
    calls = Counter()
    fake = push_git()
    app, notes = git_app(calls, fake)
    async with app.run_test(size=(140, 40)) as pilot:
        await settle(pilot, trees_loaded(app, calls))
        await focus_trees(pilot, app)
        await pilot.press("P")
        await settle(pilot, lambda: isinstance(app.screen, ConfirmScreen))
        assert app.screen._title == "push"
        assert app.screen._body == "push main → origin/main (2 commits)\n\ngit push origin -- main:main"
        assert app.screen._enter_confirms is True
        await pilot.press("n")
        await settle(pilot, idle(app))
        assert all(t[0] != "push" for t in fake.tails())
        assert notes == ["cancelled"]
        assert calls["full"] == 1  # a cancel wakes nothing
        await pilot.press("P")
        await settle(pilot, lambda: isinstance(app.screen, ConfirmScreen))
        await pilot.press("y")
        await settle(pilot, lambda: calls["full"] >= 2)
        assert fake.tails()[-1] == ("push", "origin", "--", "main:main")
        assert notes[1:] == ["pushing shop…", "shop: abc..def  main -> main"]


async def test_push_same_name_enter_pushes_without_warning():
    calls = Counter()
    fake = push_git()
    app, notes = git_app(calls, fake)
    async with app.run_test(size=(140, 40)) as pilot:
        await settle(pilot, trees_loaded(app, calls))
        await focus_trees(pilot, app)
        await pilot.press("P")
        await settle(pilot, lambda: isinstance(app.screen, ConfirmScreen))
        assert "warning" not in app.screen._body
        await pilot.press("enter")
        await settle(pilot, idle(app))
        assert fake.tails()[-1] == ("push", "origin", "--", "main:main")


async def test_push_to_differently_named_upstream_warns_and_needs_y():
    """`git switch -c feat-y origin/main` sets feat-y's upstream to main; plain git push refuses that, glance warns."""
    calls = Counter()
    fake = FakeGit({
        ("symbolic-ref", "--quiet", "--short", "HEAD"): ok("feat-y\n"),
        ("config", "--get", "branch.feat-y.remote"): ok("origin\n"),
        ("config", "--get", "branch.feat-y.merge"): ok("refs/heads/main\n"),
        ("rev-list", "--count", "@{u}..HEAD"): ok("1\n"),
        ("push", "origin", "--", "feat-y:main"): ok(stderr="   abc..def  feat-y -> main\n"),
    })
    app, notes = git_app(calls, fake)
    async with app.run_test(size=(140, 40)) as pilot:
        await settle(pilot, trees_loaded(app, calls))
        await focus_trees(pilot, app)
        await pilot.press("P")
        await settle(pilot, lambda: isinstance(app.screen, ConfirmScreen))
        assert app.screen._body.split("\n")[0] == (
            "warning: upstream is origin/main, not origin/feat-y. plain git push would refuse this."
        )
        assert app.screen._body.endswith("push feat-y → origin/main (1 commit)\n\ngit push origin -- feat-y:main")
        await pilot.press("enter")
        await settle(pilot, idle(app))
        assert all(t[0] != "push" for t in fake.tails())
        assert notes == ["cancelled"]
        await pilot.press("P")
        await settle(pilot, lambda: isinstance(app.screen, ConfirmScreen))
        await pilot.press("y")
        await settle(pilot, idle(app))
        assert fake.tails()[-1] == ("push", "origin", "--", "feat-y:main")


async def test_push_confirm_shows_set_upstream():
    calls = Counter()
    fake = FakeGit({
        ("symbolic-ref", "--quiet", "--short", "HEAD"): ok("feat-y\n"),
        ("config", "--get", "branch.feat-y.remote"): Completed(1, "", ""),
        ("config", "--get", "branch.feat-y.merge"): Completed(1, "", ""),
        ("remote",): ok("origin\n"),
    })
    app, notes = git_app(calls, fake)
    async with app.run_test(size=(140, 40)) as pilot:
        await settle(pilot, trees_loaded(app, calls))
        await focus_trees(pilot, app)
        await pilot.press("P")
        await settle(pilot, lambda: isinstance(app.screen, ConfirmScreen))
        assert app.screen._body.endswith("\n\ngit push -u origin -- feat-y:feat-y")
        await pilot.press("escape")
        await settle(pilot, idle(app))


async def test_checkout_dirty_carry_switches():
    calls = Counter()
    fake = checkout_git()
    app, notes = git_app(calls, fake)
    async with app.run_test(size=(140, 40)) as pilot:
        await start_checkout(pilot, app, calls)
        await settle(pilot, lambda: isinstance(app.screen, DirtyChoiceScreen))
        assert app.screen._files == ["src/a.py", "src/b.py"] and app.screen._branch == "feat-y"
        await pilot.press("c")
        await settle(pilot, lambda: calls["full"] >= 2)
        assert fake.tails() == [FOR_EACH, STATUS, SWITCH]
        assert notes == ["switching shop to feat-y…", "shop: Switched to branch 'feat-y'"]


async def test_checkout_dirty_stash_then_switch():
    calls = Counter()
    fake = checkout_git()
    app, notes = git_app(calls, fake)
    async with app.run_test(size=(140, 40)) as pilot:
        await start_checkout(pilot, app, calls)
        await settle(pilot, lambda: isinstance(app.screen, DirtyChoiceScreen))
        await pilot.press("s")
        await settle(pilot, idle(app))
        assert fake.tails() == [FOR_EACH, STATUS, STASH, SWITCH]
        assert notes[-1] == "shop: Switched to branch 'feat-y' · stashed: glance: before switching to feat-y"


async def test_checkout_dirty_reset_needs_second_y():
    calls = Counter()
    fake = checkout_git()
    app, notes = git_app(calls, fake)
    async with app.run_test(size=(140, 40)) as pilot:
        await start_checkout(pilot, app, calls)
        await settle(pilot, lambda: isinstance(app.screen, DirtyChoiceScreen))
        await pilot.press("x")
        await settle(pilot, lambda: isinstance(app.screen, ConfirmScreen))
        assert app.screen._title == "discard changes"
        assert app.screen._body == ("discard changes to these 2 files? This cannot be undone.\n\n"
                                    "src/a.py\nsrc/b.py")
        assert app.screen._enter_confirms is False
        await pilot.press("enter")
        await settle(pilot, idle(app))
        assert fake.tails() == [FOR_EACH, STATUS]
        assert notes == ["cancelled"]
        assert calls["full"] == 1

        await pilot.press("c")
        await settle(pilot, lambda: isinstance(app.screen, BranchPicker))
        await pilot.press("enter")
        await settle(pilot, lambda: isinstance(app.screen, DirtyChoiceScreen))
        await pilot.press("x")
        await settle(pilot, lambda: isinstance(app.screen, ConfirmScreen))
        await pilot.press("y")
        await settle(pilot, idle(app))
        assert fake.tails()[2:] == [FOR_EACH, STATUS, STATUS, RESET, SWITCH]


async def test_checkout_dirty_cancel_runs_nothing():
    calls = Counter()
    fake = checkout_git()
    app, notes = git_app(calls, fake)
    async with app.run_test(size=(140, 40)) as pilot:
        await start_checkout(pilot, app, calls)
        await settle(pilot, lambda: isinstance(app.screen, DirtyChoiceScreen))
        await pilot.press("n")
        await settle(pilot, idle(app))
        assert fake.tails() == [FOR_EACH, STATUS]
        assert notes == ["cancelled"]
        assert calls["full"] == 1


async def test_checkout_reset_refuses_when_changes_changed():
    """The file list was shown before two human-paced modals; reset --hard only discards exactly that list."""
    calls = Counter()
    fake = checkout_git()
    fake.responses[STATUS] = [ok(DIRTY), ok(DIRTY + "1 .M N... 100644 100644 100644 eee fff src/c.py\n")]
    app, notes = git_app(calls, fake)
    async with app.run_test(size=(140, 40)) as pilot:
        await start_checkout(pilot, app, calls)
        await settle(pilot, lambda: isinstance(app.screen, DirtyChoiceScreen))
        await pilot.press("x")
        await settle(pilot, lambda: isinstance(app.screen, ConfirmScreen))
        await pilot.press("y")
        await settle(pilot, lambda: isinstance(app.screen, ErrorScreen))
        assert app.screen._title == "checkout failed"
        assert app.screen._text == ("the uncommitted changes changed while you were deciding; nothing was discarded. "
                                    "Try again.")
        await settle(pilot, idle(app))
        assert fake.tails() == [FOR_EACH, STATUS, STATUS]


async def test_checkout_switch_failure_after_stash_names_the_stash():
    calls = Counter()
    fake = checkout_git()
    fake.responses[SWITCH] = Completed(1, "", "fatal: invalid reference: feat-y\n")
    app, notes = git_app(calls, fake)
    async with app.run_test(size=(140, 40)) as pilot:
        await start_checkout(pilot, app, calls)
        await settle(pilot, lambda: isinstance(app.screen, DirtyChoiceScreen))
        await pilot.press("s")
        await settle(pilot, lambda: isinstance(app.screen, ErrorScreen))
        assert app.screen._title == "checkout failed"
        assert app.screen._text == (
            "fatal: invalid reference: feat-y\n\nyour changes were stashed as \"glance: before switching to feat-y\" "
            "(see git stash list); they are not lost."
        )
        await settle(pilot, idle(app))
        assert fake.tails() == [FOR_EACH, STATUS, STASH, SWITCH]


async def test_checkout_picker_escape_runs_nothing():
    calls = Counter()
    fake = checkout_git()
    app, notes = git_app(calls, fake)
    async with app.run_test(size=(140, 40)) as pilot:
        await settle(pilot, trees_loaded(app, calls))
        await focus_trees(pilot, app)
        await pilot.press("c")
        await settle(pilot, lambda: isinstance(app.screen, BranchPicker))
        assert app.screen._choices[0].name == "feat-y"
        await pilot.press("escape")
        await settle(pilot, idle(app))
        assert fake.tails() == [FOR_EACH]


async def test_checkout_stash_failure_skips_switch():
    calls = Counter()
    fake = checkout_git()
    fake.responses[STASH] = Completed(1, "", "error: could not write index\n")
    app, notes = git_app(calls, fake)
    async with app.run_test(size=(140, 40)) as pilot:
        await start_checkout(pilot, app, calls)
        await settle(pilot, lambda: isinstance(app.screen, DirtyChoiceScreen))
        await pilot.press("s")
        await settle(pilot, lambda: isinstance(app.screen, ErrorScreen))
        assert app.screen._title == "checkout failed"
        assert app.screen._text == "error: could not write index"
        await settle(pilot, idle(app))
        assert SWITCH not in fake.tails()
        await settle(pilot, lambda: calls["full"] >= 2)  # a failed mutation still wakes the scan


async def test_checkout_reset_failure_skips_switch():
    calls = Counter()
    fake = checkout_git()
    fake.responses[RESET] = Completed(128, "", "fatal: Unable to create index.lock\n")
    app, notes = git_app(calls, fake)
    async with app.run_test(size=(140, 40)) as pilot:
        await start_checkout(pilot, app, calls)
        await settle(pilot, lambda: isinstance(app.screen, DirtyChoiceScreen))
        await pilot.press("x")
        await settle(pilot, lambda: isinstance(app.screen, ConfirmScreen))
        await pilot.press("y")
        await settle(pilot, lambda: isinstance(app.screen, ErrorScreen))
        assert app.screen._title == "checkout failed"
        assert app.screen._text == "fatal: Unable to create index.lock"
        await settle(pilot, idle(app))
        assert fake.tails() == [FOR_EACH, STATUS, STATUS, RESET]


async def test_checkout_discard_confirm_escape_resets_nothing():
    calls = Counter()
    fake = checkout_git()
    app, notes = git_app(calls, fake)
    async with app.run_test(size=(140, 40)) as pilot:
        await start_checkout(pilot, app, calls)
        await settle(pilot, lambda: isinstance(app.screen, DirtyChoiceScreen))
        await pilot.press("x")
        await settle(pilot, lambda: isinstance(app.screen, ConfirmScreen))
        await pilot.press("escape")
        await settle(pilot, idle(app))
        assert fake.tails() == [FOR_EACH, STATUS]
        assert notes == ["cancelled"]
        assert calls["full"] == 1


async def test_checkout_clean_tree_skips_choice():
    calls = Counter()
    fake = checkout_git(status="")
    app, notes = git_app(calls, fake)
    async with app.run_test(size=(140, 40)) as pilot:
        await start_checkout(pilot, app, calls)
        await settle(pilot, idle(app))
        assert fake.tails() == [FOR_EACH, STATUS, SWITCH]
        assert not isinstance(app.screen, DirtyChoiceScreen)


async def test_bare_main_checkout_errors_for_checkout_and_pull_and_runs_nothing():
    calls = Counter()

    async def scan(untracked: bool, original) -> list[RepoTrees]:
        repos = await original(untracked)
        main = repos[0].rows[0]
        bare = replace(main, tree=replace(main.tree, bare=True))
        return [replace(repos[0], rows=[bare, *repos[0].rows[1:]]), *repos[1:]]

    fake = checkout_git()
    app, notes = git_app(calls, fake, srcs=wrapped_trees(calls, scan))
    async with app.run_test(size=(140, 40)) as pilot:
        await settle(pilot, trees_loaded(app, calls))
        await focus_trees(pilot, app)
        await pilot.press("c")
        await settle(pilot, lambda: isinstance(app.screen, ErrorScreen))
        assert app.screen._text == "shop: bare repo"
        await settle(pilot, idle(app))
        await pilot.press("escape")
        await focus_trees(pilot, app)
        await pilot.press("p")
        await settle(pilot, lambda: isinstance(app.screen, ErrorScreen))
        await settle(pilot, idle(app))
        assert not any(n.startswith("pulling") for n in notes)
        assert fake.calls == []


GONE_REFS = ("refs/heads/main\0\0\n"
             "refs/heads/old-x\0refs/remotes/origin/old-x\0[gone]\n"
             "refs/heads/old-z\0refs/remotes/origin/old-z\0[gone]\n"
             "refs/heads/feat/x\0refs/remotes/origin/feat/x\0[gone]\n")
WORKTREES = (f"worktree /repos/shop\nHEAD abc\nbranch refs/heads/main\n\n"
             f"worktree {TREE}\nHEAD def\nbranch refs/heads/feat/x\n")


def clean_git(refs: str = GONE_REFS) -> FakeGit:
    return FakeGit({
        FETCH: ok(),
        ("for-each-ref", "--format=%(refname)%00%(upstream)%00%(upstream:track)", "refs/heads"): ok(refs),
        ("worktree", "list", "--porcelain"): ok(WORKTREES),
        ("rev-list", "--count", "refs/heads/old-x", "--not", "--remotes", "--"): ok("3\n"),
        ("log", "-1", "--format=%cs", "refs/heads/old-x", "--"): ok("2026-12-05\n"),
        ("rev-list", "--count", "refs/heads/old-z", "--not", "--remotes", "--"): ok("0\n"),
        ("log", "-1", "--format=%cs", "refs/heads/old-z", "--"): ok("2026-11-01\n"),
        ("branch", "-D", "--", "old-x"): ok("Deleted branch old-x (was abc).\n"),
        ("branch", "-D", "--", "old-z"): ok("Deleted branch old-z (was def).\n"),
    })


async def test_gitclean_lists_risk_lines_and_deletes():
    calls = Counter()
    fake = clean_git()
    app, notes = git_app(calls, fake)
    async with app.run_test(size=(140, 40)) as pilot:
        await settle(pilot, trees_loaded(app, calls))
        await focus_trees(pilot, app)
        await pilot.press("g")
        await settle(pilot, lambda: isinstance(app.screen, ConfirmScreen))
        assert notes[0] == "fetching shop…"
        assert app.screen._title == "gitclean"
        body_text = app.screen._body
        assert "old-x  3 commits on no remote · last commit 2026-12-05" in body_text
        assert "old-z  no unpushed commits · last commit 2026-11-01" in body_text
        assert f"feat/x  skipped: checked out in {TREE}" in body_text
        await pilot.press("y")
        await settle(pilot, idle(app))
        assert fake.tails()[-2:] == [("branch", "-D", "--", "old-x"), ("branch", "-D", "--", "old-z")]
        assert ("branch", "-D", "--", "feat/x") not in fake.tails()
        assert notes[-1] == "deleted 2 branches in shop"
        await settle(pilot, lambda: calls["full"] >= 2)


async def test_gitclean_enter_deletes_nothing():
    calls = Counter()
    fake = clean_git()
    app, notes = git_app(calls, fake)
    async with app.run_test(size=(140, 40)) as pilot:
        await settle(pilot, trees_loaded(app, calls))
        await focus_trees(pilot, app)
        await pilot.press("g")
        await settle(pilot, lambda: isinstance(app.screen, ConfirmScreen))
        await pilot.press("enter")
        await settle(pilot, idle(app))
        assert not isinstance(app.screen, ConfirmScreen)
        assert all(t[0] != "branch" for t in fake.tails())
        assert notes == ["fetching shop…", "cancelled"]


async def test_gitclean_partial_failure_shows_one_error_screen():
    calls = Counter()
    fake = clean_git()
    fake.responses[("branch", "-D", "--", "old-x")] = Completed(1, "", "error: cannot lock ref\n")
    app, notes = git_app(calls, fake)
    async with app.run_test(size=(140, 40)) as pilot:
        await settle(pilot, trees_loaded(app, calls))
        await focus_trees(pilot, app)
        await pilot.press("g")
        await settle(pilot, lambda: isinstance(app.screen, ConfirmScreen))
        await pilot.press("y")
        await settle(pilot, lambda: isinstance(app.screen, ErrorScreen))
        assert app.screen._title == "clean failed"
        assert app.screen._text == "old-x: error: cannot lock ref"
        assert ("branch", "-D", "--", "old-z") in fake.tails()
        assert "deleted 1 branch in shop" in notes


async def test_gitclean_nothing_to_clean_notifies():
    calls = Counter()
    fake = clean_git(refs="refs/heads/main\0\0\nrefs/heads/feat/x\0refs/remotes/origin/feat/x\0[gone]\n")
    app, notes = git_app(calls, fake)
    async with app.run_test(size=(140, 40)) as pilot:
        await settle(pilot, trees_loaded(app, calls))
        await focus_trees(pilot, app)
        await pilot.press("g")
        await settle(pilot, idle(app))
        assert not isinstance(app.screen, ConfirmScreen)
        assert notes[-1] == f"nothing to clean in shop\nfeat/x  skipped: checked out in {TREE}"
        assert all(t[0] != "branch" for t in fake.tails())


async def test_git_failure_shows_error_screen():
    calls = Counter()
    fake = FakeGit({PULL: Completed(1, "", "fatal: Not possible to fast-forward, aborting.\n")})
    app, notes = git_app(calls, fake)
    async with app.run_test(size=(140, 40)) as pilot:
        await settle(pilot, trees_loaded(app, calls))
        await focus_trees(pilot, app)
        await pilot.press("p")
        await settle(pilot, lambda: isinstance(app.screen, ErrorScreen))
        assert app.screen._title == "pull failed"
        assert app.screen._text == "fatal: Not possible to fast-forward, aborting."
        await settle(pilot, lambda: calls["full"] >= 2)


async def test_git_op_busy_refuses_second():
    calls = Counter()
    fake = clean_git()
    gate = asyncio.Event()
    fake.gates[FETCH] = gate
    app, notes = git_app(calls, fake)
    async with app.run_test(size=(140, 40)) as pilot:
        await settle(pilot, trees_loaded(app, calls))
        await focus_trees(pilot, app)
        await pilot.press("g")
        await settle(pilot, lambda: fake.tails() == [FETCH])
        await pilot.press("g")
        await pilot.press("p")
        await pilot.pause()
        assert notes == ["fetching shop…", "busy: shop", "busy: shop"]
        assert fake.tails() == [FETCH]
        gate.set()
        await settle(pilot, lambda: isinstance(app.screen, ConfirmScreen))
        await pilot.press("n")
        await settle(pilot, idle(app))
        assert fake.tails().count(FETCH) == 1


async def test_git_busy_refuses_another_repo_too():
    """One git action app-wide: a modal from one repo can never pop up over another repo's."""
    calls = Counter()
    fake = FakeGit({PULL: ok("Already up to date.\n")})
    gate = asyncio.Event()
    fake.gates[PULL] = gate
    app, notes = git_app(calls, fake)
    async with app.run_test(size=(140, 40)) as pilot:
        await settle(pilot, trees_loaded(app, calls))
        await focus_trees(pilot, app)
        await pilot.press("p")
        await settle(pilot, lambda: len(fake.calls) == 1)
        await pilot.press("down")
        for key in ("c", "p", "P", "g"):
            await pilot.press(key)
        await pilot.pause()
        assert notes == ["pulling shop…"] + ["busy: shop"] * 4
        assert fake.paths() == {"/repos/shop"} and len(fake.calls) == 1
        gate.set()
        await settle(pilot, idle(app))
        await pilot.press("p")
        await settle(pilot, lambda: "tools: Already up to date." in notes)


@pytest.mark.parametrize("with_branches", [False, True])
async def test_git_wakes_branches_only_when_present(with_branches):
    calls = Counter()
    fake = FakeGit({PULL: ok("Already up to date.\n")})
    if with_branches:
        app, notes = git_app(calls, fake, srcs=sprint_sources(calls), jira=JIRA)
    else:
        app, notes = git_app(calls, fake)
    async with app.run_test(size=(140, 40)) as pilot:
        await settle(pilot, trees_loaded(app, calls))
        if with_branches:
            await settle(pilot, lambda: calls["branches"] >= 1)
        assert ("branches" in app._pollers) is with_branches
        await focus_trees(pilot, app)
        await pilot.press("p")
        await settle(pilot, lambda: calls["full"] >= 2)
        if with_branches:
            await settle(pilot, lambda: calls["branches"] >= 2)
        else:
            assert calls["branches"] == 0
        assert not any("internal error" in n for n in notes)


async def test_unexpected_error_in_a_git_action_is_logged_not_raised(monkeypatch):
    calls = Counter()
    fake = FakeGit()
    logged: list[Exception] = []
    monkeypatch.setattr(app_module.debuglog, "log_exception", lambda e: logged.append(e))

    async def boom(runner, path):
        raise RuntimeError("secret detail")

    monkeypatch.setattr(app_module.gitops, "pull", boom)
    app, notes = git_app(calls, fake)
    async with app.run_test(size=(140, 40)) as pilot:
        await settle(pilot, trees_loaded(app, calls))
        await focus_trees(pilot, app)
        await pilot.press("p")
        await settle(pilot, idle(app))
        assert notes[-1] == "internal error: RuntimeError"
        assert [type(e) for e in logged] == [RuntimeError]


def test_sources_default_wires_git_runner():
    srcs = Sources.default(config())
    assert srcs.git is app_module.run


def test_help_lists_git_keys():
    lines = app_module.HELP.split("\n")
    assert "tab  move focus · ↑↓ select a row (sprint, reviews, available)" in lines
    at = next(i for i, line in enumerate(lines) if line.startswith("g  group sprint"))
    assert lines[at + 1] == "↑↓ select a repo · c checkout · p pull · P push · g gitclean (worktrees)"
    assert lines[at + 2] == ("G  clean up merged tickets: wt-serve container, idle session, worktree (worktrees, "
                             "one confirm)")
    assert lines[at + 3] == "↑↓ select a session · enter go to · x kill (sessions)"


# ---- key bar (the focused pane's keys, above the panels)

from textual.widgets import Static  # noqa: E402  (kept with this section)


WORKTREES_BAR = ("worktrees · ↑↓ select repo · c checkout · p pull · P push · g gitclean · G cleanup merged · "
                 "r refresh")
CONTAINERS_BAR = ("containers · ↑↓ select · D down · U up · S restart · b build · B build no-cache · X remove · "
                  "x prune · l logs · e shell · o open · r refresh")


def keybar(app: GlanceApp) -> str:
    return app.query_one("#keybar", Static).render().plain


async def test_keybar_no_focus_then_each_pane():
    calls = Counter()
    app = GlanceApp(config(), sources=sources(calls))
    async with app.run_test(size=(200, 40)) as pilot:
        await settle(pilot, loaded(app, calls))
        app.screen.set_focus(None)
        await settle(pilot, lambda: keybar(app) == "tab to focus a pane")
        for name in GlanceApp.PANELS:
            app.panel(name).focus()
            await settle(pilot, lambda: keybar(app).startswith(f"{name} · "))
        assert keybar(app) == CONTAINERS_BAR
        app.panel("worktrees").focus()
        await settle(pilot, lambda: keybar(app) == WORKTREES_BAR)


async def test_keybar_follows_tab():
    calls = Counter()
    app = GlanceApp(config(), sources=sources(calls))
    async with app.run_test(size=(200, 40)) as pilot:
        await settle(pilot, loaded(app, calls))
        for _ in range(2):
            await pilot.press("tab")
            name = app._focused_panel().panel_name
            await settle(pilot, lambda: keybar(app).startswith(f"{name} · "))


async def test_keybar_follows_zoom():
    calls = Counter()
    app = GlanceApp(config(), sources=sources(calls))
    async with app.run_test(size=(200, 40)) as pilot:
        await settle(pilot, loaded(app, calls))
        await pilot.press("5")
        await settle(pilot, lambda: keybar(app) == WORKTREES_BAR)
        await pilot.press("0")
        panel = app._focused_panel()
        want = "tab to focus a pane" if panel is None else f"{panel.panel_name} · "
        await settle(pilot, lambda: keybar(app).startswith(want))


async def test_keybar_unchanged_under_modal():
    calls = Counter()
    app = GlanceApp(config(), sources=sources(calls))
    async with app.run_test(size=(200, 40)) as pilot:
        await settle(pilot, loaded(app, calls))
        app.panel("worktrees").focus()
        await settle(pilot, lambda: keybar(app) == WORKTREES_BAR)
        app.push_screen(ConfirmScreen("t", "b"))
        await pilot.pause(0.05)
        assert keybar(app) == WORKTREES_BAR
        await pilot.press("escape")
        await settle(pilot, lambda: keybar(app) == WORKTREES_BAR)


async def test_keybar_truncates_on_narrow_terminal():
    calls = Counter()
    app = GlanceApp(config(), sources=sources(calls))
    async with app.run_test(size=(40, 30)) as pilot:
        await settle(pilot, lambda: calls["fast"] >= 1)  # the full loaded() check reads text cropped at 40 columns
        app.panel("worktrees").focus()
        await settle(pilot, lambda: keybar(app).endswith("…"))
        assert len(keybar(app)) <= 40


async def test_keybar_refits_after_resize_under_modal():
    calls = Counter()
    app = GlanceApp(config(), sources=sources(calls))
    async with app.run_test(size=(200, 40)) as pilot:
        await settle(pilot, lambda: calls["fast"] >= 1)
        app.panel("worktrees").focus()
        await settle(pilot, lambda: keybar(app) == WORKTREES_BAR)
        app.push_screen(ConfirmScreen("t", "b"))
        await pilot.pause(0.05)
        await pilot.resize_terminal(40, 30)
        await pilot.pause(0.05)
        await pilot.press("escape")
        await settle(pilot, lambda: keybar(app).endswith("…"))
        assert len(keybar(app)) <= 40


# ---- column headers: clicks and scrolling map past the header line


async def test_click_review_accounts_for_header(monkeypatch):
    calls = Counter()
    runner = Runner()
    monkeypatch.setattr(app_module, "run", runner)
    app = GlanceApp(config6(), sources=sources6(calls))
    async with app.run_test(size=(140, 40)) as pilot:
        await settle(pilot, reviews_loaded(app))
        lines = body(app, "reviews").split("\n")
        assert lines[0].startswith("kind")
        app.click_review(0)  # the header: nothing changes
        assert app._review_index() == 0
        second = next(n for n, line in enumerate(lines) if "#88" in line)
        app.click_review(second)
        assert app._review_index() == 1
        app.click_review(second - 1)
        assert app._review_index() == 0


@pytest.mark.parametrize("name", ["available", "reviews"])
async def test_selection_scroll_accounts_for_header(name, monkeypatch):
    scrolled: list[int] = []
    monkeypatch.setattr(GlanceApp, "_scroll_into_view", staticmethod(lambda widget, line: scrolled.append(line)))
    calls = Counter()
    srcs = sources6(calls, available=ManyAvailable(calls), sprint=FakeSprint(calls),
                    reviews=FakeReviews(calls, _items(*range(1, 31))))
    app = GlanceApp(config6(JIRA), sources=srcs)
    async with app.run_test(size=(140, 40)) as pilot:
        await settle(pilot, lambda: "DEMO-30" in body(app, "available") and "#30" in body(app, "reviews"))
        app.panel(name).focus()
        await pilot.pause()
        scrolled.clear()
        await pilot.press("down")
        await pilot.pause()
        selected = reversed_lines(app.panel(name).body_text)
        assert scrolled == selected == [2]  # header, row 0, row 1


@pytest.mark.parametrize("name, first", [("sprint", "DEMO-1"), ("reviews", "#142"), ("available", "DEMO-7")])
async def test_selection_highlighted_on_focus_before_any_key(name, first):
    """Panel.on_focus redraws before Textual sets has_focus, so the highlight must key off screen focus."""
    calls = Counter()
    app = GlanceApp(config6(JIRA), sources=sources6(calls, available=FakeAvailable(calls), sprint=FakeSprint(calls)))
    async with app.run_test(size=(140, 40)) as pilot:
        await settle(pilot, lambda: all(k in body(app, n) for n, k in
                                        [("sprint", "DEMO-1"), ("reviews", "#142"), ("available", "DEMO-7")]))
        app.panel("sessions").focus()  # sprint holds focus at startup
        await pilot.pause()
        assert reversed_lines(app.panel(name).body_text) == []
        app.panel(name).focus()
        await pilot.pause()
        lines = body(app, name).split("\n")
        assert [first in lines[i] for i in reversed_lines(app.panel(name).body_text)] == [True]
        app.panel("sessions").focus()
        await pilot.pause()
        assert reversed_lines(app.panel(name).body_text) == []


async def test_tree_selection_back_to_first_repo_scrolls_to_the_header(monkeypatch):
    calls = Counter()
    scrolled: list[int] = []
    monkeypatch.setattr(GlanceApp, "_scroll_into_view", staticmethod(lambda widget, line: scrolled.append(line)))
    app = GlanceApp(config(), sources=sources(calls))
    async with app.run_test(size=(140, 40)) as pilot:
        await settle(pilot, trees_loaded(app, calls))
        await focus_trees(pilot, app)
        await pilot.press("down")
        await pilot.pause()
        scrolled.clear()
        await pilot.press("up")
        await pilot.pause()
        assert scrolled == [0]


# ---- sessions pane: selection, enter go to, x kill


import json as _json  # noqa: E402
import signal as _signal  # noqa: E402

THREE_SESSIONS = [
    Session("sess-a", "alpha", "interactive", "busy", "/tmp/a", None, 300),
    Session("sess-b", "beta", "interactive", "idle", "/tmp/b", None, 400),
    Session("sess-c", "nightly", "background", "blocked", "/tmp/c", None, None, "ab12cd34"),
]


class SessionsRunner:
    """Fake runner for session actions: tmux panes, ps and claude agents answer from fixed tables."""

    def __init__(self, live: list[Session]):
        self.calls: list[list[str]] = []
        self.live = live

    async def __call__(self, argv, timeout):
        from glance.run import Completed

        self.calls.append(list(argv))
        if argv[:2] == ["tmux", "list-panes"]:
            return Completed(0, "$0\t@1\t1\t0\t%4\t100\tw\n$0\t@1\t1\t0\t%5\t150\tw\n", "")  # FIELDS
        if argv[:1] == ["ps"]:
            return Completed(0, "300 100\n400 150\n100 1\n150 1\n", "")
        if argv[:2] == ["claude", "agents"]:
            rows = [{"sessionId": s.session_id, "pid": s.pid, "kind": s.kind} for s in self.live]
            return Completed(0, _json.dumps(rows), "")
        return Completed(0, "", "")


def sessions_app(calls: Counter, rows: list[Session] | None = None, monkeypatch=None):
    srcs = sources(calls)
    current = {"rows": list(THREE_SESSIONS if rows is None else rows)}

    async def sessions() -> SessionsView:
        calls["sessions"] += 1
        return SessionsView([SessionRow(s, "—") for s in current["rows"]], None)

    srcs.sessions = sessions
    runner = SessionsRunner(current["rows"])
    srcs.sessionops = runner
    app = GlanceApp(config(), sources=srcs)
    killed: list[tuple[int, int]] = []
    app.kill = lambda pid, sig: killed.append((pid, sig))
    notes: list[str] = []
    return app, runner, killed, notes, current


async def sessions_ready(pilot, app, notes):
    app.notify = lambda message, **kw: notes.append(str(message))
    await settle(pilot, lambda: "nightly" in body(app, "sessions"))
    app.panel("sessions").focus()
    await pilot.pause()


def selected_session_line(app) -> str:
    lines = app.panel("sessions").body_text.split("\n")
    return next(line.plain for line in lines if any("reverse" in str(s.style) for s in line.spans))


async def test_sessions_down_selects_second_row(monkeypatch):
    monkeypatch.setenv("TMUX", "x")
    app, runner, killed, notes, _ = sessions_app(Counter())
    async with app.run_test(size=(140, 40)) as pilot:
        await sessions_ready(pilot, app, notes)
        assert "alpha" in selected_session_line(app)
        await pilot.press("down")
        await pilot.pause()
        assert "beta" in selected_session_line(app)


async def test_session_go_to_switches_pane(monkeypatch):
    monkeypatch.setenv("TMUX", "x")
    app, runner, killed, notes, _ = sessions_app(Counter())
    async with app.run_test(size=(140, 40)) as pilot:
        await sessions_ready(pilot, app, notes)
        await pilot.press("enter")
        await settle(pilot, lambda: notes)
    assert ["tmux", "switch-client", "-t", "%4"] in runner.calls
    assert notes == ["switched to alpha"]
    assert killed == []


async def test_session_kill_confirm_yes_sigterms(monkeypatch):
    monkeypatch.setenv("TMUX", "x")
    calls = Counter()
    app, runner, killed, notes, _ = sessions_app(calls)
    async with app.run_test(size=(140, 40)) as pilot:
        await sessions_ready(pilot, app, notes)
        await pilot.press("down")
        before = calls["sessions"]
        await pilot.press("x")
        await pilot.pause()
        assert killed == []
        await pilot.press("y")
        await settle(pilot, lambda: notes and calls["sessions"] > before)
    assert killed == [(400, _signal.SIGTERM)]
    assert notes == ["sent SIGTERM to beta"]


async def test_session_kill_background_runs_claude_stop(monkeypatch):
    app, runner, killed, notes, _ = sessions_app(Counter())
    async with app.run_test(size=(140, 40)) as pilot:
        await sessions_ready(pilot, app, notes)
        await pilot.press("down", "down", "x", "y")
        await settle(pilot, lambda: notes)
    assert ["claude", "stop", "ab12cd34"] in runner.calls and killed == []
    assert notes == ["stopped nightly"]


async def test_session_kill_enter_does_not_confirm(monkeypatch):
    app, runner, killed, notes, _ = sessions_app(Counter())
    async with app.run_test(size=(140, 40)) as pilot:
        await sessions_ready(pilot, app, notes)
        await pilot.press("x")
        await pilot.pause()
        await pilot.press("enter")  # ConfirmScreen(enter_confirms=False): enter answers no
        await settle(pilot, lambda: notes)
        assert len(app.screen_stack) == 1
    assert killed == [] and notes == ["cancelled"]
    assert not any(c[:2] == ["claude", "agents"] for c in runner.calls)


async def test_session_go_to_outside_tmux(monkeypatch):
    monkeypatch.delenv("TMUX", raising=False)
    app, runner, killed, notes, _ = sessions_app(Counter())
    async with app.run_test(size=(140, 40)) as pilot:
        await sessions_ready(pilot, app, notes)
        await pilot.press("enter")
        await settle(pilot, lambda: notes)
    assert notes == ["not inside tmux: can't switch panes"]
    assert runner.calls == []


async def test_sessions_selection_falls_back_when_session_ends(monkeypatch):
    calls = Counter()
    app, runner, killed, notes, current = sessions_app(calls)
    async with app.run_test(size=(140, 40)) as pilot:
        await sessions_ready(pilot, app, notes)
        await pilot.press("down")
        await pilot.pause()
        assert "beta" in selected_session_line(app)
        current["rows"][:] = [THREE_SESSIONS[0], THREE_SESSIONS[2]]
        before = calls["sessions"]
        app._wake("sessions", force=True)
        await settle(pilot, lambda: calls["sessions"] > before and "beta" not in body(app, "sessions"))
        await pilot.pause()
        assert "alpha" in selected_session_line(app)


async def test_session_keys_with_no_sessions(monkeypatch):
    app, runner, killed, notes, _ = sessions_app(Counter(), rows=[])
    async with app.run_test(size=(140, 40)) as pilot:
        app.notify = lambda message, **kw: notes.append(str(message))
        await settle(pilot, lambda: "no live sessions" in body(app, "sessions"))
        app.panel("sessions").focus()
        await pilot.press("enter", "x")
        await settle(pilot, lambda: len(notes) == 2)
    assert notes == ["no session selected", "no session selected"]
    assert runner.calls == [] and killed == []


async def test_session_action_one_at_a_time(monkeypatch):
    app, runner, killed, notes, _ = sessions_app(Counter())
    async with app.run_test(size=(140, 40)) as pilot:
        await sessions_ready(pilot, app, notes)
        await pilot.press("x")
        await pilot.pause()
        app.action_session("kill")  # a second kill while the first confirm is still open
        await pilot.pause()
        assert notes == ["session action busy"]
        await pilot.press("y")
        await settle(pilot, lambda: len(notes) == 2)
        await pilot.pause()
        assert len(app.screen_stack) == 1
    assert killed == [(300, _signal.SIGTERM)]


# ---- containers pane: compose actions, prune, the action log

import json as _cjson  # noqa: E402

from glance import stacks as stacks_module  # noqa: E402
from glance import containerpeek  # noqa: E402
from glance.containermodals import LevelPicker, LogScreen, LogsScreen, VolumeWarningScreen  # noqa: E402
from glance.dockerops import COMPOSE_ROW, prune_steps  # noqa: E402
from glance.sources.containers import PODMAN_NOT_RUNNING, Stack  # noqa: E402

C_WEB, C_WORKER, C_LOOSE = "a1" * 32, "b2" * 32, "c3" * 32
I_USED, I_DANGLE, I_TOOL = "1" * 64, "4" * 64, "3" * 64


def compose_dir(root: Path, name: str) -> str:
    d = root / name
    d.mkdir()
    (d / "compose.yml").write_text("services: {}\n")
    return str(d)


def shop_ctr(wd: str, name: str, cid: str, service: str, state: str = "running") -> Container:
    return Container(name, "example.com/shop:latest", state, "Up 1h" if state == "running" else "Exited (0)", (),
                     "shop", 1.0, 1.0, "docker", cid, service=service, working_dir=wd,
                     config_files=(f"{wd}/compose.yml",))


def _nd(rows: list[dict]) -> str:
    return "".join(_cjson.dumps(r) + "\n" for r in rows)


def _insp(cid: str, image: str, volumes=(), networks=()) -> dict:
    return {"Id": cid, "Image": "sha256:" + image,
            "Mounts": [{"Type": "volume", "Name": v} for v in volumes],
            "NetworkSettings": {"Networks": {n: {} for n in networks}}}


LISTINGS = {
    ("docker", "ps", "-a", "--no-trunc", "--format", "json"): _nd([
        {"ID": C_WEB, "Names": "shop-web-1", "State": "running", "Image": "example.com/shop:latest"},
        {"ID": C_WORKER, "Names": "shop-worker-1", "State": "exited", "Image": "example.com/shop:latest"},
    ]),
    ("docker", "container", "inspect", "--", C_WEB, C_WORKER): _cjson.dumps([
        _insp(C_WEB, I_USED, ["shop_data"], ["shop_default"]),
        _insp(C_WORKER, I_USED, ["shop_logs"]),
    ]),
    ("docker", "image", "ls", "--no-trunc", "--format", "json"): _nd([
        {"ID": "sha256:" + I_USED, "Repository": "example.com/shop", "Tag": "latest", "Size": "120MB"},
        {"ID": "sha256:" + I_DANGLE, "Repository": "<none>", "Tag": "<none>", "Size": "5MB"},
        {"ID": "sha256:" + I_TOOL, "Repository": "example.com/tool", "Tag": "latest", "Size": "10MB"},
    ]),
    ("docker", "image", "ls", "--filter", "dangling=true", "--no-trunc", "--format", "json"): _nd([
        {"ID": "sha256:" + I_DANGLE, "Repository": "<none>", "Tag": "<none>", "Size": "5MB"},
    ]),
    ("docker", "network", "ls", "--no-trunc", "--format", "json"): _nd(
        [{"Name": n} for n in ("bridge", "shop_default", "unused_net")]),
    ("docker", "system", "df", "--format", "json"): _nd([{"Type": "Build Cache", "Size": "2GB", "Reclaimable": "1.5GB (75%)"}]),
    ("docker", "volume", "ls", "--format", "json"): _nd(
        [{"Name": v, "Labels": ""} for v in ("shop_data", "shop_logs", "orphan_vol")]
        + [{"Name": "cart_db", "Labels": "com.docker.compose.project=cart,com.docker.compose.volume=db"}]),
    ("docker", "system", "df", "-v", "--format", "json"): _cjson.dumps(
        {"Volumes": [{"Name": "orphan_vol", "Size": "20MB"}]}),
}


class ListRunner:
    """The engine runner for prune listings; `image inspect` resolves a tag to its listed id."""

    def __init__(self):
        self.calls: list[list[str]] = []
        self.listings = LISTINGS

    async def __call__(self, argv, timeout, **kw):
        self.calls.append(list(argv))
        if argv[1:3] == ["image", "inspect"]:
            ids = {"example.com/shop:latest": I_USED, "example.com/tool:latest": I_TOOL}
            return Completed(0, "sha256:" + ids.get(argv[-1], argv[-1]) + "\n", "")
        key = tuple(argv)
        if key not in self.listings:
            return Completed(1, "", "unexpected")
        return Completed(0, self.listings[key], "")


class FakeStream:
    """Records (argv, cwd, env), emits scripted lines, returns rc; with `gate` it blocks until released."""

    def __init__(self, lines: tuple[str, ...] = ("step 1/2", "done"), rc: int = 0):
        self.calls: list[tuple[list[str], str | None, dict | None]] = []
        self.lines = lines
        self.rc = rc
        self.gate: asyncio.Event | None = None
        self.cancelled = False

    async def __call__(self, argv, on_line, *, env=None, cwd=None):
        self.calls.append((list(argv), cwd, env))
        for line in self.lines:
            on_line(line)
        if self.gate is not None:
            try:
                await self.gate.wait()
            except asyncio.CancelledError:
                self.cancelled = True
                raise
        return self.rc

    def argvs(self) -> list[list[str]]:
        return [a for a, _, _ in self.calls]


class World:
    gate: asyncio.Event | None = None  # set: every poll waits on it

    def __init__(self, root: Path, calls: Counter):
        self.calls = calls
        self.shop = compose_dir(root, "shop")
        self.cart = compose_dir(root, "cart")
        self.containers = [
            shop_ctr(self.shop, "shop-web-1", C_WEB, "web"),
            shop_ctr(self.shop, "shop-worker-1", C_WORKER, "worker", "exited"),
            Container("loose", "img", "running", "Up 1h", (), None, 1.0, 1.0, "docker", C_LOOSE),
        ]
        self.fail = False
        self.podman_error: str | None = PODMAN_NOT_RUNNING

    def remember_cart(self) -> None:
        stacks_module.save({("docker", "cart"): Stack("docker", "cart", self.cart, (f"{self.cart}/compose.yml",),
                                                      None, "compose")})

    async def lists(self) -> list[EngineList]:
        self.calls["containers"] += 1
        if self.gate is not None:
            await self.gate.wait()
        if self.fail:
            raise SourceError("containers: boom")
        podman = [c for c in self.containers if c.engine == "podman"]
        docker = [c for c in self.containers if c.engine != "podman"]
        return [EngineList("podman", podman, self.podman_error), EngineList("docker", docker, None)]


SHOP_ROWS = [("stack", "docker", "shop"), ("ctr", "docker", C_WEB), ("ctr", "docker", C_WORKER),
             ("ctr", "docker", C_LOOSE)]
CART = ("stack", "docker", "cart")


def ctr_app(tmp_path: Path, *, stream: FakeStream | None = None, remember: bool = True, git=None):
    calls = Counter()
    world = World(tmp_path, calls)
    if remember:
        world.remember_cart()
    srcs = sources(calls, containers=world.lists)
    srcs.engine_run = ListRunner()
    srcs.engine_stream = stream if stream is not None else FakeStream()
    srcs.git = git
    app = GlanceApp(config(), sources=srcs)
    notes: list[str] = []
    app.notify = lambda message, **kw: notes.append(str(message))
    return app, world, srcs.engine_stream, notes


async def ctr_ready(pilot, app: GlanceApp, want=CART) -> None:
    await settle(pilot, lambda: want in app._ctr_keys())
    app.panel("containers").focus()
    await pilot.pause()


def action_idle(app: GlanceApp):
    return lambda: app._action_running is None


def compose_argv(wd: str, project: str, *sub: str) -> list[str]:
    return ["docker", "compose", "-p", project, "--project-directory", wd, "-f", f"{wd}/compose.yml", *sub]


async def test_container_selection_over_stack_container_and_down_rows(tmp_path):
    app, world, stream, notes = ctr_app(tmp_path)
    async with app.run_test(size=(140, 40)) as pilot:
        await ctr_ready(pilot, app)
        assert app._ctr_keys() == [*SHOP_ROWS, CART]
        assert app._ctr_sel == SHOP_ROWS[0]
        row, down = app.selected_container_row()
        assert isinstance(row, Stack) and row.project == "shop" and not down
        for _ in range(4):
            await pilot.press("down")
        assert app._ctr_sel == CART
        row, down = app.selected_container_row()
        assert isinstance(row, Stack) and row.project == "cart" and down
        assert "cart (down)" in [body(app, "containers").split("\n")[i] for i in reversed_lines(
            app.panel("containers").body_text)][0]
        await pilot.press("up", "up")
        assert app._ctr_sel == ("ctr", "docker", C_WORKER)
        row, down = app.selected_container_row()
        assert isinstance(row, Container) and row.name == "shop-worker-1"
        # the selected container goes away: the selection resets to the first row
        world.containers = [c for c in world.containers if c.id != C_WORKER]
        app._wake("containers", force=True)
        await settle(pilot, lambda: ("ctr", "docker", C_WORKER) not in app._ctr_keys())
        assert app._ctr_sel == SHOP_ROWS[0]


async def test_container_keys_send_exact_argv_for_a_stack(tmp_path):
    app, world, stream, notes = ctr_app(tmp_path)
    async with app.run_test(size=(140, 40)) as pilot:
        await ctr_ready(pilot, app)
        for key in ("U", "b", "B"):
            await pilot.press(key)
            await settle(pilot, action_idle(app))
        assert stream.calls == [
            (compose_argv(world.shop, "shop", "up", "-d"), world.shop, None),
            (compose_argv(world.shop, "shop", "--progress", "plain", "build"), world.shop, None),
            (compose_argv(world.shop, "shop", "--progress", "plain", "build", "--no-cache"), world.shop, None),
        ]
        assert notes == ["up shop…", "shop is up", "build shop…", "built shop", "build --no-cache shop…",
                         "built shop"]
        assert app._action_log.lines[0].startswith("$ docker compose -p shop")


async def test_container_keys_send_exact_argv_for_a_container(tmp_path, monkeypatch):
    monkeypatch.delenv("COMPOSE_FILE", raising=False)
    app, world, stream, notes = ctr_app(tmp_path)
    async with app.run_test(size=(140, 40)) as pilot:
        await ctr_ready(pilot, app)
        await pilot.press("down")
        for key in ("U", "b", "B"):
            await pilot.press(key)
            await settle(pilot, action_idle(app))
        await pilot.press("D")
        await settle(pilot, lambda: isinstance(app.screen, ConfirmScreen))
        assert app.screen._body == "\n".join([
            "take shop/web down? every container of that service is removed, replicas included.",
            "volumes are kept.",
            "",
            "shop-web-1",
            "",
            "docker compose -p shop down -- web",
        ])
        await pilot.press("y")
        await settle(pilot, lambda: len(stream.calls) == 4 and app._action_running is None)
        assert stream.calls == [
            (compose_argv(world.shop, "shop", "up", "-d", "--", "web"), world.shop, None),
            (compose_argv(world.shop, "shop", "--progress", "plain", "build", "--", "web"), world.shop, None),
            (compose_argv(world.shop, "shop", "--progress", "plain", "build", "--no-cache", "--", "web"),
             world.shop, None),
            (["docker", "compose", "-p", "shop", "down", "--", "web"], "/", None),
        ]
        assert notes[-1] == "shop/web is down"


async def test_container_down_confirm_y_runs_enter_and_n_do_not(tmp_path, monkeypatch):
    monkeypatch.delenv("COMPOSE_FILE", raising=False)
    app, world, stream, notes = ctr_app(tmp_path)
    async with app.run_test(size=(140, 40)) as pilot:
        await ctr_ready(pilot, app)
        for key in ("enter", "n"):
            await pilot.press("D")
            await settle(pilot, lambda: isinstance(app.screen, ConfirmScreen))
            assert "shop-web-1" in app.screen._body and "shop-worker-1" in app.screen._body
            assert app.screen._body.startswith("bring shop down? its containers and networks are removed.\n"
                                               "volumes are kept.\n")
            assert app.screen._body.endswith("\n\ndocker compose -p shop down")
            await pilot.press(key)
            await settle(pilot, action_idle(app))
        assert stream.calls == []
        await pilot.press("D")
        await settle(pilot, lambda: isinstance(app.screen, ConfirmScreen))
        await pilot.press("y")
        await settle(pilot, lambda: stream.calls and app._action_running is None)
        assert stream.calls == [(["docker", "compose", "-p", "shop", "down"], "/", None)]
        assert notes[-1] == "shop is down"


async def test_down_works_when_the_compose_file_is_gone(tmp_path, monkeypatch):
    """D goes by project name: no compose file, no working dir, and it still runs (U still needs the file)."""
    monkeypatch.delenv("COMPOSE_FILE", raising=False)
    app, world, stream, notes = ctr_app(tmp_path)
    async with app.run_test(size=(140, 40)) as pilot:
        await ctr_ready(pilot, app)
        shutil.rmtree(world.shop)
        await pilot.press("U")
        await settle(pilot, lambda: notes)
        assert notes[-1].startswith("compose file for shop is gone: ") and stream.calls == []
        for row_key, argv in ((SHOP_ROWS[0], ["docker", "compose", "-p", "shop", "down"]),
                              (SHOP_ROWS[1], ["docker", "compose", "-p", "shop", "down", "--", "web"])):
            app._ctr_sel = row_key
            await pilot.press("D")
            await settle(pilot, lambda: isinstance(app.screen, ConfirmScreen))
            assert app.screen._body.endswith("\n\n" + shlex.join(argv))
            await pilot.press("y")
            await settle(pilot, lambda: stream.calls and stream.calls[-1][0] == argv and action_idle(app)())
        assert stream.calls == [(["docker", "compose", "-p", "shop", "down"], "/", None),
                                (["docker", "compose", "-p", "shop", "down", "--", "web"], "/", None)]


def podman_compose_shop(wd: str) -> list[Container]:
    return [dataclasses.replace(shop_ctr(wd, f"shop_{s}_1", cid, s), engine="podman", provider="podman-compose",
                                config_files=("compose.yml",))
            for s, cid in (("web", C_WEB), ("worker", C_WORKER))]


async def test_podman_compose_down_uses_its_compose_file(tmp_path):
    app, world, stream, notes = ctr_app(tmp_path)
    world.podman_error = None
    world.containers = podman_compose_shop(world.shop)
    async with app.run_test(size=(140, 40)) as pilot:
        await ctr_ready(pilot, app)
        for row_key, tail in ((("stack", "podman", "shop"), []), (("ctr", "podman", C_WEB), ["--", "web"])):
            app._ctr_sel = row_key
            await pilot.press("D")
            await settle(pilot, lambda: isinstance(app.screen, ConfirmScreen))
            argv = ["podman-compose", "-p", "shop", "-f", f"{world.shop}/compose.yml", "down", *tail]
            assert app.screen._body.endswith("\n\n" + shlex.join(argv))
            await pilot.press("y")
            await settle(pilot, lambda: stream.calls and stream.calls[-1][0] == argv and action_idle(app)())
            assert stream.calls[-1] == (argv, world.shop, None)


async def test_podman_compose_down_without_compose_file_refuses(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    app, world, stream, notes = ctr_app(tmp_path)
    world.podman_error = None
    world.containers = podman_compose_shop(world.shop)
    async with app.run_test(size=(140, 40)) as pilot:
        await ctr_ready(pilot, app)
        os.remove(f"{world.shop}/compose.yml")
        for row_key in (("stack", "podman", "shop"), ("ctr", "podman", C_WEB)):
            app._ctr_sel = row_key
            await pilot.press("D")
            await pilot.pause()
            assert not isinstance(app.screen, ConfirmScreen)
            assert notes[-1] == "no compose file found for shop; podman-compose needs one to take it down: " \
                                "~/shop/compose.yml"
        assert stream.calls == []


async def test_down_stack_up_runs_and_d_forgets(tmp_path):
    app, world, stream, notes = ctr_app(tmp_path)
    async with app.run_test(size=(140, 40)) as pilot:
        await ctr_ready(pilot, app)
        for _ in range(4):
            await pilot.press("down")
        await pilot.press("U")
        await settle(pilot, lambda: stream.calls and app._action_running is None)
        assert stream.calls == [(compose_argv(world.cart, "cart", "up", "-d"), world.cart, None)]
        await pilot.press("D")
        await settle(pilot, lambda: isinstance(app.screen, ConfirmScreen))
        assert "forget cart?" in app.screen._body
        await pilot.press("enter")
        await settle(pilot, action_idle(app))
        assert CART in app._ctr_keys()
        await pilot.press("D")
        await settle(pilot, lambda: isinstance(app.screen, ConfirmScreen))
        await pilot.press("y")
        await settle(pilot, lambda: CART not in app._ctr_keys())
        assert ("docker", "cart") not in stacks_module.load()
        assert app._ctr_sel == SHOP_ROWS[0]
        assert len(stream.calls) == 1


async def to_loose(pilot) -> None:
    for _ in range(3):
        await pilot.press("down")


async def test_standalone_container_up_down_restart(tmp_path):
    """U / D / S on a container outside any compose stack: start, stop, restart, no confirm (all reversible)."""
    app, world, stream, notes = ctr_app(tmp_path)
    async with app.run_test(size=(140, 40)) as pilot:
        await ctr_ready(pilot, app)
        await to_loose(pilot)
        assert app._ctr_sel == ("ctr", "docker", C_LOOSE)
        for key in ("D", "U", "S"):
            await pilot.press(key)
            await settle(pilot, lambda: not isinstance(app.screen, ConfirmScreen) and action_idle(app)())
        assert [a for a, _, _ in stream.calls] == [
            ["docker", "stop", "--", C_LOOSE],
            ["docker", "start", "--", C_LOOSE],
            ["docker", "restart", "--", C_LOOSE],
        ]
        assert notes == ["stop loose…", "loose stopped", "start loose…", "loose started",
                         "restart loose…", "loose restarted"]


async def test_standalone_container_rm_confirms(tmp_path):
    app, world, stream, notes = ctr_app(tmp_path)
    async with app.run_test(size=(140, 40)) as pilot:
        await ctr_ready(pilot, app)
        await to_loose(pilot)
        for key in ("enter", "n"):
            await pilot.press("X")
            await settle(pilot, lambda: isinstance(app.screen, ConfirmScreen))
            assert app.screen._title == "remove"
            assert app.screen._body == "\n".join([
                "remove loose? the container is deleted.",
                "volumes are kept.",
                "",
                f"docker rm -f -- {C_LOOSE}",
            ])
            await pilot.press(key)
            await settle(pilot, action_idle(app))
        assert stream.calls == []
        await pilot.press("X")
        await settle(pilot, lambda: isinstance(app.screen, ConfirmScreen))
        await pilot.press("y")
        await settle(pilot, lambda: stream.calls and app._action_running is None)
        assert stream.argvs() == [["docker", "rm", "-f", "--", C_LOOSE]]
        assert notes[-1] == "loose removed"


async def test_wt_serve_container_removed_through_wt_serve(tmp_path):
    """A wt-serve container: U is a plain start, X runs `wt-serve down` and its confirm names the worktree."""
    app, world, stream, notes = ctr_app(tmp_path)
    world.containers[2] = dataclasses.replace(world.containers[2], wt_service="shop", wt_worktree="/src/shop-proj-12")
    async with app.run_test(size=(140, 40)) as pilot:
        await ctr_ready(pilot, app)
        await to_loose(pilot)
        await pilot.press("U")
        await settle(pilot, lambda: stream.calls and action_idle(app)())
        await pilot.press("X")
        await settle(pilot, lambda: isinstance(app.screen, ConfirmScreen))
        assert app.screen._body == "\n".join([
            "remove loose? the container is deleted.",
            "volumes are kept.",
            "served by wt-serve: /src/shop-proj-12 (its placeholder stubs and state go too)",
            "",
            "wt-serve down shop /src/shop-proj-12",
        ])
        await pilot.press("y")
        await settle(pilot, lambda: len(stream.calls) == 2 and action_idle(app)())
        assert stream.argvs() == [["docker", "start", "--", C_LOOSE], ["wt-serve", "down", "shop", "/src/shop-proj-12"]]


async def test_podman_container_with_wt_serve_labels_is_plain(tmp_path):
    """wt-serve drives docker only: on podman its labels change nothing, and the confirm doesn't mention it."""
    app, world, stream, notes = ctr_app(tmp_path)
    world.podman_error = None
    world.containers[2] = dataclasses.replace(world.containers[2], engine="podman", wt_service="shop",
                                              wt_worktree="/src/shop-proj-12")
    async with app.run_test(size=(140, 40)) as pilot:
        await ctr_ready(pilot, app, want=("ctr", "podman", C_LOOSE))
        app._ctr_sel = ("ctr", "podman", C_LOOSE)
        await pilot.press("X")
        await settle(pilot, lambda: isinstance(app.screen, ConfirmScreen))
        assert "wt-serve" not in app.screen._body
        assert app.screen._body.endswith(f"podman rm -f -- {C_LOOSE}")


async def test_standalone_container_cannot_build(tmp_path):
    app, world, stream, notes = ctr_app(tmp_path)
    async with app.run_test(size=(140, 40)) as pilot:
        await ctr_ready(pilot, app)
        await to_loose(pilot)
        await pilot.press("b", "B")
        await pilot.pause()
        assert notes == ["can't build a container outside a compose stack"] * 2
        assert stream.calls == [] and app._action_running is None


async def test_restart_and_remove_are_for_standalone_containers(tmp_path):
    app, world, stream, notes = ctr_app(tmp_path)
    async with app.run_test(size=(140, 40)) as pilot:
        await ctr_ready(pilot, app)
        await pilot.press("S", "X")  # on the shop stack
        await pilot.press("down")
        await pilot.press("S", "X")  # on a shop container
        await pilot.pause()
        assert notes == ["restart and remove are for containers outside a compose stack; use D / U here"] * 4
        assert stream.calls == [] and app._action_running is None


async def test_run_container_op_runs_without_confirm_and_returns_rc(tmp_path):
    """The entry point for done-ticket cleanup: no confirm, the busy slot held while it runs, the rc returned."""
    stream = FakeStream(rc=3)
    stream.gate = asyncio.Event()
    app, world, stream, notes = ctr_app(tmp_path, stream=stream)
    loose = world.containers[2]
    async with app.run_test(size=(140, 40)) as pilot:
        await ctr_ready(pilot, app)
        task = asyncio.ensure_future(app.run_container_op("rm", loose))
        await settle(pilot, lambda: stream.calls)
        assert app._action_running == "rm loose" and not isinstance(app.screen, ConfirmScreen)
        assert await app.run_container_op("stop", loose) is None  # busy
        stream.gate.set()
        assert await task == 3
        assert stream.argvs() == [["docker", "rm", "-f", "--", C_LOOSE]]
        assert app._action_running is None
        assert notes == ["rm loose…", "busy: rm loose", "rm loose failed, L for log"]
        stream.rc = 0
        assert await app.run_container_op("stop", loose) == 0
        assert notes[-1] == "loose stopped"


async def test_run_container_op_refuses_a_compose_container(tmp_path):
    app, world, stream, notes = ctr_app(tmp_path)
    async with app.run_test(size=(140, 40)) as pilot:
        await ctr_ready(pilot, app)
        assert await app.run_container_op("stop", world.containers[0]) is None
        assert notes == [COMPOSE_ROW] and stream.calls == [] and app._action_running is None


class LogsRunner:
    """The engine runner for `logs`: answers from `out` / `err` / `rc`, records every argv."""

    def __init__(self, out="2026-12-14T10:00:00Z hello\n", err="2026-12-14T10:00:01Z oops\n", rc=0):
        self.calls: list[list[str]] = []
        self.out, self.err, self.rc = out, err, rc

    async def __call__(self, argv, timeout, **kw):
        self.calls.append(list(argv))
        return Completed(self.rc, self.out, self.err)


async def test_l_shows_a_containers_logs_both_streams_in_order(tmp_path):
    app, world, stream, notes = ctr_app(tmp_path)
    runner = app.sources.engine_run = LogsRunner()
    async with app.run_test(size=(140, 40)) as pilot:
        await ctr_ready(pilot, app)
        await pilot.press("down")  # shop-web-1: a compose container works too
        await pilot.press("l")
        await settle(pilot, lambda: isinstance(app.screen, LogsScreen) and app.screen.state == "loaded")
        assert runner.calls == [["docker", "logs", "--tail", "300", "--timestamps", "--", C_WEB]]
        shown = str(app.screen.query_one("#peek-body").render())
        assert shown == "2026-12-14T10:00:00Z hello\n2026-12-14T10:00:01Z oops"
        assert app.screen._title == "logs · shop-web-1"
        runner.out = "2026-12-14T10:00:02Z again\n"
        await pilot.press("r")
        await settle(pilot, lambda: len(runner.calls) == 2)
        await pilot.press("i")  # not a close key here
        await pilot.pause()
        assert isinstance(app.screen, LogsScreen)
        await pilot.press("l")
        await settle(pilot, lambda: not isinstance(app.screen, LogsScreen))


async def test_logs_follow_refetches_until_toggled_off(tmp_path, monkeypatch):
    monkeypatch.setattr(LogsScreen, "FOLLOW_EVERY", 0.05)
    app, world, stream, notes = ctr_app(tmp_path)
    runner = app.sources.engine_run = LogsRunner()
    async with app.run_test(size=(140, 40)) as pilot:
        await ctr_ready(pilot, app)
        await to_loose(pilot)
        await pilot.press("l")
        await settle(pilot, lambda: isinstance(app.screen, LogsScreen) and app.screen.state == "loaded")
        await pilot.press("f")
        assert app.screen._title == "logs · loose · following"
        await settle(pilot, lambda: len(runner.calls) >= 4)
        await pilot.press("f")
        assert app.screen._title == "logs · loose"
        n = len(runner.calls)
        await pilot.pause(0.2)
        assert len(runner.calls) <= n + 1  # at most the fetch already in flight


async def test_logs_failure_shows_the_engines_last_error_line(tmp_path):
    app, world, stream, notes = ctr_app(tmp_path)
    app.sources.engine_run = LogsRunner(out="", err="noise\nError: no such container\n", rc=1)
    async with app.run_test(size=(140, 40)) as pilot:
        await ctr_ready(pilot, app)
        await to_loose(pilot)
        await pilot.press("l")
        await settle(pilot, lambda: isinstance(app.screen, LogsScreen) and app.screen.state == "error")
        assert app.screen.error == "docker logs failed: Error: no such container"


async def test_look_keys_need_a_container_row(tmp_path):
    app, world, stream, notes = ctr_app(tmp_path)
    async with app.run_test(size=(140, 40)) as pilot:
        await ctr_ready(pilot, app)  # the shop stack header is selected
        await pilot.press("l", "e", "o")
        await pilot.pause()
        assert notes == ["select a container first"] * 3


async def test_e_opens_a_shell_window_in_tmux(tmp_path, monkeypatch):
    monkeypatch.setenv("TMUX", "/tmp/tmux-1/default,1,0")
    monkeypatch.setenv("TMUX_PANE", "%4")
    app, world, stream, notes = ctr_app(tmp_path)
    calls = []

    async def tmux(argv, timeout, **kw):
        calls.append(list(argv))
        return Completed(0, "@2\n" if argv[1] == "display-message" else "", "")

    app.sources.sessionops = tmux
    async with app.run_test(size=(140, 40)) as pilot:
        await ctr_ready(pilot, app)
        await to_loose(pilot)
        await pilot.press("e")
        await settle(pilot, lambda: notes)
        assert calls == [
            ["tmux", "display-message", "-p", "-t", "%4", "#{window_id}"],
            ["tmux", "new-window", "-a", "-t", "@2", "-n", "sh:loose", "-c", os.path.expanduser("~"),
             "docker", "exec", "-it", "--", C_LOOSE, "sh", "-c", containerpeek.SHELL],
        ]
        assert notes == ["shell in loose"]
        await pilot.press("up")  # shop-worker-1 has exited
        await pilot.press("e")
        await pilot.pause()
        assert notes[-1] == "shop-worker-1 is not running" and len(calls) == 2


async def test_e_reports_when_tmux_cannot_find_glances_window(tmp_path, monkeypatch):
    monkeypatch.setenv("TMUX", "/tmp/tmux-1/default,1,0")
    monkeypatch.setenv("TMUX_PANE", "%4")
    app, world, stream, notes = ctr_app(tmp_path)
    calls = []

    async def tmux(argv, timeout, **kw):
        calls.append(list(argv))
        return Completed(1, "", "can't find pane: %4\n")

    app.sources.sessionops = tmux
    async with app.run_test(size=(140, 40)) as pilot:
        await ctr_ready(pilot, app)
        await to_loose(pilot)
        await pilot.press("e")
        await settle(pilot, lambda: notes)
        assert len(calls) == 1
        assert notes == ["shell: tmux exited 1: can't find pane: %4"]


async def test_e_outside_tmux_says_so(tmp_path, monkeypatch):
    monkeypatch.delenv("TMUX", raising=False)
    app, world, stream, notes = ctr_app(tmp_path)
    async with app.run_test(size=(140, 40)) as pilot:
        await ctr_ready(pilot, app)
        await to_loose(pilot)
        await pilot.press("e")
        await pilot.pause()
        assert notes == ["not inside tmux: can't open a shell pane"]


async def test_o_opens_the_published_port_or_says_there_is_none(tmp_path, monkeypatch):
    recorded = []

    async def fake_run(argv, timeout):
        recorded.append(list(argv))
        return Completed(0, "", "")

    monkeypatch.setattr(app_module, "run", fake_run)
    monkeypatch.setattr(app_module, "openers", lambda: ("xdg-open",))
    monkeypatch.setattr(app_module.shutil, "which", lambda name: f"/usr/bin/{name}" if name == "xdg-open" else None)
    app, world, stream, notes = ctr_app(tmp_path)
    world.containers[2] = dataclasses.replace(world.containers[2], ports=("80", "8081→80"))
    async with app.run_test(size=(140, 40)) as pilot:
        await ctr_ready(pilot, app)
        await to_loose(pilot)
        await pilot.press("o")
        await settle(pilot, lambda: recorded)
        assert recorded == [["/usr/bin/xdg-open", "http://localhost:8081/"]]
        await pilot.press("up")  # shop-worker-1: no ports
        await pilot.press("o")
        await pilot.pause()
        assert notes == ["shop-worker-1 publishes no port"] and len(recorded) == 1


async def test_container_actions_unavailable_without_engine(tmp_path):
    app, world, stream, notes = ctr_app(tmp_path)
    app.sources.engine_stream = None
    async with app.run_test(size=(140, 40)) as pilot:
        await ctr_ready(pilot, app)
        await pilot.press("U", "x")
        await pilot.pause()
        assert notes == ["container actions unavailable"] * 2


async def test_prune_level_1_end_to_end(tmp_path):
    app, world, stream, notes = ctr_app(tmp_path)
    async with app.run_test(size=(140, 40)) as pilot:
        await ctr_ready(pilot, app)
        await pilot.press("x")
        await settle(pilot, lambda: isinstance(app.screen, LevelPicker))
        await pilot.press("1")
        await settle(pilot, lambda: isinstance(app.screen, ConfirmScreen))
        assert app.screen._title == "prune"
        text = app.screen._body
        for label in ("shop-worker-1", I_DANGLE[:12], "unused_net", f"build cache  {bytes_text(1_500_000_000)}"):
            assert label in text
        assert "example.com/tool" not in text and "orphan_vol" not in text
        assert "planning prune…" in notes
        await pilot.press("enter")  # y only
        await pilot.pause()
        assert stream.calls == []
        await pilot.press("x")
        await settle(pilot, lambda: isinstance(app.screen, LevelPicker))
        await pilot.press("1")
        await settle(pilot, lambda: isinstance(app.screen, ConfirmScreen))
        await pilot.press("y")
        await settle(pilot, action_idle(app))
        assert notes[-1] == f"pruned, freed {bytes_text(5_000_000 + 1_500_000_000)}"
        from glance.dockerops import plan_prune

        plan = await plan_prune(ListRunner(), "docker", 1)
        assert stream.argvs() == prune_steps(plan)
        assert not any("volume" in a for argv in stream.argvs() for a in argv)
        assert app._action_log.state == "done"


async def test_prune_level_3_volume_warning_enter_cancels_everything(tmp_path):
    app, world, stream, notes = ctr_app(tmp_path)
    async with app.run_test(size=(140, 40)) as pilot:
        await ctr_ready(pilot, app)
        await pilot.press("x")
        await settle(pilot, lambda: isinstance(app.screen, LevelPicker))
        await pilot.press("3")
        await settle(pilot, lambda: isinstance(app.screen, VolumeWarningScreen))
        assert [v.label for v in app.screen._volumes] == ["orphan_vol"]
        await pilot.press("enter")
        await settle(pilot, action_idle(app))
        assert len(app.screen_stack) == 1
        assert stream.calls == [] and notes[-1] == "cancelled"


async def test_prune_level_3_keeps_volumes_of_remembered_down_stacks(tmp_path):
    from glance.containermodals import KEPT_HEADING, PruneConfirmScreen

    app, world, stream, notes = ctr_app(tmp_path)  # "cart" is remembered and down on docker
    async with app.run_test(size=(140, 40)) as pilot:
        await ctr_ready(pilot, app)
        await pilot.press("x")
        await settle(pilot, lambda: isinstance(app.screen, LevelPicker))
        await pilot.press("3")
        await settle(pilot, lambda: isinstance(app.screen, VolumeWarningScreen))
        assert [v.label for v in app.screen._volumes] == ["orphan_vol"]
        assert [v.label for v in app.screen._kept] == ["cart_db  (down stack cart)"]
        await pilot.press("y")
        await settle(pilot, lambda: isinstance(app.screen, PruneConfirmScreen))
        assert "cart_db" not in app.screen._body
        assert [v.label for v in app.screen._kept] == ["cart_db  (down stack cart)"]
        assert KEPT_HEADING not in app.screen._body
        await pilot.press("y")
        await settle(pilot, action_idle(app))
        assert ["docker", "volume", "rm", "orphan_vol"] in stream.argvs()
        assert not any("cart_db" in argv for argv in stream.argvs())


async def test_prune_level_3_volumes_of_a_forgotten_stack_are_removed(tmp_path):
    app, world, stream, notes = ctr_app(tmp_path, remember=False)
    async with app.run_test(size=(140, 40)) as pilot:
        await ctr_ready(pilot, app, want=SHOP_ROWS[0])
        await pilot.press("x")
        await settle(pilot, lambda: isinstance(app.screen, LevelPicker))
        await pilot.press("3")
        await settle(pilot, lambda: isinstance(app.screen, VolumeWarningScreen))
        assert [v.label for v in app.screen._volumes] == ["orphan_vol", "cart_db"]
        assert app.screen._kept == []


# The engine after `D` on shop: no containers left, shop's volumes unused and labelled with its project.
AFTER_SHOP_DOWN = {
    **LISTINGS,
    ("docker", "ps", "-a", "--no-trunc", "--format", "json"): "",
    ("docker", "volume", "ls", "--format", "json"): _nd(
        [{"Name": v, "Labels": "com.docker.compose.project=shop"} for v in ("shop_data", "shop_logs")]
        + [{"Name": "orphan_vol", "Labels": ""}]
        + [{"Name": "cart_db", "Labels": "com.docker.compose.project=cart,com.docker.compose.volume=db"}]),
}


@pytest.mark.parametrize("row_key, tail", [(SHOP_ROWS[0], []), (SHOP_ROWS[1], ["--", "web"])])
async def test_prune_level_3_right_after_down_keeps_that_stacks_volumes(tmp_path, monkeypatch, row_key, tail):
    """From the stack row, or from a container row (its service goes down; here the other one is gone too)."""
    from glance.containermodals import PruneConfirmScreen

    monkeypatch.delenv("COMPOSE_FILE", raising=False)
    app, world, stream, notes = ctr_app(tmp_path)
    runner = app.sources.engine_run
    async with app.run_test(size=(140, 40)) as pilot:
        await ctr_ready(pilot, app)
        world.gate = asyncio.Event()  # no poll lands between D and x
        app._ctr_sel = row_key
        await pilot.press("D")
        await settle(pilot, lambda: isinstance(app.screen, ConfirmScreen))
        await pilot.press("y")
        await settle(pilot, lambda: stream.calls and app._action_running is None)
        assert stream.argvs() == [["docker", "compose", "-p", "shop", "down", *tail]]
        world.containers = [c for c in world.containers if c.project != "shop"]
        runner.listings = AFTER_SHOP_DOWN
        assert "shop" not in {s.project for s in app._down}  # the poll that would list shop as down hasn't run
        await pilot.press("x")
        await settle(pilot, lambda: isinstance(app.screen, LevelPicker))
        await pilot.press("3")
        await settle(pilot, lambda: isinstance(app.screen, VolumeWarningScreen))
        assert [v.label for v in app.screen._volumes] == ["orphan_vol"]
        assert [v.label for v in app.screen._kept] == [
            "shop_data  (down stack shop)", "shop_logs  (down stack shop)", "cart_db  (down stack cart)",
        ]
        await pilot.press("y")
        await settle(pilot, lambda: isinstance(app.screen, PruneConfirmScreen))
        assert "shop_data" not in app.screen._body and "shop_logs" not in app.screen._body
        await pilot.press("y")
        await settle(pilot, action_idle(app))
        assert ["docker", "volume", "rm", "orphan_vol"] in stream.argvs()
        assert not any(v in argv for argv in stream.argvs() for v in ("shop_data", "shop_logs", "cart_db"))
        world.gate.set()


async def test_prune_level_3_volumes_of_a_live_remembered_stack_are_not_kept(tmp_path):
    # shop is remembered (seen live) but still has a container: an unused volume of it is not a down stack's.
    listings = {
        **LISTINGS,
        ("docker", "volume", "ls", "--format", "json"): _nd(
            [{"Name": v, "Labels": ""} for v in ("shop_data", "shop_logs", "orphan_vol")]
            + [{"Name": "shop_old", "Labels": "com.docker.compose.project=shop"}]),
        ("docker", "ps", "-a", "--no-trunc", "--format", "json"): _nd([
            {"ID": C_WEB, "Names": "shop-web-1", "State": "running", "Image": "example.com/shop:latest",
             "Labels": "com.docker.compose.project=shop"},
            {"ID": C_WORKER, "Names": "shop-worker-1", "State": "exited", "Image": "example.com/shop:latest",
             "Labels": "com.docker.compose.project=shop"},
        ]),
    }
    app, world, stream, notes = ctr_app(tmp_path)
    app.sources.engine_run.listings = listings
    async with app.run_test(size=(140, 40)) as pilot:
        await ctr_ready(pilot, app)
        assert ("docker", "shop") in app._known_stacks
        await pilot.press("x")
        await settle(pilot, lambda: isinstance(app.screen, LevelPicker))
        await pilot.press("3")
        await settle(pilot, lambda: isinstance(app.screen, VolumeWarningScreen))
        assert [v.label for v in app.screen._volumes] == ["orphan_vol", "shop_old"]
        assert app.screen._kept == []


async def test_keybar_status_while_running_and_l_opens_the_log(tmp_path):
    stream = FakeStream()
    stream.gate = asyncio.Event()
    app, world, stream, notes = ctr_app(tmp_path, stream=stream)
    async with app.run_test(size=(200, 40)) as pilot:
        await ctr_ready(pilot, app)
        await pilot.press("L")
        await pilot.pause()
        assert notes == ["no log yet"]
        await pilot.press("b")
        await settle(pilot, lambda: keybar(app).endswith(" · L log · build shop… · L show log"))
        await pilot.press("L")
        await settle(pilot, lambda: isinstance(app.screen, LogScreen))
        await pilot.press("escape")
        await settle(pilot, lambda: len(app.screen_stack) == 1)
        assert app._action_running == "build shop"
        stream.gate.set()
        await settle(pilot, action_idle(app))
        await settle(pilot, lambda: keybar(app).endswith(" · r refresh · L log"))
        await pilot.press("L")
        await settle(pilot, lambda: isinstance(app.screen, LogScreen))
        assert list(app._action_log.lines)[-2:] == ["step 1/2", "done"]


async def test_log_l_with_no_log(tmp_path):
    app, world, stream, notes = ctr_app(tmp_path)
    async with app.run_test(size=(140, 40)) as pilot:
        await ctr_ready(pilot, app)
        app.panel("worktrees").focus()
        await pilot.press("L")
        await pilot.pause()
        assert notes == ["no log yet"]
        assert len(app.screen_stack) == 1


async def test_container_failure_warns_with_log_hint(tmp_path):
    app, world, stream, notes = ctr_app(tmp_path, stream=FakeStream(("boom",), rc=2))
    async with app.run_test(size=(140, 40)) as pilot:
        await ctr_ready(pilot, app)
        await pilot.press("b")
        await settle(pilot, action_idle(app))
        assert notes[-1] == "build shop failed, L for log"
        assert app._action_log.state == "failed" and app._action_log.rc == 2


async def test_log_cancel_kills_and_marks_cancelled(tmp_path):
    stream = FakeStream()
    stream.gate = asyncio.Event()
    app, world, stream, notes = ctr_app(tmp_path, stream=stream)
    async with app.run_test(size=(140, 40)) as pilot:
        await ctr_ready(pilot, app)
        await pilot.press("b")
        await settle(pilot, lambda: stream.calls)
        await pilot.press("L")
        await settle(pilot, lambda: isinstance(app.screen, LogScreen))
        await pilot.press("k")
        await settle(pilot, lambda: isinstance(app.screen, ConfirmScreen))
        await pilot.press("y")
        await settle(pilot, action_idle(app))
        assert stream.cancelled
        assert app._action_log.state == "cancelled"
        assert notes[-1] == "build shop cancelled"


async def test_container_busy_blocks_git_and_git_blocks_containers(tmp_path):
    stream = FakeStream()
    stream.gate = asyncio.Event()
    fake = FakeGit({PULL: ok("Already up to date.\n")})
    gate = asyncio.Event()
    fake.gates[PULL] = gate
    app, world, stream, notes = ctr_app(tmp_path, stream=stream, git=fake)
    async with app.run_test(size=(140, 40)) as pilot:
        await ctr_ready(pilot, app)
        await settle(pilot, lambda: "feat/x" in body(app, "worktrees"))
        await pilot.press("b")
        await settle(pilot, lambda: stream.calls)
        app.panel("worktrees").focus()
        await pilot.press("p")
        await pilot.pause()
        assert notes[-1] == "busy: build shop" and fake.calls == []
        stream.gate.set()
        await settle(pilot, action_idle(app))
        await pilot.press("p")
        await settle(pilot, lambda: len(fake.calls) == 1)
        app.panel("containers").focus()
        await pilot.press("U")
        await pilot.press("x")
        await pilot.pause()
        assert notes[-2:] == ["busy: shop", "busy: shop"]
        assert len(stream.calls) == 1
        gate.set()
        await settle(pilot, action_idle(app))


async def test_quit_during_action_confirms_and_cancels(tmp_path):
    stream = FakeStream()
    stream.gate = asyncio.Event()
    app, world, stream, notes = ctr_app(tmp_path, stream=stream)
    async with app.run_test(size=(140, 40)) as pilot:
        await ctr_ready(pilot, app)
        await pilot.press("b")
        await settle(pilot, lambda: stream.calls)
        await pilot.press("q")
        await settle(pilot, lambda: isinstance(app.screen, ConfirmScreen))
        assert app.screen._body == "an action is running (build shop). Quit and cancel it?"
        await pilot.press("enter")
        await settle(pilot, lambda: len(app.screen_stack) == 1)
        assert app._action_running == "build shop" and not stream.cancelled
        await pilot.press("q")
        await settle(pilot, lambda: isinstance(app.screen, ConfirmScreen))
        await pilot.press("y")
        await settle(pilot, lambda: stream.cancelled)
        await settle(pilot, lambda: app.return_code == 0)
    assert app._action_log.state == "cancelled"


async def test_quit_without_action_exits_directly(tmp_path):
    app, world, stream, notes = ctr_app(tmp_path)
    async with app.run_test(size=(140, 40)) as pilot:
        await ctr_ready(pilot, app)
        await pilot.press("q")
        await settle(pilot, lambda: app.return_code == 0)
        assert not isinstance(app.screen, ConfirmScreen)


async def test_remembered_stacks_survive_a_restart(tmp_path):
    app, world, stream, notes = ctr_app(tmp_path, remember=False)
    async with app.run_test(size=(140, 40)) as pilot:
        await ctr_ready(pilot, app, want=SHOP_ROWS[0])
        assert CART not in app._ctr_keys()
    assert ("docker", "shop") in stacks_module.load()
    calls = Counter()
    gone = World.__new__(World)
    gone.calls, gone.containers, gone.fail = calls, [], False
    gone.podman_error = PODMAN_NOT_RUNNING
    srcs = sources(calls, containers=gone.lists)
    srcs.engine_run, srcs.engine_stream = ListRunner(), FakeStream()
    app2 = GlanceApp(config(), sources=srcs)
    async with app2.run_test(size=(140, 40)) as pilot:
        await settle(pilot, lambda: app2._ctr_keys() == [SHOP_ROWS[0]])
        assert "shop (down)" in body(app2, "containers")


async def test_remembered_stack_dropped_when_compose_file_gone(tmp_path):
    app, world, stream, notes = ctr_app(tmp_path)
    Path(world.cart, "compose.yml").unlink()
    async with app.run_test(size=(140, 40)) as pilot:
        await ctr_ready(pilot, app, want=SHOP_ROWS[0])
        await settle(pilot, lambda: ("docker", "cart") not in stacks_module.load())
        assert CART not in app._ctr_keys()


async def test_failed_poll_keeps_the_down_list(tmp_path):
    app, world, stream, notes = ctr_app(tmp_path)
    async with app.run_test(size=(140, 40)) as pilot:
        await ctr_ready(pilot, app)
        world.fail = True
        world.containers = []
        app._wake("containers", force=True)
        await settle(pilot, lambda: app._snaps["containers"].error is not None)
        assert [s.project for s in app._down] == ["cart"]


async def test_first_poll_failing_marks_nothing_down(tmp_path):
    app, world, stream, notes = ctr_app(tmp_path)
    world.fail = True
    async with app.run_test(size=(140, 40)) as pilot:
        await settle(pilot, lambda: app._snaps["containers"].error is not None)
        assert app._down == [] and app._ctr_keys() == []


async def test_stacks_save_failure_notifies(tmp_path, monkeypatch):
    def refuse(*a, **kw):
        raise OSError("disk full")

    monkeypatch.setattr(stacks_module, "save", refuse)
    app, world, stream, notes = ctr_app(tmp_path, remember=False)
    async with app.run_test(size=(140, 40)) as pilot:
        await ctr_ready(pilot, app, want=SHOP_ROWS[0])
        await settle(pilot, lambda: "could not save stacks: disk full" in notes)


async def test_containers_pane_keybar_hints(tmp_path):
    app, world, stream, notes = ctr_app(tmp_path)
    async with app.run_test(size=(200, 40)) as pilot:
        await ctr_ready(pilot, app)
        await settle(pilot, lambda: keybar(app) == (
            "containers · ↑↓ select · D down · U up · S restart · b build · B build no-cache · X remove · x prune · "
            "l logs · e shell · o open · r refresh"))


def test_sources_default_wires_engine_runner_and_streamer():
    srcs = Sources.default(config())
    assert srcs.engine_run is app_module.run
    assert srcs.engine_stream is app_module.stream


async def test_prune_listing_failure_shows_error_and_runs_nothing(tmp_path):
    app, world, stream, notes = ctr_app(tmp_path)

    async def failing(argv, timeout, **kw):
        return Completed(1, "", "socket detail")

    app.sources.engine_run = failing
    async with app.run_test(size=(140, 40)) as pilot:
        await ctr_ready(pilot, app)
        await pilot.press("x")
        await settle(pilot, lambda: isinstance(app.screen, LevelPicker))
        await pilot.press("2")
        await settle(pilot, lambda: isinstance(app.screen, ErrorScreen))
        assert app.screen._title == "prune failed" and "socket detail" not in app.screen._text
        await settle(pilot, action_idle(app))
        assert stream.calls == []


# ---- containers pane: review fixes (round 1)

from glance.containermodals import EnginePicker  # noqa: E402
from glance.render import bytes_text  # noqa: E402


class BrokenStream(FakeStream):
    async def __call__(self, argv, on_line, *, env=None, cwd=None):
        self.calls.append((list(argv), cwd, env))
        raise OSError(2, "No such file or directory", "/gone")


class StepStream(FakeStream):
    """Per prune step (argv[1]): (rc, lines), or an exception to raise."""

    def __init__(self, steps: dict):
        super().__init__()
        self.steps = steps

    async def __call__(self, argv, on_line, *, env=None, cwd=None):
        self.calls.append((list(argv), cwd, env))
        step = self.steps.get(argv[1], (0, []))
        if isinstance(step, Exception):
            raise step
        rc, lines = step
        for line in lines:
            on_line(line)
        return rc


async def test_stream_oserror_fails_the_log_and_frees_the_slot(tmp_path):
    app, world, stream, notes = ctr_app(tmp_path, stream=BrokenStream())
    async with app.run_test(size=(200, 40)) as pilot:
        await ctr_ready(pilot, app)
        await pilot.press("b")
        await settle(pilot, action_idle(app))
        assert app._action_log.state == "failed"
        assert notes[-1] == "build shop failed, L for log"
        assert not any("internal error" in n for n in notes)
        await settle(pilot, lambda: keybar(app).endswith(" · L log"))
        assert "show log" not in keybar(app)
        await pilot.press("L")
        await settle(pilot, lambda: isinstance(app.screen, LogScreen))
        await pilot.press("k")
        await pilot.pause()
        assert isinstance(app.screen, LogScreen)


async def test_forget_save_failure_always_notifies(tmp_path, monkeypatch):
    app, world, stream, notes = ctr_app(tmp_path)

    def refuse(*a, **kw):
        raise OSError("disk full")

    async with app.run_test(size=(140, 40)) as pilot:
        await ctr_ready(pilot, app)
        monkeypatch.setattr(stacks_module, "save", refuse)
        world.containers = world.containers[2:]  # shop goes down: a change, so the poll saves (and fails)
        app._wake("containers", force=True)
        await settle(pilot, lambda: "could not save stacks: disk full" in notes)
        app._ctr_sel = CART
        await pilot.press("D")
        await settle(pilot, lambda: isinstance(app.screen, ConfirmScreen))
        await pilot.press("y")
        await settle(pilot, action_idle(app))
        assert notes.count("could not save stacks: disk full") == 2


async def test_stacks_saved_only_when_something_changed(tmp_path, monkeypatch):
    saves: list[int] = []
    real = stacks_module.save

    def counting(*a, **kw):
        saves.append(1)
        return real(*a, **kw)

    monkeypatch.setattr(stacks_module, "save", counting)
    app, world, stream, notes = ctr_app(tmp_path)
    async with app.run_test(size=(140, 40)) as pilot:
        await ctr_ready(pilot, app)
        first = len(saves)
        assert first >= 1
        for _ in range(2):
            before = world.calls["containers"]
            app._wake("containers", force=True)
            await settle(pilot, lambda: world.calls["containers"] > before)
            await pilot.pause()
        assert len(saves) == first
        world.containers = world.containers[2:]  # shop goes down
        app._wake("containers", force=True)
        await settle(pilot, lambda: len(saves) == first + 1)


async def test_quit_during_git_action_names_it_and_cancels_it(tmp_path):
    fake = FakeGit({PULL: ok("Already up to date.\n")})
    fake.gates[PULL] = asyncio.Event()
    app, world, stream, notes = ctr_app(tmp_path, git=fake)
    async with app.run_test(size=(140, 40)) as pilot:
        await ctr_ready(pilot, app)
        await settle(pilot, lambda: "feat/x" in body(app, "worktrees"))
        app.panel("worktrees").focus()
        await pilot.press("p")
        await settle(pilot, lambda: len(fake.calls) == 1)
        await pilot.press("q")
        await settle(pilot, lambda: isinstance(app.screen, ConfirmScreen))
        assert app.screen._body == "an action is running (git pull shop). Quit and cancel it?"
        worker = app._git_worker
        await pilot.press("y")
        await settle(pilot, lambda: app.return_code == 0)
        assert worker.is_cancelled


async def test_stopped_stack_is_not_down(tmp_path):
    app, world, stream, notes = ctr_app(tmp_path)
    world.containers = [replace(c, state="exited", status="Exited (0)") for c in world.containers[:2]]
    async with app.run_test(size=(140, 40)) as pilot:
        await ctr_ready(pilot, app)
        assert SHOP_ROWS[0] in app._ctr_keys()
        assert [s.project for s in app._down] == ["cart"]
        assert "shop (down)" not in body(app, "containers")


async def test_one_engine_failing_keeps_its_down_rows(tmp_path):
    app, world, stream, notes = ctr_app(tmp_path)
    world.podman_error = None
    pod = compose_dir(tmp_path, "pod")
    stacks_module.save({("podman", "pod"): Stack("podman", "pod", pod, (f"{pod}/compose.yml",), None, "compose")})
    async with app.run_test(size=(140, 40)) as pilot:
        await ctr_ready(pilot, app, want=("stack", "podman", "pod"))
        world.podman_error = PODMAN_NOT_RUNNING
        before = world.calls["containers"]
        app._wake("containers", force=True)
        await settle(pilot, lambda: world.calls["containers"] > before)
        await pilot.pause()
        down = {(s.engine, s.project) for s in app._down}
        assert down == {("podman", "pod"), ("docker", "cart")}


async def test_engine_picker_only_with_two_reachable_engines(tmp_path):
    app, world, stream, notes = ctr_app(tmp_path)
    world.podman_error = None
    async with app.run_test(size=(140, 40)) as pilot:
        await ctr_ready(pilot, app)
        await pilot.press("x")
        await settle(pilot, lambda: isinstance(app.screen, EnginePicker))
        assert app.screen._values == ["docker", "podman"]  # the selected row's engine first
        await pilot.press("escape")
        await settle(pilot, action_idle(app))
        assert notes[-1] == "cancelled"
        world.podman_error = PODMAN_NOT_RUNNING
        before = world.calls["containers"]
        app._wake("containers", force=True)
        await settle(pilot, lambda: world.calls["containers"] > before)
        await pilot.pause()
        await pilot.press("x")
        await settle(pilot, lambda: isinstance(app.screen, LevelPicker))


async def test_prune_log_does_not_repeat_streamed_failures(tmp_path):
    in_use = "Error response from daemon: conflict: unable to delete 444444444444 (image is in use)"
    stream = StepStream({"rm": SourceError("docker not installed"), "rmi": (1, [in_use])})
    app, world, stream, notes = ctr_app(tmp_path, stream=stream)
    async with app.run_test(size=(140, 40)) as pilot:
        await ctr_ready(pilot, app)
        await pilot.press("x")
        await settle(pilot, lambda: isinstance(app.screen, LevelPicker))
        await pilot.press("1")
        await settle(pilot, lambda: isinstance(app.screen, ConfirmScreen))
        await pilot.press("y")
        await settle(pilot, action_idle(app))
        lines = list(app._action_log.lines)
        assert lines.count(in_use) == 1
        assert f"failed: {in_use}" not in lines
        assert "failed: docker not installed" in lines
        assert notes[-1] == "prune docker failed, L for log"


async def test_row_highlight_stays_under_a_confirm(tmp_path):
    app, world, stream, notes = ctr_app(tmp_path)
    async with app.run_test(size=(140, 40)) as pilot:
        await ctr_ready(pilot, app)
        await pilot.press("D")
        await settle(pilot, lambda: isinstance(app.screen, ConfirmScreen))
        app.panel("containers").redraw()
        assert reversed_lines(app.panel("containers").body_text)
        await pilot.press("n")
        await settle(pilot, action_idle(app))


# --- session launch (t / c / a / v) ---------------------------------------------------------------------------

from glance import launch as launch_module  # noqa: E402
from glance.run import Completed  # noqa: E402

FLUFFLE_SOCK = "/fluffle/run/tmux.sock"
OPEN_WINDOW = "$0\t@3\t4\t900\t%12\t312\tmisc"


class TmuxRunner:
    """Answers tmux list-panes and ps like the operator's layout: glance and the fluffle client in window 1, and
    `windows` (default: one open window, 4 "misc") beside them. Records every argv."""

    def __init__(self, windows: list[str] | None = None):
        self.calls: list[list[str]] = []
        self.windows = [OPEN_WINDOW] if windows is None else windows

    def tmux(self) -> list[list[str]]:
        return [c for c in self.calls if c[0] == "tmux" and c[1] != "list-panes"]

    async def __call__(self, argv, timeout):
        self.calls.append(list(argv))
        if argv[:2] == ["tmux", "list-panes"]:
            rows = ["$0\t@0\t1\t1000\t%3\t3213\tdash", "$0\t@0\t1\t1000\t%1\t2487\tdash", *self.windows]
            return Completed(0, "\n".join(rows) + "\n", "")
        if argv[0] == "ps":
            return Completed(0, "\n".join([
                "3213 1 -zsh", f"{os.getpid()} 3213 python -m glance",
                "2487 1 -zsh", f"7744 2487 tmux -S {FLUFFLE_SOCK} attach -t fluffle",
                "312 1 -zsh",
            ]) + "\n", "")
        return Completed(0, "%20\n", "")


class FakeTrust:
    """Stands in for fluffle.trust.pretrust: records (dir, dry_run) and answers `status` for the key `dir`."""

    def __init__(self, status: str = "already"):
        self.status = status
        self.calls: list[tuple[str, bool]] = []

    def __call__(self, directory, roots=None, *, dry_run=False, **kw):
        from fluffle.trust import ADDED, WOULD_ADD, TrustResult
        self.calls.append((str(directory), dry_run))
        status = self.status
        if status == ADDED and dry_run:
            status = WOULD_ADD
        return TrustResult(status, str(directory))


def launch_modes():
    from fluffle.modes import Mode, ModeSet
    return ModeSet((Mode("work", Path("/w/root"), "services", "work"), Mode("play", Path("/p/root"), command="play")))


def launch_app(tmp_path, monkeypatch, *, items=None, branches=None, runner=None, tmux=True, trust=None,
               modes=launch_modes):
    monkeypatch.setattr(launch_module, "pretrust", trust if trust is not None else FakeTrust())
    monkeypatch.setattr(launch_module, "load_modes", modes)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("SHELL", "/bin/zsh")
    if tmux:
        monkeypatch.setenv("TMUX", "/tmp/tmux-501/default,1,0")
        monkeypatch.setenv("TMUX_PANE", "%3")
    else:
        monkeypatch.delenv("TMUX", raising=False)
        monkeypatch.delenv("TMUX_PANE", raising=False)
    monkeypatch.setattr(launch_module, "fluffle_socket", lambda: FLUFFLE_SOCK)
    calls = Counter()
    srcs = sources6(calls, reviews=FakeReviews(calls, items), available=FakeAvailable(calls), sprint=FakeSprint(calls))
    srcs.sessionops = runner if runner is not None else TmuxRunner()

    async def fetch_branches() -> dict[str, list[str]]:
        calls["branches"] += 1
        return branches or {}

    srcs.branches = fetch_branches
    app = GlanceApp(config6(JIRA), sources=srcs)
    notes: list[str] = []
    app.notify = lambda message, **kw: notes.append(str(message))
    return app, srcs.sessionops, notes, calls


from glance.launchmodal import LaunchConfirmScreen  # noqa: E402

LAUNCH_KEYS = "y yes · w work · p play · n/esc no"


def launched(prompt: str, cwd: str, mode: str = "work") -> list[str]:
    m = launch_modes().get(mode)
    return ["/bin/zsh", "-lic", launch_module.script(m), "glance-launch", cwd or str(m.root), prompt]


async def launch_ready(pilot, app, calls) -> None:
    await settle(pilot, lambda: "DEMO-1" in body(app, "sprint") and "DEMO-7" in body(app, "available")
                 and "#142" in body(app, "reviews") and calls["branches"])


async def press_and_confirm(pilot, app, key: str, answer: str = "y") -> str:
    await pilot.press(key)
    await settle(pilot, lambda: isinstance(app.screen, LaunchConfirmScreen))
    shown = app.screen._body(app.screen.mode)
    await pilot.press(answer)
    await settle(pilot, lambda: not app._launch_running)
    return shown


async def test_sprint_t_starts_ticket_in_the_repo_with_its_branch(tmp_path, monkeypatch):
    repo = tmp_path / "repos" / "shop"
    repo.mkdir(parents=True)
    app, runner, notes, calls = launch_app(tmp_path, monkeypatch, branches={str(repo): ["main", "DEMO-1-fix"]})
    async with app.run_test(size=(140, 40)) as pilot:
        await launch_ready(pilot, app, calls)
        app.panel("sprint").focus()
        await pilot.pause()
        shown = await press_and_confirm(pilot, app, "t")
        argv = launched("/start-ticket DEMO-1", str(repo))
        assert shown == "\n".join([
            "start a claude session?",
            "",
            "/start-ticket DEMO-1",
            "mode: work",
            'where: window 4 "misc" (1 pane → 2)',
            "cwd: ~/repos/shop  (the one repo with a branch for DEMO-1)",
            "trust: already trusted",
            "",
            shlex.join(argv),
        ])
        assert runner.tmux() == [
            ["tmux", "split-window", "-d", "-t", "@3", "-c", str(repo), "-P", "-F", "#{pane_id}", *argv],
            ["tmux", "select-layout", "-t", "@3", "tiled"],
        ]
        assert ["tmux", "list-panes", "-s", "-t", "%3", "-F", launch_module.FIELDS] in runner.calls
        assert notes[-1] == 'started /start-ticket DEMO-1 in window 4 "misc" · work · ~/repos/shop · trust: already trusted'


@pytest.mark.parametrize(("key", "prompt"), [("c", "/resume-ticket DEMO-1"), ("a", "/pr-assist DEMO-1")])
async def test_sprint_c_and_a_without_a_branch_start_in_the_modes_default(tmp_path, monkeypatch, key, prompt):
    app, runner, notes, calls = launch_app(tmp_path, monkeypatch)
    async with app.run_test(size=(140, 40)) as pilot:
        await launch_ready(pilot, app, calls)
        app.panel("sprint").focus()
        await pilot.pause()
        shown = await press_and_confirm(pilot, app, key)
        assert "cwd: /w/root (work's root)  (no local branch for DEMO-1; the skill picks the repo)" in shown
        assert runner.tmux()[0][-6:] == launched(prompt, "")  # the mode's root
        assert runner.tmux()[0][6] == "/w/root"  # the pane opens there too


async def test_several_repos_with_the_branch_start_in_the_modes_default(tmp_path, monkeypatch):
    a, b = tmp_path / "a", tmp_path / "b"
    a.mkdir()
    b.mkdir()
    app, runner, notes, calls = launch_app(tmp_path, monkeypatch, branches={str(a): ["DEMO-1"], str(b): ["DEMO-1"]})
    async with app.run_test(size=(140, 40)) as pilot:
        await launch_ready(pilot, app, calls)
        app.panel("sprint").focus()
        await pilot.pause()
        shown = await press_and_confirm(pilot, app, "t")
        assert "cwd: /w/root (work's root)  (2 repos have a branch for DEMO-1; the skill picks the repo)" in shown
        assert runner.tmux()[0][-2] == "/w/root"


async def test_available_t_starts_its_issue(tmp_path, monkeypatch):
    app, runner, notes, calls = launch_app(tmp_path, monkeypatch)
    async with app.run_test(size=(140, 40)) as pilot:
        await launch_ready(pilot, app, calls)
        app.panel("available").focus()
        await pilot.pause()
        await press_and_confirm(pilot, app, "t")
        assert runner.tmux()[0][-6:] == launched("/start-ticket DEMO-7", "")


def my_pr(pr_id: int = 40, branch: str = "DEMO-40-my-change", title: str = "My change", authored: bool = True):
    return ReviewItem(MINE, "repo-a", pr_id, title, f"{PR}{pr_id}", UPDATED, authored=authored, branch=branch)


async def test_reviews_v_starts_review_pr_with_the_validated_url_in_the_clone(tmp_path, monkeypatch):
    clone = tmp_path / "code" / "Repo-A"
    clone.mkdir(parents=True)
    app, runner, notes, calls = launch_app(tmp_path, monkeypatch, branches={str(clone): ["main"]})
    async with app.run_test(size=(140, 40)) as pilot:
        await launch_ready(pilot, app, calls)
        app.panel("reviews").focus()
        await pilot.pause()
        shown = await press_and_confirm(pilot, app, "v")
        assert f"/review-pr {PR}142" in shown
        assert "cwd: ~/code/Repo-A  (the local clone of repo-a)" in shown
        assert runner.tmux()[0][6] == str(clone)
        assert runner.tmux()[0][-6:] == launched(f"/review-pr {PR}142", str(clone))


async def test_reviews_v_refuses_an_unexpected_url(tmp_path, monkeypatch):
    host = "bitbucket.org" + ".evil" + ".example"  # split so the privacy scan does not read it as a real host
    evil = ReviewItem(REVIEW, "repo-a", 9, "x", "https:" + "//" + host + "/example-workspace/repo-a/pull-requests/9", UPDATED)
    app, runner, notes, calls = launch_app(tmp_path, monkeypatch, items=[evil, *FakeReviews(Counter()).items])
    async with app.run_test(size=(140, 40)) as pilot:
        await launch_ready(pilot, app, calls)
        app._review_sel = ("repo-a", 9)
        app.panel("reviews").focus()
        await pilot.pause()
        await pilot.press("v")
        await pilot.pause()
        assert notes[-1] == browser.REFUSED and runner.calls == []


async def test_reviews_a_takes_the_key_from_the_branch_then_the_title(tmp_path, monkeypatch):
    items = [*FakeReviews(Counter()).items, my_pr(40), my_pr(41, branch="fix-login", title="DEMO-9: fix login")]
    app, runner, notes, calls = launch_app(tmp_path, monkeypatch, items=items)
    async with app.run_test(size=(140, 40)) as pilot:
        await launch_ready(pilot, app, calls)
        app.panel("reviews").focus()
        await pilot.pause()
        for sel, prompt in ((("repo-a", 40), "/pr-assist DEMO-40"), (("repo-a", 41), "/pr-assist DEMO-9")):
            app._review_sel = sel
            shown = await press_and_confirm(pilot, app, "a")
            assert prompt in shown
            assert runner.tmux()[-2][-6:] == launched(prompt, "")


@pytest.mark.parametrize(("item", "note"), [
    (my_pr(40, authored=False), "pr-assist is for your own pull requests"),
    (my_pr(40, branch="fix-login", title="fix login"), "no ticket key in this pull request's branch or title"),
])
async def test_reviews_a_refuses(tmp_path, monkeypatch, item, note):
    app, runner, notes, calls = launch_app(tmp_path, monkeypatch, items=[*FakeReviews(Counter()).items, item])
    async with app.run_test(size=(140, 40)) as pilot:
        await launch_ready(pilot, app, calls)
        app._review_sel = ("repo-a", 40)
        app.panel("reviews").focus()
        await pilot.pause()
        await pilot.press("a")
        await pilot.pause()
        assert notes[-1] == note and runner.calls == []
        assert not isinstance(app.screen, LaunchConfirmScreen)


async def test_launch_n_esc_and_enter_do_not_start(tmp_path, monkeypatch):
    app, runner, notes, calls = launch_app(tmp_path, monkeypatch)
    async with app.run_test(size=(140, 40)) as pilot:
        await launch_ready(pilot, app, calls)
        app.panel("sprint").focus()
        await pilot.pause()
        for answer in ("n", "escape"):
            await press_and_confirm(pilot, app, "t", answer)
            assert notes[-1] == "cancelled"
        await pilot.press("t")
        await settle(pilot, lambda: isinstance(app.screen, LaunchConfirmScreen))
        await pilot.press("enter")  # Enter never starts a session
        await pilot.pause()
        assert isinstance(app.screen, LaunchConfirmScreen)
        await pilot.press("n")
        await settle(pilot, lambda: not app._launch_running)
        assert runner.tmux() == []


async def test_launch_p_switches_to_play_and_w_back(tmp_path, monkeypatch):
    repo = tmp_path / "repos" / "shop"
    repo.mkdir(parents=True)
    app, runner, notes, calls = launch_app(tmp_path, monkeypatch, branches={str(repo): ["DEMO-1-fix"]})
    async with app.run_test(size=(140, 40)) as pilot:
        await launch_ready(pilot, app, calls)
        app.panel("sprint").focus()
        await pilot.pause()
        await pilot.press("t")
        await settle(pilot, lambda: isinstance(app.screen, LaunchConfirmScreen))
        assert "mode: work" in app.screen.text() and LAUNCH_KEYS in app.screen.text()
        await pilot.press("p")
        await pilot.pause()
        shown = app.screen.text()
        assert "mode: play" in shown and shlex.join(launched("/start-ticket DEMO-1", str(repo), "play")) in shown
        await pilot.press("w", "p", "y")
        await settle(pilot, lambda: not app._launch_running)
        assert runner.tmux()[0][-6:] == launched("/start-ticket DEMO-1", str(repo), "play")
        assert notes[-1] == 'started /start-ticket DEMO-1 in window 4 "misc" · play · ~/repos/shop · trust: already trusted'


async def test_launch_previews_trust_then_pretrusts_the_cwd_after_the_confirm(tmp_path, monkeypatch):
    repo = tmp_path / "repos" / "shop"
    repo.mkdir(parents=True)
    fake = FakeTrust("added")
    app, runner, notes, calls = launch_app(tmp_path, monkeypatch, branches={str(repo): ["DEMO-1-fix"]}, trust=fake)
    async with app.run_test(size=(140, 40)) as pilot:
        await launch_ready(pilot, app, calls)
        app.panel("sprint").focus()
        await pilot.pause()
        await pilot.press("t")
        await settle(pilot, lambda: isinstance(app.screen, LaunchConfirmScreen))
        assert "trust: will pre-trust ~/repos/shop" in app.screen.text()
        assert fake.calls == [(str(repo), True)]  # only a dry run before the answer
        await pilot.press("y")
        await settle(pilot, lambda: not app._launch_running)
        assert fake.calls == [(str(repo), True), (str(repo), False)]
        assert notes[-1].endswith("· trust: pre-trusted ~/repos/shop") and runner.tmux()


@pytest.mark.parametrize(("status", "shown"), [
    ("outside_roots", "outside the trusted roots: the trust dialog will show"),
    ("declined", "declined earlier: the trust dialog will show"),
    ("error", "trust check failed: the trust dialog may show"),
])
async def test_launch_goes_ahead_and_warns_when_trust_is_not_recorded(tmp_path, monkeypatch, status, shown):
    repo = tmp_path / "repos" / "shop"
    repo.mkdir(parents=True)
    app, runner, notes, calls = launch_app(tmp_path, monkeypatch, branches={str(repo): ["DEMO-1-fix"]},
                                           trust=FakeTrust(status))
    severities: list[str] = []
    app.notify = lambda message, **kw: (notes.append(str(message)), severities.append(kw.get("severity", "")))
    async with app.run_test(size=(140, 40)) as pilot:
        await launch_ready(pilot, app, calls)
        app.panel("sprint").focus()
        await pilot.pause()
        confirm = await press_and_confirm(pilot, app, "t")
        assert f"trust: {shown}" in confirm
        assert runner.tmux() and notes[-1].endswith(f"· trust: {shown}") and severities[-1] == "warning"


async def test_launch_into_the_modes_default_is_not_pretrusted(tmp_path, monkeypatch):
    fake = FakeTrust("added")
    app, runner, notes, calls = launch_app(tmp_path, monkeypatch, trust=fake)
    async with app.run_test(size=(140, 40)) as pilot:
        await launch_ready(pilot, app, calls)
        app.panel("sprint").focus()
        await pilot.pause()
        shown = await press_and_confirm(pilot, app, "t")
        assert "trust: not pre-trusted (the mode's root)" in shown
        assert fake.calls == [] and runner.tmux()


async def test_launch_defaults_to_the_first_mode(tmp_path, monkeypatch):
    from fluffle.modes import ModeSet
    order = lambda: ModeSet((launch_modes().get("play"), launch_modes().get("work")))  # noqa: E731
    app, runner, notes, calls = launch_app(tmp_path, monkeypatch, modes=order)
    async with app.run_test(size=(140, 40)) as pilot:
        await launch_ready(pilot, app, calls)
        app.panel("sprint").focus()
        await pilot.pause()
        shown = await press_and_confirm(pilot, app, "t")
        assert "mode: play" in shown
        assert runner.tmux()[0][-6:] == launched("/start-ticket DEMO-1", "", "play")


async def test_launch_without_a_modes_file_uses_home_and_plain_claude(tmp_path, monkeypatch):
    from fluffle import modes
    app, runner, notes, calls = launch_app(tmp_path, monkeypatch, modes=modes.load)  # FLUFFLE_MODES: no file
    async with app.run_test(size=(140, 40)) as pilot:
        await launch_ready(pilot, app, calls)
        app.panel("sprint").focus()
        await pilot.pause()
        await pilot.press("t")
        await settle(pilot, lambda: isinstance(app.screen, LaunchConfirmScreen))
        text = app.screen.text()
        assert "mode: default" in text and text.endswith("y yes · n/esc no")
        await pilot.press("y")
        await settle(pilot, lambda: not app._launch_running)
        argv = runner.tmux()[0]
        assert argv[argv.index("-c") + 1] == str(tmp_path)
        assert argv[-4].endswith('exec claude "$@"') and argv[-2:] == [str(tmp_path), "/start-ticket DEMO-1"]


async def test_launch_reports_mode_problems(tmp_path, monkeypatch):
    from fluffle.modes import ModeSet, default_mode
    bad = lambda: ModeSet((default_mode(tmp_path),), ("mode Bad: the name must be lowercase",), False)  # noqa: E731
    app, runner, notes, calls = launch_app(tmp_path, monkeypatch, modes=bad)
    async with app.run_test(size=(140, 40)) as pilot:
        await launch_ready(pilot, app, calls)
        app.panel("sprint").focus()
        await pilot.pause()
        await pilot.press("t")
        await settle(pilot, lambda: isinstance(app.screen, LaunchConfirmScreen))
        assert "launch modes: mode Bad: the name must be lowercase" in notes


async def test_launch_new_window_when_none_has_room(tmp_path, monkeypatch):
    full = [f"$0\t@1\t2\t950\t%{n}\t{100 + n}\tclaude" for n in (4, 5, 6, 7)]
    app, runner, notes, calls = launch_app(tmp_path, monkeypatch, runner=TmuxRunner(full))
    async with app.run_test(size=(140, 40)) as pilot:
        await launch_ready(pilot, app, calls)
        app.panel("sprint").focus()
        await pilot.pause()
        shown = await press_and_confirm(pilot, app, "t")
        assert 'where: new window "DEMO-1"' in shown
        assert runner.tmux() == [["tmux", "new-window", "-d", "-t", "$0:", "-n", "DEMO-1", "-c", "/w/root",
                                  "-P", "-F", "#{pane_id}", *launched("/start-ticket DEMO-1", "")]]


async def test_launch_rechecks_tmux_after_the_confirm(tmp_path, monkeypatch):
    runner = TmuxRunner()
    app, runner, notes, calls = launch_app(tmp_path, monkeypatch, runner=runner)
    async with app.run_test(size=(140, 40)) as pilot:
        await launch_ready(pilot, app, calls)
        app.panel("sprint").focus()
        await pilot.pause()
        await pilot.press("t")
        await settle(pilot, lambda: isinstance(app.screen, LaunchConfirmScreen))
        runner.windows = []  # the open window closed while the confirm was up
        await pilot.press("y")
        await settle(pilot, lambda: not app._launch_running)
        assert runner.tmux() == []
        assert notes[-1] == "tmux windows changed since the confirm; press the key again"


async def test_launch_outside_tmux_refuses(tmp_path, monkeypatch):
    app, runner, notes, calls = launch_app(tmp_path, monkeypatch, tmux=False)
    async with app.run_test(size=(140, 40)) as pilot:
        await launch_ready(pilot, app, calls)
        app.panel("sprint").focus()
        await pilot.pause()
        await pilot.press("t")
        await pilot.pause()
        assert notes[-1] == "not inside tmux: can't start a session pane" and runner.calls == []


# --- reviews: s sorts, g groups mine / assigned, every open PR, the no-reviewers alarm ------------------------

from glance.sources.reviews import ON_AUTHOR, WAITING  # noqa: E402


def all_open_items() -> list[ReviewItem]:
    """Source order: a review in repo-b, one of mine needing a response in repo-a, a quiet one of mine with no
    reviewers in repo-a, and one on its author in repo-a."""
    return [
        ReviewItem(REVIEW, "repo-b", 88, "Add export button", f"{PR_B}88", UPDATED),
        ReviewItem(MINE, "repo-a", 61, "Tidy the export job", f"{PR}61", UPDATED, others_open=1, authored=True,
                   reviewers=RILEY),
        ReviewItem(WAITING, "repo-a", 62, "Lonely change", f"{PR}62", UPDATED, authored=True),
        ReviewItem(ON_AUTHOR, "repo-a", 63, "Waiting on its author", f"{PR}63", UPDATED),
    ]


def reviews_with(items):
    calls = Counter()
    app = GlanceApp(config6(), sources=sources6(calls, reviews=FakeReviews(calls, items)))
    return app


async def test_reviews_s_and_g_reorder_title_and_selection():
    app = reviews_with(all_open_items())
    async with app.run_test(size=(160, 40)) as pilot:
        await settle(pilot, lambda: "#63" in body(app, "reviews") and "web-container" in body(app, "containers"))
        title = app.panel("reviews").title_text
        assert "⚠ 1 without reviewers" in title.plain
        at = title.plain.index("⚠ 1 without")
        assert any("reverse" in str(s.style) and s.start <= at < s.end for s in title.spans)
        assert app._review_keys() == [("repo-b", 88), ("repo-a", 61), ("repo-a", 62), ("repo-a", 63)]
        app.panel("reviews").focus()
        await pilot.press("right")
        await pilot.pause()
        assert app._review_keys() == [("repo-a", 61), ("repo-a", 62), ("repo-a", 63), ("repo-b", 88)]
        assert "sort repo ▲" in app.panel("reviews").title_text.plain
        await pilot.press("g")
        await pilot.pause()
        lines = [line.rstrip() for line in body(app, "reviews").split("\n")]
        assert lines[1] == "mine · 2" and lines[4] == "assigned to me · 2"
        assert app._review_keys() == [("repo-a", 61), ("repo-a", 62), ("repo-a", 63), ("repo-b", 88)]
        await pilot.press("left", "g")  # repo -> kind (the default), and ungrouped
        await pilot.pause()
        assert app._sorts["reviews"] == Sort("kind") and not app._review_grouped
        assert "grouped" not in app.panel("reviews").title_text.plain


async def test_grouped_clicks_skip_group_lines_and_scroll_lands_on_the_row(monkeypatch):
    scrolled: list[int] = []
    monkeypatch.setattr(GlanceApp, "_scroll_into_view", staticmethod(lambda widget, line: scrolled.append(line)))
    app = reviews_with(all_open_items())
    async with app.run_test(size=(160, 40)) as pilot:
        await settle(pilot, lambda: "#63" in body(app, "reviews") and "web-container" in body(app, "containers"))
        app.panel("reviews").focus()
        await pilot.press("g")
        await pilot.pause()
        # header, "mine · 2", #61, #62, "assigned to me · 2", #88, #63
        assert app._review_rows == [None, ("repo-a", 61), ("repo-a", 62), None, ("repo-b", 88), ("repo-a", 63)]
        before = app._review_sel
        app.click_review(1)  # "mine · 2": nothing happens
        assert app._review_sel == before
        app.click_review(5)
        assert app._review_sel == ("repo-b", 88)
        app._review_sel = ("repo-a", 62)
        scrolled.clear()
        await pilot.press("down")
        await pilot.pause()
        assert app._review_sel == ("repo-b", 88)
        assert scrolled == [5]  # the column header, two group lines and two rows above it
        # Line 5 is the selection; line 3 (#62) carries the reverse-video NO REVIEWERS badge.
        assert reversed_lines(app.panel("reviews").body_text) == [3, 5]
        assert "NO REVIEWERS" in body(app, "reviews").split("\n")[3]


async def test_reviews_launch_keys_still_work_when_grouped(tmp_path, monkeypatch):
    items = [*FakeReviews(Counter()).items, *all_open_items(), my_pr(40)]
    app, runner, notes, calls = launch_app(tmp_path, monkeypatch, items=items)
    async with app.run_test(size=(140, 40)) as pilot:
        await launch_ready(pilot, app, calls)
        app.panel("reviews").focus()
        await pilot.press("g", "right")
        await pilot.pause()
        app._review_sel = ("repo-a", 40)
        shown = await press_and_confirm(pilot, app, "a")
        assert "/pr-assist DEMO-40" in shown


# --- m on sprint: move an issue through one of its Jira transitions -------------------------------------------

from textual.widgets import OptionList  # noqa: E402

from glance import transitions as transitions_module  # noqa: E402
from glance.jira_api import JiraError  # noqa: E402
from glance.sprint_flags import Flag  # noqa: E402

TRANSITIONS = {"transitions": [
    {"id": "11", "name": "Back to do", "to": {"name": "To Do"}},
    {"id": "21", "name": "Send to review", "to": {"name": "In Review"}},
    {"id": "31", "name": "Close", "to": {"name": "Done"},
     "fields": {"resolution": {"required": True, "name": "Resolution", "hasDefaultValue": False}}},
]}


class FakeJira(FakeClient):
    def __init__(self, data=TRANSITIONS, post_error: Exception | None = None):
        self.data = data
        self.post_error = post_error
        self.gets: list[str] = []
        self.posts: list[tuple[str, str]] = []

    async def transitions(self, key):
        self.gets.append(key)
        return self.data

    async def transition(self, key, transition_id):
        if self.post_error is not None:
            raise self.post_error
        self.posts.append((key, transition_id))


def move_app(jira: FakeJira, *, suggest: str | None = None, dry_run: bool = False):
    calls = Counter()
    app = GlanceApp(config(JIRA), sources=sources(calls, sprint=FakeSprint(calls), client=jira), dry_run=dry_run)
    if suggest is not None:
        app._swimlane_flags = lambda: {"DEMO-1": Flag(suggest, "PR open for review")}
    notes: list[str] = []
    app.notify = lambda message, **kw: notes.append(str(message))
    return app, calls, notes


async def open_picker(pilot, app) -> None:
    await settle(pilot, lambda: "DEMO-1" in body(app, "sprint"))
    app.panel("sprint").focus()
    await pilot.press("m")
    await settle(pilot, lambda: isinstance(app.screen, transitions_module.TransitionPicker))


async def test_m_moves_the_issue_through_the_suggested_transition():
    jira = FakeJira()
    app, calls, notes = move_app(jira, suggest="In Review")
    async with app.run_test(size=(140, 40)) as pilot:
        await open_picker(pilot, app)
        assert jira.gets == ["DEMO-1"]
        await settle(pilot, lambda: app.screen.query_one(OptionList).highlighted == 1)  # the swimlane suggestion
        await pilot.press("enter")
        await settle(pilot, lambda: isinstance(app.screen, ConfirmScreen))
        assert app.screen._body == "move DEMO-1?\n\nDEMO-1 · In Progress → In Review\ntransition: Send to review"
        before = calls["jira"]
        await pilot.press("y")
        await settle(pilot, lambda: not app._transition_running and calls["jira"] > before)
        assert jira.posts == [("DEMO-1", "21")]
        assert notes[-1] == "moved DEMO-1: In Progress → In Review"


async def test_m_without_a_suggestion_starts_at_the_top_and_enter_never_confirms():
    jira = FakeJira()
    app, calls, notes = move_app(jira)
    async with app.run_test(size=(140, 40)) as pilot:
        await open_picker(pilot, app)
        assert app.screen.query_one(OptionList).highlighted == 0
        await pilot.press("enter")
        await settle(pilot, lambda: isinstance(app.screen, ConfirmScreen))
        await pilot.press("enter")  # only y confirms
        await settle(pilot, lambda: not app._transition_running)
        assert jira.posts == [] and notes[-1] == "cancelled"


async def test_m_refuses_a_transition_with_required_fields():
    jira = FakeJira()
    app, calls, notes = move_app(jira, suggest="Done")  # the only way to Done needs a resolution: no preselect
    async with app.run_test(size=(140, 40)) as pilot:
        await open_picker(pilot, app)
        assert app.screen.query_one(OptionList).highlighted == 0
        await pilot.press("down", "down", "enter")
        await settle(pilot, lambda: not app._transition_running)
        assert jira.posts == []
        assert notes[-1] == "DEMO-1 → Done: needs Resolution: do this one in Jira"
        assert not isinstance(app.screen, ConfirmScreen)


async def test_m_escape_and_dry_run_send_nothing():
    jira = FakeJira()
    app, calls, notes = move_app(jira, dry_run=True)
    async with app.run_test(size=(140, 40)) as pilot:
        await open_picker(pilot, app)
        await pilot.press("escape")
        await settle(pilot, lambda: not app._transition_running)
        await pilot.press("m")
        await settle(pilot, lambda: isinstance(app.screen, transitions_module.TransitionPicker))
        await pilot.press("down", "enter")
        await settle(pilot, lambda: isinstance(app.screen, ConfirmScreen))
        await pilot.press("y")
        await settle(pilot, lambda: not app._transition_running)
        assert jira.posts == [] and notes[-1] == "dry run: would move DEMO-1 to In Review"


async def test_m_no_transitions_says_why():
    jira = FakeJira({"transitions": []})
    app, calls, notes = move_app(jira)
    async with app.run_test(size=(140, 40)) as pilot:
        await settle(pilot, lambda: "DEMO-1" in body(app, "sprint"))
        app.panel("sprint").focus()
        await pilot.press("m")
        await settle(pilot, lambda: not app._transition_running and notes)
        assert notes[-1] == transitions_module.NO_TRANSITIONS.format(key="DEMO-1")


@pytest.mark.parametrize(("error", "note"), [
    (JiraError("auth failed (run glance doctor)", status=403, pause=True), f"jira: {transitions_module.DENIED}"),
    (JiraError("400: resolution: Resolution is required.", status=400),
     "jira: 400: resolution: Resolution is required."),
])
async def test_m_shows_jiras_error(error, note):
    jira = FakeJira(post_error=error)
    app, calls, notes = move_app(jira)
    async with app.run_test(size=(140, 40)) as pilot:
        await open_picker(pilot, app)
        await pilot.press("down", "enter")
        await settle(pilot, lambda: isinstance(app.screen, ConfirmScreen))
        await pilot.press("y")
        await settle(pilot, lambda: not app._transition_running)
        assert notes[-1] == note


async def test_m_without_jira_says_so():
    calls = Counter()
    app = GlanceApp(config(), sources=sources(calls))
    notes: list[str] = []
    app.notify = lambda message, **kw: notes.append(str(message))
    async with app.run_test(size=(140, 40)) as pilot:
        await settle(pilot, lambda: calls["sessions"])
        app.panel("sprint").focus()
        await pilot.press("m")
        await pilot.pause()
        assert notes[-1] == "jira not configured"


async def test_launch_uses_the_configured_prompt_and_an_off_shortcut_says_so(tmp_path, monkeypatch):
    from glance.config import LaunchConfig
    app, runner, notes, calls = launch_app(tmp_path, monkeypatch)
    prompts = {**LaunchConfig().prompts, "start": "/my-flow {key}", "resume": ""}
    app.config = dataclasses.replace(app.config, launch=LaunchConfig(prompts))
    async with app.run_test(size=(140, 40)) as pilot:
        await launch_ready(pilot, app, calls)
        app.panel("sprint").focus()
        await pilot.pause()
        shown = await press_and_confirm(pilot, app, "t")
        assert "/my-flow DEMO-1" in shown
        assert runner.tmux()[0][-1] == "/my-flow DEMO-1"
        await pilot.press("c")
        await pilot.pause()
        assert not isinstance(app.screen, LaunchConfirmScreen)
        assert "the resume shortcut is off ([launch] resume in glance.toml)" in notes


async def test_reviews_o_without_a_browser_uses_the_system_opener(monkeypatch):
    recorded = []

    async def fake_run(argv, timeout):
        recorded.append(list(argv))
        return Completed(0, "", "")

    monkeypatch.setattr(app_module, "run", fake_run)
    monkeypatch.setattr(app_module, "openers", lambda: ("xdg-open",))
    monkeypatch.setattr(app_module.shutil, "which", lambda name: f"/usr/bin/{name}" if name == "xdg-open" else None)
    app = GlanceApp(config6(reviews=dataclasses.replace(REVIEWS, browser=())), sources=sources6(Counter()))
    async with app.run_test(size=(140, 40)) as pilot:
        await settle(pilot, reviews_loaded(app))
        app.panel("reviews").focus()
        await pilot.press("o")
        await settle(pilot, lambda: recorded)
    assert recorded == [["/usr/bin/xdg-open", f"{PR}142"]]


# ---- the "needs you" badge

from fluffle.state import HELD, IDLE, SessionState  # noqa: E402
from glance import needs as needs_module  # noqa: E402
from glance import sessionops  # noqa: E402
from glance.config import NeedsConfig  # noqa: E402
from glance.containermodals import NeedsPicker  # noqa: E402

HELD_ROW = SessionRow(Session("sess-h", "hoppy", "interactive", "idle", "/tmp/h", None, 210,
                              state=SessionState(HELD, "(held) question", None)), "—")
NEEDS_PANES = "$0\t@0\t0\t0\t%0\t100\twin\n$0\t@5\t1\t0\t%5\t500\twin\n"  # fluffle.launcher.FIELDS
NEEDS_PS = "100 1\n500 1\n210 500\n"


def needs_app(tmp_path, raw: needs_module.Raw, *, items=None, bell=False, rows=()):
    calls = Counter()
    cfg = dataclasses.replace(config6(), needs=NeedsConfig(bell=bell))
    srcs = sources6(calls, reviews=FakeReviews(calls, items) if items is not None else None)
    state = {"raw": raw, "rows": list(rows)}

    async def fetch_needs():
        calls["needs"] += 1
        return state["raw"]

    async def fetch_sessions() -> SessionsView:
        calls["sessions"] += 1
        return SessionsView(list(state["rows"]), None)

    srcs.needs = fetch_needs
    srcs.sessions = fetch_sessions
    tmux = []

    async def runner(argv, timeout, **kw):
        tmux.append(list(argv))
        if argv[:2] == ["tmux", "list-panes"]:
            return Completed(0, NEEDS_PANES, "")
        if argv[:1] == ["ps"]:
            return Completed(0, NEEDS_PS, "")
        return Completed(0, "", "")

    srcs.sessionops = runner
    app = GlanceApp(cfg, sources=srcs)
    app.seen_path = tmp_path / "state" / "glance" / "seen.json"
    notes: list[str] = []
    app.notify = lambda message, **kw: notes.append(str(message))
    return app, state, tmux, notes


async def test_needs_enter_on_session_goes_to_its_pane(tmp_path, monkeypatch):
    monkeypatch.setenv("TMUX", "/tmp/tmux-1/default,1,0")
    app, state, tmux, notes = needs_app(tmp_path, needs_module.Raw(None), rows=[HELD_ROW])
    async with app.run_test(size=(200, 40)) as pilot:
        await settle(pilot, lambda: keybar(app).endswith("● 1 needs you · !"))
        await pilot.press("exclamation_mark")
        await settle(pilot, lambda: isinstance(app.screen, NeedsPicker))
        await pilot.press("enter")
        await settle(pilot, lambda: notes)
        assert notes[-1] == "switched to hoppy"  # sessionops.go_to, as enter on the sessions panel
        assert tmux[:2] == [sessionops.PANES, sessionops.PS]
        assert tmux[2:] == [["tmux", verb, "-t", "%5"] for verb in ("switch-client", "select-window", "select-pane")]
        state["rows"] = [dataclasses.replace(HELD_ROW, session=dataclasses.replace(
            HELD_ROW.session, state=SessionState(IDLE, "idle", None)))]
        app._wake("sessions", force=True)
        await settle(pilot, lambda: "need" not in keybar(app))
        await pilot.press("exclamation_mark")
        await pilot.pause()
        assert notes[-1] == "nothing needs you"


async def test_needs_enter_outside_tmux_notifies(tmp_path, monkeypatch):
    monkeypatch.delenv("TMUX", raising=False)
    app, state, tmux, notes = needs_app(tmp_path, needs_module.Raw(None), rows=[HELD_ROW])
    async with app.run_test(size=(200, 40)) as pilot:
        await settle(pilot, lambda: "● 1 needs you" in keybar(app))
        await pilot.press("exclamation_mark")
        await settle(pilot, lambda: isinstance(app.screen, NeedsPicker))
        await pilot.press("enter")
        await settle(pilot, lambda: notes)
        assert notes[-1] == "not inside tmux: can't switch panes" and tmux == []


async def test_needs_enter_on_session_without_a_window_notifies(tmp_path, monkeypatch):
    monkeypatch.setenv("TMUX", "/tmp/tmux-1/default,1,0")
    stray = dataclasses.replace(HELD_ROW, session=dataclasses.replace(HELD_ROW.session, pid=999))
    app, state, tmux, notes = needs_app(tmp_path, needs_module.Raw(None), rows=[stray])
    async with app.run_test(size=(200, 40)) as pilot:
        await settle(pilot, lambda: "● 1 needs you" in keybar(app))
        app._go_to_need(app._needs[0])
        await settle(pilot, lambda: notes)
        assert notes[-1] == "hoppy: not running in a tmux pane"
        assert not any(a[1] == "switch-client" for a in tmux)
        notes.clear()
        state["rows"] = []
        app._wake("sessions", force=True)
        await settle(pilot, lambda: "need" not in keybar(app))
        app._go_to_need(needs_module.Need("session", "hoppy: (held) question", "sess-h"))
        await settle(pilot, lambda: notes)
        assert notes[-1] == "session no longer listed"


async def test_needs_held_requests_counted_and_bell_rings_only_on_a_rise(tmp_path):
    app, state, tmux, notes = needs_app(tmp_path, needs_module.Raw(1), bell=True)
    rings = []
    app.bell = lambda: rings.append(1)
    async with app.run_test(size=(200, 40)) as pilot:
        await settle(pilot, lambda: "● 1 needs you" in keybar(app))
        assert rings == []  # already there at startup
        state["raw"] = needs_module.Raw(3)
        app._wake("needs", force=True)
        await settle(pilot, lambda: app._needs and app._needs[0].label == "3 fluffle requests held for you")
        assert "● 1 needs you" in keybar(app) and rings == []  # still one need: the held count is one line
        state["rows"] = [HELD_ROW]
        app._wake("sessions", force=True)
        await settle(pilot, lambda: "● 2 need you" in keybar(app))
        assert rings == [1]


async def test_needs_pr_news_seeded_saved_and_cleared_when_opened(tmp_path, monkeypatch):
    recorded = []

    async def fake_run(argv, timeout):
        recorded.append(list(argv))
        return Completed(0, "", "")

    monkeypatch.setattr(app_module, "run", fake_run)
    monkeypatch.setattr(app_module, "openers", lambda: ("xdg-open",))
    monkeypatch.setattr(app_module.shutil, "which", lambda name: f"/usr/bin/{name}" if name == "xdg-open" else None)
    mine = ReviewItem("mine", "repo-a", 7, "My change", f"{PR}7", UPDATED, changes_requested=True, authored=True)
    quiet = ReviewItem("mine", "repo-a", 8, "Quiet one", f"{PR}8", UPDATED, authored=True)
    app, state, tmux, notes = needs_app(tmp_path, needs_module.Raw(None), items=[mine, quiet])
    async with app.run_test(size=(200, 40)) as pilot:
        await settle(pilot, lambda: "● 1 needs you" in keybar(app))
        saved = _json.loads(app.seen_path.read_text())["prs"]
        assert saved == {"repo-a#7": "", "repo-a#8": needs_module.stamp(UPDATED)}
        await pilot.press("exclamation_mark")
        await settle(pilot, lambda: isinstance(app.screen, NeedsPicker))
        await pilot.press("enter")
        await settle(pilot, lambda: recorded)
        assert len(recorded) == 1 and recorded[0][-1] == f"{PR}7"  # through _open_review's safe_pr_url
        await settle(pilot, lambda: "need" not in keybar(app))
        assert _json.loads(app.seen_path.read_text())["prs"]["repo-a#7"] == needs_module.stamp(UPDATED)


async def test_needs_off_without_a_needs_source_writes_nothing(tmp_path):
    calls = Counter()
    app = GlanceApp(config6(), sources=sources6(calls))
    app.seen_path = tmp_path / "seen.json"
    async with app.run_test(size=(200, 40)) as pilot:
        await settle(pilot, reviews_loaded(app))
        assert "need" not in keybar(app) and not app.seen_path.exists()


def test_ticket_pr_keys_include_worktree_branches():
    from glance.snapshot import Snapshot

    calls = Counter()
    app = GlanceApp(config6(JIRA), sources=sources6(calls, sprint=FakeSprint(calls)))
    sprint = Sprint(1, "Sprint 1", "active", None)
    issue = Issue("DEMO-1", "summary", "In Progress", "indeterminate", "Story", None, None, (sprint,))
    app._snaps["jira"] = Snapshot(SprintView([SprintGroup(sprint, [issue], {"new": 0, "indeterminate": 1, "done": 0},
                                                          None, None)]), 1.0)

    def row(branch):
        return TreeRow(Worktree("/repos/shop/wt", None, branch, False, False, None, None), None, None)

    app._tree_snaps["trees_full"] = Snapshot([RepoTrees("/repos/shop", [row("demo-9-old"), row("DEMO-1-also"), row("main"),
                                                                       row(None)],
                                                        None)], 2.0)
    assert app._ticket_pr_keys() == ["DEMO-1", "DEMO-9"]


async def test_app_session_rows_show_ticket():
    calls = Counter()
    src = sources(calls)
    plain_worktrees = src.worktrees

    async def worktrees(untracked: bool) -> list[RepoTrees]:
        repos = await plain_worktrees(untracked)
        return [replace(repo, rows=[replace(row, tree=replace(row.tree, branch="DEMO-1-x"))
                                    if row.tree.path == TREE else row for row in repo.rows]) for repo in repos]

    async def sessions() -> SessionsView:  # the resolver puts it on the worktree's ticket
        s = Session("s1", "scratch-session", "interactive", "busy", "/repos/shop", None, None,
                    worksite=Worksite(TREE, "/repos/shop", "DEMO-1-x", "DEMO-1", "work"))
        return SessionsView([SessionRow(s, "alpha/tui")], None)

    src.worktrees = worktrees
    src.sessions = sessions
    app = GlanceApp(config(), sources=src)
    async with app.run_test(size=(140, 40)) as pilot:
        await settle(pilot, lambda: "DEMO-1" in body(app, "sessions"))
        assert "ticket" in body(app, "sessions")


# ---- cross-panel link markers

LINK_TREES = {"DEMO-1": "/repos/shop/.claude/worktrees/one", "DEMO-2": "/repos/shop/.claude/worktrees/two"}


def link_app() -> GlanceApp:
    """Two tickets, each with a worktree, a session, a container and a review PR."""
    calls = Counter()
    src = sources6(calls, sprint=FakeSprintTwo(calls),
                   reviews=FakeReviews(calls, [
                       ReviewItem(REVIEW, "repo-a", 1, "DEMO-1: Fix the login redirect", f"{PR}1", UPDATED),
                       ReviewItem(REVIEW, "repo-a", 2, "DEMO-2: Add export button", f"{PR}2", UPDATED),
                   ]))

    async def sessions() -> SessionsView:
        return SessionsView([SessionRow(Session(f"s{n}", f"sess-{n}", "interactive", "busy", path + "/src", None, None,
                                                worksite=Worksite(path, "/repos/shop", f"{key}-work", key, "work")),
                                        "—") for n, (key, path) in enumerate(LINK_TREES.items(), 1)], None)

    async def worktrees(untracked: bool) -> list[RepoTrees]:
        rows = [TreeRow(Worktree(path, "def", f"{key}-work", False, False, None, None), TreeStatus(0, 0, 0), None)
                for key, path in LINK_TREES.items()]
        return [RepoTrees("/repos/shop", rows, None)]

    async def containers() -> list[EngineList]:
        found = [dataclasses.replace(web_container(f"web-{n}"), id=f"{n}" * 64, project=None, wt_worktree=path)
                 for n, path in enumerate(LINK_TREES.values(), 1)]
        return [EngineList("podman", found, None), EngineList("docker", [], None)]

    src.sessions, src.worktrees, src.containers = sessions, worktrees, containers
    return GlanceApp(config6(JIRA), sources=src)


class FakeSprintTwo:
    def __init__(self, calls: Counter):
        self.calls = calls
        self.latest_sprints: list[Sprint] = []

    async def fetch(self) -> SprintView:
        sprint = Sprint(1, "Sprint 42", "active", datetime.now(timezone.utc) + timedelta(days=3))
        issues = [Issue(key, f"Work on {key}", "In Progress", "indeterminate", "Story", None, None, (sprint,))
                  for key in (*LINK_TREES, "DEMO-3")]  # DEMO-3 has no worktree, session, container or review
        return SprintView([SprintGroup(sprint, issues, {"new": 0, "indeterminate": 3, "done": 0}, None, None)])


def marked(app: GlanceApp, panel: str) -> list[str]:
    """The body lines of `panel` that carry the link marker."""
    return [line for line in body(app, panel).split("\n") if line.startswith(render.LINK_MARK)]


async def link_settle(pilot, app: GlanceApp) -> None:
    await settle(pilot, lambda: all(k in body(app, p) for k, p in (
        ("DEMO-2", "sprint"), ("#2", "reviews"), ("sess-2", "sessions"), ("web-2", "containers"),
        ("DEMO-2-work", "worktrees"))) and app._index.of_session)


async def test_app_sprint_selection_marks_linked_rows():
    app = link_app()
    async with app.run_test(size=(160, 50)) as pilot:
        await link_settle(pilot, app)
        assert app._selected == "DEMO-1"
        await pilot.pause(0.05)
        for panel, needle in (("worktrees", "DEMO-1-work"), ("sessions", "sess-1"), ("containers", "web-1"),
                              ("reviews", "#1")):
            rows = marked(app, panel)
            assert len(rows) == 1 and needle in rows[0], (panel, rows)
        assert marked(app, "sprint") == []  # the selected row is not marked in its own panel
        app.move_selection(1, "sprint")
        await pilot.pause(0.05)
        assert app._selected == "DEMO-2"
        for panel, needle in (("worktrees", "DEMO-2-work"), ("sessions", "sess-2"), ("containers", "web-2"),
                              ("reviews", "#2")):
            rows = marked(app, panel)
            assert len(rows) == 1 and needle in rows[0], (panel, rows)


async def test_app_selected_session_marks_its_sprint_row():
    app = link_app()
    async with app.run_test(size=(160, 50)) as pilot:
        await link_settle(pilot, app)
        app.panel("sessions").focus()
        await pilot.pause(0.05)
        app._session_sel = "s2"
        app.move_selection(0, "sessions")
        await pilot.pause(0.05)
        rows = marked(app, "sprint")
        assert len(rows) == 1 and "DEMO-2" in rows[0]
        assert marked(app, "worktrees") == []  # the reverse direction marks the sprint row alone


async def test_app_selected_container_marks_its_sprint_row():
    app = link_app()
    async with app.run_test(size=(160, 50)) as pilot:
        await link_settle(pilot, app)
        app.panel("containers").focus()
        await pilot.pause(0.05)
        app._ctr_sel = ("ctr", "podman", "2" * 64)
        app.move_selection(0, "containers")
        await pilot.pause(0.05)
        rows = marked(app, "sprint")
        assert len(rows) == 1 and "DEMO-2" in rows[0]


async def test_app_moving_to_an_unlinked_ticket_clears_every_mark():
    app = link_app()
    async with app.run_test(size=(160, 50)) as pilot:
        await link_settle(pilot, app)
        await pilot.pause(0.05)
        assert all(marked(app, p) for p in ("worktrees", "sessions", "containers", "reviews"))
        app.move_selection(2, "sprint")  # DEMO-3: nothing links to it
        assert app._selected == "DEMO-3"
        await pilot.pause(0.05)
        assert all(marked(app, p) == [] for p in ("worktrees", "sessions", "containers", "reviews", "sprint"))


async def test_app_containers_table_does_not_shift_between_tickets():
    app = link_app()
    async with app.run_test(size=(160, 50)) as pilot:
        await link_settle(pilot, app)
        await pilot.pause(0.05)
        first = body(app, "containers")
        app.move_selection(2, "sprint")
        assert app._selected == "DEMO-3"
        await pilot.pause(0.05)
        unlinked = body(app, "containers")
        assert first != unlinked
        strip = lambda text: [line[2:] for line in text.split("\n")]  # noqa: E731
        assert strip(first) == strip(unlinked)
        assert all(line.startswith("  ") for line in unlinked.split("\n") if line)


async def test_app_stale_sprint_marker_cleared_when_selection_reset_by_refresh():
    app = link_app()
    async with app.run_test(size=(160, 50)) as pilot:
        await link_settle(pilot, app)
        app.panel("sessions").focus()
        await pilot.pause(0.05)
        app._session_sel = "s2"
        app.move_selection(0, "sessions")
        await pilot.pause(0.05)
        assert "DEMO-2" in marked(app, "sprint")[0]
        # A refresh drops s2: the selection resets to the first session, and the sprint marker follows it.
        view = app._snaps["sessions"].data
        gone = dataclasses.replace(view, rows=[r for r in view.rows if r.session.session_id != "s2"])
        app._on_snapshot("sessions", dataclasses.replace(app._snaps["sessions"], data=gone))
        await pilot.pause(0.05)
        assert app._session_sel == "s1"
        rows = marked(app, "sprint")
        assert len(rows) == 1 and "DEMO-1" in rows[0]


# ---- G: clean up merged tickets (worktrees pane)

from glance.cleanmodal import CleanupPicker  # noqa: E402
from glance.config import SprintFlagsConfig  # noqa: E402
from glance.sprint_flags import PullRequest, TicketPrs  # noqa: E402

CLEAN_ROOT = "/Users/example/repos/shop"
CLEAN_TREES = {"DEMO-1": f"{CLEAN_ROOT}/.claude/worktrees/demo-1", "DEMO-2": f"{CLEAN_ROOT}/.claude/worktrees/demo-2"}
CLEAN_STATUS = ("status", "--porcelain", "--ignored", "--untracked-files=normal")
CLEAN_PRS = [PullRequest("example-workspace/shop", 412, "DEMO-1-fix", "Fix the login redirect", "MERGED"),
             PullRequest("example-workspace/shop", 413, "DEMO-2-add", "Add export button", "MERGED")]
CLEAN_CTR = Container("shop-demo-1", "img", "running", "Up 2h", (), None, 1.0, 1.0, "docker", "e" * 64,
                      wt_service="shop", wt_worktree=CLEAN_TREES["DEMO-1"])
CLEAN_SESSION = Session("s-clean", "shop-demo-1", "interactive", "idle", CLEAN_TREES["DEMO-1"] + "/src", None, 4242)


def remove_tail(key: str) -> tuple[str, ...]:
    return ("worktree", "remove", "--", CLEAN_TREES[key])


class CleanPrs:
    """The ticket_prs source: answers with `prs`, raises `error`, or (gate set) never answers."""

    def __init__(self, prs=(), error: Exception | None = None, gate: asyncio.Event | None = None):
        self.prs, self.error, self.gate = tuple(prs), error, gate

    async def fetch(self, keys: list[str]) -> TicketPrs:
        if self.gate is not None:
            await self.gate.wait()
        if self.error is not None:
            raise self.error
        return TicketPrs(frozenset(keys), self.prs)


class OrderGit(FakeGit):
    def __init__(self, order: list, app_ref: list, responses):
        super().__init__(responses)
        self.order, self.app_ref = order, app_ref

    async def __call__(self, argv: list[str], timeout: float, **kwargs) -> Completed:
        if tuple(argv[3:5]) == ("worktree", "remove"):
            self.order.append(("worktree", argv[-1], self.app_ref[0]._action_running))
        return await super().__call__(argv, timeout, **kwargs)


class AgentsRunner:
    """`claude agents --json` lists the live sessions; anything else succeeds silently."""

    def __init__(self, live: list[Session]):
        self.live = live
        self.calls: list[list[str]] = []

    async def __call__(self, argv, timeout):
        self.calls.append(list(argv))
        if argv[:2] == ["claude", "agents"]:
            rows = [{"sessionId": s.session_id, "pid": s.pid, "kind": s.kind} for s in self.live]
            return Completed(0, _json.dumps(rows), "")
        return Completed(0, "", "")


def cleanup_app(*, prs=CLEAN_PRS, ticket_prs=None, flags: bool = True, status=None, ctr_rc=None,
                session: Session = CLEAN_SESSION, engines=None, containers_off: bool = False, live=None,
                git_responses=None):
    """Two merged tickets with a worktree each; DEMO-1 also has a wt-serve container and an idle session.

    Returns the app, the notes, the ordered record of every step run, and the git fake.
    """
    calls = Counter()
    srcs = sources6(calls, sprint=FakeSprint(calls))
    cfg = dataclasses.replace(config6(JIRA), sprint_flags=SprintFlagsConfig() if flags else None)

    async def worktrees(untracked: bool) -> list[RepoTrees]:
        main = Worktree(CLEAN_ROOT, "abc", "main", False, False, None, None)
        rows = [TreeRow(main, TreeStatus(0, 0, 0), None)]
        rows += [TreeRow(Worktree(path, "def", f"{key}-{'fix' if key == 'DEMO-1' else 'add'}", False, False, None,
                                  None), TreeStatus(0, 0, 0), None) for key, path in CLEAN_TREES.items()]
        return [RepoTrees(CLEAN_ROOT, rows, None)]

    async def sessions() -> SessionsView:
        return SessionsView([SessionRow(session, "DEMO-1")], None)

    async def containers() -> list[EngineList]:
        return engines if engines is not None else [EngineList("podman", [], None),
                                                    EngineList("docker", [CLEAN_CTR], None)]

    srcs.worktrees, srcs.sessions, srcs.containers = worktrees, sessions, None if containers_off else containers
    srcs.ticket_prs = ticket_prs if ticket_prs is not None else CleanPrs(prs)
    order: list = []
    app_ref: list = []
    responses = {CLEAN_STATUS: status if status is not None else ok(""),
                 remove_tail("DEMO-1"): ok(), remove_tail("DEMO-2"): ok(), **(git_responses or {})}
    git = OrderGit(order, app_ref, responses)
    srcs.git = git
    srcs.sessionops = AgentsRunner([session] if live is None else live)
    app = GlanceApp(cfg, sources=srcs)
    app_ref.append(app)
    notes: list[str] = []
    app.notify = lambda message, **kw: notes.append(str(message))
    app.kill = lambda pid, sig: order.append(("kill", pid, app._action_running))

    async def container_op(op, row):
        order.append(("container", op, row.name, app._action_running))
        return (ctr_rc or {}).get(row.name, 0)

    app._container_op_steps = container_op
    return app, notes, order, git


def clean_ready(app: GlanceApp):
    return lambda: (app._snaps["ticket_prs"].data is not None and app._snaps["sessions"].data is not None
                    and (app._snaps["containers"].data is not None or not app.sources.containers)
                    and app._index.of_worktree)


async def press_G(pilot, app: GlanceApp) -> None:
    await focus_trees(pilot, app)
    await pilot.press("G")


async def test_G_with_swimlanes_off():
    app, notes, order, git = cleanup_app(flags=False)
    async with app.run_test(size=(160, 50)) as pilot:
        await settle(pilot, lambda: app._index.of_worktree)
        await press_G(pilot, app)
        await settle(pilot, lambda: notes)
        assert notes == ["needs the PR check ([sprint_flags]) on"]
        assert not isinstance(app.screen, CleanupPicker) and git.calls == []


async def test_G_with_pr_poll_error_offers_nothing():
    app, notes, order, git = cleanup_app(ticket_prs=CleanPrs(error=SourceError("bitbucket: HTTP 503")))
    async with app.run_test(size=(160, 50)) as pilot:
        await settle(pilot, lambda: app._snaps["ticket_prs"].error is not None)
        await press_G(pilot, app)
        await settle(pilot, lambda: notes)
        assert notes == ["PR state unknown: bitbucket: HTTP 503"]
        assert not isinstance(app.screen, CleanupPicker) and git.calls == []


async def test_G_before_first_pr_poll():
    app, notes, order, git = cleanup_app(ticket_prs=CleanPrs(gate=asyncio.Event()))
    async with app.run_test(size=(160, 50)) as pilot:
        await settle(pilot, lambda: app._index.of_worktree)
        await press_G(pilot, app)
        await settle(pilot, lambda: notes)
        assert notes == ["PR state not loaded yet"]
        assert not isinstance(app.screen, CleanupPicker) and git.calls == []


async def test_G_nothing_to_clean():
    open_prs = [dataclasses.replace(pr, state="OPEN") for pr in CLEAN_PRS]
    app, notes, order, git = cleanup_app(prs=open_prs)
    async with app.run_test(size=(160, 50)) as pilot:
        await settle(pilot, clean_ready(app))
        await press_G(pilot, app)
        await settle(pilot, lambda: notes)
        assert notes == ["no merged tickets with worktrees"]
        assert not isinstance(app.screen, CleanupPicker) and git.calls == []
        assert app._action_running is None


async def test_G_picker_then_confirm_lists_exact_steps_and_ignored():
    ignored = ok("!! node_modules/\n!! .claude/\n!! vendor/\n!! .env.local\n")
    app, notes, order, git = cleanup_app(status=ignored)
    async with app.run_test(size=(160, 50)) as pilot:
        await settle(pilot, clean_ready(app))
        await press_G(pilot, app)
        await settle(pilot, lambda: isinstance(app.screen, CleanupPicker))
        lines = app.screen.lines()
        assert lines[0].startswith("DEMO-1") and "PR #412 merged" in lines[0]
        assert any("[x]" in line and "shop-demo-1" in line and "container" in line for line in lines)
        assert any("[x]" in line and "kill session shop-demo-1" in line for line in lines)
        assert any("[x]" in line and "demo-2" in line for line in lines)
        await pilot.press("enter")
        await settle(pilot, lambda: isinstance(app.screen, ConfirmScreen))
        assert app.screen._title == "clean up"
        body_text = app.screen._body
        for argv_text in (f"wt-serve down shop {CLEAN_TREES['DEMO-1']}",
                          "kill session shop-demo-1 (pid 4242)",
                          f"git -C {CLEAN_ROOT} worktree remove -- {CLEAN_TREES['DEMO-1']}",
                          f"git -C {CLEAN_ROOT} worktree remove -- {CLEAN_TREES['DEMO-2']}"):
            assert argv_text in body_text
        also = [line for line in body_text.split("\n") if "also deleted" in line]
        assert len(also) == 2
        assert also[0].index(".claude/") < also[0].index(".env.local") < also[0].index("node_modules/")
        await pilot.press("enter")  # enter never confirms a cleanup: it answers no
        await settle(pilot, lambda: app._action_running is None)
        assert order == []
        assert not any(t[:2] == ("worktree", "remove") for t in git.tails())
        assert "cancelled" in notes


async def test_G_picker_escape_runs_nothing():
    app, notes, order, git = cleanup_app()
    async with app.run_test(size=(160, 50)) as pilot:
        await settle(pilot, clean_ready(app))
        await press_G(pilot, app)
        await settle(pilot, lambda: isinstance(app.screen, CleanupPicker))
        await pilot.press("escape")
        await settle(pilot, lambda: app._action_running is None)
        assert order == [] and not isinstance(app.screen, ConfirmScreen)


async def test_G_picker_untick_container_unticks_its_worktree():
    """Removing a worktree under a live wt-serve container would orphan its stubs: the two go together."""
    app, notes, order, git = cleanup_app(prs=CLEAN_PRS[:1])
    async with app.run_test(size=(160, 50)) as pilot:
        await settle(pilot, clean_ready(app))
        await press_G(pilot, app)
        await settle(pilot, lambda: isinstance(app.screen, CleanupPicker))
        picker = app.screen
        assert "container" in picker.lines()[1]
        await pilot.press("down")  # the container row
        await pilot.press("space")
        lines = picker.lines()
        assert "[ ]" in lines[1] and "[x]" in lines[2] and "[ ]" in lines[3]  # container off, session on, tree off
        await pilot.press("down", "down", "space")  # tick the worktree again: its container comes back with it
        lines = picker.lines()
        assert all("[x]" in line for line in lines[1:4])


async def test_G_blocked_steps_show_and_cannot_be_ticked():
    """A busy session blocks itself and its worktree; the container may still go."""
    busy = dataclasses.replace(CLEAN_SESSION, activity="busy")
    app, notes, order, git = cleanup_app(prs=CLEAN_PRS[:1], session=busy)
    async with app.run_test(size=(160, 50)) as pilot:
        await settle(pilot, clean_ready(app))
        await press_G(pilot, app)
        await settle(pilot, lambda: isinstance(app.screen, CleanupPicker))
        picker = app.screen
        lines = picker.lines()
        assert "[x]" in lines[1]
        assert "⚠" in lines[2] and "session busy" in lines[2]
        assert "⚠" in lines[3] and "session busy in worktree" in lines[3]
        await pilot.press("down", "down", "space", "down", "space")
        assert picker.lines() == lines
        await pilot.press("enter")
        await settle(pilot, lambda: isinstance(app.screen, ConfirmScreen))
        body_text = app.screen._body
        assert "wt-serve down" in body_text and "kill session" not in body_text and "worktree remove" not in body_text
        await pilot.press("y")
        await settle(pilot, lambda: app._action_running is None and any(n.startswith("cleaned") for n in notes))
        assert [o[0] for o in order] == ["container"] and notes[-1] == "cleaned 1 ticket"


async def test_cleanup_runs_in_order():
    app, notes, order, git = cleanup_app(prs=CLEAN_PRS[:1])
    async with app.run_test(size=(160, 50)) as pilot:
        await settle(pilot, clean_ready(app))
        await press_G(pilot, app)
        await settle(pilot, lambda: isinstance(app.screen, CleanupPicker))
        await pilot.press("enter")
        await settle(pilot, lambda: isinstance(app.screen, ConfirmScreen))
        await pilot.press("y")
        await settle(pilot, lambda: app._action_running is None and "cleaned 1 ticket" in notes)
        assert order == [
            ("container", "rm", "shop-demo-1", "clean up merged"),
            ("kill", 4242, "clean up merged"),
            ("worktree", CLEAN_TREES["DEMO-1"], "clean up merged"),
        ]
        assert notes[-1] == "cleaned 1 ticket"
        assert not any("--force" in argv for argv, _, _ in git.calls)


async def test_cleanup_container_failure_keeps_worktree():
    app, notes, order, git = cleanup_app(ctr_rc={"shop-demo-1": 1})
    async with app.run_test(size=(160, 50)) as pilot:
        await settle(pilot, clean_ready(app))
        await press_G(pilot, app)
        await settle(pilot, lambda: isinstance(app.screen, CleanupPicker))
        await pilot.press("enter")
        await settle(pilot, lambda: isinstance(app.screen, ConfirmScreen))
        await pilot.press("y")
        await settle(pilot, lambda: app._action_running is None and any(n.startswith("cleaned") for n in notes))
        assert order == [
            ("container", "rm", "shop-demo-1", "clean up merged"),
            ("worktree", CLEAN_TREES["DEMO-2"], "clean up merged"),
        ]
        assert notes[-1] == "cleaned 1 ticket · 1 failed"
        assert any(n.startswith("DEMO-1:") and "shop-demo-1" in n and "worktree kept" in n for n in notes)


async def test_cleanup_rechecks_dirty_at_run_time():
    dirty = [ok(""), ok("1 .M N... 100644 100644 100644 aaa bbb src/a.py\n")]
    app, notes, order, git = cleanup_app(prs=CLEAN_PRS[1:], status=dirty)
    async with app.run_test(size=(160, 50)) as pilot:
        await settle(pilot, clean_ready(app))
        await press_G(pilot, app)
        await settle(pilot, lambda: isinstance(app.screen, CleanupPicker))
        await pilot.press("enter")
        await settle(pilot, lambda: isinstance(app.screen, ConfirmScreen))
        await pilot.press("y")
        await settle(pilot, lambda: app._action_running is None and any(n.startswith("cleaned") for n in notes))
        assert order == []
        assert not any(t[:2] == ("worktree", "remove") for t in git.tails())
        assert any(n.startswith("DEMO-2 skipped") and "demo-2" in n and "1 changed" in n for n in notes)
        assert notes[-1] == "cleaned 0 tickets · 1 skipped"


async def test_cleanup_session_busy_at_run_time_keeps_it_and_its_worktree():
    """The plan saw the session idle; by the time the job runs it is busy. Its kill and its worktree are skipped."""
    app, notes, order, git = cleanup_app(prs=CLEAN_PRS[:1])
    async with app.run_test(size=(160, 50)) as pilot:
        await settle(pilot, clean_ready(app))
        await press_G(pilot, app)
        await settle(pilot, lambda: isinstance(app.screen, CleanupPicker))
        await pilot.press("enter")
        await settle(pilot, lambda: isinstance(app.screen, ConfirmScreen))
        busy = dataclasses.replace(CLEAN_SESSION, activity="busy")
        app._on_snapshot("sessions", dataclasses.replace(app._snaps["sessions"],
                                                         data=SessionsView([SessionRow(busy, "DEMO-1")], None)))
        await pilot.press("y")
        await settle(pilot, lambda: app._action_running is None and any(n.startswith("cleaned") for n in notes))
        assert [o[0] for o in order] == ["container"]
        assert notes[-1] == "cleaned 0 tickets · 1 partly cleaned"
        assert any(n.startswith("DEMO-1 skipped kill session shop-demo-1") and "busy" in n for n in notes)
        assert any(n.startswith("DEMO-1 skipped remove worktree demo-1") for n in notes)


async def test_cleanup_busy_slot():
    app, notes, order, git = cleanup_app()
    async with app.run_test(size=(160, 50)) as pilot:
        await settle(pilot, clean_ready(app))
        app._action_running = "pull shop"
        await press_G(pilot, app)
        await settle(pilot, lambda: notes)
        assert notes == ["busy: pull shop"]
        assert not isinstance(app.screen, CleanupPicker) and git.calls == []


async def run_cleanup(pilot, app: GlanceApp, notes: list[str]) -> None:
    """G, enter on the picker, y on the confirm; wait for the summary."""
    await press_G(pilot, app)
    await settle(pilot, lambda: isinstance(app.screen, CleanupPicker))
    await pilot.press("enter")
    await settle(pilot, lambda: isinstance(app.screen, ConfirmScreen))
    await pilot.press("y")
    await settle(pilot, lambda: app._action_running is None and any(n.startswith("cleaned") for n in notes))


async def test_cleanup_engine_error_blocks_every_worktree():
    """docker's list failed: a wt-serve container there would be invisible, so no worktree may go."""
    engines = [EngineList("podman", [], None), EngineList("docker", [], "docker is not running")]
    app, notes, order, git = cleanup_app(prs=CLEAN_PRS[1:], engines=engines)
    async with app.run_test(size=(160, 50)) as pilot:
        await settle(pilot, clean_ready(app))
        await press_G(pilot, app)
        await settle(pilot, lambda: isinstance(app.screen, CleanupPicker))
        lines = app.screen.lines()
        assert "⚠" in lines[1] and "container list unknown (docker: docker is not running)" in lines[1]
        await pilot.press("down", "space", "enter")
        await settle(pilot, lambda: app._action_running is None)
        assert "nothing ticked; nothing cleaned" in notes
        assert order == [] and not any(t[:2] == ("worktree", "remove") for t in git.tails())


async def test_cleanup_container_snapshot_error_blocks_worktrees_but_not_the_rest():
    app, notes, order, git = cleanup_app(prs=CLEAN_PRS[:1])
    async with app.run_test(size=(160, 50)) as pilot:
        await settle(pilot, clean_ready(app))
        app._on_snapshot("containers", dataclasses.replace(app._snaps["containers"], error="podman: timed out"))
        await press_G(pilot, app)
        await settle(pilot, lambda: isinstance(app.screen, CleanupPicker))
        lines = app.screen.lines()
        assert "[x]" in lines[1] and "[x]" in lines[2]  # the container and the session still go
        assert "⚠" in lines[3] and "container list unknown (podman: timed out)" in lines[3]
        await pilot.press("enter")
        await settle(pilot, lambda: isinstance(app.screen, ConfirmScreen))
        assert "worktree remove" not in app.screen._body
        await pilot.press("y")
        await settle(pilot, lambda: app._action_running is None and any(n.startswith("cleaned") for n in notes))
        assert [o[0] for o in order] == ["container", "kill"]
        assert not any(t[:2] == ("worktree", "remove") for t in git.tails())
        assert notes[-1] == "cleaned 1 ticket"


async def test_cleanup_container_error_at_run_time_keeps_the_worktree():
    app, notes, order, git = cleanup_app(prs=CLEAN_PRS[1:])
    async with app.run_test(size=(160, 50)) as pilot:
        await settle(pilot, clean_ready(app))
        await press_G(pilot, app)
        await settle(pilot, lambda: isinstance(app.screen, CleanupPicker))
        await pilot.press("enter")
        await settle(pilot, lambda: isinstance(app.screen, ConfirmScreen))
        lists = [EngineList("podman", [], None), EngineList("docker", [], "docker is not running")]
        app._on_snapshot("containers", dataclasses.replace(app._snaps["containers"], data=lists))
        await pilot.press("y")
        await settle(pilot, lambda: app._action_running is None and any(n.startswith("cleaned") for n in notes))
        assert not any(t[:2] == ("worktree", "remove") for t in git.tails())
        assert any(n.startswith("DEMO-2 skipped remove worktree demo-2: container list unknown") for n in notes)
        assert notes[-1] == "cleaned 0 tickets · 1 skipped"


async def test_cleanup_session_error_at_run_time_keeps_the_worktree():
    app, notes, order, git = cleanup_app(prs=CLEAN_PRS[1:])
    async with app.run_test(size=(160, 50)) as pilot:
        await settle(pilot, clean_ready(app))
        await press_G(pilot, app)
        await settle(pilot, lambda: isinstance(app.screen, CleanupPicker))
        await pilot.press("enter")
        await settle(pilot, lambda: isinstance(app.screen, ConfirmScreen))
        app._on_snapshot("sessions", dataclasses.replace(app._snaps["sessions"], error="claude agents failed"))
        await pilot.press("y")
        await settle(pilot, lambda: app._action_running is None and any(n.startswith("cleaned") for n in notes))
        assert not any(t[:2] == ("worktree", "remove") for t in git.tails())
        assert any("session list unknown: claude agents failed" in n for n in notes)
        assert notes[-1] == "cleaned 0 tickets · 1 skipped"


async def test_cleanup_with_containers_off_warns_in_the_confirm():
    app, notes, order, git = cleanup_app(prs=CLEAN_PRS[1:], containers_off=True)
    async with app.run_test(size=(160, 50)) as pilot:
        await settle(pilot, clean_ready(app))
        await press_G(pilot, app)
        await settle(pilot, lambda: isinstance(app.screen, CleanupPicker))
        await pilot.press("enter")
        await settle(pilot, lambda: isinstance(app.screen, ConfirmScreen))
        assert "⚠ containers not checked (containers off)" in app.screen._body.split("\n")
        await pilot.press("y")
        await settle(pilot, lambda: app._action_running is None and any(n.startswith("cleaned") for n in notes))
        assert order == [("worktree", CLEAN_TREES["DEMO-2"], "clean up merged")]
        assert notes[-1] == "cleaned 1 ticket"


async def test_cleanup_container_op_not_run_stops_the_ticket():
    app, notes, order, git = cleanup_app(prs=CLEAN_PRS[:1], ctr_rc={"shop-demo-1": None})
    async with app.run_test(size=(160, 50)) as pilot:
        await settle(pilot, clean_ready(app))
        await run_cleanup(pilot, app, notes)
        assert [o[0] for o in order] == ["container"]
        assert any(n == "DEMO-1: remove container shop-demo-1 failed: did not run; worktree kept" for n in notes)
        assert notes[-1] == "cleaned 0 tickets · 1 failed"


async def test_cleanup_kill_failure_keeps_the_worktree():
    app, notes, order, git = cleanup_app(prs=CLEAN_PRS[:1], live=[])  # the session ended since the list
    async with app.run_test(size=(160, 50)) as pilot:
        await settle(pilot, clean_ready(app))
        await run_cleanup(pilot, app, notes)
        assert [o[0] for o in order] == ["container"]
        assert not any(t[:2] == ("worktree", "remove") for t in git.tails())
        assert any(n.startswith("DEMO-1: kill session shop-demo-1 failed:") and n.endswith("worktree kept")
                   for n in notes)
        assert notes[-1] == "cleaned 0 tickets · 1 partly cleaned"


async def test_cleanup_worktree_remove_failure_is_reported():
    refused = Completed(128, "", "fatal: '/Users/example/x' contains modified or untracked files, use --force\n")
    app, notes, order, git = cleanup_app(prs=CLEAN_PRS[:1], git_responses={remove_tail("DEMO-1"): refused})
    async with app.run_test(size=(160, 50)) as pilot:
        await settle(pilot, clean_ready(app))
        await run_cleanup(pilot, app, notes)
        assert [o[0] for o in order] == ["container", "kill", "worktree"]
        assert any(n.startswith("DEMO-1: remove worktree demo-1 failed:") and "modified or untracked" in n
                   for n in notes)
        assert notes[-1] == "cleaned 0 tickets · 1 partly cleaned"
        assert not any("--force" in argv[:-1] for argv, _, _ in git.calls)


async def test_G_with_worktree_poll_error_offers_nothing():
    app, notes, order, git = cleanup_app()
    async with app.run_test(size=(160, 50)) as pilot:
        await settle(pilot, clean_ready(app))
        app._on_snapshot("trees_full", dataclasses.replace(app._tree_snaps["trees_full"], error="git timed out",
                                                           fetched_at=10**12))
        await press_G(pilot, app)
        await settle(pilot, lambda: notes)
        assert notes == ["worktree list unknown: git timed out"]
        assert not isinstance(app.screen, CleanupPicker) and git.calls == []
        assert app._action_running is None


async def test_cleanup_worktree_poll_error_at_run_time_skips_the_ticket():
    app, notes, order, git = cleanup_app(prs=CLEAN_PRS[:1])
    async with app.run_test(size=(160, 50)) as pilot:
        await settle(pilot, clean_ready(app))
        await press_G(pilot, app)
        await settle(pilot, lambda: isinstance(app.screen, CleanupPicker))
        await pilot.press("enter")
        await settle(pilot, lambda: isinstance(app.screen, ConfirmScreen))
        app._on_snapshot("trees_full", dataclasses.replace(app._tree_snaps["trees_full"], error="git timed out",
                                                           fetched_at=10**12))
        await pilot.press("y")
        await settle(pilot, lambda: app._action_running is None and any(n.startswith("cleaned") for n in notes))
        assert order == []
        assert "DEMO-1 skipped: worktree list unknown: git timed out" in notes
        assert notes[-1] == "cleaned 0 tickets · 1 skipped"


async def test_cleanup_session_that_ended_on_its_own_counts_as_done():
    app, notes, order, git = cleanup_app(prs=CLEAN_PRS[:1])
    async with app.run_test(size=(160, 50)) as pilot:
        await settle(pilot, clean_ready(app))
        await press_G(pilot, app)
        await settle(pilot, lambda: isinstance(app.screen, CleanupPicker))
        await pilot.press("enter")
        await settle(pilot, lambda: isinstance(app.screen, ConfirmScreen))
        app._on_snapshot("sessions", dataclasses.replace(app._snaps["sessions"], data=SessionsView([], None)))
        await pilot.press("y")
        await settle(pilot, lambda: app._action_running is None and any(n.startswith("cleaned") for n in notes))
        assert [o[0] for o in order] == ["container", "worktree"]  # no kill
        assert notes[-1] == "cleaned 1 ticket"


async def test_new_worktree_branch_key_fetches_pr_state_once():
    """A worktree branch for a ticket the PR poll hasn't asked about wakes the poll early, once per new key set."""
    app, notes, order, git = cleanup_app()
    async with app.run_test(size=(160, 50)) as pilot:
        await settle(pilot, clean_ready(app))
        woken: list[tuple[str, bool]] = []
        app._wake = lambda name, force=False: woken.append((name, force))
        trees = app._tree_snaps["trees_full"]
        repo = trees.data[0]
        extra = TreeRow(Worktree("/Users/example/shop-demo-7", "fed", "DEMO-7-new", False, False, None, None),
                        TreeStatus(0, 0, 0), None)
        grown = dataclasses.replace(trees, data=[dataclasses.replace(repo, rows=[*repo.rows, extra])])
        app._on_snapshot("trees_full", trees)
        assert woken == []  # every key already polled
        app._on_snapshot("trees_full", grown)
        app._on_snapshot("trees_fast", grown)
        assert woken == [("ticket_prs", True)]


async def test_cleanup_unexpected_error_still_reports_what_ran():
    app, notes, order, git = cleanup_app()
    real = app._cleanup_ticket
    seen: list[str] = []

    async def flaky(ticket, *args):
        seen.append(ticket.key)
        if len(seen) > 1:
            raise RuntimeError("boom")
        return await real(ticket, *args)

    app._cleanup_ticket = flaky
    async with app.run_test(size=(160, 50)) as pilot:
        await settle(pilot, clean_ready(app))
        await run_cleanup(pilot, app, notes)
        await settle(pilot, lambda: any(n.startswith("internal error") for n in notes))
        assert "cleaned 1 ticket · stopped with 1 not done" in notes
        assert "internal error: RuntimeError" in notes
