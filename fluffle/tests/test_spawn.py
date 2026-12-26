"""fluffle.spawn: start a session in a launch mode in the operator's tmux and invite it into a fluffle."""
import subprocess
from pathlib import Path

import pytest

from fluffle import client, spawn
from fluffle import trust as fluffle_trust
from fluffle.launcher import FIELDS, PS, LaunchError, command
from fluffle.modes import Mode, ModeSet
from fluffle.spawn import Spawner, find_mode, resolve_dir, target_session

SOCK = "/home/u/.local/state/fluffle/run/tmux.sock"
OWN = 4000  # the switchboard / CLI process
SID = "11111111-2222-3333-4444-555555555555"
WORK = Mode("work", Path("/b"), "services", "work")
PLAY = Mode("play", Path("/p"), command="play")


def panes_text(rows):
    return "\n".join("\t".join(map(str, r)) for r in rows) + "\n"


# Operator tmux: session $0 holds the fluffle client (window @0) and a 3-pane window @1; session $1 is elsewhere.
PANES = panes_text([
    ("$0", "@0", "1", 900, "%1", 2487, "dash"),
    ("$0", "@1", "2", 950, "%4", 104, "claude"),
    ("$0", "@1", "2", 950, "%5", 105, "claude"),
    ("$0", "@1", "2", 950, "%6", 106, "claude"),
    ("$1", "@9", "1", 999, "%9", 109, "other"),
])
PS_TEXT = "\n".join([
    "2487 1 -zsh",
    f"7744 2487 /opt/homebrew/bin/tmux -S {SOCK} attach -t fluffle",
    "104 1 claude", "105 1 claude", "106 1 claude", "109 1 -zsh",
]) + "\n"
# After the launch: the new pane's shell (5000) runs zsh -lic ... which runs claude (5002).
PS_AFTER = PS_TEXT + "5000 1 /bin/zsh -lic x\n5002 5000 claude --session-id x\n"


class FakeRun:
    """Answers tmux/ps by argv prefix; records every call."""

    def __init__(self, answers: dict[tuple, str], fail: dict[tuple, str] | None = None):
        self.answers, self.fail, self.calls = answers, fail or {}, []

    def __call__(self, argv):
        self.calls.append(list(argv))
        for prefix, err in self.fail.items():
            if tuple(argv[:len(prefix)]) == prefix:
                return subprocess.CompletedProcess(argv, 1, "", err)
        best = max((p for p in self.answers if tuple(argv[:len(p)]) == p), key=len, default=None)
        return subprocess.CompletedProcess(argv, 0, self.answers.get(best, ""), "")


def run_for(ps_seq=(PS_TEXT, PS_AFTER), extra=None):
    seq = list(ps_seq)
    answers = {
        ("tmux", "list-panes", "-a", "-F", FIELDS): PANES,
        ("tmux", "split-window"): "%20\n",
        ("tmux", "new-window"): "%21\n",
        ("tmux", "display-message", "-p", "-t"): "5000\n",
        ("tmux", "list-sessions"): "",
        **(extra or {}),
    }
    r = FakeRun(answers)
    orig = r.__call__

    def call(argv):
        if list(argv) == PS:
            r.calls.append(list(argv))
            text = seq.pop(0) if len(seq) > 1 else seq[0]
            return subprocess.CompletedProcess(argv, 0, text, "")
        return orig(argv)
    call.calls = r.calls
    return call


class FakeCall:
    """fluffled: `state` answers from a list of session listings (the last repeats); `invite` records."""

    def __init__(self, listings, fluffles=({"id": 3, "name": "work"},), invite_error=None):
        self.listings, self.fluffles, self.invite_error, self.ops = list(listings), fluffles, invite_error, []

    def __call__(self, op, **kw):
        self.ops.append(op)
        if op["op"] == "state":
            rows = self.listings.pop(0) if len(self.listings) > 1 else self.listings[0]
            return {"ok": True, "fluffles": list(self.fluffles), "sessions": rows}
        if op["op"] == "invite":
            if self.invite_error:
                raise client.DaemonError(self.invite_error)
            return {"ok": True, "name": op["name"]}
        raise AssertionError(op)


class Clock:
    def __init__(self):
        self.t = 0.0

    def __call__(self):
        return self.t

    def sleep(self, s):
        self.t += s


