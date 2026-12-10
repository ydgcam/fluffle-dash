import asyncio
import contextlib
import functools
import json
from pathlib import Path

import httpx
import pytest

from fluffle.common import run_editor
from glance import app as app_module
from glance import ticket
from glance.ticket import state_dir
from glance.app import GlanceApp, Sources
from glance.config import Config, ContainersConfig, JiraConfig, Refresh
from glance.jira_api import JiraClient
from glance.sources.jira_sprint import Sprint, SprintView
from glance.sources.containers import EngineList
from glance.sources.sessions import SessionsView
from glance.ticket import render_template
from glance.ticket_flow import PreviewScreen, ResumeScreen, TicketFlow

BASE = "https://api.atlassian.com/ex/jira/00000000-0000-0000-0000-000000000000"
CFG = JiraConfig(api_base=BASE, browse_base="https://example.atlassian.net/browse/", email="you@example.com",
                 sprint_field="customfield_10020", default_project="DEMO")
SLOW = Refresh(sessions=3600, containers=3600, worktrees=3600, worktrees_full=3600, jira=3600)
ACCOUNT = "000000:00000000-0000-0000-0000-000000000000"
SPRINT_FIELD = "customfield_10020"
S42 = Sprint(42, "Sprint 42", "active", None)
S43 = Sprint(43, "Sprint 43", "active", None)
TYPES = [{"id": "1", "name": "Bug"}, {"id": "2", "name": "Story"}]
TEMPLATE = render_template("DEMO", "Story")
SUMMARY = "Fix the login redirect"


def field(fid, required=False):
    return {"fieldId": fid, "name": fid, "required": required, "hasDefaultValue": False}


class Jira:
    """MockTransport handler: createmeta, myself, create and the agile sprint call."""

    def __init__(self, *, sprint_on_create=False, agile_status=204, create_status=201):
        self.fields = [field("summary", True), field("project", True)]
        if sprint_on_create:
            self.fields.append(field(SPRINT_FIELD))
        self.agile_status = agile_status
        self.create_status = create_status
        self.requests: list[tuple[str, str, dict | None]] = []

    def __call__(self, req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content) if req.content else None
        self.requests.append((req.method, req.url.path, body))
        p = req.url.path
        if p == "/ex/jira/00000000-0000-0000-0000-000000000000/rest/api/3/issue/createmeta/DEMO/issuetypes":
            return httpx.Response(200, json={"issueTypes": TYPES, "isLast": True})
        if p.endswith("/rest/api/3/issue/createmeta/DEMO/issuetypes/2"):
            return httpx.Response(200, json={"fields": self.fields, "isLast": True})
        if p.endswith("/rest/api/3/myself"):
            return httpx.Response(200, json={"accountId": ACCOUNT})
        if p.endswith("/rest/api/3/issue") and req.method == "POST":
            if self.create_status != 201:
                return httpx.Response(self.create_status, json={"errors": {"summary": "is \x1b[31mbad"}})
            return httpx.Response(201, json={"key": "DEMO-1"})
        if p.endswith("/rest/agile/1.0/sprint/42/issue") or p.endswith("/rest/agile/1.0/sprint/43/issue"):
            if self.agile_status != 204:
                return httpx.Response(self.agile_status, json={"errorMessages": ["sprint closed"]})
            return httpx.Response(204)
        return httpx.Response(404, json={"errorMessages": ["unexpected"]})

    def posted(self, suffix: str) -> list[dict | None]:
        return [b for m, p, b in self.requests if m == "POST" and p.endswith(suffix)]

    def agile(self) -> list[str]:
        return [p for _, p, _ in self.requests if "/rest/agile/" in p]


class FakeSprint:
    def __init__(self, sprints: list[Sprint]):
        self.latest_sprints = sprints
        self.fetches = 0

    async def fetch(self) -> SprintView:
        self.fetches += 1
        return SprintView([])


