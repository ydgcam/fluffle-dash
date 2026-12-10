import functools
import json
from pathlib import Path

import pytest
from fluffle import trust as fluffle_trust
from fluffle.modes import Mode

from glance import launch
from glance.launch import (
    FIELDS,
    LaunchError,
    Pane,
    Placement,
    command,
    cwd_label,
    key_of,
    parse_panes,
    parse_ps,
    plan,
    prompt,
    reserved,
    script,
    tmux_argv,
    window_name,
)
from glance.run import Completed
from glance.sessionops import SessionOpError

SOCK = "/home/u/.local/state/fluffle/run/tmux.sock"
WORK = Mode("work", Path("/home/u/code"), "services", "work")
PLAY = Mode("play", Path("/home/u/toys"))
OWN = 7557  # glance's own pid
URL = "https://bitbucket.org/example-workspace/repo-a/pull-requests/42"


class FakeRunner:
    """Records argv; answers by exact argv, else rc 0 with no output."""

    def __init__(self, answers: dict[tuple, Completed] | None = None):
        self.calls: list[list[str]] = []
        self.answers = answers or {}

    async def __call__(self, argv, timeout):
        self.calls.append(list(argv))
        return self.answers.get(tuple(argv), Completed(0, "", ""))


def pane(window: str, index: str, activity: int, pane_id: str, pid: int, name: str = "work") -> Pane:
    return Pane("$0", window, index, activity, pane_id, pid, name)


# The operator's layout: glance and the fluffle client share window 1, window 2 is full of claude sessions, windows
# 3 and 4 are open (4 the most recently active).
PANES = [
    pane("@0", "1", 900, "%3", 3213, "dash"), pane("@0", "1", 900, "%1", 2487, "dash"),
    *[pane("@1", "2", 950, f"%{n}", 100 + n, "claude") for n in (4, 5, 6, 7)],
    *[pane("@2", "3", 500, f"%{n}", 200 + n, "shells") for n in (8, 9, 10)],
    pane("@3", "4", 800, "%12", 312, "misc"),
]
PROCS = {
    3213: (1, "-zsh"), OWN: (3213, "/home/u/bin/scripts/env/bin/python -m glance"),
    2487: (1, "-zsh"), 7744: (2487, f"/opt/homebrew/bin/tmux -S {SOCK} attach -t fluffle"),
    **{100 + n: (1, "claude") for n in (4, 5, 6, 7)},
    **{200 + n: (1, "-zsh") for n in (8, 9, 10)},
    312: (1, "-zsh"),
}


# --- prompt and argument ----------------------------------------------------------------------------------------


@pytest.mark.parametrize(("kind", "skill"), [("start", "/start-ticket"), ("resume", "/resume-ticket"),
                                             ("assist", "/pr-assist")])
def test_prompt_for_a_ticket(kind, skill):
    assert prompt(kind, "DEMO-123") == f"{skill} DEMO-123"


@pytest.mark.parametrize("bad", ["", "abc-123", "DEMO-123; rm -rf ~", "DEMO-123 $(id)", "DEMO", "-DEMO-1", "DEMO-1\n"])
def test_prompt_refuses_anything_but_a_key(bad):
    with pytest.raises(LaunchError):
        prompt("start", bad)


def test_prompt_review_takes_the_url():
    assert prompt("review", URL) == f"/review-pr {URL}"
    for bad in ("", "http:" + "//x", f"{URL} extra", "DEMO-1"):
        with pytest.raises(LaunchError):
            prompt("review", bad)


def test_prompt_uses_the_configured_template():
    prompts = {"start": "/my-flow begin {key} please", "resume": "", "assist": "/a {key}", "review": "/look {url}"}
    assert prompt("start", "DEMO-1", prompts) == "/my-flow begin DEMO-1 please"
    assert prompt("review", URL, prompts) == f"/look {URL}"
    with pytest.raises(LaunchError, match=r"the resume shortcut is off \(\[launch\] resume in glance.toml\)"):
        prompt("resume", "DEMO-1", prompts)
    # the arg is still validated before any template is used
    with pytest.raises(LaunchError, match="no valid ticket key"):
        prompt("start", "DEMO-1; id", prompts)


def test_prompt_unknown_kind():
    with pytest.raises(ValueError):
        prompt("delete", "DEMO-1")


def test_key_of_prefers_the_branch_then_the_title():
    assert key_of("DEMO-12-fix-login", "DEMO-9 something") == "DEMO-12"
    assert key_of("feature/DEMO-12", "") == "DEMO-12"
    assert key_of("fix-login", "DEMO-9: fix the login") == "DEMO-9"
    assert key_of("", "") is None
    assert key_of("lowercase-abc-12", "no key here") is None


