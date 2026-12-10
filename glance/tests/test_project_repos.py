"""[project_repos]: a Jira project key -> repo map, so every sprint ticket has a repo whether or not it has a branch."""

import dataclasses
import io
from collections import Counter
from pathlib import Path

import httpx

from glance import app as app_module
from glance import debuglog
from glance.app import GlanceApp
from glance.config import ConfigError, load
from glance.doctor import _project_repo_check, _Report
from glance.jira_api import JiraClient
from glance.sources.ticket_repos import project_of, resolve
from test_app import JIRA, body, config, settle, sprint_sources


def write(tmp_path: Path, text: str) -> Path:
    path = tmp_path / "glance.toml"
    path.write_text(text)
    return path


# ---- config


def test_config_reads_the_map_and_upper_cases_keys(tmp_path):
    cfg = load(write(tmp_path, '[project_repos]\nDEMO = "repo-a"\ntools = " repo-b "\n'))
    assert cfg.project_repos == {"DEMO": "repo-a", "TOOLS": "repo-b"}
    assert cfg.warnings == []


def test_config_skips_bad_entries_without_naming_them(tmp_path):
    cfg = load(write(tmp_path, '[project_repos]\nDEMO = "repo-a"\n"1BAD" = "x"\nGOOD = "a/b"\nDOT = ".."\n'
                               'NUM = 5\n'))
    assert cfg.project_repos == {"DEMO": "repo-a"}
    assert len(cfg.warnings) == 1 and cfg.warnings[0].startswith("project_repos: skipped 4 entries")
    assert "1BAD" not in cfg.warnings[0] and "GOOD" not in cfg.warnings[0]


def test_config_without_the_table_has_an_empty_map(tmp_path):
    assert load(write(tmp_path, "[refresh]\n")).project_repos == {}
    try:
        load(write(tmp_path, 'project_repos = "x"\n'))
    except ConfigError as e:
        assert "[project_repos] must be a table" in str(e)
    else:
        raise AssertionError("a non-table [project_repos] must be refused")


def test_example_config_uses_fake_values():
    example = Path(app_module.__file__).with_name("glance.example.toml")
    cfg = load(example)
    assert cfg.project_repos == {"DEMO": "repo-a", "TOOLS": "repo-b"}


# ---- resolve


def test_resolve_map_wins_then_branch_then_unmapped():
    mapped = resolve("DEMO-4", {"DEMO": "web"}, ("svc", "api"))
    assert (mapped.group, mapped.mapped, mapped.branches) == ("web", "web", ("api", "svc"))
    assert mapped.elsewhere == ("api", "svc") and mapped.cell() == "web ↗api +1"
    assert not mapped.unmapped

    by_branch = resolve("O-1", {"DEMO": "web"}, ("tools",))
    assert (by_branch.group, by_branch.mapped, by_branch.cell()) == ("tools", None, "tools")

    lost = resolve("o-2", {"DEMO": "web"}, ())
    assert lost.unmapped and lost.group == "unmapped: O" and lost.cell() == "—"

    same = resolve("DEMO-5", {"DEMO": "web"}, ("web",))
    assert same.elsewhere == () and same.cell() == "web"


def test_project_of():
    assert project_of("DEMO-12") == "DEMO" and project_of("d_x-3") == "D_X"


# ---- the app


def mapped_config(project_repos: dict[str, str]):
    return dataclasses.replace(config(JIRA), project_repos=project_repos)


async def test_sprint_groups_by_the_mapped_repo_and_shows_the_branch_elsewhere():
    calls = Counter()
    # sprint_sources: DEMO-1 has a branch in web, DEMO-3 one in api, DEMO-2 none.
    app = GlanceApp(mapped_config({"DEMO": "web"}), sources=sprint_sources(calls))
    async with app.run_test(size=(140, 40)) as pilot:
        await settle(pilot, lambda: calls["branches"] and "api" in body(app, "sprint"))
        rows = {line.split()[0]: line for line in body(app, "sprint").split("\n") if line.startswith("DEMO-")}
        assert " web " in rows["DEMO-2"]  # no branch, but the map places it
        assert "web ↗api" in rows["DEMO-3"]
        await pilot.press("g")
        await pilot.pause()
        plain = body(app, "sprint").split("\n")
        assert "web · 3" in plain and not any(p.startswith("unmapped") for p in plain)
        assert "unmapped" not in app.panel("sprint").title_text.plain


async def test_unmapped_tickets_get_a_title_tag_and_a_last_group():
    calls = Counter()
    app = GlanceApp(mapped_config({"OTHER": "x"}), sources=sprint_sources(calls))
    async with app.run_test(size=(140, 40)) as pilot:
        await settle(pilot, lambda: calls["branches"] and "api" in body(app, "sprint"))
        assert "1 unmapped (DEMO)" in app.panel("sprint").title_text.plain
        await pilot.press("g")
        await pilot.pause()
        plain = body(app, "sprint").split("\n")
        assert plain.index("api · 1") < plain.index("web · 1") < plain.index("unmapped: DEMO · 1")


