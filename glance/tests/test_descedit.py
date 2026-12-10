"""descedit: `e` in the description popup edits the description as markdown, confirms a diff, then writes it."""

import contextlib
import os
import stat

from glance.descedit import (ConfirmScreen, DescriptionEditor, diff_text, draft_path, edit_markdown, load_draft,
                             save_draft)
from glance.jira_api import JiraError

KEY = "DEMO-7"


def t(s, *marks):
    node = {"type": "text", "text": s}
    if marks:
        node["marks"] = [{"type": m} for m in marks]
    return node


def doc(*paras):
    return {"type": "doc", "version": 1, "content": [{"type": "paragraph", "content": list(p)} for p in paras]}


BASE = doc([t("Export every row as CSV.")])
MENTIONED = doc([t("ask "), {"type": "mention", "attrs": {"id": "acc-1", "text": "@Ann", "accessLevel": "CONTAINER",
                                                           "localId": "z"}}, t(" first")])
TABLE = {"type": "doc", "version": 1, "content": [{"type": "table", "content": []}]}


class FakeApp:
    def __init__(self, answers=()):
        self.notes: list[tuple[str, str]] = []
        self.answers = list(answers)
        self.screens: list[ConfirmScreen] = []
        self.suspend = contextlib.nullcontext

    def notify(self, message, *, severity="information", markup=True):
        self.notes.append((severity, str(message)))

    async def push_screen_wait(self, screen):
        self.screens.append(screen)
        return self.answers.pop(0)


class FakeJira:
    def __init__(self, *descriptions, write_error=None, read_error=None):
        self.descriptions = list(descriptions)  # one per read; the last repeats
        self.reads: list[bool] = []
        self.writes: list[tuple[str, dict | None]] = []
        self.write_error = write_error
        self.read_error = read_error

    async def issue(self, key, *, fresh=False):
        self.reads.append(fresh)
        if self.read_error is not None:
            raise self.read_error
        desc = self.descriptions.pop(0) if len(self.descriptions) > 1 else self.descriptions[0]
        return {"key": key, "summary": "s", "description": desc}

    async def update_description(self, key, description):
        if self.write_error is not None:
            raise self.write_error
        self.writes.append((key, description))


def editor_returning(*texts):
    seen: list[str] = []
    replies = list(texts)

    def editor(text):
        seen.append(text)
        return replies.pop(0)

    editor.seen = seen
    return editor


async def run(app, jira, editor, **kw):
    written = []
    flow = DescriptionEditor(app, jira, KEY, editor=editor, on_written=lambda: written.append(1), **kw)
    assert flow.busy
    await flow.run()
    assert not flow.busy
    return written


async def test_edit_confirm_and_write_only_the_description():
    app, jira = FakeApp(["write"]), FakeJira(BASE)
    editor = editor_returning("Export every row as **CSV**.\n")
    written = await run(app, jira, editor)
    assert editor.seen == ["Export every row as CSV.\n"]
    assert jira.reads == [True, True]  # past the cache: at the start and again right before writing
    assert jira.writes == [(KEY, doc([t("Export every row as "), t("CSV", "strong"), t(".")]))]
    assert written == [1]
    assert app.notes[-1] == ("information", f"{KEY}: description updated")
    screen = app.screens[0]
    assert (screen._before, screen._after) == ("Export every row as CSV.\n", "Export every row as **CSV**.\n")
    diff = diff_text(screen._before, screen._after).plain
    assert "-Export every row as CSV.\n+Export every row as **CSV**.\n" in diff
    assert not draft_path(KEY).exists()


async def test_unchanged_text_writes_nothing():
    app, jira = FakeApp(), FakeJira(BASE)
    await run(app, jira, editor_returning("Export every row as CSV.\n\n\n"))
    assert jira.writes == [] and app.screens == []
    assert app.notes == [("information", f"{KEY}: no change")]


async def test_unsupported_content_is_refused_before_the_editor():
    app, jira = FakeApp(), FakeJira(TABLE)
    editor = editor_returning()
    await run(app, jira, editor)
    assert editor.seen == [] and jira.writes == []
    assert app.notes == [("warning", f"{KEY}: can't edit this description here (table); edit it in Jira (o opens it)")]


async def test_discard_writes_nothing_and_edit_again_reopens_the_text():
    app, jira = FakeApp(["edit", None]), FakeJira(BASE)
    editor = editor_returning("first try\n", "second try\n")
    await run(app, jira, editor)
    assert editor.seen == ["Export every row as CSV.\n", "first try\n"]
    assert jira.writes == []
    assert app.notes[-1] == ("information", f"{KEY}: edit discarded")
    assert not draft_path(KEY).exists()


