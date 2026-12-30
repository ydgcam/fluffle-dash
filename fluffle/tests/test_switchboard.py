import copy
import threading
import time

import pytest

from fluffle.client import DaemonError, NotRunning
from fluffle.switchboard import Switchboard
from fluffle.worksite import Worksite


def msg(i, sender="s1", recipient="s2", kind="request", body="run tests", state="held", fluffle_id=1):
    return {"id": i, "fluffle_id": fluffle_id, "sender": sender, "recipient": recipient,
            "kind": kind, "body": body, "state": state, "edited_body": None,
            "created": 0.0, "decided": None}


def sess(sid, name, status="idle", cwd="/work"):
    return {"pid": 1, "cwd": cwd, "kind": "interactive", "startedAt": 0,
            "sessionId": sid, "name": name, "status": status}


def base_state():
    return {
        "fluffles": [{"id": 1, "name": "tooling"}, {"id": 2, "name": "mail"}],
        "members": [
            {"session_id": "s1", "name": "peek", "fluffle_id": 1, "joined": 0, "left": None},
            {"session_id": "s2", "name": "mailer", "fluffle_id": 1, "joined": 0, "left": None},
        ],
        "held": [msg(7)],
        "rules": [{"id": 3, "fluffle_id": 1, "sender": "s1", "recipient": "s2",
                   "created": 0, "revoked": None}],
        "log": {"1": [msg(7)], "2": []},
        "sessions": [sess("s1", "peek", "busy"), sess("s2", "mailer", "idle"),
                     sess("s9", "loose", "idle", "/tmp/loose")],
        "waiters": ["s1"],
        "removed": [],
        "sessions_age": 1.0,
    }


class Fake:
    def __init__(self, state=None):
        self.state = state or base_state()
        self.ops = []
        self.raises = None
        self.mutate_error = None

    def __call__(self, op, *, timeout=5.0):
        if self.raises:
            raise self.raises
        if op["op"] == "state":
            return {"ok": True, **copy.deepcopy(self.state)}
        self.ops.append(op)
        if self.mutate_error:
            raise DaemonError(self.mutate_error)
        return {"ok": True}


def text_of(app, sel):
    w = app.query_one(sel)
    if hasattr(w, "option_count"):
        return "\n".join(str(w.get_option_at_index(i).prompt) for i in range(w.option_count))
    r = w.render()
    return r.plain if hasattr(r, "plain") else str(r)


async def test_held_request_approve_sends_decide():
    fake = Fake()
    app = Switchboard(call=fake)
    async with app.run_test() as pilot:
        await pilot.pause()
        await pilot.press("a")
        await pilot.pause()
    assert fake.ops == [{"op": "decide", "msg_id": 7, "action": "approve"}]


async def test_A_sends_approve_always():
    fake = Fake()
    async with Switchboard(call=fake).run_test() as pilot:
        await pilot.pause()
        await pilot.press("A")
        await pilot.pause()
    assert fake.ops == [{"op": "decide", "msg_id": 7, "action": "approve_always"}]


async def test_drop():
    fake = Fake()
    async with Switchboard(call=fake).run_test() as pilot:
        await pilot.pause()
        await pilot.press("d")
        await pilot.pause()
    assert fake.ops == [{"op": "decide", "msg_id": 7, "action": "drop"}]


async def test_edit_sends_new_body_and_empty_cancels():
    fake = Fake()
    bodies = []
    results = iter(["new body\n", "  \n", "run tests \n"])

    def editor(body):
        bodies.append(body)
        return next(results)

    async with Switchboard(call=fake, editor=editor).run_test() as pilot:
        await pilot.pause()
        for _ in range(3):
            await pilot.press("e")
            await pilot.pause()
    assert bodies == ["run tests"] * 3
    assert fake.ops == [{"op": "decide", "msg_id": 7, "action": "edit", "body": "new body\n"}]


def by_cwd(branch):
    """A worksite resolver whose branch is `branch(launch cwd)`, as a stand-in for fluffle.worksite.Resolver."""
    def resolve(sid, launch_cwd, name):
        return Worksite(None, None, branch(launch_cwd or ""), None, "launch")
    return resolve


def branches(cwd):
    return {"/tmp/loose": "main"}.get(cwd)


async def test_invite_lists_only_uninvited_sessions():
    fake = Fake()
    app = Switchboard(call=fake, resolver=by_cwd(branches))
    async with app.run_test() as pilot:
        await pilot.pause()
        await pilot.press("i")
        await pilot.pause()
        opts = app.screen.query_one("OptionList")
        assert opts.option_count == 1
        prompt = str(opts.get_option_at_index(0).prompt)
        assert "loose" in prompt and "idle" in prompt and "/tmp/loose" in prompt
        assert "main" in prompt
        await pilot.press("enter")
        await pilot.pause()
        assert app.screen.query_one("Input").value == "loose@main"
        await pilot.press("enter")
        await pilot.pause()
    assert fake.ops == [{"op": "invite", "fluffle_id": 1, "sid": "s9", "name": "loose@main"}]


async def test_invite_name_can_be_edited_or_cancelled():
    fake = Fake()
    app = Switchboard(call=fake, resolver=by_cwd(branches))
    async with app.run_test() as pilot:
        await pilot.pause()
        await pilot.press("i", "enter")
        await pilot.pause()
        await pilot.press("escape")  # cancels the whole invite
        await pilot.pause()
        assert len(app.screen_stack) == 1
        assert fake.ops == []
        await pilot.press("i", "enter")
        await pilot.pause()
        app.screen.query_one("Input").value = "helper"
        await pilot.press("enter")
        await pilot.pause()
    assert fake.ops == [{"op": "invite", "fluffle_id": 1, "sid": "s9", "name": "helper"}]


async def test_invite_picker_shows_home_relative_cwd_and_age(monkeypatch):
    import os
    import time
    monkeypatch.setenv("HOME", "/Users/someone")
    fake = Fake()
    fake.state["sessions"].append(dict(sess("s8", "app-3c", cwd="/Users/someone/code/app"),
                                       startedAt=str(int((time.time() - 7200) * 1000))))
    app = Switchboard(call=fake, resolver=by_cwd(lambda cwd: None))
    async with app.run_test(size=(160, 40)) as pilot:
        await pilot.pause()
        await pilot.press("i")
        await pilot.pause()
        opts = app.screen.query_one("OptionList")
        prompt = str(opts.get_option_at_index(1).prompt)
        assert "~/code/app" in prompt and "/Users/someone" not in prompt
        assert "2h ago" in prompt
        await pilot.press("down", "enter")
        await pilot.pause()
        assert app.screen.query_one("Input").value == "app"  # no branch: directory alone
    assert os.environ["HOME"] == "/Users/someone"


async def test_invite_survives_branch_lookup_error():
    def boom(cwd):
        raise OSError("git exploded")
    fake = Fake()
    app = Switchboard(call=fake, resolver=by_cwd(boom))
    async with app.run_test() as pilot:
        await pilot.pause()
        await pilot.press("i", "enter")
        await pilot.pause()
        assert app.screen.query_one("Input").value == "loose"
        await pilot.press("enter")
        await pilot.pause()
    assert fake.ops == [{"op": "invite", "fluffle_id": 1, "sid": "s9", "name": "loose"}]


async def test_unassigned_pane_lists_orphans():
    app = Switchboard(call=Fake())
    async with app.run_test() as pilot:
        await pilot.pause()
        assert text_of(app, "#unassigned-label") == "unassigned (1)"
        row = text_of(app, "#unassigned")
        assert "loose" in row and "idle" in row and "/tmp/loose" in row
        assert app.query_one("#unassigned-label").display and app.query_one("#unassigned").display


async def test_unassigned_pane_lists_a_session_with_two_pids_once():
    st = base_state()
    st["sessions"].append(dict(sess("s9", "loose", "idle", "/tmp/loose"), pid=2))
    app = Switchboard(call=Fake(st), resolver=by_cwd(branches))
    async with app.run_test() as pilot:
        await pilot.pause()
        await app.poll()
        await pilot.pause()
        assert text_of(app, "#unassigned-label") == "unassigned (1)"
        assert app.query_one("#unassigned").option_count == 1


async def test_unassigned_row_is_two_lines_with_branch_looked_up_off_the_ui_loop():
    threads = []

    def branch(cwd):
        threads.append(threading.current_thread())
        return branches(cwd)

    app = Switchboard(call=Fake(), resolver=by_cwd(branch))
    async with app.run_test() as pilot:
        await pilot.pause()
        await app.workers.wait_for_complete()
        first, second = text_of(app, "#unassigned").split("\n")
        assert first.split() == ["loose", "idle"]
        assert second == "/tmp/loose  ⎇ main"
        await app.poll()
        await app.workers.wait_for_complete()
    assert len(threads) == 1  # cached between polls
    assert threads[0] is not threading.main_thread()