def trusted(d, **kw):
    return fluffle_trust.TrustResult(fluffle_trust.ADDED, d)


def make(run, call, *, pretrust=trusted, clock=None, **kw):
    clock = clock or Clock()
    return Spawner(run=run, call=call, pretrust=pretrust, sleep=clock.sleep, clock=clock,
                   new_sid=lambda: SID, shell="/bin/zsh", own_pid=OWN, socket=SOCK, **kw)


# --- directories --------------------------------------------------------------------------------------------------


@pytest.fixture
def home(tmp_path):
    for d in ("code/services/shop", "toys/box"):
        (tmp_path / d).mkdir(parents=True)
    return tmp_path


def modes_in(home):
    return ModeSet((Mode("work", home / "code", "services", "work"), Mode("play", home / "toys")))


def test_resolve_dir_defaults_to_the_mode_root(home):
    ms = modes_in(home)
    assert resolve_dir(ms.get("work")) == str(home / "code")
    assert resolve_dir(ms.get("play")) == str(home / "toys")


def test_resolve_dir_sub_goes_under_the_modes_sub_parent(home):
    ms = modes_in(home)
    assert resolve_dir(ms.get("work"), sub="shop") == str(home / "code/services/shop")
    assert resolve_dir(ms.get("play"), sub="box") == str(home / "toys/box")


@pytest.mark.parametrize("bad", ["..", ".", "a/b", "", "-x", "nope"])
def test_resolve_dir_refuses_odd_or_missing_subs(home, bad):
    with pytest.raises(LaunchError):
        resolve_dir(modes_in(home).get("play"), sub=bad)


def test_resolve_dir_explicit_dir_is_resolved_and_must_exist(home):
    play = modes_in(home).get("play")
    (home / "link").symlink_to(home / "toys/box")
    assert resolve_dir(play, directory=str(home / "link")) == str(home / "toys/box")
    with pytest.raises(LaunchError):
        resolve_dir(play, directory=str(home / "missing"))


def test_resolve_dir_sub_and_dir_together_is_an_error(home):
    with pytest.raises(LaunchError):
        resolve_dir(modes_in(home).get("play"), sub="box", directory=str(home))


def test_resolve_dir_missing_root(tmp_path):
    with pytest.raises(LaunchError):
        resolve_dir(Mode("gone", tmp_path / "gone"))


def test_find_mode(home):
    ms = modes_in(home)
    assert find_mode(None, ms).name == "work"
    assert find_mode("play", ms).name == "play"
    with pytest.raises(LaunchError, match="configured: work, play"):
        find_mode("sudo", ms)


# --- which tmux session -------------------------------------------------------------------------------------------


def test_target_is_the_session_holding_the_fluffle_client():
    from fluffle.launcher import parse_panes, parse_ps
    assert target_session(parse_panes(PANES), parse_ps(PS_TEXT), OWN, SOCK, "") == "$0"


def test_target_falls_back_to_the_last_attached_session():
    from fluffle.launcher import parse_panes, parse_ps
    procs = {k: v for k, v in parse_ps(PS_TEXT).items() if k != 7744}
    assert target_session(parse_panes(PANES), procs, OWN, SOCK, "100\t$0\n300\t$1\nbad\n") == "$1"


def test_no_target_session():
    with pytest.raises(LaunchError):
        target_session([], {}, OWN, SOCK, "")


# --- the spawn ----------------------------------------------------------------------------------------------------


def test_spawn_launches_in_the_fluffle_session_and_invites_by_session_id():
    run = run_for()
    call = FakeCall([[], [{"sessionId": SID, "pid": 5002, "cwd": "/b/shop"}]])
    out = make(run, call).spawn(3, WORK, "/b/shop", "shop")
    argv = command("/bin/zsh", WORK, "/b/shop", ["--session-id", SID, "--name", "shop"], label="fluffle-spawn")
    split = next(c for c in run.calls if c[1] == "split-window")
    assert split == ["tmux", "split-window", "-d", "-t", "@1", "-c", "/b/shop", "-P", "-F", "#{pane_id}", *argv]
    assert {"op": "invite", "fluffle_id": 3, "sid": SID, "name": "shop", "brief": True} in call.ops
    assert out.joined and out.sid == SID and out.name == "shop" and out.pane_id == "%20"
    assert out.trust.status == fluffle_trust.ADDED