async def test_upstream_change_refuses_and_keeps_a_draft_that_reopens(glance_state):
    changed = doc([t("Someone else edited this.")])
    app, jira = FakeApp(["write"]), FakeJira(BASE, changed)
    await run(app, jira, editor_returning("my version\n"))
    assert jira.writes == []
    severity, note = app.notes[-1]
    assert severity == "error" and "changed in Jira since you started editing; nothing written" in note
    assert str(draft_path(KEY)) in note
    assert load_draft(KEY) == "my version\n"
    assert stat.S_IMODE(os.stat(draft_path(KEY)).st_mode) == 0o600

    # The next `e` opens the draft; the diff compares it with Jira's current text.
    app2, jira2 = FakeApp(["write"]), FakeJira(changed)
    editor = editor_returning("my version, merged\n")
    await run(app2, jira2, editor)
    assert editor.seen == ["my version\n"]
    assert "opening your saved draft" in app2.notes[0][1]
    assert app2.screens[0]._before == "Someone else edited this.\n"
    assert jira2.writes == [(KEY, doc([t("my version, merged")]))]
    assert load_draft(KEY) is None


async def test_failed_write_keeps_the_draft():
    app, jira = FakeApp(["write"]), FakeJira(BASE, write_error=JiraError("400: description is invalid"))
    written = await run(app, jira, editor_returning("new text\n"))
    assert written == []
    assert app.notes[-1][0] == "error" and "not written: 400: description is invalid" in app.notes[-1][1]
    assert load_draft(KEY) == "new text\n"


async def test_unexpected_write_failure_still_keeps_the_draft():
    app, jira = FakeApp(["write"]), FakeJira(BASE, write_error=RuntimeError("boom"))
    await run(app, jira, editor_returning("new text\n"))
    assert "not written: internal error: RuntimeError" in app.notes[-1][1]
    assert load_draft(KEY) == "new text\n"


async def test_read_error_is_reported():
    app, jira = FakeApp(), FakeJira(BASE, read_error=JiraError("404: Issue does not exist"))
    await run(app, jira, editor_returning())
    assert app.notes == [("error", f"{KEY}: 404: Issue does not exist")]


async def test_editor_failure_keeps_only_edited_text():
    app, jira = FakeApp(), FakeJira(BASE)
    await run(app, jira, editor_returning(None))
    assert app.notes == [("warning", f"{KEY}: the editor exited with an error")]
    assert load_draft(KEY) is None

    save_draft(KEY, "a saved draft\n")
    app = FakeApp()
    await run(app, FakeJira(BASE), editor_returning(None))
    assert app.notes[-1][0] == "error" and "the editor exited with an error" in app.notes[-1][1]
    assert load_draft(KEY) == "a saved draft\n"


async def test_editor_that_cannot_start_is_reported():
    def broken(text):
        raise FileNotFoundError("nvim")

    app = FakeApp()
    await run(app, FakeJira(BASE), broken)
    assert app.notes == [("warning", f"{KEY}: could not start the editor")]


async def test_dry_run_writes_nothing():
    app, jira = FakeApp(["write"]), FakeJira(BASE)
    await run(app, jira, editor_returning("new\n"), dry_run=True)
    assert jira.writes == [] and jira.reads == [True]
    assert app.screens[0]._dry_run
    assert app.notes[-1] == ("information", f"{KEY}: dry run: nothing written")


async def test_existing_mentions_are_written_back_exactly():
    app, jira = FakeApp(["write"]), FakeJira(MENTIONED)
    editor = editor_returning("ask @[Ann](accountId:acc-1) first, please\n")
    await run(app, jira, editor)
    assert editor.seen == ["ask @[Ann](accountId:acc-1) first\n"]
    para = jira.writes[0][1]["content"][0]["content"]
    assert para[1] == {"type": "mention", "attrs": {"id": "acc-1", "text": "@Ann", "accessLevel": "CONTAINER"}}


async def test_clearing_the_text_clears_the_description():
    app, jira = FakeApp(["write"]), FakeJira(BASE)
    await run(app, jira, editor_returning("   \n"))
    assert jira.writes == [(KEY, None)]


def test_edit_markdown_uses_a_md_file_and_reports_failure(monkeypatch):
    monkeypatch.setenv("EDITOR", "true")
    assert edit_markdown("hello\n") == "hello\n"
    monkeypatch.setenv("EDITOR", "false")
    assert edit_markdown("hello\n") is None
    seen = []
    monkeypatch.setattr("subprocess.call", lambda argv: seen.append(argv) or 0)
    monkeypatch.setenv("EDITOR", "nvim -u NONE")
    edit_markdown("x")
    assert seen[0][:3] == ["nvim", "-u", "NONE"] and seen[0][3].endswith(".md")