class Editor:
    """Fake $EDITOR: returns scripted results in turn and records what it was given."""

    def __init__(self, *results):
        self.results = list(results)
        self.seen: list[str] = []

    def __call__(self, text: str) -> str | None:
        self.seen.append(text)
        result = self.results.pop(0)
        return result(text) if callable(result) else result


def filled(summary: str = SUMMARY, type_: str = "Story", sprint: str = "current") -> str:
    return (TEMPLATE.replace("Summary:\n", f"Summary: {summary}\n")
            .replace("Type: Story\n", f"Type: {type_}\n" if type_ else "Type:\n")
            .replace("Sprint: current\n", f"Sprint: {sprint}\n")
            + "Some details.\n")


@pytest.fixture
def state(glance_state):
    """The per-test state dir set by conftest's autouse fixture."""
    return glance_state


def make_app(monkeypatch, editor: Editor, jira: Jira, *, sprints=(S42,), dry_run=False, cfg=CFG):
    async def sessions() -> SessionsView:
        return SessionsView([], None)

    async def worktrees(untracked: bool) -> list:
        return []

    async def podman() -> list[EngineList]:
        return []

    client = JiraClient(cfg, token=lambda: "fake-token", transport=httpx.MockTransport(jira))
    sprint = FakeSprint(list(sprints))
    srcs = Sources(sessions, worktrees, podman, sprint, jira_client=client)
    config = Config(SLOW, None, [], cfg, [], Path("/nonexistent/glance.toml"), False)
    monkeypatch.setattr(app_module, "TicketFlow", functools.partial(TicketFlow, editor=editor))
    app = GlanceApp(config, dry_run=dry_run, sources=srcs)
    app.suspend = contextlib.nullcontext
    app.notes = []
    app.notify = lambda message, **kw: app.notes.append(str(message))
    return app, sprint


async def settle(pilot, cond, tries: int = 100) -> None:
    for _ in range(tries):
        if cond():
            return
        await pilot.pause(0.01)
    assert cond()


def preview(app) -> PreviewScreen | None:
    screen = app.screen
    return screen if isinstance(screen, PreviewScreen) else None


async def test_flow_validation_loop(monkeypatch):
    editor = Editor(filled(type_=""), None)
    app, _ = make_app(monkeypatch, editor, Jira())
    async with app.run_test() as pilot:
        await pilot.press("n")
        await settle(pilot, lambda: "editor exited with an error; draft kept" in app.notes)
    assert len(editor.seen) == 2
    assert editor.seen[0] == TEMPLATE
    assert editor.seen[1].startswith("# ERROR: ")
    assert "Type is required" in editor.seen[1].splitlines()[0]
    assert f"Summary: {SUMMARY}" in editor.seen[1]


async def test_flow_preview_submit(monkeypatch):
    jira = Jira()
    editor = Editor(filled())
    app, sprint = make_app(monkeypatch, editor, jira)
    async with app.run_test() as pilot:
        await settle(pilot, lambda: sprint.fetches >= 1)
        await pilot.press("n")
        await settle(pilot, lambda: preview(app) is not None)
        shown = preview(app).body_text.plain
        assert SUMMARY in shown and "Sprint 42" in shown and "agile" in shown
        await pilot.press("y")
        await settle(pilot, lambda: "created DEMO-1" in app.notes)
        await settle(pilot, lambda: sprint.fetches >= 2)
    [body] = jira.posted("/rest/api/3/issue")
    fields = body["fields"]
    assert fields["project"] == {"key": "DEMO"}
    assert fields["issuetype"] == {"id": "2"}
    assert fields["summary"] == SUMMARY
    assert fields["assignee"] == {"accountId": ACCOUNT}
    assert fields["description"]["type"] == "doc"
    assert SPRINT_FIELD not in fields
    assert jira.posted("/rest/agile/1.0/sprint/42/issue") == [{"issues": ["DEMO-1"]}]
    assert ticket.load_draft() is None


