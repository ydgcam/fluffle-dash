import asyncio
from dataclasses import replace

from textual._time import get_time
from textual.app import App

from fluffle import orphans
from fluffle.autoassign import AutoAssign


def _row(sid, name, cwd):
    return {"sessionId": sid, "pid": 1, "cwd": cwd, "name": name, "kind": "interactive", "status": "idle",
            "startedAt": 0}


SESSIONS = {"o1": ("alpha", "/work/app"), "o2": ("beta", "/work/tools"), "o3": ("gamma", "/work/tools-2"),
            "o4": ("delta", "/work/misc")}


def _view(removed=()):
    return orphans.View(
        fluffles=[{"id": 1, "name": "tooling"}, {"id": 2, "name": "mail"}],
        members=[{"fluffle_id": 1, "session_id": "m1", "name": "peek", "cwd": "/work/app"}],
        sessions=[_row(sid, name, cwd) for sid, (name, cwd) in SESSIONS.items()],
        removed=frozenset(removed), bigbun=None,
    )


def _digests():
    return {sid: orphans.Digest(sid=sid, name=name, cwd=cwd, status="idle", repo=None, branch=None, prompts=(),
                                actions=(), paths=(), tickets=())
            for sid, (name, cwd) in SESSIONS.items()}


def _proposals():
    return [
        orphans.Proposal("o1", "existing", 1, None, ("o1",), ("repo:app", "topic:release"), 6.0),
        orphans.Proposal("o2", "new", None, "tools", ("o2", "o3"), ("repo:tools",), 4.0),
        orphans.Proposal("o3", "new", None, "tools", ("o2", "o3"), ("repo:tools",), 4.0),
        orphans.Proposal("o4", "none", None, None, ("o4",), (), 0.0),
    ]


class Mutate:
    """Records ops; `fail` names ops that fail (the switchboard has already posted the error)."""

    def __init__(self, fail=()):
        self.ops, self.fail, self.next_id = [], set(fail), 10

    async def __call__(self, op):
        self.ops.append(op)
        if op["op"] in self.fail:
            return None
        if op["op"] == "new_fluffle":
            self.next_id += 1
            return {"ok": True, "fluffle_id": self.next_id}
        return {"ok": True}


class Host(App):
    def __init__(self, screen):
        super().__init__()
        self._modal = screen

    def on_mount(self) -> None:
        self.push_screen(self._modal)


def _modal(mutate=None, refine=None, proposals=None, view=None, branches=None, down=None, digests=None):
    return AutoAssign(proposals or _proposals(), view or _view(), digests or _digests(), mutate or Mutate(), refine,
                      branch_of=lambda sid: (branches or {}).get(sid), down=down or (lambda: False))


def rows_of(modal):
    opts = modal.query_one("#rows")
    return [str(opts.get_option_at_index(i).prompt) for i in range(opts.option_count)]


def status_of(modal):
    return str(modal.query_one("#status").render())


def invite(fid, sid, name):
    return {"op": "invite", "fluffle_id": fid, "sid": sid, "name": name, "brief": True}


async def test_rows_show_proposals_and_reasons():
    modal = _modal()
    async with Host(modal).run_test() as pilot:
        await pilot.pause()
        assert rows_of(modal) == [
            '  alpha  → tooling (repo:app, topic:release)',
            '  beta  → new fluffle "tools" with gamma (repo:tools)',
            '  gamma  → new fluffle "tools" with beta (repo:tools)',
            '  delta  → no match',
        ]
        assert status_of(modal) == "structural tags only (model off)"


async def test_rows_render_untrusted_names_plainly():
    view = _view()
    view.sessions[0]["name"] = "evil\x1b[31m\nname"
    digests = _digests()
    digests["o1"] = orphans.Digest(sid="o1", name="evil\x1b[31m\nname", cwd="/work/app", status="", repo=None,
                                   branch=None, prompts=(), actions=(), paths=(), tickets=())
    props = [orphans.Proposal("o1", "existing", 1, None, ("o1",), ("topic:a\x07b",), 6.0)]
    modal = AutoAssign(props, view, digests, Mutate(), None)
    async with Host(modal).run_test() as pilot:
        await pilot.pause()
        [row] = rows_of(modal)
        assert "\x1b" not in row and "\n" not in row and "\x07" not in row
        assert row.startswith("  evil")


async def test_enter_invites_existing_with_brief():
    mutate = Mutate()
    modal = _modal(mutate, branches={"o1": "main"})
    async with Host(modal).run_test() as pilot:
        await pilot.pause()
        await pilot.press("enter")
        await pilot.pause()
        assert mutate.ops == [invite(1, "o1", "app@main")]
        assert rows_of(modal)[0].startswith("✓ alpha")
        await pilot.press("up", "enter", "x")  # an accepted row can't be acted on again
        await pilot.pause()
        assert mutate.ops == [invite(1, "o1", "app@main")]
        assert rows_of(modal)[0].startswith("✓ alpha")