async def test_unassigned_branch_is_refreshed_every_five_seconds(monkeypatch):
    current = ["main"]
    app = Switchboard(call=Fake(), resolver=by_cwd(lambda cwd: current[0]))
    now = [1000.0]
    monkeypatch.setattr(app, "_clock", lambda: now[0])
    async with app.run_test() as pilot:
        await pilot.pause()
        await app.workers.wait_for_complete()
        current[0] = "feature"
        now[0] += 4
        await app.poll()
        await app.workers.wait_for_complete()
        assert "⎇ main" in text_of(app, "#unassigned")
        now[0] += 2
        await app.poll()
        await app.workers.wait_for_complete()
        assert "⎇ feature" in text_of(app, "#unassigned")


async def test_unassigned_branch_is_cached_per_session_not_per_directory():
    st = base_state()
    st["sessions"].append(sess("s8", "other", "idle", "/tmp/loose"))
    asked = []

    def resolve(sid, launch_cwd, name):
        asked.append((sid, launch_cwd, name))
        return Worksite(None, None, {"s9": "ABC-1-cart", "s8": "ABC-2-fix"}[sid], None, "work")

    app = Switchboard(call=Fake(st), resolver=resolve)
    async with app.run_test() as pilot:
        await pilot.pause()
        await app.workers.wait_for_complete()
        await pilot.pause()
        rows = text_of(app, "#unassigned")
        assert "⎇ ABC-1-cart" in rows and "⎇ ABC-2-fix" in rows
    assert sorted(asked) == [("s8", "/tmp/loose", "other"), ("s9", "/tmp/loose", "loose")]


async def test_unassigned_branch_lookup_forgets_sessions_that_are_gone():
    class Resolver:
        def __init__(self):
            self.kept = []

        def __call__(self, sid, launch_cwd, name):
            return Worksite(None, None, "main", None, "launch")

        def keep(self, sids):
            self.kept.append(set(sids))

    resolver = Resolver()
    app = Switchboard(call=Fake(), resolver=resolver)
    async with app.run_test() as pilot:
        await pilot.pause()
        await app.workers.wait_for_complete()
        app._branches["gone"] = ("old", 0.0)
        app._branches["s9"] = ("main", -100.0)  # stale: resolved again on the next poll
        await app.poll()
        await app.workers.wait_for_complete()
    assert resolver.kept and resolver.kept[-1] == {"s1", "s2", "s9"}
    assert "gone" not in app._branches and "s9" in app._branches


async def test_unassigned_pane_shows_the_branch_of_where_a_session_works_now(tmp_path):
    """Launched in the main clone (on ABC-1), editing in ABC-2's worktree: the pane shows ABC-2's branch."""
    import json
    import os
    import subprocess

    from fluffle.worksite import Resolver

    def git(*args, cwd):
        subprocess.run(["git", "-c", "user.email=t@example.com", "-c", "user.name=T", *args], cwd=cwd, check=True,
                       capture_output=True)

    main, wt = tmp_path / "app", tmp_path / "app-wt"
    main.mkdir()
    git("init", "-q", "-b", "ABC-1-cart", cwd=main)
    git("commit", "-q", "--allow-empty", "-m", "init", cwd=main)
    git("worktree", "add", "-q", "-b", "ABC-2-fix", str(wt), cwd=main)
    main, wt = os.path.realpath(main), os.path.realpath(wt)
    edit = {"type": "tool_use", "id": "e1", "name": "Edit", "input": {"file_path": wt + "/src/a.py"}}
    t = tmp_path / "cfg" / "projects" / "-app" / "s9.jsonl"
    t.parent.mkdir(parents=True)
    t.write_text(json.dumps({"type": "assistant", "cwd": main, "timestamp": "2026-12-20T10:00:00Z",
                             "message": {"content": [edit]}}) + "\n")
    st = base_state()
    st["sessions"][2] = sess("s9", "loose", "idle", main)
    app = Switchboard(call=Fake(st), resolver=Resolver({"CLAUDE_CONFIG_DIR": str(tmp_path / "cfg")}))
    async with app.run_test(size=(160, 40)) as pilot:
        await pilot.pause()
        await app.workers.wait_for_complete()
        await pilot.pause()
        assert "⎇ ABC-2-fix" in text_of(app, "#unassigned")


async def test_unassigned_row_clips_long_values_to_the_pane():
    st = base_state()
    st["sessions"][2] = dict(sess("s9", "n" * 40, "idle", "/tmp/" + "d" * 60),
                             startedAt=(time.time() - 45 * 86400) * 1000)
    app = Switchboard(call=Fake(st), resolver=by_cwd(lambda cwd: "b" * 40))
    async with app.run_test() as pilot:
        await pilot.pause()
        await app.workers.wait_for_complete()
        await pilot.pause()
        lines = text_of(app, "#unassigned").split("\n")
        assert len(lines) == 2 and all(len(line) <= 26 for line in lines), lines
        assert lines[0].endswith("ago") and "⎇ b" in lines[1]
        opts = app.query_one("#unassigned")
        assert opts.virtual_size.height == 2  # neither line wraps


async def test_unassigned_pane_hidden_when_none():
    fake = Fake()
    app = Switchboard(call=fake)
    async with app.run_test() as pilot:
        await pilot.pause()
        await pilot.press("u")
        assert app.focused.id == "unassigned"
        fake.state["sessions"] = fake.state["sessions"][:2]  # s9 gone
        await app.poll()
        await pilot.pause()
        assert not app.query_one("#unassigned-label").display
        assert not app.query_one("#unassigned").display
        assert app.focused.id == "held"  # focus does not stay on a hidden list
        await pilot.press("u")
        await pilot.pause()
        assert app.focused.id == "held"


UNAVAILABLE = "session list unavailable (claude agents failing); try again shortly"


@pytest.mark.parametrize("age", ["missing", None, 31.0])
async def test_unassigned_pane_says_so_when_the_session_list_is_stale(age):
    st = base_state()
    if age == "missing":
        del st["sessions_age"]  # an older fluffled
    else:
        st["sessions_age"] = age
    fake = Fake(st)
    app = Switchboard(call=fake)
    async with app.run_test() as pilot:
        await pilot.pause()
        assert text_of(app, "#unassigned-label") == "unassigned: session list unavailable"
        assert app.query_one("#unassigned-label").display
        assert not app.query_one("#unassigned").display
        assert app.query_one("#unassigned").option_count == 0
        fake.state["sessions_age"] = 2.0  # listing again
        await app.poll()
        await pilot.pause()
        assert text_of(app, "#unassigned-label") == "unassigned (1)"
        assert app.query_one("#unassigned").display


async def test_unassigned_pane_gives_up_focus_when_the_list_goes_stale():
    fake = Fake()
    app = Switchboard(call=fake)
    async with app.run_test() as pilot:
        await pilot.pause()
        await pilot.press("u")
        assert app.focused.id == "unassigned"
        fake.state["sessions_age"] = 120.0
        await app.poll()
        await pilot.pause()
        assert app.focused.id == "held"


async def test_enter_on_unassigned_picks_fluffle_then_name_then_invites():
    fake = Fake()
    app = Switchboard(call=fake, resolver=by_cwd(branches))
    async with app.run_test() as pilot:
        await pilot.pause()
        await pilot.press("u", "enter")
        await pilot.pause()
        rows = text_of(app.screen, "OptionList")
        assert rows.splitlines() == ["tooling", "mail"]
        await pilot.press("down", "enter")
        await pilot.pause()
        assert app.screen.query_one("Input").value == "loose@main"
        await pilot.press("enter")
        await pilot.pause()
    assert fake.ops == [{"op": "invite", "fluffle_id": 2, "sid": "s9", "name": "loose@main", "brief": True}]


async def test_unassigned_escape_at_either_modal_does_nothing():
    fake = Fake()
    app = Switchboard(call=fake, resolver=by_cwd(branches))
    async with app.run_test() as pilot:
        await pilot.pause()
        await pilot.press("u", "enter")
        await pilot.pause()
        await pilot.press("escape")
        await pilot.pause()
        assert len(app.screen_stack) == 1
        await pilot.press("enter")
        await pilot.pause()
        await pilot.press("enter")  # pick tooling
        await pilot.pause()
        await pilot.press("escape")
        await pilot.pause()
        assert len(app.screen_stack) == 1
    assert fake.ops == []


