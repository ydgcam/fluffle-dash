import asyncio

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


def _modal(mutate=None, refine=None, proposals=None, view=None, branches=None):
    return AutoAssign(proposals or _proposals(), view or _view(), _digests(), mutate or Mutate(), refine,
                      branch_of=lambda cwd: (branches or {}).get(cwd))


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
            '  beta  → new fluffle "tools" (with gamma)',
            '  gamma  → new fluffle "tools" (with beta)',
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
    modal = _modal(mutate, branches={"/work/app": "main"})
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
        assert rows_of(modal)[1] == '  beta  → new fluffle "tools" (with gamma)'
        await pilot.press("c", "escape")
        await pilot.pause()
        assert rows_of(modal)[1] == '  beta  → new fluffle "tools" (with gamma)'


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
            '– beta  → new fluffle "tools" (with gamma)',
            '  gamma  → new fluffle "misc" (with delta)',
            '  delta  → new fluffle "misc" (with gamma)',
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


async def test_escape_closes():
    modal = _modal()
    app = Host(modal)
    async with app.run_test() as pilot:
        await pilot.pause()
        await pilot.press("escape")
        await pilot.pause()
        assert app.screen is not modal