async def test_member_name_uses_the_worksite_branch_of_the_session_not_its_directory():
    # o1's cached branch is by session id; with none cached, its digest's (where it works now) names it.
    digests = _digests()
    digests["o1"] = replace(digests["o1"], branch="ABC-2-fix")
    for branches, name in (({"o1": "ABC-3-x", "/work/app": "wrong"}, "app@ABC-3-x"), ({}, "app@ABC-2-fix")):
        mutate = Mutate()
        modal = _modal(mutate, branches=branches, digests=digests)
        async with Host(modal).run_test() as pilot:
            await pilot.pause()
            await pilot.press("enter")
            await pilot.pause()
        assert mutate.ops == [invite(1, "o1", name)]


async def test_enter_on_new_group_creates_fluffle_once_then_invites_each():
    mutate = Mutate()
    modal = _modal(mutate)
    async with Host(modal).run_test() as pilot:
        await pilot.pause()
        await pilot.press("down", "enter")  # beta; the highlight moves on to gamma
        await pilot.pause()
        await pilot.press("enter")
        await pilot.pause()
    assert mutate.ops == [{"op": "new_fluffle", "name": "tools"}, invite(11, "o2", "tools"),
                          invite(11, "o3", "tools-2")]


async def test_enter_on_none_row_does_nothing():
    mutate = Mutate()
    modal = _modal(mutate)
    async with Host(modal).run_test() as pilot:
        await pilot.pause()
        await pilot.press("end", "enter")
        await pilot.pause()
        assert rows_of(modal)[3] == "  delta  → no match"
    assert mutate.ops == []


async def test_change_to_other_fluffle_then_accept():
    mutate = Mutate()
    modal = _modal(mutate)
    async with Host(modal).run_test() as pilot:
        await pilot.pause()
        await pilot.press("c")
        await pilot.pause()
        picker = pilot.app.screen
        opts = picker.query_one("OptionList")
        assert [str(opts.get_option_at_index(i).prompt) for i in range(opts.option_count)] == [
            "tooling", "mail", "new fluffle…", "skip"]
        await pilot.press("down", "enter")  # mail
        await pilot.pause()
        assert pilot.app.screen is modal
        assert rows_of(modal)[0] == "  alpha  → mail"
        assert mutate.ops == []  # changing acts on nothing
        await pilot.press("enter")
        await pilot.pause()
    assert mutate.ops == [invite(2, "o1", "app")]


async def test_change_leaves_out_a_fluffle_the_session_was_removed_from():
    modal = _modal(view=_view(removed=[(1, "o1")]))
    async with Host(modal).run_test() as pilot:
        await pilot.pause()
        await pilot.press("c")
        await pilot.pause()
        opts = pilot.app.screen.query_one("OptionList")
        assert [str(opts.get_option_at_index(i).prompt) for i in range(opts.option_count)] == [
            "mail", "new fluffle…", "skip"]


async def test_change_to_new_fluffle_asks_its_name_then_accept_creates_it():
    mutate = Mutate()
    modal = _modal(mutate)
    async with Host(modal).run_test() as pilot:
        await pilot.pause()
        await pilot.press("end", "c")  # delta, no match
        await pilot.pause()
        await pilot.press("down", "down", "enter")  # new fluffle…
        await pilot.pause()
        field = pilot.app.screen.query_one("Input")
        assert field.value == "misc"  # the session's default name
        field.value = "odds"
        await pilot.press("enter")
        await pilot.pause()
        assert rows_of(modal)[3] == '  delta  → new fluffle "odds"'
        await pilot.press("enter")
        await pilot.pause()
    assert mutate.ops == [{"op": "new_fluffle", "name": "odds"}, invite(11, "o4", "misc")]


async def test_change_to_new_fluffle_defaults_to_the_group_name_and_escape_keeps_the_row():
    modal = _modal()
    async with Host(modal).run_test() as pilot:
        await pilot.pause()
        await pilot.press("down", "c", "down", "down", "enter")
        await pilot.pause()
        assert pilot.app.screen.query_one("Input").value == "tools"
        await pilot.press("escape")
        await pilot.pause()
        assert rows_of(modal)[1] == '  beta  → new fluffle "tools" with gamma (repo:tools)'
        await pilot.press("c", "escape")
        await pilot.pause()
        assert rows_of(modal)[1] == '  beta  → new fluffle "tools" with gamma (repo:tools)'


async def test_change_to_skip_skips():
    mutate = Mutate()
    modal = _modal(mutate)
    async with Host(modal).run_test() as pilot:
        await pilot.pause()
        await pilot.press("c", "end", "enter")
        await pilot.pause()
        assert rows_of(modal)[0].startswith("– alpha")
        await pilot.press("home", "enter")
        await pilot.pause()
    assert mutate.ops == []