def test_spawn_trusts_before_it_launches():
    order = []
    run = run_for()

    def tracking_run(argv):
        if argv[1:2] in (["split-window"], ["new-window"]):
            order.append("launch")
        return run(argv)

    def pretrust(d, **kw):
        order.append(("trust", d))
        return fluffle_trust.TrustResult(fluffle_trust.ALREADY, d)
    call = FakeCall([[{"sessionId": SID, "pid": 5002}]])
    make(tracking_run, call, pretrust=pretrust).spawn(3, WORK, "/b/shop", "shop")
    assert order == [("trust", "/b/shop"), "launch"]


@pytest.mark.parametrize("result", [
    fluffle_trust.TrustResult(fluffle_trust.DECLINED, "/b/shop"),
    fluffle_trust.TrustResult(fluffle_trust.OUTSIDE_ROOTS, "/x"),
    None,  # pretrust raised
])
def test_spawn_launches_whatever_trust_says(result):
    def pretrust(d, **kw):
        if result is None:
            raise OSError("boom")
        return result
    run = run_for()
    call = FakeCall([[{"sessionId": SID, "pid": 5002}]])
    out = make(run, call, pretrust=pretrust).spawn(3, WORK, "/b/shop", "shop")
    assert any(c[1] == "split-window" for c in run.calls)
    assert out.joined
    if result is None:
        assert out.trust.status == fluffle_trust.ERROR and "OSError" in out.trust.detail


def test_spawn_falls_back_to_the_pane_process_tree():
    """A mode function that drops its args never passes --session-id: find the session by the pane's pid."""
    run = run_for()
    other = "99999999-0000-0000-0000-000000000000"
    call = FakeCall([[{"sessionId": "elsewhere", "pid": 104}, {"sessionId": other, "pid": 5002}]])
    out = make(run, call).spawn(3, PLAY, "/p", "p")
    assert out.joined and out.sid == other
    assert {"op": "invite", "fluffle_id": 3, "sid": other, "name": "p", "brief": True} in call.ops


def test_spawn_gives_up_joining_after_the_timeout_and_leaves_the_pane():
    clock = Clock()
    run = run_for()
    call = FakeCall([[]])
    out = make(run, call, clock=clock, join_timeout=30.0).spawn(3, PLAY, "/p", "p")
    assert not out.joined and out.pane_id == "%20"
    assert "invite" in out.detail
    assert clock.t >= 30.0
    assert not any(op["op"] == "invite" for op in call.ops)


def test_spawn_reports_a_refused_invite():
    run = run_for()
    call = FakeCall([[{"sessionId": SID, "pid": 5002}]], invite_error="no such fluffle")
    out = make(run, call).spawn(3, PLAY, "/p", "p")
    assert not out.joined and "no such fluffle" in out.detail


def test_spawn_needs_fluffled_before_launching():
    run = run_for()

    def down(op, **kw):
        raise client.NotRunning("nope")
    with pytest.raises(LaunchError, match="fluffled is not running"):
        make(run, down).spawn(3, PLAY, "/p", "p")
    assert not any(c[0] == "tmux" and c[1] in ("split-window", "new-window") for c in run.calls)


def test_spawn_refuses_an_unknown_fluffle_before_launching():
    run = run_for()
    with pytest.raises(LaunchError, match="no fluffle"):
        make(run, FakeCall([[]])).spawn(42, PLAY, "/p", "p")
    assert not any(c[1:2] == ["split-window"] for c in run.calls if c[0] == "tmux")


def test_spawn_tmux_failure_is_a_launch_error():
    run = FakeRun({("tmux", "list-panes"): PANES}, fail={("tmux", "split-window"): "no space for new pane"})
    orig = run.__call__

    def call_run(argv):
        if list(argv) == PS:
            return subprocess.CompletedProcess(argv, 0, PS_TEXT, "")
        return orig(argv)
    with pytest.raises(LaunchError, match="no space"):
        make(call_run, FakeCall([[]])).spawn(3, PLAY, "/p", "p")