async def test_unassigned_with_no_fluffles_says_how_to_make_one(monkeypatch):
    st = base_state()
    st.update(fluffles=[], members=[], held=[], sessions=[sess("s9", "loose")])
    app = Switchboard(call=Fake(st))
    said = []
    monkeypatch.setattr(app, "notify", lambda message, **kw: said.append(message))
    async with app.run_test() as pilot:
        await pilot.pause()
        await pilot.press("u", "enter")
        await pilot.pause()
        assert len(app.screen_stack) == 1
    assert said == ["no fluffles yet: create one with n"]


async def test_existing_invite_key_unchanged():
    fake = Fake()
    app = Switchboard(call=fake, resolver=by_cwd(branches))
    async with app.run_test() as pilot:
        await pilot.pause()
        await pilot.press("i", "enter")
        await pilot.pause()
        await pilot.press("enter")
        await pilot.pause()
    assert fake.ops == [{"op": "invite", "fluffle_id": 1, "sid": "s9", "name": "loose@main"}]


async def test_rename_member_prefills_and_sends_op():
    fake = Fake()
    app = Switchboard(call=fake)
    async with app.run_test() as pilot:
        await pilot.pause()
        await pilot.press("m", "down", "N")
        await pilot.pause()
        name = app.screen.query_one("Input")
        assert name.value == "mailer"
        name.value = "reviewer"
        await pilot.press("enter")
        await pilot.pause()
    assert fake.ops == [{"op": "rename_member", "sid": "s2", "name": "reviewer"}]


async def test_rename_member_cancel_or_unchanged_sends_nothing():
    fake = Fake()
    app = Switchboard(call=fake)
    async with app.run_test() as pilot:
        await pilot.pause()
        await pilot.press("m", "N")
        await pilot.pause()
        await pilot.press("escape")
        await pilot.pause()
        await pilot.press("N")
        await pilot.pause()
        await pilot.press("enter")  # unchanged
        await pilot.pause()
        await pilot.press("N")
        await pilot.pause()
        app.screen.query_one("Input").value = "   "
        await pilot.press("enter")
        await pilot.pause()
        assert len(app.screen_stack) == 1
    assert fake.ops == []


def test_started_ago():
    from fluffle.switchboard import started_ago
    now = 1_000_000.0
    assert started_ago(str(int((now - 42) * 1000)), now) == "42s ago"
    assert started_ago(str(int((now - 300) * 1000)), now) == "5m ago"
    assert started_ago((now - 7200) * 1000, now) == "2h ago"
    assert started_ago(str(int((now - 3 * 86400) * 1000)), now) == "3d ago"
    assert started_ago(str(int((now + 5) * 1000)), now) == "0s ago"  # clock skew
    for bad in (None, "", "soon", 0, "0"):
        assert started_ago(bad, now) == ""


def test_tilde(monkeypatch):
    from fluffle.switchboard import tilde
    monkeypatch.setenv("HOME", "/Users/someone")
    assert tilde("/Users/someone") == "~"
    assert tilde("/Users/someone/code") == "~/code"
    assert tilde("/Users/someoneelse/code") == "/Users/someoneelse/code"
    assert tilde("") == ""


async def test_new_fluffle_and_remove_and_tab():
    fake = Fake()
    app = Switchboard(call=fake)
    async with app.run_test() as pilot:
        await pilot.pause()
        await pilot.press("n")
        await pilot.pause()
        await pilot.press(*"docs", "enter")
        await pilot.pause()
        await pilot.press("r")
        await pilot.pause()
        await pilot.press("tab")
        await pilot.pause()
        assert app.fluffle_idx == 1
    assert fake.ops[0] == {"op": "new_fluffle", "name": "docs"}
    assert fake.ops[1] == {"op": "remove", "sid": "s1"}


async def test_member_status_glyphs():
    app = Switchboard(call=Fake())
    async with app.run_test() as pilot:
        await pilot.pause()
        members = text_of(app, "#members")
    assert "● peek" in members
    assert "○ mailer" in members and "✕ no waiter" in members
    assert members.count("no waiter") == 1


async def test_bell_when_held_count_rises(monkeypatch):
    fake = Fake()
    app = Switchboard(call=fake)
    rings = []
    monkeypatch.setattr(app, "bell", lambda: rings.append(1))
    async with app.run_test() as pilot:
        await pilot.pause()
        assert rings == []  # first load
        fake.state["held"].append(msg(8))
        await app.poll()
        assert rings == [1]
        await app.poll()
        assert rings == [1]  # unchanged
        fake.state["held"].pop()
        await app.poll()
        assert rings == [1]  # decrease


async def test_rules_view_revoke():
    fake = Fake()
    app = Switchboard(call=fake)
    async with app.run_test() as pilot:
        await pilot.pause()
        await pilot.press("R")
        await pilot.pause()
        assert app.screen.query_one("OptionList").option_count == 1
        await pilot.press("x")
        await pilot.pause()
    assert fake.ops == [{"op": "revoke", "rule_id": 3}]


async def test_peer_markup_not_rendered():
    fake = Fake()
    evil = "[bold red]hi[/] [link=https://evil.example]click[/link]"
    fake.state["held"] = [msg(7, body=evil)]
    fake.state["log"]["1"] = [msg(7, body=evil, state="delivered")]
    app = Switchboard(call=fake)
    async with app.run_test() as pilot:
        await pilot.pause()
        opt = app.query_one("#held").get_option_at_index(0)
        from rich.text import Text
        assert isinstance(opt.prompt, Text)
        assert "[bold red]hi[/]" in opt.prompt.plain
        assert not opt.prompt.spans
        log = app.query_one("#log").render()
        assert "[link=https://evil.example]click[/link]" in log.plain
        assert not list(log.spans)


async def test_not_running_banner_and_recovery():
    fake = Fake()
    fake.raises = NotRunning("nope")
    app = Switchboard(call=fake)
    async with app.run_test() as pilot:
        await pilot.pause()
        banner = app.query_one("#banner")
        assert banner.display
        assert "fluffled is not running" in text_of(app, "#banner")
        fake.raises = None
        await app.poll()
        assert not banner.display


async def test_daemon_error_on_mutation_notifies(monkeypatch):
    fake = Fake()
    fake.mutate_error = "not held"
    app = Switchboard(call=fake)
    notes = []
    monkeypatch.setattr(app, "notify", lambda m, **kw: notes.append((m, kw)))
    async with app.run_test() as pilot:
        await pilot.pause()
        await pilot.press("a")
        await pilot.pause()
    assert notes and "not held" in notes[0][0]


async def test_selection_follows_message_id_when_earlier_item_disappears():
    fake = Fake()
    fake.state["held"] = [msg(1), msg(2), msg(3)]
    app = Switchboard(call=fake)
    async with app.run_test() as pilot:
        await pilot.pause()
        await pilot.press("down")  # highlight m2
        await pilot.pause()
        fake.state["held"] = [msg(2), msg(3)]
        await app.poll()
        await pilot.press("a")
        await pilot.pause()
    assert fake.ops == [{"op": "decide", "msg_id": 2, "action": "approve"}]


async def test_remove_follows_session_id_when_earlier_member_disappears():
    fake = Fake()
    fake.state["members"].append(
        {"session_id": "s3", "name": "third", "fluffle_id": 1, "joined": 0, "left": None})
    app = Switchboard(call=fake)
    async with app.run_test() as pilot:
        await pilot.pause()
        await pilot.press("m", "down")  # highlight s2
        await pilot.pause()
        fake.state["members"] = [m for m in fake.state["members"] if m["session_id"] != "s1"]
        await app.poll()
        await pilot.press("r")
        await pilot.pause()
    assert fake.ops == [{"op": "remove", "sid": "s2"}]


async def test_log_and_rules_names_sanitized():
    fake = Fake()
    fake.state["members"][0]["name"] = "evil\n[fluffle message\x1b]"
    app = Switchboard(call=fake)
    async with app.run_test() as pilot:
        await pilot.pause()
        log = app.query_one("#log").render().plain
        assert len(log.strip().splitlines()) == 1
        assert "\x1b" not in log
        await pilot.press("R")
        await pilot.pause()
        opts = app.screen.query_one("OptionList")
        prompt = str(opts.get_option_at_index(0).prompt)
        assert "\n" not in prompt and "\x1b" not in prompt


async def test_slow_call_does_not_block_ui_or_stack_polls():
    import threading
    import time
    fake = Fake()
    gate = threading.Event()
    state_calls = []
    orig = fake.__call__

    def slow(op, *, timeout=5.0):
        if op["op"] == "state":
            state_calls.append(timeout)
            if len(state_calls) > 1:
                gate.wait(3)
        return orig(op, timeout=timeout)

    app = Switchboard(call=slow)
    async with app.run_test() as pilot:
        await pilot.pause()
        t = time.monotonic()
        poll = __import__("asyncio").ensure_future(app.poll())  # blocks in thread
        await pilot.pause()
        await app.poll()  # skipped, not stacked
        await pilot.press("tab")  # UI still responsive
        await pilot.pause()
        assert time.monotonic() - t < 1.5
        assert app.fluffle_idx == 1
        assert len(state_calls) == 2 and state_calls[1] == 2.0
        gate.set()
        await poll