async def test_skip_then_Y_accepts_rest_but_not_none_rows():
    mutate = Mutate()
    modal = _modal(mutate)
    async with Host(modal).run_test() as pilot:
        await pilot.pause()
        await pilot.press("x")  # alpha
        await pilot.pause()
        await pilot.press("Y")
        await pilot.pause()
        rows = rows_of(modal)
        assert [r[0] for r in rows] == ["–", "✓", "✓", " "]
        await pilot.press("Y")  # nothing left to accept
        await pilot.pause()
    assert mutate.ops == [{"op": "new_fluffle", "name": "tools"}, invite(11, "o2", "tools"),
                          invite(11, "o3", "tools-2")]


async def test_Y_after_one_accept_in_a_group_reuses_its_fluffle():
    mutate = Mutate()
    modal = _modal(mutate)
    async with Host(modal).run_test() as pilot:
        await pilot.pause()
        await pilot.press("down", "enter")  # beta creates "tools"
        await pilot.pause()
        await pilot.press("Y")
        await pilot.pause()
    assert mutate.ops == [{"op": "new_fluffle", "name": "tools"}, invite(11, "o2", "tools"),
                          invite(1, "o1", "app"), invite(11, "o3", "tools-2")]


async def test_refine_updates_rows_and_status():
    release = asyncio.Event()
    refined = [
        orphans.Proposal("o1", "existing", 2, None, ("o1",), ("topic:mail",), 7.0),
        orphans.Proposal("o2", "existing", 1, None, ("o2",), ("topic:tooling",), 5.0),
        orphans.Proposal("o3", "new", None, "misc", ("o3", "o4"), ("topic:misc",), 3.0),
        orphans.Proposal("o4", "new", None, "misc", ("o3", "o4"), ("topic:misc",), 3.0),
    ]

    async def refine():
        await release.wait()
        return refined

    mutate = Mutate()
    modal = _modal(mutate, refine=refine)
    async with Host(modal).run_test() as pilot:
        await pilot.pause()
        assert status_of(modal) == "tagging topics…"
        await pilot.press("enter")  # alpha is accepted on the structural proposal
        await pilot.pause()
        await pilot.press("x")  # beta is skipped
        await pilot.pause()
        release.set()
        await pilot.pause()
        await pilot.pause()
        assert status_of(modal) == "topics tagged"
        assert rows_of(modal) == [
            "✓ alpha  → tooling (repo:app, topic:release)",
            '– beta  → new fluffle "tools" (repo:tools)',  # gamma has left the group
            '  gamma  → new fluffle "misc" with delta (topic:misc)',
            '  delta  → new fluffle "misc" with gamma (topic:misc)',
        ]
    assert mutate.ops == [invite(1, "o1", "app")]


async def test_refine_arriving_mid_accept_leaves_the_row_showing_what_was_done():
    release = asyncio.Event()

    async def refine():
        await release.wait()
        return [orphans.Proposal("o1", "existing", 2, None, ("o1",), ("topic:mail",), 9.0)]

    class Slow(Mutate):
        async def __call__(self, op):
            release.set()  # the tagger answers while the invite is in flight
            for _ in range(5):
                await asyncio.sleep(0)
            return await super().__call__(op)

    mutate = Slow()
    modal = _modal(mutate, refine=refine)
    async with Host(modal).run_test() as pilot:
        await pilot.pause()
        await pilot.press("enter")
        await pilot.pause()
        await pilot.pause()
        assert status_of(modal) == "topics tagged"
        assert rows_of(modal)[0] == "✓ alpha  → tooling (repo:app, topic:release)"
    assert mutate.ops == [invite(1, "o1", "app")]


async def test_refine_keeps_a_row_the_operator_changed():
    async def refine():
        return [orphans.Proposal("o1", "existing", 1, None, ("o1",), ("topic:x",), 9.0)]

    release = asyncio.Event()

    async def slow_refine():
        await release.wait()
        return await refine()

    modal = _modal(refine=slow_refine)
    async with Host(modal).run_test() as pilot:
        await pilot.pause()
        await pilot.press("c", "down", "enter")  # alpha → mail
        await pilot.pause()
        release.set()
        await pilot.pause()
        await pilot.pause()
        assert rows_of(modal)[0] == "  alpha  → mail"


async def test_refine_failure_says_so_and_keeps_rows():
    async def refine():
        return None

    modal = _modal(refine=refine)
    async with Host(modal).run_test() as pilot:
        await pilot.pause()
        await pilot.pause()
        assert status_of(modal) == "structural tags only (tagging failed)"
        assert rows_of(modal)[0] == "  alpha  → tooling (repo:app, topic:release)"


async def test_refine_that_raises_counts_as_failed():
    async def refine():
        raise RuntimeError("boom")

    modal = _modal(refine=refine)
    async with Host(modal).run_test() as pilot:
        await pilot.pause()
        await pilot.pause()
        assert status_of(modal) == "structural tags only (tagging failed)"