async def test_without_a_map_there_is_no_unmapped_tag():
    calls = Counter()
    app = GlanceApp(config(JIRA), sources=sprint_sources(calls))
    async with app.run_test(size=(140, 40)) as pilot:
        await settle(pilot, lambda: calls["branches"] and "api" in body(app, "sprint"))
        assert "unmapped" not in app.panel("sprint").title_text.plain


async def test_swimlane_flags_still_ask_only_about_branches(monkeypatch):
    seen = []
    monkeypatch.setattr(app_module, "swimlane_flags", lambda issues, found, with_branch, cfg: seen.append(with_branch)
                        or {})
    calls = Counter()
    app = GlanceApp(mapped_config({"DEMO": "web"}), sources=sprint_sources(calls))
    async with app.run_test(size=(140, 40)) as pilot:
        await settle(pilot, lambda: calls["branches"] and "api" in body(app, "sprint"))
        monkeypatch.setattr(app, "_swimlanes_on", lambda: True)
        app._snaps["ticket_prs"] = dataclasses.replace(app._snaps["ticket_prs"], data=object())
        app._swimlane_flags()
    assert seen[-1] == {"DEMO-1", "DEMO-3"}  # DEMO-2 is mapped to web but has no branch


async def test_launch_cwd_falls_back_to_the_mapped_repo_clone(tmp_path):
    web = tmp_path / "code" / "web"
    other = tmp_path / "code" / "api"
    web.mkdir(parents=True)
    other.mkdir(parents=True)
    calls = Counter()
    srcs = sprint_sources(calls)

    async def branches() -> dict[str, list[str]]:
        calls["branches"] += 1
        return {str(web): ["main"], str(other): ["DEMO-3-fix"]}

    srcs.branches = branches
    app = GlanceApp(mapped_config({"DEMO": "web"}), sources=srcs)
    async with app.run_test(size=(140, 40)) as pilot:
        await settle(pilot, lambda: calls["branches"] and "api" in body(app, "sprint"))
        app._selected = "DEMO-2"
        _, cwd, why, _ = app._launch_target("start", "sprint")
        assert cwd == str(web) and why == "no local branch for DEMO-2; DEMO maps to web"
        app._selected = "DEMO-3"  # its own branch wins over the map
        _, cwd, why, _ = app._launch_target("start", "sprint")
        assert cwd == str(other) and why == "the one repo with a branch for DEMO-3"


async def test_launch_cwd_is_left_to_the_mode_when_the_mapped_repo_is_not_unique(tmp_path):
    clones = [tmp_path / "a" / "web", tmp_path / "b" / "web"]
    for c in clones:
        c.mkdir(parents=True)
    calls = Counter()
    srcs = sprint_sources(calls)

    async def branches() -> dict[str, list[str]]:
        calls["branches"] += 1
        return {str(c): ["main"] for c in clones}

    srcs.branches = branches
    app = GlanceApp(mapped_config({"DEMO": "web", "O": "nowhere"}), sources=srcs)
    async with app.run_test(size=(140, 40)) as pilot:
        await settle(pilot, lambda: calls["branches"])
        app._selected = "DEMO-2"
        _, cwd, why, _ = app._launch_target("start", "sprint")
        assert cwd is None and "DEMO maps to web, found in 2 places" in why
        app._available_sel = "O-1"
        _, cwd, why, _ = app._launch_target("start", "available")
        assert cwd is None and "O maps to nowhere, which is not checked out here" in why


def test_the_map_is_redacted_from_the_debug_log():
    GlanceApp(mapped_config({"Q": "secret-repo"}))
    out = debuglog.redact("failed for Q-1 and q in secret-repo; qx-2 stays")
    assert out == "failed for <redacted> and <redacted> in <redacted>; qx-2 stays"
    debuglog.configure([])


# ---- doctor


def client_with(keys):
    def handler(req):
        return httpx.Response(200, json={"issues": [{"key": k, "fields": {}} for k in keys], "isLast": True})

    return JiraClient(JIRA, token=lambda: "fake-token", transport=httpx.MockTransport(handler))


async def run_check(project_repos, keys):
    out = io.StringIO()
    cfg = dataclasses.replace(config(JIRA), project_repos=project_repos)
    client = client_with(keys)
    try:
        await _project_repo_check(cfg, client, _Report(out))
    finally:
        await client.aclose()
    return out.getvalue().strip()


async def test_doctor_lists_sprint_projects_missing_from_the_map():
    assert await run_check({"DEMO": "web"}, ["DEMO-1", "O-2", "A-3"]) == \
        "warn project repos: not in [project_repos]: A, O"
    assert await run_check({"DEMO": "web"}, ["DEMO-1", "DEMO-2"]) == "ok   project repos: all 1 sprint project(s) mapped"
    assert (await run_check({}, ["DEMO-1"])).startswith("skip project repos: no [project_repos]")