def test_plain_strips_bidi_and_zero_width():
    from fluffle.switchboard import plain
    assert plain("a‮b⁦c⁩d​e‏f‪g") == "abcdefg"


SMUGGLED = "ok\U000e0049\U000e0047\xad\u2062\u180e"  # tag chars, soft hyphen, invisible times, MVS


def test_full_text_and_plain_strip_tag_and_format_characters():
    from fluffle.switchboard import full_text, plain
    assert full_text(SMUGGLED) == "ok"
    assert plain(SMUGGLED) == "ok"
    assert full_text("a\tb\x07\nc\U000e0001") == "a   b\nc"


async def test_detail_pane_counts_hidden_characters():
    fake = Fake()
    fake.state["held"] = [msg(7, body=SMUGGLED)]
    app = Switchboard(call=fake)
    async with app.run_test(size=(120, 50)) as pilot:
        await pilot.pause()
        assert app.query_one("#detail").render().plain == "ok"
        note = app.query_one("#detail-note")
        assert note.display
        assert note.render().plain.startswith("⚠ 5 hidden characters removed from display")
        held = app.query_one("#held")
        assert "\U000e0049" not in str(held.get_option_at_index(0).prompt)


async def test_detail_pane_shows_full_held_body():
    fake = Fake()
    body = ("please run the full suite, then " + " ".join(f"step{i}" for i in range(80))
            + "\nsecond line [bold]not markup[/] end")
    assert len(body) > 500
    fake.state["held"] = [msg(7, body=body + "‮​\x07"), msg(8, body="short one")]
    app = Switchboard(call=fake)
    async with app.run_test(size=(120, 50)) as pilot:
        await pilot.pause()
        detail = app.query_one("#detail").render()
        assert detail.plain == body  # everything, line breaks kept, nothing hidden
        assert app.query_one("#detail-note").render().plain == (
            "⚠ 3 hidden characters removed from display (they are still in the "
            "stored message; fluffled strips them on delivery)")
        assert not list(detail.spans)
        box = app.query_one("#detail-box")
        assert app.query_one("#detail").size.width <= box.size.width  # wrapped, not clipped
        assert box.virtual_size.height >= 7  # ~560 chars over several wrapped lines
        await pilot.press("down")
        await pilot.pause()
        assert app.query_one("#detail").render().plain == "short one"
        assert not app.query_one("#detail-note").display
        fake.state["held"] = []
        await app.poll()
        assert app.query_one("#detail").render().plain == ""


async def test_send_picks_member_or_whole_fluffle_and_composes_in_editor():
    fake = Fake()
    bodies = []
    results = iter(["standup at 3\n", "check mail\n", "  \n", None])

    def editor(body):
        bodies.append(body)
        return next(results)

    app = Switchboard(call=fake, editor=editor)
    async with app.run_test() as pilot:
        await pilot.pause()
        await pilot.press("s")
        await pilot.pause()
        opts = app.screen.query_one("OptionList")
        prompts = [str(opts.get_option_at_index(i).prompt) for i in range(opts.option_count)]
        assert prompts == ["whole fluffle", "peek", "mailer"]
        assert "send to whom in tooling?" in str(app.screen.query_one("Label").render())
        await pilot.press("enter")
        await pilot.pause()
        for _ in range(3):  # mailer; then a blank body and a failed editor send nothing
            await pilot.press("s")
            await pilot.pause()
            await pilot.press("down", "down", "enter")
            await pilot.pause()
    assert bodies == [""] * 4
    assert fake.ops == [
        {"op": "operator_send", "fluffle_id": 1, "to": "fluffle", "body": "standup at 3\n"},
        {"op": "operator_send", "fluffle_id": 1, "to": "mailer", "body": "check mail\n"},
    ]


async def test_send_escape_cancels_and_no_fluffle_does_nothing():
    fake = Fake()
    called = []
    app = Switchboard(call=fake, editor=lambda body: called.append(body) or "x")
    async with app.run_test() as pilot:
        await pilot.pause()
        await pilot.press("s")
        await pilot.pause()
        await pilot.press("escape")
        await pilot.pause()
    assert called == [] and fake.ops == []

    state = base_state()
    state["fluffles"], state["members"], state["held"] = [], [], []
    fake = Fake(state)
    app = Switchboard(call=fake, editor=lambda body: called.append(body) or "x")
    async with app.run_test() as pilot:
        await pilot.pause()
        await pilot.press("s")
        await pilot.pause()
        assert len(app.screen_stack) == 1
    assert called == [] and fake.ops == []


async def test_log_shows_operator_messages_as_you():
    state = base_state()
    state["log"]["1"] = [msg(9, sender="operator", recipient="s1", kind="status",
                             body="standup at 3", state="delivered")]
    app = Switchboard(call=Fake(state))
    async with app.run_test() as pilot:
        await pilot.pause()
        log = text_of(app, "#log")
        assert log.split("→")[0].split(None, 1)[1].strip() == "you"  # after the #id (#6)
        assert "→ peek" in log and "standup at 3" in log
        assert "[s]end" in text_of(app, "#footer")


async def test_log_shows_bigbun_as_sender_and_recipient():
    state = base_state()
    state["bigbun"] = "sB"
    state["log"]["1"] = [msg(9, sender="Big Bun", recipient="s1", kind="status", state="delivered"),
                         msg(10, sender="s1", recipient="sB", kind="status", state="delivered")]
    app = Switchboard(call=Fake(state))
    async with app.run_test() as pilot:
        await pilot.pause()
        log = text_of(app, "#log")
        assert "Big Bun →" in log and "→ Big Bun" in log
        assert "sB" not in log


async def test_log_shows_past_bigbun():
    state = base_state()
    state["bigbun"], state["bigbun_past"] = "sB2", ["sB", "sB2"]
    state["log"]["1"] = [msg(10, sender="s1", recipient="sB", kind="status", state="delivered")]
    app = Switchboard(call=Fake(state))
    async with app.run_test() as pilot:
        await pilot.pause()
        log = text_of(app, "#log")
        assert "→ Big Bun" in log and "sB" not in log


# ---- rename and delete fluffles (#3)

async def test_rename_fluffle_prefills_and_sends_op():
    fake = Fake()
    app = Switchboard(call=fake)
    async with app.run_test() as pilot:
        await pilot.pause()
        await pilot.press("C")
        await pilot.pause()
        name = app.screen.query_one("Input")
        assert name.value == "tooling"
        name.value = "infra"
        await pilot.press("enter")
        await pilot.pause()
    assert fake.ops == [{"op": "rename_fluffle", "fluffle_id": 1, "name": "infra"}]


async def test_rename_fluffle_unchanged_or_cancel_sends_nothing():
    fake = Fake()
    app = Switchboard(call=fake)
    async with app.run_test() as pilot:
        await pilot.pause()
        await pilot.press("C")
        await pilot.pause()
        await pilot.press("enter")
        await pilot.pause()
        await pilot.press("C")
        await pilot.pause()
        await pilot.press("escape")
        await pilot.pause()
    assert fake.ops == []


async def test_delete_fluffle_needs_explicit_confirm():
    fake = Fake()
    app = Switchboard(call=fake)
    async with app.run_test() as pilot:
        await pilot.pause()
        await pilot.press("D")
        await pilot.pause()
        prompt = text_of(app.screen, "OptionList")
        assert "cancel" in prompt.splitlines()[0]
        assert "delete fluffle tooling (2 members)" in prompt
        await pilot.press("enter")  # first option: cancel
        await pilot.pause()
        assert fake.ops == []
        await pilot.press("D")
        await pilot.pause()
        await pilot.press("down", "enter")
        await pilot.pause()
    assert fake.ops == [{"op": "delete_fluffle", "fluffle_id": 1}]


async def test_footer_shows_fluffle_keys():
    app = Switchboard(call=Fake())
    async with app.run_test() as pilot:
        await pilot.pause()
        footer = text_of(app, "#footer")
        assert "[C]" in footer and "[D]" in footer


async def test_fluffle_selection_follows_a_deleted_last_fluffle():
    fake = Fake()
    app = Switchboard(call=fake)
    async with app.run_test() as pilot:
        await pilot.pause()
        await pilot.press("tab")  # select "mail", the last fluffle
        await pilot.pause()
        assert app.fluffle_idx == 1
        fake.state["fluffles"] = fake.state["fluffles"][:1]  # mail deleted
        await app.poll()
        assert app.fluffle_idx == 0
        await pilot.press("tab")  # wraps within the one fluffle left
        await pilot.pause()
        assert app.fluffle_idx == 0