async def test_model_off_skips_refine():
    modal = _modal(refine=None)
    async with Host(modal).run_test() as pilot:
        await pilot.pause()
        assert status_of(modal) == "structural tags only (model off)"


async def test_stale_accept_reports_daemon_error():
    mutate = Mutate(fail={"invite"})
    modal = _modal(mutate)
    async with Host(modal).run_test() as pilot:
        await pilot.pause()
        await pilot.press("enter")
        await pilot.pause()
        assert rows_of(modal)[0].startswith("  alpha")  # still open
        assert modal.query_one("#rows").highlighted == 0
        mutate.fail.clear()
        await pilot.press("enter")  # a retry works
        await pilot.pause()
        assert rows_of(modal)[0].startswith("✓ alpha")
    assert mutate.ops == [invite(1, "o1", "app")] * 2


async def test_failed_new_fluffle_sends_no_invites_for_its_group():
    mutate = Mutate(fail={"new_fluffle"})
    modal = _modal(mutate)
    async with Host(modal).run_test() as pilot:
        await pilot.pause()
        await pilot.press("x", "Y")  # skip alpha; the group's fluffle can't be made
        await pilot.pause()
        assert [r[0] for r in rows_of(modal)] == ["–", " ", " ", " "]
    assert mutate.ops == [{"op": "new_fluffle", "name": "tools"}]


async def test_new_fluffle_reply_without_an_id_is_a_failure():
    class NoId(Mutate):
        async def __call__(self, op):
            self.ops.append(op)
            return {"ok": True}

    mutate = NoId()
    modal = _modal(mutate)
    said = []
    modal.notify = lambda message, **kw: said.append(message)
    async with Host(modal).run_test() as pilot:
        await pilot.pause()
        await pilot.press("down", "enter")
        await pilot.pause()
        assert rows_of(modal)[1].startswith("  beta")
    assert mutate.ops == [{"op": "new_fluffle", "name": "tools"}]
    assert said


async def test_mutate_that_raises_leaves_the_row_open():
    class Boom(Mutate):
        async def __call__(self, op):
            self.ops.append(op)
            raise RuntimeError("socket gone")

    modal = _modal(Boom())
    said = []
    modal.notify = lambda message, **kw: said.append(message)
    async with Host(modal).run_test() as pilot:
        await pilot.pause()
        await pilot.press("enter")
        await pilot.pause()
        assert rows_of(modal)[0].startswith("  alpha")
    assert said


async def test_Y_stops_at_the_first_failure_once_fluffled_is_down():
    gone = []

    class Down(Mutate):
        async def __call__(self, op):
            self.ops.append(op)
            gone.append(True)  # the switchboard posted "fluffled is not running" and marked it down
            return None

    props = _proposals()
    props[1] = orphans.Proposal("o2", "existing", 2, None, ("o2",), ("topic:mail",), 5.0)
    mutate = Down()
    modal = _modal(mutate, proposals=props, down=lambda: bool(gone))
    async with Host(modal).run_test() as pilot:
        await pilot.pause()
        await pilot.press("Y")
        await pilot.pause()
        rows = rows_of(modal)
    assert mutate.ops == [invite(1, "o1", "app")]  # one failure, not one per row
    assert all(r.startswith("  ") for r in rows)


async def test_Y_goes_on_past_a_failure_while_fluffled_is_up():
    mutate = Mutate(fail={"invite"})
    modal = _modal(mutate)
    async with Host(modal).run_test() as pilot:
        await pilot.pause()
        await pilot.press("Y")
        await pilot.pause()
    assert [op["op"] for op in mutate.ops] == ["invite", "new_fluffle", "invite", "invite"]


async def test_escape_closes():
    modal = _modal()
    app = Host(modal)
    async with app.run_test() as pilot:
        await pilot.pause()
        await pilot.press("escape")
        await pilot.pause()
        assert app.screen is not modal


async def test_new_row_lists_only_partners_still_open_in_its_group():
    modal = _modal()
    async with Host(modal).run_test() as pilot:
        await pilot.pause()
        await pilot.press("down", "enter")  # beta is accepted
        await pilot.pause()
        rows = rows_of(modal)
        assert rows[1] == '✓ beta  → new fluffle "tools" with gamma (repo:tools)'
        assert rows[2] == '  gamma  → new fluffle "tools" (repo:tools)'
        await pilot.press("c", "home", "enter")  # gamma → tooling
        await pilot.pause()
        assert rows_of(modal)[1] == '✓ beta  → new fluffle "tools" (repo:tools)'