def test_spawn_new_window_when_the_session_is_full():
    full = panes_text([
        ("$0", "@0", "1", 900, "%1", 2487, "dash"),
        *[("$0", "@1", "2", 950, f"%{n}", 100 + n, "claude") for n in (4, 5, 6, 7)],
    ])
    run = run_for(extra={("tmux", "list-panes", "-a", "-F", FIELDS): full})
    call = FakeCall([[{"sessionId": SID, "pid": 5002}]])
    out = make(run, call).spawn(3, PLAY, "/p", "toys")
    new = next(c for c in run.calls if c[1] == "new-window")
    assert new[:6] == ["tmux", "new-window", "-d", "-t", "$0:", "-n"] and new[6] == "toys"
    assert out.pane_id == "%21"


def test_default_run_targets_the_operators_server_not_fluffles(monkeypatch):
    seen = {}

    def fake(argv, **kw):
        seen.update(kw)
        return subprocess.CompletedProcess(argv, 0, "", "")
    monkeypatch.setattr(spawn.subprocess, "run", fake)
    monkeypatch.setenv("TMUX", f"{SOCK},1,0")
    monkeypatch.setenv("TMUX_PANE", "%3")
    spawn.default_run(["tmux", "list-sessions"])
    assert "TMUX" not in seen["env"] and "TMUX_PANE" not in seen["env"]
    assert seen["timeout"] and seen["capture_output"] and seen["text"]


def test_notice_lines():
    ok = spawn.Outcome(SID, "shop", "%20", 'window 2 "claude"', fluffle_trust.TrustResult("added", "/b/shop"),
                       True, "")
    assert "shop joined" in ok.notice()
    late = spawn.Outcome(None, "shop", "%20", 'window 2 "claude"', None, False, "not seen")
    assert "not joined" in late.notice() and "not seen" in late.notice()


def test_spawn_without_brief_asks_for_none():
    run = run_for()
    call = FakeCall([[{"sessionId": SID, "pid": 5002}]])
    make(run, call).spawn(3, PLAY, "/p", "p", brief=False)
    assert {"op": "invite", "fluffle_id": 3, "sid": SID, "name": "p", "brief": False} in call.ops


# --- the starter prompt: held by fluffled and delivered after the welcome and briefing, never on claude's argv ----


def test_spawn_hands_the_prompt_to_the_invite_and_keeps_it_off_the_command_line():
    run = run_for()
    call = FakeCall([[{"sessionId": SID, "pid": 5002}]])
    out = make(run, call).spawn(3, PLAY, "/p", "p", prompt="fix the \"bug\" $HOME it's")
    assert {"op": "invite", "fluffle_id": 3, "sid": SID, "name": "p", "brief": True,
            "prompt": "fix the \"bug\" $HOME it's"} in call.ops
    argv = command("/bin/zsh", PLAY, "/p", ["--session-id", SID, "--name", "p"], label="fluffle-spawn")
    split = next(c for c in run.calls if c[1] == "split-window")
    assert split[-len(argv):] == argv
    assert not any("fix the" in word for c in run.calls for word in c)
    assert out.joined


@pytest.mark.parametrize("prompt", [None, "", "  \n "])
def test_spawn_without_a_prompt_sends_none_to_the_invite(prompt):
    run = run_for()
    call = FakeCall([[{"sessionId": SID, "pid": 5002}]])
    make(run, call).spawn(3, PLAY, "/p", "p", prompt=prompt)
    invite = next(op for op in call.ops if op["op"] == "invite")
    assert invite == {"op": "invite", "fluffle_id": 3, "sid": SID, "name": "p", "brief": True}


def test_spawn_says_the_prompt_was_not_delivered_when_the_session_never_joins():
    out = make(run_for(), FakeCall([[]]), clock=Clock(), join_timeout=30.0).spawn(3, PLAY, "/p", "p", prompt="go")
    assert not out.joined and "prompt not delivered" in out.notice()


def test_spawn_says_the_prompt_was_not_delivered_when_the_invite_is_refused():
    call = FakeCall([[{"sessionId": SID, "pid": 5002}]], invite_error="no such fluffle")
    out = make(run_for(), call).spawn(3, PLAY, "/p", "p", prompt="go")
    assert not out.joined and "prompt not delivered" in out.notice()


def test_spawn_without_a_prompt_does_not_mention_one_when_it_never_joins():
    out = make(run_for(), FakeCall([[]]), clock=Clock(), join_timeout=30.0).spawn(3, PLAY, "/p", "p")
    assert "prompt" not in out.notice()