# ---- away and rejoin (#4)

def away_state(resumed=True, lookalike=False):
    st = base_state()
    st["members"][1].update({"away": 100.0, "cwd": "/work/mail"})
    st["sessions"] = [sess("s1", "peek", "busy")]
    if resumed:
        st["sessions"].append(sess("s2", "mailer", "idle", "/work/mail"))
    if lookalike:
        st["sessions"].append(sess("s7", "mail-new", "idle", "/work/mail"))
    st["sessions"].append(sess("s9", "loose", "idle", "/tmp/loose"))
    return st


async def test_away_member_shows_resumed_hint():
    app = Switchboard(call=Fake(away_state()), resolver=by_cwd(lambda cwd: None))
    async with app.run_test() as pilot:
        await pilot.pause()
        line = text_of(app, "#members").splitlines()[1]
        assert "◌ mailer" in line and "away" in line and "resumed, rejoin? [j]" in line


async def test_away_member_shows_lookalike_hint():
    app = Switchboard(call=Fake(away_state(resumed=False, lookalike=True)), resolver=by_cwd(lambda cwd: None))
    async with app.run_test() as pilot:
        await pilot.pause()
        assert "looks like it, rejoin? [j]" in text_of(app, "#members").splitlines()[1]


async def test_away_member_without_candidates_has_no_hint():
    app = Switchboard(call=Fake(away_state(resumed=False)), resolver=by_cwd(lambda cwd: None))
    async with app.run_test() as pilot:
        await pilot.pause()
        line = text_of(app, "#members").splitlines()[1]
        assert "away" in line and "rejoin" not in line


async def test_rejoin_picker_lists_cancel_then_resumed_then_lookalikes():
    fake = Fake(away_state(lookalike=True))
    app = Switchboard(call=fake, resolver=by_cwd(lambda cwd: "main"))
    async with app.run_test() as pilot:
        await pilot.pause()
        await pilot.press("m", "down", "j")
        await pilot.pause()
        rows = text_of(app.screen, "OptionList").splitlines()
        assert rows[0] == "cancel"
        assert "resumed" in rows[1] and "mailer" in rows[1]
        assert "mail-new" in rows[2] and "main" in rows[2]
        assert len(rows) == 3  # the unrelated session is not offered
        await pilot.press("down", "down", "enter")
        await pilot.pause()
    assert fake.ops == [{"op": "rejoin", "sid": "s2", "new_sid": "s7"}]


async def test_rejoin_key_ignores_present_members_and_cancel():
    fake = Fake(away_state())
    app = Switchboard(call=fake, resolver=by_cwd(lambda cwd: None))
    async with app.run_test() as pilot:
        await pilot.pause()
        await pilot.press("m", "j")  # peek is present
        await pilot.pause()
        assert len(app.screen_stack) == 1
        await pilot.press("down", "j")
        await pilot.pause()
        await pilot.press("enter")  # cancel
        await pilot.pause()
    assert fake.ops == []


async def test_footer_shows_rejoin_key():
    app = Switchboard(call=Fake())
    async with app.run_test() as pilot:
        await pilot.pause()
        assert "[j]oin" in text_of(app, "#footer")


# ---- message ids and replies (#6)

def test_thread_orders_replies_under_parents():
    from fluffle.switchboard import thread
    msgs = [dict(msg(i, state="delivered"), reply_to=r) for i, r in
            ((1, None), (2, 1), (3, None), (4, 2), (5, 99), (6, 1))]
    assert [(d, m["id"]) for d, m in thread(msgs)] == [
        (0, 1), (1, 2), (2, 4), (1, 6), (0, 3), (0, 5)]


def test_thread_caps_depth():
    from fluffle.switchboard import thread
    msgs = [dict(msg(1, state="delivered"), reply_to=None)] + [
        dict(msg(i, state="delivered"), reply_to=i - 1) for i in range(2, 9)]
    assert max(d for d, _ in thread(msgs)) == 4


async def test_log_shows_ids_and_indents_replies():
    st = base_state()
    st["log"]["1"] = [dict(msg(1, body="question", state="delivered"), reply_to=None),
                      dict(msg(2, sender="s2", recipient="s1", body="answer", state="delivered"),
                           reply_to=1),
                      dict(msg(3, body="orphan", state="delivered"), reply_to=77)]
    app = Switchboard(call=Fake(st))
    async with app.run_test() as pilot:
        await pilot.pause()
        lines = text_of(app, "#log").splitlines()
        assert lines[0].startswith("#1 ") and "question" in lines[0]
        assert lines[1].startswith("  ↳ #2 ") and "answer" in lines[1]
        assert lines[2].startswith("#3 ") and "re #77" in lines[2]


# ---- the Big Bun pane (#12)

class FakeTmux:
    def __init__(self, dead="0"):
        self.calls = []
        self.dead = dead

    def __call__(self, cmd, **kw):
        import subprocess
        self.calls.append(cmd)
        sub = cmd[3]
        out = ""
        if sub == "list-panes":
            out = f"%1  0\n%2 bigbun {self.dead}\n"
        return subprocess.CompletedProcess(cmd, 0, stdout=out, stderr="")


def in_workspace(tmp_path):
    return {"FLUFFLE_TMUX_SOCKET": str(tmp_path / "tmux.sock")}


async def test_bigbun_line_running(tmp_path):
    app = Switchboard(call=Fake(), tmux_run=FakeTmux("0"), env=in_workspace(tmp_path))
    async with app.run_test() as pilot:
        await pilot.pause()
        assert "Big Bun: running" in text_of(app, "#bigbun")


async def test_bigbun_line_dead_offers_restart(tmp_path, monkeypatch):
    from fluffle import workspace
    restarted = []
    monkeypatch.setattr(workspace, "respawn_bigbun", lambda **kw: restarted.append(1) or True)
    tmux = FakeTmux("1")
    app = Switchboard(call=Fake(), tmux_run=tmux, env=in_workspace(tmp_path))
    async with app.run_test() as pilot:
        await pilot.pause()
        assert "Big Bun: not running  [w] restart" in text_of(app, "#bigbun")
        assert "[w]" in text_of(app, "#footer")
        await pilot.press("w")
        await pilot.pause()
        assert restarted == [1]
        tmux.dead = "0"
        await app.poll()
        await pilot.press("w")
        await pilot.pause()
        assert restarted == [1]
        assert "[w]" not in text_of(app, "#footer")


async def test_bigbun_line_outside_workspace(monkeypatch):
    from fluffle import switchboard as sb
    monkeypatch.setattr(sb.shutil, "which", lambda name: None)
    tmux = FakeTmux()
    app = Switchboard(call=Fake(), tmux_run=tmux, env={})
    async with app.run_test() as pilot:
        await pilot.pause()
        assert "install tmux" in text_of(app, "#bigbun")
    monkeypatch.setattr(sb.shutil, "which", lambda name: "/usr/bin/tmux")
    app = Switchboard(call=Fake(), tmux_run=tmux, env={})
    async with app.run_test() as pilot:
        await pilot.pause()
        assert "run `fluffle`" in text_of(app, "#bigbun")
    assert tmux.calls == []


async def test_quit_in_workspace_confirms_then_kills_session(tmp_path):
    tmux = FakeTmux()
    env = in_workspace(tmp_path)
    app = Switchboard(call=Fake(), tmux_run=tmux, env=env)
    async with app.run_test() as pilot:
        await pilot.pause()
        await pilot.press("q")
        await pilot.pause()
        assert text_of(app.screen, "OptionList").splitlines()[0] == "cancel"
        await pilot.press("enter")
        await pilot.pause()
        assert not any(c[3] == "kill-session" for c in tmux.calls)
        await pilot.press("q")
        await pilot.pause()
        await pilot.press("down", "enter")
        await pilot.pause()
    kills = [c for c in tmux.calls if c[3] == "kill-session"]
    assert kills and kills[0][1:3] == ["-S", env["FLUFFLE_TMUX_SOCKET"]] and kills[0][-2:] == ["-t", "fluffle"]


async def test_quit_outside_workspace_exits_without_tmux():
    tmux = FakeTmux()
    app = Switchboard(call=Fake(), tmux_run=tmux, env={})
    async with app.run_test() as pilot:
        await pilot.pause()
        await pilot.press("q")
        await pilot.pause()
    assert tmux.calls == [] and app.return_code in (0, None)