async def test_Y_never_accepts_a_row_that_showed_no_match_when_pressed():
    release = asyncio.Event()

    async def refine():
        await release.wait()
        # delta was "no match" when Y was pressed; the tagger now proposes mail for it
        return [orphans.Proposal("o4", "existing", 2, None, ("o4",), ("topic:mail",), 9.0)]

    class Slow(Mutate):
        async def __call__(self, op):
            release.set()  # the tagger answers during the first op of the pass
            for _ in range(5):
                await asyncio.sleep(0)
            return await super().__call__(op)

    mutate = Slow()
    modal = _modal(mutate, refine=refine)
    async with Host(modal).run_test() as pilot:
        await pilot.pause()
        await pilot.press("Y")
        for _ in range(4):
            await pilot.pause()
        assert status_of(modal) == "topics tagged"
        assert rows_of(modal)[3] == "  delta  → mail (topic:mail)"  # proposed now, still waiting on the operator
    assert all(op.get("sid") != "o4" for op in mutate.ops), mutate.ops


async def test_refine_landing_mid_Y_does_not_change_what_Y_sends():
    release = asyncio.Event()

    async def refine():
        await release.wait()
        return [
            orphans.Proposal("o1", "existing", 2, None, ("o1",), ("topic:mail",), 9.0),
            orphans.Proposal("o2", "existing", 2, None, ("o2",), ("topic:mail",), 9.0),
            orphans.Proposal("o3", "none", None, None, ("o3",), (), 0.0),
            orphans.Proposal("o4", "new", None, "odds", ("o4", "o3"), ("topic:odds",), 4.0),
        ]

    class Slow(Mutate):
        async def __call__(self, op):
            release.set()
            for _ in range(5):
                await asyncio.sleep(0)
            return await super().__call__(op)

    mutate = Slow()
    modal = _modal(mutate, refine=refine)
    async with Host(modal).run_test() as pilot:
        await pilot.pause()
        await pilot.press("Y")
        for _ in range(4):
            await pilot.pause()
        rows = rows_of(modal)
        assert rows[:3] == ["✓ alpha  → tooling (repo:app, topic:release)",
                            '✓ beta  → new fluffle "tools" (repo:tools)',
                            '✓ gamma  → new fluffle "tools" (repo:tools)']
        assert rows[3] == '  delta  → new fluffle "odds" (topic:odds)'
    assert mutate.ops == [invite(1, "o1", "app"), {"op": "new_fluffle", "name": "tools"},
                          invite(11, "o2", "tools"), invite(11, "o3", "tools-2")]


def _send_key(host, key):
    """Press `key` right now, as the driver would: the Key is made at this moment and queued."""
    from textual import events

    ev = events.Key(key, key if len(key) == 1 else None)
    ev.set_sender(host)
    host._driver.send_message(ev)


def _input_mid_accept(*inputs, proposals=None):
    """A modal whose first op, while it is in flight, gets `inputs`: key names, or ("click", row) for a click made
    then. Each is given a few turns of the loop to be taken in before the next one is made."""

    class Slow(Mutate):
        async def __call__(self, op):
            if not self.ops:
                for what in inputs:
                    if isinstance(what, tuple):
                        _click_now(modal, what[1])
                    else:
                        _send_key(host, what)
                    for _ in range(5):
                        await asyncio.sleep(0)
            for _ in range(5):
                await asyncio.sleep(0)
            return await super().__call__(op)

    mutate = Slow()
    modal = _modal(mutate, proposals=proposals)
    said = []
    modal.notify = lambda message, **kw: said.append(message)
    host = Host(modal)
    return mutate, modal, host, said


async def _run_mid_accept(host, modal):
    """Press enter on alpha and let everything settle; return the rows and the highlighted index."""
    async with host.run_test() as pilot:
        await pilot.pause()
        await pilot.press("enter")
        for _ in range(10):
            await pilot.pause()
        return rows_of(modal), modal.query_one("#rows").highlighted


async def test_enter_twice_on_one_row_invites_once():
    props = _proposals()
    props[1] = orphans.Proposal("o2", "existing", 2, None, ("o2",), ("topic:mail",), 5.0)
    mutate, modal, host, said = _input_mid_accept("enter", proposals=props[:2])
    rows, _ = await _run_mid_accept(host, modal)
    assert mutate.ops == [invite(1, "o1", "app")]  # not beta, where the review moved on to
    assert said == ["proposal updated: check it and press again"]
    assert rows[1].startswith("  beta")


async def test_enter_double_tapped_mid_accept_does_not_accept_the_next_row():
    mutate, modal, host, said = _input_mid_accept("enter")  # the second tap, while the highlight is still on alpha
    await _run_mid_accept(host, modal)
    assert mutate.ops == [invite(1, "o1", "app")]  # no new_fluffle "tools", no invite for beta
    assert said == ["proposal updated: check it and press again"]


async def test_an_arrow_pressed_mid_accept_then_enter_is_refused():
    mutate, modal, host, said = _input_mid_accept("down", "enter")
    _, highlighted = await _run_mid_accept(host, modal)
    assert mutate.ops == [invite(1, "o1", "app")]
    assert said == ["proposal updated: check it and press again"]
    assert highlighted == 1