async def test_flow_dry_run_sends_nothing(monkeypatch):
    jira = Jira()
    app, _ = make_app(monkeypatch, Editor(filled()), jira, dry_run=True)
    async with app.run_test() as pilot:
        await pilot.press("n")
        await settle(pilot, lambda: preview(app) is not None)
        shown = preview(app).body_text.plain
        assert '"summary": "Fix the login redirect"' in shown
        assert "dry run" in shown
        await pilot.press("y")
        await settle(pilot, lambda: "dry run: nothing sent" in app.notes)
        assert preview(app) is None
    assert jira.posted("/rest/api/3/issue") == []
    assert jira.agile() == []


async def test_flow_dry_run_from_config(monkeypatch):
    jira = Jira()
    cfg = JiraConfig(**{**CFG.__dict__, "dry_run": True})
    app, _ = make_app(monkeypatch, Editor(filled()), jira, cfg=cfg)
    async with app.run_test() as pilot:
        await pilot.press("n")
        await settle(pilot, lambda: preview(app) is not None)
        await pilot.press("enter")
        await settle(pilot, lambda: "dry run: nothing sent" in app.notes)
    assert jira.posted("/rest/api/3/issue") == []


async def test_flow_cancel_unchanged(monkeypatch, state):
    jira = Jira()
    app, _ = make_app(monkeypatch, Editor(lambda text: text), jira)
    async with app.run_test() as pilot:
        await pilot.press("n")
        await settle(pilot, lambda: "cancelled" in app.notes)
    assert jira.requests == []
    assert ticket.load_draft() is None


async def test_flow_cancel_empty_summary_clears_draft(monkeypatch):
    ticket.save_draft(filled())
    jira = Jira()
    app, _ = make_app(monkeypatch, Editor(filled(summary="")), jira)
    async with app.run_test() as pilot:
        await pilot.press("n")
        await settle(pilot, lambda: isinstance(app.screen, ResumeScreen))
        await pilot.press("y")
        await settle(pilot, lambda: "cancelled" in app.notes)
    assert jira.requests == []
    assert ticket.load_draft() is None


async def test_editor_failure_keeps_draft(monkeypatch, state):
    first = filled(type_="")
    editor = Editor(first, None)
    app, _ = make_app(monkeypatch, editor, Jira())
    async with app.run_test() as pilot:
        await pilot.press("n")
        await settle(pilot, lambda: "editor exited with an error; draft kept" in app.notes)
    path = state / "draft.txt"
    assert path.exists()
    assert path.read_text() == editor.seen[-1]
    assert f"Summary: {SUMMARY}" in path.read_text()


def test_run_editor_nonzero_exit_returns_none(monkeypatch):
    monkeypatch.setenv("EDITOR", "sh -c 'exit 1' --")
    assert run_editor("hello\n") is None


def test_run_editor_true_returns_text_unchanged(monkeypatch):
    monkeypatch.setenv("EDITOR", "true")
    assert run_editor("hello\n") == "hello\n"


async def test_flow_resume_draft(monkeypatch):
    saved = filled(summary="Resumed summary")
    ticket.save_draft(saved)
    editor = Editor(None)
    app, _ = make_app(monkeypatch, editor, Jira())
    async with app.run_test() as pilot:
        await pilot.press("n")
        await settle(pilot, lambda: isinstance(app.screen, ResumeScreen))
        await pilot.press("y")
        await settle(pilot, lambda: len(editor.seen) == 1)
    assert editor.seen == [saved]


async def test_flow_decline_resume_uses_template(monkeypatch):
    ticket.save_draft(filled(summary="Old summary"))
    editor = Editor(None)
    app, _ = make_app(monkeypatch, editor, Jira())
    async with app.run_test() as pilot:
        await pilot.press("n")
        await settle(pilot, lambda: isinstance(app.screen, ResumeScreen))
        await pilot.press("n")
        await settle(pilot, lambda: len(editor.seen) == 1)
    assert editor.seen == [TEMPLATE]


