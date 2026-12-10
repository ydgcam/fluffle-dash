"""fluffle.launcher: tmux placement and the launch command, shared by fluffle spawn and glance."""
import subprocess
from pathlib import Path

import pytest

from fluffle.launcher import (
    FIELDS,
    MAX_PANES,
    LaunchError,
    Pane,
    Placement,
    command,
    parse_panes,
    parse_ps,
    plan,
    reserved,
    script,
    tmux_argv,
    tree,
    window_name,
)
from fluffle.modes import Mode

SOCK = "/home/u/.local/state/fluffle/run/tmux.sock"
OWN = 7557  # the launching process


def pane(window: str, index: str, activity: int, pane_id: str, pid: int, name: str = "work") -> Pane:
    return Pane("$0", window, index, activity, pane_id, pid, name)


# The operator's layout: the launcher and the fluffle client share window 1, window 2 is full of claude sessions,
# windows 3 and 4 are open (4 the most recently active).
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


# --- the launch command -----------------------------------------------------------------------------------------


WORK = Mode("work", Path("/home/u/code"), "services", "work")
PLAIN = Mode("default", Path("/home/u"), trust=False)


def test_command_passes_dir_and_args_as_positional_arguments():
    """The shell script is a fixed literal per mode; the directory and args are only its positional parameters."""
    hostile = "--name x'; touch /tmp/x; '"
    argv = command("/bin/zsh", WORK, "/repos/shop", ["--session-id", "abc", hostile])
    assert argv == ["/bin/zsh", "-lic", script(WORK), "fluffle-launch", "/repos/shop", "--session-id", "abc", hostile]
    assert command(None, WORK, None, [])[0] == "/bin/sh"


def test_command_without_cwd_uses_the_mode_root():
    assert command("/bin/zsh", PLAIN, None, ["/x"])[2:] == [script(PLAIN), "fluffle-launch", "/home/u", "/x"]
    assert command("/bin/zsh", WORK, None, [])[4] == "/home/u/code"


def test_command_label_is_the_zero_argument():
    assert command("/bin/zsh", WORK, "/r", ["p"], label="glance-launch")[3] == "glance-launch"


def test_script_with_a_command_runs_it_with_all_args():
    text = script(WORK)
    assert text.endswith('d="$1"; shift; work -d "$d" -- "$@"')
    assert "command -v work " in text and "the work command is not defined" in text
    assert "eval" not in text and "$2" not in text


def test_script_without_a_command_cds_and_execs_claude():
    text = script(PLAIN)
    assert "command -v claude " in text and "claude is not on PATH" in text
    assert 'cd -- "$d" ||' in text and text.endswith('exec claude "$@"')
    assert "eval" not in text and "$2" not in text


def test_script_really_passes_args_through_a_mode_command(tmp_path):
    """Run the script under sh with a stand-in `work` that records what it got."""
    rec = tmp_path / "rec"
    fn = (f'work() {{ OPTIND=1; while getopts "d:" o; do d2="$OPTARG"; done; shift $((OPTIND-1)); '
          f'printf "%s|" "$d2" "$@" > {rec}; }}; ')
    hostile = "a b'; touch pwned; '"
    subprocess.run(["/bin/sh", "-c", fn + script(WORK), "fluffle-launch", "/r s", "--session-id", hostile],
                   check=True, cwd=tmp_path)
    assert rec.read_text() == f"/r s|--session-id|{hostile}|"
    assert not (tmp_path / "pwned").exists()


def test_script_really_cds_and_runs_claude(tmp_path):
    """Without a command: a stand-in `claude` on PATH records its cwd and args."""
    bindir, target, rec = tmp_path / "bin", tmp_path / "a dir", tmp_path / "rec"
    bindir.mkdir()
    target.mkdir()
    stub = bindir / "claude"
    stub.write_text(f'#!/bin/sh\nprintf "%s|" "$PWD" "$@" > "{rec}"\n')
    stub.chmod(0o755)
    hostile = "a b'; touch pwned; '"
    env = {"PATH": f"{bindir}:/usr/bin:/bin"}
    subprocess.run(["/bin/sh", "-c", script(PLAIN), "fluffle-launch", str(target), "--name", hostile],
                   check=True, cwd=tmp_path, env=env)
    assert rec.read_text() == f"{target}|--name|{hostile}|"
    assert not (tmp_path / "pwned").exists() and not (target / "pwned").exists()