async def test_down_enter_click_mid_accept_sends_only_what_was_clicked():
    mutate, modal, host, said = _input_mid_accept("down", "enter", ("click", 2))
    rows, _ = await _run_mid_accept(host, modal)
    # The enter is refused: the click moved the highlight after it. The click accepts gamma, the row it was made on.
    assert mutate.ops == [invite(1, "o1", "app"), {"op": "new_fluffle", "name": "tools"}, invite(11, "o3", "tools-2")]
    assert said == ["proposal updated: check it and press again"]
    assert rows[1].startswith("  beta")


async def test_x_pressed_mid_accept_does_not_skip_the_row_moved_to():
    mutate, modal, host, said = _input_mid_accept("x")  # pressed on alpha while alpha's accept runs
    rows, highlighted = await _run_mid_accept(host, modal)
    assert mutate.ops == [invite(1, "o1", "app")]
    assert said == ["proposal updated: check it and press again"]
    assert rows[0].startswith("✓ alpha") and rows[1].startswith("  beta")  # beta is still open
    assert highlighted == 1


async def test_c_pressed_mid_accept_does_not_change_the_row_moved_to():
    from fluffle.switchboard import Picker

    mutate, modal, host, said = _input_mid_accept("c")
    async with host.run_test() as pilot:
        await pilot.pause()
        await pilot.press("enter")
        for _ in range(10):
            await pilot.pause()
        assert not isinstance(host.screen, Picker)  # no picker opened for beta
        assert host.screen is modal
    assert mutate.ops == [invite(1, "o1", "app")]
    assert said == ["proposal updated: check it and press again"]


async def test_c_pressed_before_the_row_changed_is_refused():
    from textual import events

    from fluffle.switchboard import Picker

    modal = _modal()
    said = []
    modal.notify = lambda message, **kw: said.append(message)
    host = Host(modal)
    async with host.run_test() as pilot:
        await pilot.pause()
        key = events.Key("c", "c")  # pressed now, handled after the tagger's answer reached alpha's row
        modal._rows[0].show(orphans.Proposal("o1", "existing", 2, None, ("o1",), ("topic:mail",), 9.0))
        await modal.on_key(key)
        await pilot.pause()
        assert not isinstance(host.screen, Picker)
        await pilot.press("c")  # a fresh press opens the picker
        await pilot.pause()
        assert isinstance(host.screen, Picker)
    assert said == ["proposal updated: check it and press again"]


async def test_down_then_enter_pressed_together_accepts_the_row_moved_to():
    mutate = Mutate()
    modal = _modal(mutate)
    said = []
    modal.notify = lambda message, **kw: said.append(message)
    host = Host(modal)
    async with host.run_test() as pilot:
        await pilot.pause()
        _send_key(host, "down")  # both made before either is handled
        _send_key(host, "enter")
        for _ in range(10):
            await pilot.pause()
    assert mutate.ops == [{"op": "new_fluffle", "name": "tools"}, invite(11, "o2", "tools")]
    assert said == []


async def test_x_then_enter_pressed_together_never_accepts_the_skipped_row():
    mutate = Mutate()
    modal = _modal(mutate)
    said = []
    modal.notify = lambda message, **kw: said.append(message)
    host = Host(modal)
    async with host.run_test() as pilot:
        await pilot.pause()
        _send_key(host, "x")
        _send_key(host, "enter")
        for _ in range(10):
            await pilot.pause()
        rows = rows_of(modal)
    assert rows[0].startswith("– alpha")
    assert all(op.get("sid") != "o1" for op in mutate.ops), mutate.ops
    assert rows[2].startswith("  gamma")  # x skipped alpha only


async def test_navigate_then_pause_then_enter_accepts():
    mutate = Mutate()
    modal = _modal(mutate)
    said = []
    modal.notify = lambda message, **kw: said.append(message)
    async with Host(modal).run_test() as pilot:
        await pilot.pause()
        await pilot.press("down", "down", "up", "end", "home", "pagedown", "pageup", "down", "down")
        await pilot.pause()
        await pilot.press("enter")  # gamma
        await pilot.pause()
        await pilot.click("#rows", offset=(5, 1))  # alpha
        await pilot.pause()
        await pilot.press("enter")  # the review moved on to beta
        await pilot.pause()
    assert mutate.ops == [{"op": "new_fluffle", "name": "tools"}, invite(11, "o3", "tools-2"), invite(1, "o1", "app"),
                          invite(11, "o2", "tools")]
    assert said == []


async def test_one_enter_right_after_opening_accepts_the_first_row():
    mutate = Mutate()
    modal = _modal(mutate)
    said = []
    modal.notify = lambda message, **kw: said.append(message)
    host = Host(modal)
    async with host.run_test() as pilot:
        _send_key(host, "enter")
        for _ in range(5):
            await pilot.pause()
    assert mutate.ops == [invite(1, "o1", "app")]
    assert said == []