async def test_flow_add_to_sprint_partial_failure(monkeypatch):
    jira = Jira(agile_status=400)
    app, _ = make_app(monkeypatch, Editor(filled()), jira)
    async with app.run_test() as pilot:
        await pilot.press("n")
        await settle(pilot, lambda: preview(app) is not None)
        await pilot.press("y")
        await settle(pilot, lambda: any(n.startswith("created DEMO-1 but") for n in app.notes))
    assert "created DEMO-1 but not added to sprint: 400: sprint closed" in app.notes
    assert "created DEMO-1" not in app.notes
    assert ticket.load_draft() is None


async def test_flow_sprint_on_create_skips_agile(monkeypatch):
    jira = Jira(sprint_on_create=True)
    app, _ = make_app(monkeypatch, Editor(filled()), jira)
    async with app.run_test() as pilot:
        await pilot.press("n")
        await settle(pilot, lambda: preview(app) is not None)
        assert "on create" in preview(app).body_text.plain
        await pilot.press("y")
        await settle(pilot, lambda: "created DEMO-1" in app.notes)
    [body] = jira.posted("/rest/api/3/issue")
    assert body["fields"][SPRINT_FIELD] == 42
    assert jira.agile() == []


async def test_flow_two_sprints_picker(monkeypatch):
    jira = Jira()
    app, _ = make_app(monkeypatch, Editor(filled()), jira, sprints=(S42, S43))
    async with app.run_test() as pilot:
        await pilot.press("n")
        await settle(pilot, lambda: preview(app) is not None)
        shown = preview(app).body_text.plain
        assert "Sprint 42" in shown and "Sprint 43" in shown
        await pilot.press("y")  # ignored until a sprint is picked
        await pilot.pause()
        assert preview(app) is not None
        await pilot.press("2")
        await pilot.pause()
        await pilot.press("y")
        await settle(pilot, lambda: "created DEMO-1" in app.notes)
    assert jira.posted("/rest/agile/1.0/sprint/43/issue") == [{"issues": ["DEMO-1"]}]


async def test_flow_preview_edit_and_escape(monkeypatch):
    editor = Editor(filled(), filled(summary="Second try"))
    jira = Jira()
    app, _ = make_app(monkeypatch, editor, jira)
    async with app.run_test() as pilot:
        await pilot.press("n")
        await settle(pilot, lambda: preview(app) is not None)
        await pilot.press("e")
        await settle(pilot, lambda: len(editor.seen) == 2 and preview(app) is not None)
        assert "Second try" in preview(app).body_text.plain
        await pilot.press("escape")
        await settle(pilot, lambda: "cancelled; draft kept" in app.notes)
    assert jira.posted("/rest/api/3/issue") == []
    assert "Second try" in ticket.load_draft()


async def test_flow_create_failure_keeps_draft(monkeypatch):
    jira = Jira(create_status=400)
    app, _ = make_app(monkeypatch, Editor(filled()), jira)
    async with app.run_test() as pilot:
        await pilot.press("n")
        await settle(pilot, lambda: preview(app) is not None)
        await pilot.press("y")
        await settle(pilot, lambda: any(n.startswith("create failed") for n in app.notes))
    [note] = [n for n in app.notes if n.startswith("create failed")]
    assert "400" in note and "\x1b" not in note
    assert SUMMARY in ticket.load_draft()


async def test_flow_jira_error_loops_to_editor(monkeypatch):
    def dead(req):
        raise httpx.ConnectError("refused")

    editor = Editor(filled(), lambda text: text)
    app, _ = make_app(monkeypatch, editor, dead)
    async with app.run_test() as pilot:
        await pilot.press("n")
        await settle(pilot, lambda: "cancelled; draft kept" in app.notes)
    assert editor.seen[1].splitlines()[0] == "# ERROR: jira: network: ConnectError"
    assert SUMMARY in ticket.load_draft()