def test_command_passes_dir_and_prompt_as_positional_arguments():
    """The shell script is a fixed literal per mode; the directory and prompt are only its $1 and $2."""
    hostile = "/start-ticket DEMO-1'; touch /tmp/x; '"
    argv = command("/bin/zsh", WORK, "/repos/shop", hostile)
    assert argv == ["/bin/zsh", "-lic", script(WORK), launch.LABEL, "/repos/shop", hostile]
    assert launch.LABEL == "glance-launch"
    assert command("/bin/zsh", PLAY, None, "/x")[2:] == [script(PLAY), "glance-launch", "/home/u/toys", "/x"]
    assert command(None, WORK, None, "/start-ticket DEMO-1")[0] == "/bin/sh"


def test_script_runs_the_mode_command_or_claude():
    assert script(WORK).endswith('work -d "$d" -- "$@"')
    assert script(PLAY).endswith('exec claude "$@"')
    for mode in (WORK, PLAY):
        assert "eval" not in script(mode)
    with pytest.raises(ValueError):
        script(Mode("x", Path("/x"), command="sudo rm"))


def test_shared_launcher_parts_are_the_ones_glance_uses():
    from fluffle import launcher
    for name in ("plan", "Placement", "Pane", "parse_panes", "parse_ps", "reserved", "tmux_argv", "window_name",
                 "script", "LaunchError", "FIELDS"):
        assert getattr(launch, name) is getattr(launcher, name)


def test_cwd_label_names_the_mode_root_when_there_is_no_directory(monkeypatch):
    monkeypatch.setenv("HOME", "/home/u")
    assert cwd_label(WORK, "/home/u/repos/shop") == "~/repos/shop"
    assert cwd_label(PLAY, None) == "~/toys (play's root)"


def test_load_modes_is_fluffles_and_reads_FLUFFLE_MODES(tmp_path, monkeypatch):
    from fluffle import modes
    assert launch.load_modes is modes.load
    assert launch.load_modes().names == ("default",)  # conftest points FLUFFLE_MODES at a missing file
    f = tmp_path / "m.toml"
    f.write_text('[modes.ship]\nroot = "/srv"\n')
    monkeypatch.setenv("FLUFFLE_MODES", str(f))
    assert launch.load_modes().names == ("ship",)


# --- parsing ----------------------------------------------------------------------------------------------------


def test_parse_panes_skips_bad_lines():
    text = "\n".join([
        "$0\t@1\t2\t1700000000\t%4\t104\tmy window\tname",  # a tab in the name is kept
        "$0\t@1\t2\t\t%5\t105\tw",  # no activity: 0
        "garbage",
        "$0\t1\t2\t1\t%6\t106\tw",  # bad window id
        "$0\t@1\t2\t1\t%7\tx\tw",  # bad pid
    ])
    assert parse_panes(text) == [
        Pane("$0", "@1", "2", 1700000000, "%4", 104, "my window\tname"),
        Pane("$0", "@1", "2", 0, "%5", 105, "w"),
    ]


def test_parse_ps_keeps_the_whole_command_line():
    text = "  10     1 /usr/bin/python -m glance --x\n11 10\nbad line\n"
    assert parse_ps(text) == {10: (1, "/usr/bin/python -m glance --x"), 11: (10, "")}


# --- what marks a window off-limits -----------------------------------------------------------------------------


@pytest.mark.parametrize("cmdline", [
    "/home/u/bin/scripts/env/bin/python -m glance",
    "python3 -m glance doctor",
    "python -m fluffle.switchboard",
    "/x/python -m fluffle.workspace",
    f"/opt/homebrew/bin/tmux -S {SOCK} attach -t fluffle",
    f"tmux -S {SOCK} new-session -d -s fluffle",
])
def test_reserved(cmdline):
    assert reserved(cmdline, SOCK)


@pytest.mark.parametrize("cmdline", [
    "-zsh", "claude", "vim glance.py", "python -m glanceish", "python -m fluffle.hook stop", "fluffle-mcp",
    "tmux -S /tmp/other.sock attach", "tmux attach", "less tmux.sock",
])
def test_not_reserved(cmdline):
    assert not reserved(cmdline, SOCK)


# --- placement --------------------------------------------------------------------------------------------------


def test_plan_skips_glance_fluffle_and_full_windows_and_takes_the_most_recent():
    where = plan(PANES, PROCS, OWN, SOCK)
    assert where == Placement("split", "$0", "@3", "4", "misc", 1)


