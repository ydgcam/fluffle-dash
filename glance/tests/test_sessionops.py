import json
import signal

import pytest

from glance import sessionops
from glance.run import Completed
from glance.sessionops import SessionOpError, go_to, kill, pane_for, pane_pids, parents, ref
from glance.snapshot import SourceError
from glance.sources.sessions import Session

from fluffle.launcher import FIELDS, PS

PANES = ["tmux", "list-panes", "-a", "-F", FIELDS]


def pane_rows(*pairs: tuple[int, str]) -> str:
    """`tmux list-panes -F FIELDS` lines for (pane_pid, pane_id) pairs."""
    return "".join(f"$0\t@1\t1\t0\t{pane}\t{pid}\twin\n" for pid, pane in pairs)
AGENTS = ["claude", "agents", "--json"]


def interactive(pid: int | None = 300, name: str = "worker") -> Session:
    return Session("sess-1", name, "interactive", "idle", "/tmp/x", None, pid)


def background(name: str = "nightly", agent_id: str = "ab12cd34") -> Session:
    return Session("sess-2", name, "background", "blocked", "/tmp/y", None, None, agent_id)


class FakeRunner:
    """Records argv; answers by exact argv, else rc 0 with no output."""

    def __init__(self, answers: dict[tuple, Completed] | None = None, raises: Exception | None = None):
        self.calls: list[list[str]] = []
        self.answers = answers or {}
        self.raises = raises

    async def __call__(self, argv, timeout):
        self.calls.append(list(argv))
        if self.raises:
            raise self.raises
        return self.answers.get(tuple(argv), Completed(0, "", ""))


def ok(stdout: str) -> Completed:
    return Completed(0, stdout, "")


def tree_answers() -> dict[tuple, Completed]:
    return {
        tuple(PANES): ok(pane_rows((100, "%4"), (555, "%7"))),
        tuple(PS): ok("  300   200 claude\n  200   100 -zsh\n  100     1 -zsh\n  555     1 -zsh\n"),
    }


def agents_listing(*rows: dict) -> Completed:
    return ok(json.dumps(list(rows)))


class Killer:
    def __init__(self, error: Exception | None = None):
        self.calls: list[tuple[int, int]] = []
        self.error = error

    def __call__(self, pid: int, sig: int) -> None:
        self.calls.append((pid, sig))
        if self.error:
            raise self.error


def test_pane_for_walks_ancestors():
    parents = {300: 200, 200: 100, 100: 1}
    assert pane_for(300, {100: "%4"}, parents) == "%4"
    assert pane_for(300, {300: "%9", 100: "%4"}, parents) == "%9"
    assert pane_for(300, {555: "%7"}, parents) is None
    assert pane_for(5, {1: "%1"}, {5: 6, 6: 5}) is None


def test_pane_pids_and_parents_come_from_fluffles_parsers():
    import glance.sessionops as so
    from fluffle import launcher
    assert so.PANES == ["tmux", "list-panes", "-a", "-F", launcher.FIELDS] and so.PS == launcher.PS
    assert pane_pids(pane_rows((100, "%4")) + "junk\n\nx\t%6\n") == {100: "%4"}
    assert parents("  300   200 claude --x\nbad\n 7\n  12 x\n") == {300: 200}


def test_ref_prefers_agent_id():
    assert ref(background()) == "ab12cd34"
    assert ref(interactive()) == "sess-1"


async def test_go_to_interactive_switches_to_pane():
    runner = FakeRunner(tree_answers())
    notice = await go_to(runner, interactive(), True)
    assert runner.calls[2:] == [
        ["tmux", "switch-client", "-t", "%4"],
        ["tmux", "select-window", "-t", "%4"],
        ["tmux", "select-pane", "-t", "%4"],
    ]
    assert notice == "switched to worker"


async def test_go_to_background_opens_attach_window():
    runner = FakeRunner()
    notice = await go_to(runner, background(), True)
    assert runner.calls == [["tmux", "new-window", "-n", "nightly", "claude", "attach", "ab12cd34"]]
    assert notice == "attached nightly in a new window"