async def test_concurrent_accepts_of_one_row_send_one_op_and_one_new_fluffle_per_group():
    class Slow(Mutate):
        async def __call__(self, op):
            for _ in range(3):
                await asyncio.sleep(0)
            return await super().__call__(op)

    mutate = Slow()
    modal = _modal(mutate)
    async with Host(modal).run_test() as pilot:
        await pilot.pause()
        await asyncio.gather(modal._accept_row(0, get_time()), modal._accept_row(0, get_time()))
        assert mutate.ops == [invite(1, "o1", "app")]
        now = get_time()
        await asyncio.gather(modal._accept_row(1, now), modal._accept_row(1, now), modal._accept_row(2, now))
        await pilot.pause()
    assert mutate.ops == [invite(1, "o1", "app"), {"op": "new_fluffle", "name": "tools"},
                          invite(11, "o2", "tools"), invite(11, "o3", "tools-2")]


async def test_change_to_new_fluffle_default_is_plain():
    props = _proposals()
    props[1] = orphans.Proposal("o2", "new", None, "to\x1bols\nx", ("o2", "o3"), (), 4.0)
    modal = _modal(proposals=props)
    async with Host(modal).run_test() as pilot:
        await pilot.pause()
        await pilot.press("down", "c", "down", "down", "enter")
        await pilot.pause()
        value = pilot.app.screen.query_one("Input").value
        assert "\x1b" not in value and "\n" not in value


def _key_mid_pass(key):
    """A modal whose first op presses `key` (while delta still reads "no match"), then lets the tagger answer with
    o4 → mail, all before that op returns."""
    from textual import events

    release = asyncio.Event()
    host = []

    async def refine():
        await release.wait()
        return [orphans.Proposal("o4", "existing", 2, None, ("o4",), ("topic:mail",), 9.0)]

    class Slow(Mutate):
        async def __call__(self, op):
            if not self.ops:
                ev = events.Key(key, key if len(key) == 1 else None)
                ev.set_sender(host[0])
                host[0]._driver.send_message(ev)
                release.set()
            for _ in range(5):
                await asyncio.sleep(0)
            return await super().__call__(op)

    mutate = Slow()
    modal = _modal(mutate, refine=refine)
    said = []
    modal.notify = lambda message, **kw: said.append(message)
    host.append(Host(modal))
    return mutate, modal, host[0], said


async def test_Y_pressed_during_a_Y_pass_ignores_a_proposal_shown_after_it():
    mutate, modal, host, said = _key_mid_pass("Y")
    async with host.run_test() as pilot:
        await pilot.pause()
        await pilot.press("Y")
        for _ in range(10):
            await pilot.pause()
        assert rows_of(modal)[3] == "  delta  → mail (topic:mail)"
    assert all(op.get("sid") != "o4" for op in mutate.ops), mutate.ops
    assert "some proposals updated: check them and press Y again" in said


async def test_enter_pressed_during_a_Y_pass_ignores_a_proposal_shown_after_it():
    mutate, modal, host, said = _key_mid_pass("enter")
    async with host.run_test() as pilot:
        await pilot.pause()
        await pilot.press("end")
        await pilot.pause()
        await pilot.press("Y")
        for _ in range(10):
            await pilot.pause()
        assert rows_of(modal)[3] == "  delta  → mail (topic:mail)"
    assert all(op.get("sid") != "o4" for op in mutate.ops), mutate.ops
    assert said == ["proposal updated: check it and press again"]


async def test_enter_without_a_refine_is_never_refused():
    mutate = Mutate()
    modal = _modal(mutate)
    said = []
    modal.notify = lambda message, **kw: said.append(message)
    async with Host(modal).run_test() as pilot:
        await pilot.pause()
        await pilot.press("enter", "enter", "enter")
        await pilot.pause()
    assert mutate.ops == [invite(1, "o1", "app"), {"op": "new_fluffle", "name": "tools"}, invite(11, "o2", "tools"),
                          invite(11, "o3", "tools-2")]
    assert said == []


async def test_a_fresh_keypress_after_the_tagger_answered_accepts_the_new_proposal():
    release = asyncio.Event()

    async def refine():
        await release.wait()
        return [orphans.Proposal("o4", "existing", 2, None, ("o4",), ("topic:mail",), 9.0)]

    class Slow(Mutate):
        async def __call__(self, op):
            release.set()  # the tagger answers while the first accept runs
            for _ in range(5):
                await asyncio.sleep(0)
            return await super().__call__(op)

    mutate = Slow()
    modal = _modal(mutate, refine=refine)
    said = []
    modal.notify = lambda message, **kw: said.append(message)
    async with Host(modal).run_test() as pilot:
        await pilot.pause()
        await pilot.press("enter")  # alpha, on the structural proposal
        for _ in range(4):
            await pilot.pause()
        assert rows_of(modal)[3] == "  delta  → mail (topic:mail)"
        await pilot.press("end", "enter")  # pressed after delta's new proposal was on screen
        await pilot.pause()
        await pilot.press("Y")
        await pilot.pause()
    assert mutate.ops == [invite(1, "o1", "app"), invite(2, "o4", "misc"), {"op": "new_fluffle", "name": "tools"},
                          invite(11, "o2", "tools"), invite(11, "o3", "tools-2")]
    assert said == []