async def test_new_ticket_without_jira(monkeypatch):
    async def sessions() -> SessionsView:
        return SessionsView([], None)

    async def worktrees(untracked: bool) -> list:
        return []

    config = Config(SLOW, None, [], None, [], Path("/nonexistent/glance.toml"), False,
                    containers=ContainersConfig(podman=False))
    app = GlanceApp(config, sources=Sources(sessions, worktrees, None, None))
    notes = []
    app.notify = lambda message, **kw: notes.append(str(message))
    async with app.run_test() as pilot:
        await pilot.press("n")
        await pilot.pause()
    assert notes == ["jira not configured"]



def test_state_dir_isolated_by_default(tmp_path):
    assert state_dir() == tmp_path / "state"
    assert Path("~/.local/state/glance").expanduser() not in state_dir().parents


async def test_flow_resume_unchanged_reaches_preview(monkeypatch):
    saved = filled()
    ticket.save_draft(saved)
    jira = Jira()
    editor = Editor(lambda text: text)
    app, _ = make_app(monkeypatch, editor, jira)
    async with app.run_test() as pilot:
        await pilot.press("n")
        await settle(pilot, lambda: isinstance(app.screen, ResumeScreen))
        await pilot.press("y")
        await settle(pilot, lambda: preview(app) is not None)
        await pilot.press("y")
        await settle(pilot, lambda: "created DEMO-1" in app.notes)
    assert editor.seen == [saved]
    assert len(jira.posted("/rest/api/3/issue")) == 1
    assert ticket.load_draft() is None


async def test_flow_error_round_unchanged_stops_and_keeps_draft(monkeypatch):
    editor = Editor(filled(type_=""), lambda text: text)
    jira = Jira()
    app, _ = make_app(monkeypatch, editor, jira)
    async with app.run_test() as pilot:
        await pilot.press("n")
        await settle(pilot, lambda: "cancelled; draft kept" in app.notes)
    assert len(editor.seen) == 2 and editor.seen[1].startswith("# ERROR: ")
    assert ticket.load_draft() == editor.seen[1]
    assert jira.posted("/rest/api/3/issue") == []


async def test_flow_created_but_draft_not_cleared(monkeypatch, state):
    from glance import ticket_flow

    def broken_clear():
        raise PermissionError(13, "Permission denied")

    monkeypatch.setattr(ticket_flow, "clear_draft", broken_clear)
    jira = Jira()
    app, sprint = make_app(monkeypatch, Editor(filled()), jira)
    async with app.run_test() as pilot:
        await settle(pilot, lambda: sprint.fetches >= 1)
        await pilot.press("n")
        await settle(pilot, lambda: preview(app) is not None)
        await pilot.press("y")
        await settle(pilot, lambda: any("created DEMO-1" in n for n in app.notes))
        await settle(pilot, lambda: sprint.fetches >= 2)  # on_created still ran
        flow = app._ticket
        await settle(pilot, lambda: not flow.busy)
    [note] = [n for n in app.notes if "created DEMO-1" in n]
    assert "draft not cleared" in note
    assert jira.posted("/rest/agile/1.0/sprint/42/issue") == [{"issues": ["DEMO-1"]}]
    assert not any("internal error" in n for n in app.notes)


async def test_flow_created_draft_not_cleared_and_not_added_to_sprint(monkeypatch, state):
    from glance import ticket_flow

    def broken_clear():
        raise OSError("disk gone")

    monkeypatch.setattr(ticket_flow, "clear_draft", broken_clear)
    app, _ = make_app(monkeypatch, Editor(filled()), Jira(agile_status=400))
    async with app.run_test() as pilot:
        await pilot.press("n")
        await settle(pilot, lambda: preview(app) is not None)
        await pilot.press("y")
        await settle(pilot, lambda: any("created DEMO-1" in n for n in app.notes))
    [note] = [n for n in app.notes if "created DEMO-1" in n]
    assert "draft not cleared" in note and "not added to sprint: 400: sprint closed" in note