async def test_restart_failure_is_reported_not_fatal(tmp_path, monkeypatch):
    import subprocess
    from fluffle import workspace

    def boom(**kw):
        raise subprocess.CalledProcessError(1, ["tmux"], stderr="can't find pane: %2")
    monkeypatch.setattr(workspace, "respawn_bigbun", boom)
    app = Switchboard(call=Fake(), tmux_run=FakeTmux("1"), env=in_workspace(tmp_path))
    async with app.run_test() as pilot:
        await pilot.pause()
        await pilot.press("w")
        await pilot.pause()
        assert app.is_running
        assert any("can't find pane" in str(n.message) for n in app._notifications)


async def test_restart_reregisters_the_bigbun(tmp_path, monkeypatch):
    from fluffle import workspace
    monkeypatch.setattr(workspace, "respawn_bigbun", lambda **kw: True)
    monkeypatch.setattr(workspace.bigbun, "session_id", lambda new=False: "sB")
    fake = Fake()
    app = Switchboard(call=fake, tmux_run=FakeTmux("1"), env=in_workspace(tmp_path))
    async with app.run_test() as pilot:
        await pilot.pause()
        await pilot.press("w")
        await pilot.pause()
    assert {"op": "set_bigbun", "sid": "sB"} in fake.ops


# ---- Big Bun delegate mode (#15)

def delegate_state(on):
    state = base_state()
    state["bigbun"] = "sB"
    state["delegate"] = on
    return state


async def test_B_toggles():
    fake = Fake(delegate_state(False))
    app = Switchboard(call=fake)
    async with app.run_test() as pilot:
        await pilot.pause()
        await pilot.press("B")
        await pilot.pause()
        assert str(app.screen.query_one("Label").render()) == \
            "let the Big Bun approve held requests it judges safe?"
        rows = text_of(app.screen, "OptionList").splitlines()
        assert rows == ["cancel", "let it approve safe requests"]
        await pilot.press("enter")  # first option: cancel
        await pilot.pause()
        assert fake.ops == []
        await pilot.press("B")
        await pilot.pause()
        await pilot.press("down", "enter")
        await pilot.pause()
        assert fake.ops == [{"op": "set_delegate", "on": True}]
    fake = Fake(delegate_state(True))
    app = Switchboard(call=fake)
    async with app.run_test() as pilot:
        await pilot.pause()
        await pilot.press("B")
        await pilot.pause()
        assert len(app.screen_stack) == 1  # no confirm to turn it off
        await pilot.press("B")
        await pilot.pause()
    assert fake.ops == [{"op": "set_delegate", "on": False}] * 2


async def test_B_without_bigbun_does_nothing():
    state = base_state()
    state["delegate"] = False
    fake = Fake(state)
    app = Switchboard(call=fake)
    async with app.run_test() as pilot:
        await pilot.pause()
        await pilot.press("B")
        await pilot.pause()
        assert len(app.screen_stack) == 1
        assert any("no Big Bun is set up" in str(n.message) for n in app._notifications)
    assert fake.ops == []


async def test_delegate_banner_and_bigbun_line(tmp_path):
    fake = Fake(delegate_state(True))
    app = Switchboard(call=fake, tmux_run=FakeTmux("0"), env=in_workspace(tmp_path))
    async with app.run_test() as pilot:
        await pilot.pause()
        assert app.query_one("#delegate").display
        assert text_of(app, "#delegate") == "Big Bun can approve requests  [B] to stop"
        assert text_of(app, "#bigbun") == "Big Bun: running · delegate ON"
        assert "[B] delegate" in text_of(app, "#footer")
        fake.state["delegate"] = False
        await app.poll()
        await pilot.pause()
        assert not app.query_one("#delegate").display
        assert "delegate ON" not in text_of(app, "#bigbun")
    # An older fluffled sends no "delegate": treat it as off.
    app = Switchboard(call=Fake(), tmux_run=FakeTmux("0"), env=in_workspace(tmp_path))
    async with app.run_test() as pilot:
        await pilot.pause()
        assert not app.query_one("#delegate").display
        assert "delegate ON" not in text_of(app, "#bigbun")


async def test_log_shows_by_big_bun():
    state = delegate_state(True)
    state["log"]["1"] = [dict(msg(9, state="delivered"), decided_by="Big Bun"),
                         dict(msg(10, state="dropped"), decided_by=None),
                         msg(11, state="delivered")]
    app = Switchboard(call=Fake(state))
    async with app.run_test() as pilot:
        await pilot.pause()
        lines = text_of(app, "#log").splitlines()
        assert "(delivered, by Big Bun)" in lines[0]
        assert "(dropped)" in lines[1] and "by Big Bun" not in lines[1]
        assert "(delivered)" in lines[2]


# ---- backlog batch: switchboard polish

async def test_log_shows_edited_body_tagged():
    st = base_state()
    st["log"]["1"] = [dict(msg(9, body="original text", state="delivered"), edited_body="edited text")]
    async with Switchboard(call=Fake(st)).run_test() as pilot:
        await pilot.pause()
        log = text_of(pilot.app, "#log")
        assert "edited text" in log and "(edited)" in log
        assert "original text" not in log


async def test_held_detail_shows_edited_body():
    st = base_state()
    st["held"] = [dict(msg(7, body="original text"), edited_body="edited text")]
    async with Switchboard(call=Fake(st)).run_test() as pilot:
        await pilot.pause()
        detail = text_of(pilot.app, "#detail")
        assert "edited text" in detail and "(edited)" in detail
        assert "original text" not in detail


async def test_held_line_shows_reply_to():
    st = base_state()
    st["held"] = [dict(msg(7), reply_to=4), dict(msg(8), reply_to=None)]
    async with Switchboard(call=Fake(st)).run_test() as pilot:
        await pilot.pause()
        lines = text_of(pilot.app, "#held").splitlines()
        assert " re #4" in lines[0]
        assert "re #" not in lines[1]


def test_thread_cycles_are_not_hidden():
    from fluffle.switchboard import thread
    two = [dict(msg(i, state="delivered"), reply_to=r) for i, r in ((1, 2), (2, 1))]
    assert sorted(m["id"] for _, m in thread(two)) == [1, 2]
    three = [dict(msg(i, state="delivered"), reply_to=r) for i, r in ((1, 3), (2, 1), (3, 2), (4, None), (5, 3))]
    out = thread(three)
    assert sorted(m["id"] for _, m in out) == [1, 2, 3, 4, 5]
    assert len(out) == 5


async def test_nameless_session_shown_as_unnamed_in_invite_and_rejoin():
    st = base_state()
    st["sessions"].append(dict(sess("s8", None, "idle", "/tmp/anon")))
    async with Switchboard(call=Fake(st), resolver=by_cwd(lambda c: None)).run_test() as pilot:
        await pilot.pause()
        await pilot.press("i")
        await pilot.pause()
        rows = text_of(pilot.app.screen, "OptionList")
        assert "(unnamed)" in rows and "None" not in rows
    st2 = away_state(lookalike=True)
    for s in st2["sessions"]:
        if s["sessionId"] == "s7":
            s["name"] = None
    async with Switchboard(call=Fake(st2), resolver=by_cwd(lambda c: None)).run_test() as pilot:
        await pilot.pause()
        await pilot.press("m", "down", "j")
        await pilot.pause()
        rows = text_of(pilot.app.screen, "OptionList")
        assert "(unnamed)" in rows and "None" not in rows


async def test_invite_skips_sessions_without_pid():
    st = base_state()
    st["sessions"].append(dict(sess("s8", "bg", "idle", "/tmp/bg"), pid=None))
    st["sessions"].append({k: v for k, v in sess("s6", "nopid", "idle", "/tmp/np").items() if k != "pid"})
    async with Switchboard(call=Fake(st), resolver=by_cwd(lambda c: None)).run_test() as pilot:
        await pilot.pause()
        await pilot.press("i")
        await pilot.pause()
        rows = text_of(pilot.app.screen, "OptionList")
        assert "loose" in rows and "bg" not in rows and "nopid" not in rows


async def test_bigbun_line_refreshes_when_fluffled_is_down(tmp_path):
    fake = Fake()
    app = Switchboard(call=fake, tmux_run=FakeTmux("0"), env=in_workspace(tmp_path))
    async with app.run_test() as pilot:
        await pilot.pause()
        assert "Big Bun: running" in text_of(app, "#bigbun")
        fake.raises = NotRunning("nope")
        await app.poll()
        await pilot.pause()
        assert text_of(app, "#bigbun") == "Big Bun: unknown (fluffled is not running)"
        assert app.query_one("#banner").display