def _click_now(modal, row):
    """Click `row` of the review right now, as the driver would: the Click is made at this moment and forwarded."""
    from textual.events import Click
    from textual.pilot import _get_mouse_message_arguments

    rows = modal.query_one("#rows")
    modal._forward_event(Click(**_get_mouse_message_arguments(rows, (5, row + 1)), chain=1))


async def test_click_accepts_row():
    mutate = Mutate()
    modal = _modal(mutate)
    said = []
    modal.notify = lambda message, **kw: said.append(message)
    async with Host(modal).run_test() as pilot:
        await pilot.pause()
        await pilot.click("#rows", offset=(5, 1))
        await pilot.pause()
        assert rows_of(modal)[0].startswith("✓ alpha")
    assert mutate.ops == [invite(1, "o1", "app")]
    assert said == []


async def test_click_made_mid_Y_on_a_row_refined_after_it_is_refused():
    release = asyncio.Event()

    async def refine():
        await release.wait()
        return [orphans.Proposal("o4", "existing", 2, None, ("o4",), ("topic:mail",), 9.0)]

    class Slow(Mutate):
        async def __call__(self, op):
            if not self.ops:
                _click_now(modal, 3)  # delta, which still reads "no match"
                release.set()
            for _ in range(5):
                await asyncio.sleep(0)
            return await super().__call__(op)

    mutate = Slow()
    modal = _modal(mutate, refine=refine)
    said = []
    modal.notify = lambda message, **kw: said.append(message)
    async with Host(modal).run_test() as pilot:
        await pilot.pause()
        await pilot.press("Y")
        for _ in range(10):
            await pilot.pause()
        assert rows_of(modal)[3] == "  delta  → mail (topic:mail)"
    assert all(op.get("sid") != "o4" for op in mutate.ops), mutate.ops
    assert said == ["proposal updated: check it and press again"]


async def test_a_selection_without_a_click_is_refused():
    mutate = Mutate()
    modal = _modal(mutate)
    said = []
    modal.notify = lambda message, **kw: said.append(message)
    async with Host(modal).run_test() as pilot:
        await pilot.pause()
        modal.query_one("#rows").action_select()
        await pilot.pause()
        assert rows_of(modal)[0].startswith("  alpha")
    assert mutate.ops == []
    assert said == ["proposal updated: check it and press again"]


async def test_a_click_mid_accept_does_not_retarget_an_enter_pressed_before_it():
    from textual import events

    class Slow(Mutate):
        async def __call__(self, op):
            if not self.ops:  # alpha's accept is in flight: enter is pressed on alpha, then gamma is clicked
                ev = events.Key("enter", None)
                ev.set_sender(host)
                host._driver.send_message(ev)
                for _ in range(5):
                    await asyncio.sleep(0)
                _click_now(modal, 2)
            for _ in range(5):
                await asyncio.sleep(0)
            return await super().__call__(op)

    props = _proposals()
    props[2] = orphans.Proposal("o3", "none", None, None, ("o3",), (), 0.0)
    mutate = Slow()
    modal = _modal(mutate, proposals=props)
    said = []
    modal.notify = lambda message, **kw: said.append(message)
    host = Host(modal)
    async with host.run_test() as pilot:
        await pilot.pause()
        await pilot.press("enter")
        for _ in range(10):
            await pilot.pause()
    assert mutate.ops == [invite(1, "o1", "app")]
    # The enter is refused, since the click moved the highlight after it; the click on gamma gets its own notice.
    assert said == ["proposal updated: check it and press again", "no match: c to choose a fluffle"]


async def test_Y_notice_ignores_rows_that_changed_to_no_match():
    from textual import events

    release = asyncio.Event()

    async def refine():
        await release.wait()
        return [orphans.Proposal("o4", "none", None, None, ("o4",), (), 1.0)]  # still no match, newly scored

    class Slow(Mutate):
        async def __call__(self, op):
            if not self.ops:
                ev = events.Key("Y", "Y")
                ev.set_sender(host)
                host._driver.send_message(ev)
                release.set()
            for _ in range(5):
                await asyncio.sleep(0)
            return await super().__call__(op)

    mutate = Slow()
    modal = _modal(mutate, refine=refine)
    said = []
    modal.notify = lambda message, **kw: said.append(message)
    host = Host(modal)
    async with host.run_test() as pilot:
        await pilot.pause()
        await pilot.press("Y")
        for _ in range(10):
            await pilot.pause()
        assert modal._rows[3].shown_at > modal._rows[0].shown_at  # delta's row did change after the second Y
    assert said == []