def test_plan_ties_on_activity_go_to_the_higher_index():
    panes = [p if p.window_id != "@2" else Pane(p.session_id, p.window_id, p.window_index, 800, p.pane_id, p.pid,
                                                 p.window_name) for p in PANES]
    panes = [p if p.window_id != "@3" else Pane(p.session_id, p.window_id, "0", 800, p.pane_id, p.pid,
                                                 p.window_name) for p in panes]
    assert plan(panes, PROCS, OWN, SOCK).window_id == "@2"


def test_plan_new_window_when_nothing_is_open():
    panes = [p for p in PANES if p.window_id in ("@0", "@1")]
    assert plan(panes, PROCS, OWN, SOCK) == Placement("new", "$0")


def test_plan_own_pid_marks_glance_window_whatever_its_command():
    procs = {**PROCS, OWN: (3213, "/some/other/launcher")}
    panes = [p for p in PANES if p.window_id == "@0"]
    assert plan(panes, procs, OWN, SOCK).kind == "new"


def test_plan_a_window_with_one_reserved_pane_is_off_even_with_room():
    # Window 3 has room, but one of its panes runs the switchboard on its own.
    procs = {**PROCS, 999: (208, "python -m fluffle.switchboard")}
    assert plan(PANES, procs, OWN, SOCK).window_id == "@3"
    procs[998] = (312, f"tmux -S {SOCK} attach -t fluffle")
    assert plan(PANES, procs, OWN, SOCK).kind == "new"


def test_plan_deep_descendants_count():
    procs = {**PROCS, 500: (312, "bash"), 501: (500, "python -m glance")}
    assert plan(PANES, procs, OWN, SOCK).window_id == "@2"


def test_plan_no_panes():
    with pytest.raises(LaunchError):
        plan([], PROCS, OWN, SOCK)


# --- tmux calls -------------------------------------------------------------------------------------------------


ARGV = command("/bin/zsh", WORK, "/repos/shop", "/start-ticket DEMO-1")


def test_tmux_argv_split_then_tile():
    where = Placement("split", "$0", "@3", "4", "misc", 1)
    assert tmux_argv(where, "/repos/shop", ARGV, "DEMO-1") == [
        ["tmux", "split-window", "-d", "-t", "@3", "-c", "/repos/shop", "-P", "-F", "#{pane_id}", *ARGV],
        ["tmux", "select-layout", "-t", "@3", "tiled"],
    ]


def test_tmux_argv_new_window_in_glances_session():
    assert tmux_argv(Placement("new", "$0"), "/home/u", ARGV, "repo-a#42") == [
        ["tmux", "new-window", "-d", "-t", "$0:", "-n", "repo-a##42", "-c", "/home/u", "-P", "-F", "#{pane_id}",
         *ARGV],
    ]


def test_window_name_is_cut_and_escaped():
    assert window_name("a" * 30) == "a" * 20
    assert window_name("#{pane_id}") == "##{pane_id}"
    assert window_name("x\x1b[2Jy") == "x[2Jy"


def test_describe_for_the_confirm():
    assert Placement("split", "$0", "@3", "4", "misc", 3).describe("DEMO-1") == 'window 4 "misc" (3 panes → 4)'
    assert Placement("new", "$0").describe("DEMO-1") == 'new window "DEMO-1"'


async def test_placement_reads_glances_own_session(monkeypatch):
    monkeypatch.setattr(launch, "fluffle_socket", lambda: SOCK)
    panes = "\n".join("\t".join([p.session_id, p.window_id, p.window_index, str(p.activity), p.pane_id, str(p.pid),
                                 p.window_name]) for p in PANES)
    ps = "\n".join(f"{pid} {parent} {cmd}" for pid, (parent, cmd) in PROCS.items())
    runner = FakeRunner({
        ("tmux", "list-panes", "-s", "-t", "%3", "-F", FIELDS): Completed(0, panes, ""),
        ("ps", "-A", "-o", "pid=,ppid=,command="): Completed(0, ps, ""),
    })
    assert await launch.placement(runner, "%3", OWN) == Placement("split", "$0", "@3", "4", "misc", 1)
    assert [c[:2] for c in runner.calls] == [["tmux", "list-panes"], ["ps", "-A"]]