async def test_go_to_background_window_name_is_cleaned_and_short():
    runner = FakeRunner()
    await go_to(runner, background(name="\x1b[31m" + "n" * 40), True)
    name = runner.calls[0][3]
    assert "\x1b" not in name and len(name) <= 20


async def test_go_to_not_in_tmux():
    runner = FakeRunner(tree_answers())
    with pytest.raises(SessionOpError, match="^not inside tmux: can't switch panes$"):
        await go_to(runner, interactive(), False)
    assert runner.calls == []


async def test_go_to_no_pane():
    answers = tree_answers()
    answers[tuple(PANES)] = ok(pane_rows((555, "%7")))
    runner = FakeRunner(answers)
    with pytest.raises(SessionOpError, match="^worker: not running in a tmux pane$"):
        await go_to(runner, interactive(), True)
    assert not any(c[1] == "switch-client" for c in runner.calls)


async def test_go_to_no_pid():
    with pytest.raises(SessionOpError, match="^worker: no process id$"):
        await go_to(FakeRunner(), interactive(pid=None), True)


async def test_kill_background_runs_claude_stop():
    runner = FakeRunner()
    killer = Killer()
    notice = await kill(runner, background(), killer)
    assert runner.calls == [["claude", "stop", "ab12cd34"]]
    assert notice == "stopped nightly" and killer.calls == []


async def test_kill_interactive_sends_sigterm():
    runner = FakeRunner({tuple(AGENTS): agents_listing({"sessionId": "sess-1", "pid": 300, "kind": "interactive"})})
    killer = Killer()
    notice = await kill(runner, interactive(), killer)
    assert killer.calls == [(300, signal.SIGTERM)]
    assert notice == "sent SIGTERM to worker"


@pytest.mark.parametrize("listing", [
    agents_listing({"sessionId": "sess-1", "pid": 301, "kind": "interactive"}),
    agents_listing({"sessionId": "other", "pid": 300, "kind": "interactive"}),
    agents_listing(),
])
async def test_kill_interactive_refuses_when_pid_changed(listing):
    runner = FakeRunner({tuple(AGENTS): listing})
    killer = Killer()
    with pytest.raises(SessionOpError, match="^worker already ended or changed; nothing killed$"):
        await kill(runner, interactive(), killer)
    assert killer.calls == []


async def test_kill_interactive_process_gone():
    runner = FakeRunner({tuple(AGENTS): agents_listing({"sessionId": "sess-1", "pid": 300})})
    with pytest.raises(SessionOpError, match="already ended or changed"):
        await kill(runner, interactive(), Killer(ProcessLookupError()))


async def test_runner_failure_becomes_error():
    runner = FakeRunner({("claude", "stop", "ab12cd34"): Completed(1, "", "no such session\nmore detail\n")})
    with pytest.raises(SessionOpError, match="^claude stop failed: no such session$"):
        await kill(runner, background(), Killer())
    runner = FakeRunner({("claude", "stop", "ab12cd34"): Completed(3, "", "")})
    with pytest.raises(SessionOpError, match="^claude stop failed: exit 3$"):
        await kill(runner, background(), Killer())


async def test_runner_source_error_becomes_error():
    runner = FakeRunner(raises=SourceError("tmux not installed", stop=True))
    with pytest.raises(SessionOpError, match="^tmux not installed$"):
        await go_to(runner, background(), True)


def test_name_falls_back_to_session_id():
    assert sessionops.label(Session("abcdef123456", "", "interactive", "", "", None, 1)) == "abcdef12"


async def test_go_to_background_window_name_escapes_tmux_formats():
    runner = FakeRunner()
    await go_to(runner, background(name="PR #{pane_id} #(x)"), True)
    assert runner.calls[0][3] == "PR ##{pane_id} ##(x)"


def test_render_clean_is_fluffles():
    from fluffle import common
    from glance import render
    assert render.clean is common.clean