async def test_flow_on_created_failure_is_contained(monkeypatch, state):
    app, sprint = make_app(monkeypatch, Editor(filled()), Jira())
    async with app.run_test() as pilot:
        await settle(pilot, lambda: sprint.fetches >= 1)
        flow = app._ticket_flow()

        def boom():
            raise RuntimeError("refresh failed")

        flow._on_created = boom
        await pilot.press("n")
        await settle(pilot, lambda: preview(app) is not None)
        await pilot.press("y")
        await settle(pilot, lambda: "created DEMO-1" in app.notes)
        await settle(pilot, lambda: not flow.busy)
        assert app.return_code is None
    assert not any("internal error" in n for n in app.notes)


async def test_flow_editor_cannot_start_keeps_draft(monkeypatch, state):
    first = filled(type_="")

    def missing(text):
        raise FileNotFoundError(2, "No such file or directory")

    editor = Editor(first, missing)
    app, _ = make_app(monkeypatch, editor, Jira())
    async with app.run_test() as pilot:
        await pilot.press("n")
        await settle(pilot, lambda: "could not start the editor; draft kept" in app.notes)
        assert app.return_code is None
    assert (state / "draft.txt").read_text() == editor.seen[-1]


async def test_flow_unexpected_error_is_reported_by_type(monkeypatch, state):
    from glance import ticket_flow

    async def broken_resolve(*args, **kw):
        raise KeyError("id")

    monkeypatch.setattr(ticket_flow, "resolve", broken_resolve)
    app, _ = make_app(monkeypatch, Editor(filled()), Jira())
    async with app.run_test() as pilot:
        await pilot.press("n")
        await settle(pilot, lambda: "ticket: internal error: KeyError" in app.notes)
        flow = app._ticket
        await settle(pilot, lambda: not flow.busy)
        assert app.return_code is None
        await pilot.press("4")
        await pilot.pause()
        assert [n for n in app.PANELS if app.panel(n).display] == ["sessions"]


class GatedJira(Jira):
    """Holds POST /issue until released; the handler is async so the gate does not block the loop."""

    def __init__(self):
        super().__init__()
        self.gate = asyncio.Event()
        self.in_flight = asyncio.Event()

    async def __call__(self, req):
        if req.method == "POST" and req.url.path.endswith("/rest/api/3/issue"):
            body = json.loads(req.content)
            self.requests.append((req.method, req.url.path, body))
            self.in_flight.set()
            await self.gate.wait()
            return httpx.Response(201, json={"key": "DEMO-1"})
        return super().__call__(req)


async def test_quit_during_create_posts_once(monkeypatch, state):
    jira = GatedJira()
    app, sprint = make_app(monkeypatch, Editor(filled()), jira)
    async with app.run_test() as pilot:
        await settle(pilot, lambda: sprint.fetches >= 1)
        await pilot.press("n")
        await settle(pilot, lambda: preview(app) is not None)
        await pilot.press("y")
        await settle(pilot, lambda: jira.in_flight.is_set())
        app.exit()
        await pilot.pause(0.05)
        jira.gate.set()
    assert len(jira.posted("/rest/api/3/issue")) == 1
    assert ticket.load_draft() is None


async def test_killed_mid_create_leaves_marker(monkeypatch, state):
    from glance.config import JiraConfig  # noqa: F401
    from glance.ticket import Draft, Resolved

    class Dying:
        async def create_issue(self, payload):
            raise asyncio.CancelledError

    flow = TicketFlow(object(), Dying(), CFG, lambda: [], dry_run=False)
    text = filled()
    ticket.save_draft(text)
    draft = Draft("DEMO", "Story", SUMMARY, None, (), "none", "none", "")
    resolved = Resolved("2", None, None, (), None)
    with pytest.raises(asyncio.CancelledError):
        await flow._submit(draft, resolved, None, text)
    saved = ticket.load_draft()
    assert saved.split("\n")[0] == ticket.SUBMITTED_MARK
    assert ticket.unmark(saved) == text