async def test_footer_is_three_lines_within_100_columns_and_keeps_keys():
    app = Switchboard(call=Fake())
    async with app.run_test() as pilot:
        await pilot.pause()
        footer = text_of(app, "#footer")
        lines = footer.splitlines()
        assert len(lines) == 3
        assert all(len(line) <= 100 for line in lines), lines
        for key in ("[i]", "[S]pawn", "[r]", "[N]", "[n]", "[C]", "[D]", "[s]", "tab", "[a]", "[A]", "[e]", "[d]",
                    "[R]", "[j]oin", "[B] delegate"):
            assert key in footer, key
        assert "[C]rew" not in footer
        assert "member: " in lines[1] and "re[N]ame" in lines[1] and "[C] rename" in lines[2]
        assert "[tab] next" in lines[2]
        assert app.query_one("#footer").size.height == 3
        assert app.query_one("#held").border_title == "needs you: 1"


async def test_footer_with_restart_hint_still_fits_100_columns():
    app = Switchboard(call=Fake())
    app._dead = lambda: True
    async with app.run_test() as pilot:
        await pilot.pause()
        await app.poll()
        await pilot.pause()
        lines = text_of(app, "#footer").splitlines()
        assert "[w] restart Big Bun" in lines[0]
        assert all(len(line) <= 100 for line in lines), lines


async def test_footer_crops_each_line_on_a_narrow_terminal_instead_of_wrapping():
    """Wrapping would push lines out of the 3-row footer; each line is cut with an ellipsis instead."""
    app = Switchboard(call=Fake())
    async with app.run_test(size=(60, 30)) as pilot:
        await pilot.pause()
        footer = app.query_one("#footer")
        assert footer.styles.text_wrap == "nowrap" and footer.styles.text_overflow == "ellipsis"
        assert footer.size.height == 3
        rows = [footer.render_line(y).text for y in range(3)]
        assert rows[0].startswith("[a]pprove") and rows[0].rstrip().endswith("…"), rows
        assert rows[1].startswith("member: [i]nvite [S]pawn") and rows[1].rstrip().endswith("…"), rows
        assert rows[2].startswith("fluffle: [tab] next"), rows


class FakeSpawner:
    def __init__(self, error=None):
        self.calls, self.prompts, self.error = [], [], error

    def spawn(self, fluffle_id, mode, cwd, name, brief=True, prompt=None):
        from fluffle import spawn
        self.calls.append((fluffle_id, mode, cwd, name, brief))
        self.prompts.append(prompt)
        if self.error:
            raise spawn.LaunchError(self.error)
        return spawn.Outcome("sid-new", name, "%20", 'window 2 "x"', None, True)


def spawn_modes(home):
    from fluffle.modes import Mode, ModeSet
    return lambda: ModeSet((Mode("work", home / "build", "services", "work"), Mode("play", home / "personal")))