async def test_launch_runs_the_tmux_calls_and_says_where(monkeypatch):
    monkeypatch.setenv("HOME", "/home/u")
    runner = FakeRunner()
    where = Placement("split", "$0", "@3", "4", "misc", 1)
    notice = await launch.launch(runner, where, "/home/u/repos/shop", ARGV, "DEMO-1", WORK)
    assert runner.calls == tmux_argv(where, "/home/u/repos/shop", ARGV, "DEMO-1")
    assert notice == 'started /start-ticket DEMO-1 in window 4 "misc" · work · ~/repos/shop'


async def test_launch_without_a_directory_opens_in_the_mode_root(monkeypatch):
    monkeypatch.setenv("HOME", "/home/u")
    runner = FakeRunner()
    where = Placement("new", "$0")
    argv = command("/bin/zsh", PLAY, None, "/review-pr x")
    notice = await launch.launch(runner, where, None, argv, "repo-a#1", PLAY)
    assert runner.calls == tmux_argv(where, "/home/u/toys", argv, "repo-a#1")
    assert notice.endswith("· play · ~/toys (play's root)")


async def test_launch_failure_names_the_tmux_call():
    where = Placement("new", "$0")
    argv = tmux_argv(where, "/x", ARGV, "DEMO-1")[0]
    runner = FakeRunner({tuple(argv): Completed(1, "", "can't find session: $0\n")})
    with pytest.raises(SessionOpError) as e:
        await launch.launch(runner, where, "/x", ARGV, "DEMO-1", WORK)
    assert str(e.value) == "tmux new-window failed: can't find session: $0"


# --- trust --------------------------------------------------------------------------------------------------------


def _claude_json(path, projects):
    path.write_text(json.dumps({"projects": projects}))
    return path


async def test_check_trust_writes_only_the_launch_dir_into_the_injected_file(tmp_path, monkeypatch):
    """The real pretrust against an injected ~/.claude.json and lock: dry run first writes nothing, then the
    launch directory gets the flag."""
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    root = tmp_path / "home" / "personal"
    work = root / "shop"
    work.mkdir(parents=True)
    cj = _claude_json(tmp_path / "claude.json", {"/elsewhere": {"keep": 1}})
    monkeypatch.setattr(launch, "pretrust", functools.partial(
        fluffle_trust.pretrust, roots=[root], claude_json=cj, lock=tmp_path / "lock", settle=0))
    dry = await launch.check_trust(str(work), dry_run=True)
    assert dry.status == fluffle_trust.WOULD_ADD and json.loads(cj.read_text())["projects"] == {"/elsewhere": {"keep": 1}}
    done = await launch.check_trust(str(work), dry_run=False)
    assert done.status == fluffle_trust.ADDED and done.ok
    projects = json.loads(cj.read_text())["projects"]
    assert projects[str(work.resolve())] == {"hasTrustDialogAccepted": True} and projects["/elsewhere"] == {"keep": 1}
    outside = tmp_path / "other"
    outside.mkdir()
    assert (await launch.check_trust(str(outside), dry_run=False)).status == fluffle_trust.OUTSIDE_ROOTS


async def test_check_trust_skips_the_mode_default_and_never_raises(monkeypatch):
    def boom(*a, **kw):
        raise RuntimeError("x")
    monkeypatch.setattr(launch, "pretrust", boom)
    assert await launch.check_trust(None, dry_run=False) is None
    failed = await launch.check_trust("/x", dry_run=False)
    assert failed.status == fluffle_trust.ERROR and not failed.ok and "RuntimeError" in failed.detail


def test_trust_labels(monkeypatch):
    monkeypatch.setenv("HOME", "/home/u")
    r = fluffle_trust.TrustResult
    assert launch.trust_label(r("already", "/home/u/repos/shop")) == "already trusted"
    assert launch.trust_label(r("would_add", "/home/u/repos/shop")) == "will pre-trust ~/repos/shop"
    assert launch.trust_label(r("added", "/home/u/repos/shop")) == "pre-trusted ~/repos/shop"
    assert launch.trust_label(r("home", "/home/u")) == "home directory: the trust dialog will show"
    assert launch.trust_label(r("unexpected_shape", "/x", "bad\x1b[2J file")) == \
        "trust check failed: the trust dialog may show (bad[2J file)"
    assert launch.trust_label(None).startswith("not pre-trusted")


def test_mode_keys_use_first_letters_and_digits_for_clashes():
    from glance.launchmodal import mode_keys
    ms = [Mode(n, Path("/x")) for n in ("work", "play", "web", "yolo", "notes", "pets")]
    keys = {k: m.name for k, m in mode_keys(tuple(ms)).items()}
    assert keys == {"w": "work", "p": "play", "1": "web", "2": "yolo", "3": "notes", "4": "pets"}