async def test_create_failure_resaves_draft_without_marker(monkeypatch, state):
    jira = Jira(create_status=400)
    app, sprint = make_app(monkeypatch, Editor(filled()), jira)
    async with app.run_test() as pilot:
        await settle(pilot, lambda: sprint.fetches >= 1)
        await pilot.press("n")
        await settle(pilot, lambda: preview(app) is not None)
        await pilot.press("y")
        await settle(pilot, lambda: any("create failed" in n for n in app.notes))
    assert ticket.load_draft() == filled()


async def test_resume_shows_submitted_warning(monkeypatch, state):
    ticket.mark_submitting(filled())
    app, _ = make_app(monkeypatch, Editor(None), Jira())
    async with app.run_test() as pilot:
        await pilot.press("n")
        await settle(pilot, lambda: isinstance(app.screen, ResumeScreen))
        assert "may already have been created" in app.screen.prompt_text
        await pilot.press("escape")


MAYBE = "create may have succeeded \u2014 check Jira before resubmitting"


class OddJira(Jira):
    """Jira whose POST /issue answers with a scripted response or raises a scripted error."""

    def __init__(self, outcome):
        super().__init__()
        self.outcome = outcome

    def __call__(self, req):
        if req.method == "POST" and req.url.path.endswith("/rest/api/3/issue"):
            self.requests.append((req.method, req.url.path, None))
            if isinstance(self.outcome, Exception):
                raise self.outcome
            return self.outcome
        return super().__call__(req)


async def submit_with(monkeypatch, jira, notice):
    app, sprint = make_app(monkeypatch, Editor(filled()), jira)
    async with app.run_test() as pilot:
        await settle(pilot, lambda: sprint.fetches >= 1)
        await pilot.press("n")
        await settle(pilot, lambda: preview(app) is not None)
        await pilot.press("y")
        await settle(pilot, lambda: any(notice in n for n in app.notes))
    return app


async def test_create_400_removes_marker(monkeypatch, state):
    app = await submit_with(monkeypatch, Jira(create_status=400), "create failed")
    assert ticket.load_draft() == filled()
    assert MAYBE not in app.notes


@pytest.mark.parametrize("outcome", [
    httpx.ConnectError("boom"),
    httpx.Response(503, json={"errorMessages": ["down"]}),
    httpx.Response(200, content=b"<html>not json</html>"),
], ids=["network", "503", "bad-2xx-body"])
async def test_uncertain_create_keeps_marker(monkeypatch, state, outcome):
    jira = OddJira(outcome)
    app = await submit_with(monkeypatch, jira, MAYBE)
    saved = ticket.load_draft()
    assert saved.split("\n")[0] == ticket.SUBMITTED_MARK
    assert ticket.unmark(saved) == filled()
    assert not any("create failed" in n for n in app.notes)
    assert len(jira.posted("/rest/api/3/issue")) == 1


async def test_quit_during_create_timeout_keeps_marker(monkeypatch, state):
    class TimingOut(GatedJira):
        async def __call__(self, req):
            if req.method == "POST" and req.url.path.endswith("/rest/api/3/issue"):
                self.requests.append((req.method, req.url.path, None))
                self.in_flight.set()
                await self.gate.wait()
                raise httpx.ReadTimeout("slow")
            return Jira.__call__(self, req)

    jira = TimingOut()
    app, sprint = make_app(monkeypatch, Editor(filled()), jira)
    async with app.run_test() as pilot:
        await settle(pilot, lambda: sprint.fetches >= 1)
        await pilot.press("n")
        await settle(pilot, lambda: preview(app) is not None)
        await pilot.press("y")
        await settle(pilot, lambda: jira.in_flight.is_set())
        app.exit()
        await pilot.pause(0.05)
        jira.gate.set()
    assert len(jira.posted("/rest/api/3/issue")) == 1
    assert ticket.load_draft().split("\n")[0] == ticket.SUBMITTED_MARK