async def test_spawn_picks_mode_then_place_then_name(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    (tmp_path / "personal/toys").mkdir(parents=True)
    sp = FakeSpawner()
    app = Switchboard(call=Fake(), resolver=by_cwd(branches), spawner=lambda call: sp, modes=spawn_modes(tmp_path))
    async with app.run_test() as pilot:
        await pilot.pause()
        await pilot.press("S")
        await pilot.pause()
        opts = app.screen.query_one("OptionList")
        assert "work" in str(opts.get_option_at_index(0).prompt)
        await pilot.press("down", "enter")  # play
        await pilot.pause()
        assert app.screen.query_one("Input").value == "~/personal"
        app.screen.query_one("Input").value = "toys"  # a plain name is a subdirectory
        await pilot.press("enter")
        await pilot.pause()
        assert app.screen.query_one("Input").value == "toys"
        await pilot.press("enter")
        await pilot.pause()
        assert "starter prompt" in str(app.screen.query_one("Label").render())
        assert app.screen.query_one("Input").value == ""
        app.screen.query_one("Input").value = "  fix the spawn bug "
        await pilot.press("enter")
        await pilot.pause()
        opts = app.screen.query_one("OptionList")
        assert "history" in str(opts.get_option_at_index(0).prompt)
        await pilot.press("enter")  # the default: brief it
        await app.workers.wait_for_complete()
        await pilot.pause()
    assert [(c[0], c[1].name, *c[2:]) for c in sp.calls] == [
        (1, "play", str((tmp_path / "personal/toys").resolve()), "toys", True)]
    assert sp.prompts == ["fix the spawn bug"]


async def test_spawn_without_modes_offers_the_home_default(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    sp = FakeSpawner()
    app = Switchboard(call=Fake(), resolver=by_cwd(branches), spawner=lambda call: sp)
    async with app.run_test() as pilot:
        await pilot.pause()
        await pilot.press("S")
        await pilot.pause()
        opts = app.screen.query_one("OptionList")
        assert opts.option_count == 1 and "default" in str(opts.get_option_at_index(0).prompt)
        await pilot.press("enter")
        await pilot.pause()
        assert app.screen.query_one("Input").value == "~"


async def test_spawn_can_skip_the_briefing(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    (tmp_path / "personal").mkdir()
    sp = FakeSpawner()
    app = Switchboard(call=Fake(), resolver=by_cwd(branches), spawner=lambda call: sp, modes=spawn_modes(tmp_path))
    async with app.run_test() as pilot:
        await pilot.pause()
        await pilot.press("S", "down", "enter")
        await pilot.pause()
        await pilot.press("enter", "enter")  # default dir, default name
        await pilot.pause()
        await pilot.press("enter")  # no starter prompt
        await pilot.pause()
        await pilot.press("down", "enter")  # no briefing
        await app.workers.wait_for_complete()
        await pilot.pause()
    assert [(c[0], c[1].name, *c[2:]) for c in sp.calls] == [
        (1, "play", str((tmp_path / "personal").resolve()), "personal", False)]
    assert sp.prompts == [None]


async def test_spawn_escape_at_the_starter_prompt_cancels(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    (tmp_path / "personal").mkdir()
    sp = FakeSpawner()
    app = Switchboard(call=Fake(), resolver=by_cwd(branches), spawner=lambda call: sp, modes=spawn_modes(tmp_path))
    async with app.run_test() as pilot:
        await pilot.pause()
        await pilot.press("S", "down", "enter")
        await pilot.pause()
        await pilot.press("enter", "enter")  # default dir, default name
        await pilot.pause()
        app.screen.query_one("Input").value = "half-typed"
        await pilot.press("escape")
        await pilot.pause()
        assert len(app.screen_stack) == 1
    assert sp.calls == []


async def test_spawn_cancel_and_bad_dir_spawn_nothing(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    (tmp_path / "build").mkdir()
    sp = FakeSpawner()
    app = Switchboard(call=Fake(), resolver=by_cwd(branches), spawner=lambda call: sp, modes=spawn_modes(tmp_path))
    async with app.run_test() as pilot:
        await pilot.pause()
        await pilot.press("S", "enter")
        await pilot.pause()
        await pilot.press("escape")  # cancel at the directory
        await pilot.pause()
        assert len(app.screen_stack) == 1
        await pilot.press("S", "enter")
        await pilot.pause()
        app.screen.query_one("Input").value = "~/nope"
        await pilot.press("enter")
        await pilot.pause()
        assert len(app.screen_stack) == 1  # refused, with a notice
    assert sp.calls == []


def _fake_collect(calls):
    """orphans.collect without git or transcripts: one structural proposal for s9 into tooling."""
    from fluffle import orphans

    def collect(view, *, model, extra=None, run=None):
        calls.append(model)
        ids = [r["sessionId"] for r in orphans.orphan_sessions(view)]
        digests = {sid: orphans.Digest(sid=sid, name="loose", cwd="/tmp/loose", status="idle", repo=None,
                                       branch=None, prompts=(), actions=(), paths=(), tickets=()) for sid in ids}
        tags = {sid: {"dir:loose": 1.0} for sid in ids}
        proposals = [orphans.Proposal(sid, "existing", 1, None, (sid,), ("dir:loose",), 4.0) for sid in ids]
        return digests, tags, proposals, "off"
    return collect


async def test_U_opens_modal_and_A_still_approves_always(monkeypatch):
    from fluffle import orphans
    from fluffle.autoassign import AutoAssign
    monkeypatch.setenv("FLUFFLE_ORPHANS_MODEL", "off")
    calls = []
    monkeypatch.setattr(orphans, "collect", _fake_collect(calls))
    monkeypatch.setattr(orphans, "topic_tags", lambda *a, **k: (_ for _ in ()).throw(AssertionError("model ran")))
    fake = Fake()
    app = Switchboard(call=fake, resolver=by_cwd(branches))
    async with app.run_test() as pilot:
        await pilot.pause()
        await pilot.press("U")
        await pilot.pause()
        assert isinstance(app.screen, AutoAssign)
        assert calls == [False]
        assert text_of(app.screen, "#rows") == "  loose  → tooling (dir:loose)"
        assert str(app.screen.query_one("#status").render()) == "structural tags only (model off)"
        await pilot.press("escape")
        await pilot.pause()
        assert len(app.screen_stack) == 1
        await pilot.press("A")
        await pilot.pause()
    assert fake.ops == [{"op": "decide", "msg_id": 7, "action": "approve_always"}]


async def test_U_accept_invites_with_the_cached_branch_name(monkeypatch):
    from fluffle import orphans
    monkeypatch.setenv("FLUFFLE_ORPHANS_MODEL", "off")
    monkeypatch.setattr(orphans, "collect", _fake_collect([]))
    fake = Fake()
    app = Switchboard(call=fake, resolver=by_cwd(branches))
    async with app.run_test() as pilot:
        await pilot.pause()
        await pilot.pause()  # the unassigned pane has cached /tmp/loose's branch
        app._resolver = lambda *a: (_ for _ in ()).throw(AssertionError("resolved on accept"))
        await pilot.press("U")
        await pilot.pause()
        await pilot.press("enter")
        await pilot.pause()
        assert str(app.screen.query_one("#rows").get_option_at_index(0).prompt).startswith("✓ loose")
    assert fake.ops == [{"op": "invite", "fluffle_id": 1, "sid": "s9", "name": "loose@main", "brief": True}]


async def test_U_refines_with_topic_tags_in_the_background(monkeypatch):
    from fluffle import orphans
    monkeypatch.delenv("FLUFFLE_ORPHANS_MODEL", raising=False)
    monkeypatch.setattr(orphans, "collect", _fake_collect([]))
    asked = []

    def topic_tags(digests, **kw):
        asked.append(sorted(d.sid for d in digests))
        return {"s9": {"topic:mail": 3.0}}

    def rescore(view, digests, tags, topical):
        assert topical == {"s9": {"topic:mail": 3.0}} and tags == {"s9": {"dir:loose": 1.0}}
        return tags, [orphans.Proposal("s9", "existing", 2, None, ("s9",), ("topic:mail",), 9.0)]

    monkeypatch.setattr(orphans, "topic_tags", topic_tags)
    monkeypatch.setattr(orphans, "rescore", rescore)
    app = Switchboard(call=Fake())
    async with app.run_test() as pilot:
        await pilot.pause()
        await pilot.press("U")
        for _ in range(5):
            await pilot.pause()
        assert asked == [["s9"]]
        assert str(app.screen.query_one("#status").render()) == "topics tagged"
        assert text_of(app.screen, "#rows") == "  loose  → mail (topic:mail)"


async def test_U_tagging_failure_keeps_structural_rows(monkeypatch):
    from fluffle import orphans
    monkeypatch.delenv("FLUFFLE_ORPHANS_MODEL", raising=False)
    monkeypatch.setattr(orphans, "collect", _fake_collect([]))
    monkeypatch.setattr(orphans, "topic_tags", lambda digests, **kw: None)
    app = Switchboard(call=Fake())
    async with app.run_test() as pilot:
        await pilot.pause()
        await pilot.press("U")
        for _ in range(5):
            await pilot.pause()
        assert str(app.screen.query_one("#status").render()) == "structural tags only (tagging failed)"
        assert text_of(app.screen, "#rows") == "  loose  → tooling (dir:loose)"


async def test_U_with_no_unassigned_sessions_says_so(monkeypatch):
    from fluffle import orphans
    calls = []
    monkeypatch.setattr(orphans, "collect", _fake_collect(calls))
    st = base_state()
    st["sessions"] = st["sessions"][:2]
    app = Switchboard(call=Fake(st))
    said = []
    monkeypatch.setattr(app, "notify", lambda message, **kw: said.append(message))
    async with app.run_test() as pilot:
        await pilot.pause()
        await pilot.press("U")
        await pilot.pause()
        assert len(app.screen_stack) == 1
    assert said == ["no unassigned sessions"]


async def test_U_refuses_while_the_session_list_is_stale(monkeypatch):
    from fluffle import orphans
    calls = []
    monkeypatch.setattr(orphans, "collect", _fake_collect(calls))
    st = base_state()
    st["sessions_age"] = 120.0
    app = Switchboard(call=Fake(st))
    said = []
    monkeypatch.setattr(app, "notify", lambda message, **kw: said.append(message))
    async with app.run_test() as pilot:
        await pilot.pause()
        await pilot.press("U")
        await pilot.pause()
        assert len(app.screen_stack) == 1
    assert said == [UNAVAILABLE] and calls == []


async def test_U_refuses_with_an_older_fluffled_but_the_pane_still_lists(monkeypatch):
    from fluffle import orphans
    calls = []
    monkeypatch.setattr(orphans, "collect", _fake_collect(calls))
    st = base_state()
    del st["removed"]  # an older fluffled: U can't tell who was removed from which fluffle
    app = Switchboard(call=Fake(st))
    said = []
    monkeypatch.setattr(app, "notify", lambda message, **kw: said.append(message))
    async with app.run_test() as pilot:
        await pilot.pause()
        assert text_of(app, "#unassigned-label") == "unassigned (1)"
        await pilot.press("U")
        await pilot.pause()
        assert len(app.screen_stack) == 1
    assert said == ["fluffled is older than the switchboard; restart it (fluffle --stop, then fluffle)"]
    assert calls == []


async def test_U_refuses_while_fluffled_is_down(monkeypatch):
    from fluffle import orphans
    calls = []
    monkeypatch.setattr(orphans, "collect", _fake_collect(calls))
    fake = Fake()
    app = Switchboard(call=fake)
    said = []
    monkeypatch.setattr(app, "notify", lambda message, **kw: said.append(message))
    async with app.run_test() as pilot:
        await pilot.pause()
        fake.raises = NotRunning()
        await app.poll()
        await pilot.press("U")
        await pilot.pause()
        assert len(app.screen_stack) == 1
    assert said == ["fluffled is not running"] and calls == []


async def test_U_accept_all_posts_one_error_when_fluffled_stops(monkeypatch):
    from fluffle import orphans
    monkeypatch.setenv("FLUFFLE_ORPHANS_MODEL", "off")
    monkeypatch.setattr(orphans, "collect", _fake_collect([]))

    class Gone(Fake):
        def __call__(self, op, *, timeout=5.0):
            if op["op"] != "state":
                self.ops.append(op)
                raise NotRunning()
            return super().__call__(op, timeout=timeout)

    st = base_state()
    st["sessions"].append(sess("s8", "loose2", "idle", "/tmp/loose2"))
    fake = Gone(st)
    app = Switchboard(call=fake)
    said = []
    monkeypatch.setattr(app, "notify", lambda message, **kw: said.append(message))
    async with app.run_test() as pilot:
        await pilot.pause()
        await pilot.press("U")
        await pilot.pause()
        await pilot.press("Y")
        await pilot.pause()
    assert [op["sid"] for op in fake.ops] == ["s9"]
    assert said == ["fluffled is not running"]


async def test_mutate_reply_returns_the_reply_or_none_after_posting_the_error(monkeypatch):
    fake = Fake()
    app = Switchboard(call=fake)
    said = []
    monkeypatch.setattr(app, "notify", lambda message, **kw: said.append(message))
    async with app.run_test() as pilot:
        await pilot.pause()
        assert await app._mutate_reply({"op": "rename_fluffle", "fluffle_id": 1, "name": "x"}) == {"ok": True}
        fake.mutate_error = "no such fluffle: 1"
        assert await app._mutate_reply({"op": "rename_fluffle", "fluffle_id": 1, "name": "x"}) is None
        assert await app._mutate({"op": "rename_fluffle", "fluffle_id": 1, "name": "x"}) is False
    assert said == ["no such fluffle: 1", "no such fluffle: 1"]


async def test_footer_shows_unassigned_and_auto_assign_keys():
    app = Switchboard(call=Fake())
    async with app.run_test() as pilot:
        await pilot.pause()
        lines = text_of(app, "#footer").splitlines()
        assert "[u] unassigned" in "\n".join(lines) and "[U] auto-assign" in "\n".join(lines)
        assert all(len(line) <= 100 for line in lines), lines


async def test_footer_with_big_bun_down_keeps_every_key_within_100_columns():
    app = Switchboard(call=Fake())
    app._dead = lambda: True
    async with app.run_test(size=(100, 30)) as pilot:
        await pilot.pause()
        footer = app.query_one("#footer")
        lines = text_of(app, "#footer").splitlines()
        assert len(lines) == 3 and all(len(line) <= 100 for line in lines), lines
        assert "[w] restart Big Bun" in lines[0]
        for key in ("[u] unassigned", "[U] auto-assign", "[B] delegate", "[i]", "[S]pawn", "[j]oin", "[n]", "[C]",
                    "[D]", "tab", "[R]", "[s]"):
            assert key in "\n".join(lines), key
        rows = [footer.render_line(y).text.rstrip() for y in range(3)]
        assert rows == lines  # nothing cropped at 100 columns