def test_script_refuses_a_command_that_is_not_one_word():
    with pytest.raises(ValueError):
        script(Mode("x", Path("/x"), command="work; rm -rf /"))


# --- parsing ----------------------------------------------------------------------------------------------------


def test_fields_match_the_pane_shape():
    assert FIELDS.count("\t") == 6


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


def test_tree_is_the_pid_and_its_descendants():
    procs = {2: (1, "a"), 3: (2, "b"), 4: (3, "c"), 5: (1, "d")}
    assert tree(2, procs) == {2, 3, 4}
    assert tree(9, procs) == {9}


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


def test_plan_skips_reserved_and_full_windows_and_takes_the_most_recent():
    assert plan(PANES, PROCS, OWN, SOCK) == Placement("split", "$0", "@3", "4", "misc", 1)


def test_plan_full_means_max_panes():
    assert MAX_PANES == 4
    three = [p for p in PANES if p.window_id == "@2"]
    assert plan(three, PROCS, OWN, SOCK).kind == "split"
    full = [p for p in PANES if p.window_id == "@1"]
    assert plan(full, PROCS, OWN, SOCK) == Placement("new", "$0")


def test_plan_ties_on_activity_go_to_the_higher_index():
    panes = [p if p.window_id != "@2" else Pane(p.session_id, p.window_id, p.window_index, 800, p.pane_id, p.pid,
                                                 p.window_name) for p in PANES]
    panes = [p if p.window_id != "@3" else Pane(p.session_id, p.window_id, "0", 800, p.pane_id, p.pid,
                                                 p.window_name) for p in panes]
    assert plan(panes, PROCS, OWN, SOCK).window_id == "@2"


def test_plan_own_pid_marks_its_window_whatever_its_command():
    procs = {**PROCS, OWN: (3213, "/some/other/launcher")}
    panes = [p for p in PANES if p.window_id == "@0"]
    assert plan(panes, procs, OWN, SOCK).kind == "new"


def test_plan_a_window_with_one_reserved_pane_is_off_even_with_room():
    procs = {**PROCS, 999: (208, "python -m fluffle.switchboard")}
    assert plan(PANES, procs, OWN, SOCK).window_id == "@3"
    procs[998] = (312, f"tmux -S {SOCK} attach -t fluffle")
    assert plan(PANES, procs, OWN, SOCK).kind == "new"


def test_plan_no_panes():
    with pytest.raises(LaunchError):
        plan([], PROCS, OWN, SOCK)


# --- tmux calls -------------------------------------------------------------------------------------------------


ARGV = command("/bin/zsh", WORK, "/repos/shop", ["--session-id", "abc"])


def test_tmux_argv_split_then_tile():
    where = Placement("split", "$0", "@3", "4", "misc", 1)
    assert tmux_argv(where, "/repos/shop", ARGV, "shop") == [
        ["tmux", "split-window", "-d", "-t", "@3", "-c", "/repos/shop", "-P", "-F", "#{pane_id}", *ARGV],
        ["tmux", "select-layout", "-t", "@3", "tiled"],
    ]


def test_tmux_argv_new_window():
    assert tmux_argv(Placement("new", "$0"), "/home/u", ARGV, "repo-a#42") == [
        ["tmux", "new-window", "-d", "-t", "$0:", "-n", "repo-a##42", "-c", "/home/u", "-P", "-F", "#{pane_id}",
         *ARGV],
    ]


def test_tmux_argv_takes_another_tmux_base():
    base = ["tmux", "-S", "/s"]
    calls = tmux_argv(Placement("split", "$0", "@3", "4", "misc", 1), "/r", ARGV, "x", tmux=base)
    assert all(c[:3] == base for c in calls)


def test_window_name_is_cut_and_escaped():
    assert window_name("a" * 30) == "a" * 20
    assert window_name("#{pane_id}") == "##{pane_id}"
    assert window_name("x\x1b[2Jy") == "x[2Jy"


def test_describe():
    assert Placement("split", "$0", "@3", "4", "misc", 3).describe("x") == 'window 4 "misc" (3 panes → 4)'
    assert Placement("new", "$0").describe("x") == 'new window "x"'
