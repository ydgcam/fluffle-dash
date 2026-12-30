import io
import json
import socket
import stat
import subprocess
from pathlib import Path

import pytest

from fluffle import cli, setup

HOOK = "/opt/tools/bin/fluffle-hook"
MCP = "/opt/tools/bin/fluffle-mcp"


class Tty(io.StringIO):
    def __init__(self, text="", tty=True):
        super().__init__(text)
        self._tty = tty

    def isatty(self):
        return self._tty


class Claude:
    """Fake `claude mcp` runner: records argv; `get` succeeds when the server is registered."""

    def __init__(self, registered=False, add_rc=0):
        self.registered = registered
        self.add_rc = add_rc
        self.calls = []

    def __call__(self, argv, **kw):
        self.calls.append(list(argv))
        if argv[1:3] == ["mcp", "get"]:
            return subprocess.CompletedProcess(argv, 0 if self.registered else 1, "", "")
        if argv[1:3] == ["mcp", "add"]:
            return subprocess.CompletedProcess(argv, self.add_rc, "", "boom" if self.add_rc else "")
        raise AssertionError(argv)


@pytest.fixture
def home(tmp_path, monkeypatch):
    h = tmp_path / "home"
    (h / ".claude").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(h))
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    monkeypatch.delenv("FLUFFLE_ENABLED_FILE", raising=False)
    return h


def which_all(name):
    return {"fluffle-hook": HOOK, "fluffle-mcp": MCP, "claude": "/usr/bin/claude"}.get(name)


def run(home, *args, claude=None, stdin=None, which=which_all):
    out, err = io.StringIO(), io.StringIO()
    claude = claude or Claude()
    code = setup.main(list(args), stdin=stdin or Tty(tty=False), stdout=out, stderr=err, which=which, run=claude)
    return code, out.getvalue(), err.getvalue(), claude


def settings(home):
    return json.loads((home / ".claude" / "settings.json").read_text())


def fluffle_commands(data):
    return {(event, h["command"]) for event, groups in data.get("hooks", {}).items()
            for g in groups for h in g["hooks"] if "fluffle-hook" in h["command"]}


EXPECTED = {("Stop", f"{HOOK} stop"), ("PostToolUse", f"{HOOK} drain"), ("UserPromptSubmit", f"{HOOK} drain"),
            ("Notification", f"{HOOK} notify"), ("SessionEnd", f"{HOOK} end"), ("PreToolUse", f"{HOOK} shell")}


# ---- fresh machine

def test_fresh_machine_with_yes_does_everything(home):
    code, out, err, claude = run(home, "--yes")
    assert code == 0, err
    assert (home / ".config" / "fluffle" / "enabled").exists()
    data = settings(home)
    assert fluffle_commands(data) == EXPECTED
    stop = data["hooks"]["Stop"][0]["hooks"][0]
    assert stop == {"type": "command", "command": f"{HOOK} stop", "asyncRewake": True, "timeout": 7200}
    assert ["/usr/bin/claude", "mcp", "add", "--scope", "user", "fluffle", "--", MCP] in claude.calls
    assert "restart" in out.lower()


def test_print_shows_the_plan_and_changes_nothing(home):
    code, out, err, claude = run(home, "--print")
    assert code == 0
    assert not (home / ".config" / "fluffle" / "enabled").exists()
    assert not (home / ".claude" / "settings.json").exists()
    assert not any(c[1:3] == ["mcp", "add"] for c in claude.calls)
    assert f"{HOOK} stop" in out and "claude mcp add --scope user fluffle --" in out
    assert "~/.config/fluffle/enabled" in out


def test_without_a_terminal_or_yes_it_refuses_to_write(home):
    code, out, err, claude = run(home)
    assert code == 2
    assert "--yes" in err
    assert not (home / ".claude" / "settings.json").exists()
    assert not (home / ".config" / "fluffle" / "enabled").exists()


def test_asks_on_a_terminal_and_n_changes_nothing(home):
    code, out, err, claude = run(home, stdin=Tty("n\n"))
    assert code == 1
    assert "apply" in out.lower()
    assert not (home / ".claude" / "settings.json").exists()


def test_asks_on_a_terminal_and_y_applies(home):
    code, out, err, claude = run(home, stdin=Tty("y\n"))
    assert code == 0, err
    assert fluffle_commands(settings(home)) == EXPECTED


# ---- an existing settings.json

def test_other_settings_and_hooks_are_kept_and_a_backup_is_made(home):
    path = home / ".claude" / "settings.json"
    before = {"theme": "dark", "hooks": {"Stop": [{"hooks": [{"type": "command", "command": "notify-me"}]}],
                                         "Notification": [{"hooks": [{"type": "command", "command": "beep"}]}]}}
    path.write_text(json.dumps(before))
    code, out, err, _ = run(home, "--yes")
    assert code == 0, err
    data = settings(home)
    assert data["theme"] == "dark"
    assert data["hooks"]["Notification"][0] == before["hooks"]["Notification"][0]  # ours is appended after it
    assert data["hooks"]["Stop"][0] == before["hooks"]["Stop"][0]
    assert fluffle_commands(data) == EXPECTED
    backups = list(path.parent.glob("settings.json.bak-*"))
    assert len(backups) == 1 and json.loads(backups[0].read_text()) == before


def test_second_run_is_a_no_op(home):
    run(home, "--yes")
    text = (home / ".claude" / "settings.json").read_text()
    code, out, err, claude = run(home, "--yes", claude=Claude(registered=True))
    assert code == 0
    assert (home / ".claude" / "settings.json").read_text() == text
    assert "already set up" in out
    assert list((home / ".claude").glob("settings.json.bak-*")) == []  # nothing written, nothing backed up


def test_hooks_present_under_another_path_count(home):
    # A hook installed under any other path counts: never add a second copy.
    data = {"hooks": {"Stop": [{"hooks": [{"type": "command", "command": "~/bin/fluffle-hook stop"}]}],
                      "PostToolUse": [{"hooks": [{"type": "command", "command": "~/bin/fluffle-hook drain"}]}],
                      "UserPromptSubmit": [{"hooks": [{"type": "command", "command": "'/x y/fluffle-hook' drain"}]}],
                      "Notification": [{"hooks": [{"type": "command", "command": "~/bin/fluffle-hook notify"}]}],
                      "SessionEnd": [{"hooks": [{"type": "command", "command": "~/bin/fluffle-hook end"}]}],
                      "PreToolUse": [{"matcher": "Bash",
                                      "hooks": [{"type": "command", "command": "~/bin/fluffle-hook shell"}]}]}}
    (home / ".claude" / "settings.json").write_text(json.dumps(data))
    code, out, err, _ = run(home, "--print", claude=Claude(registered=True))
    assert "ok   hooks" in out
    assert "add  hook" not in out


def test_an_older_setup_gains_only_the_tmux_state_hooks(home):
    data = {"hooks": {"Stop": [{"hooks": [{"type": "command", "command": "~/bin/fluffle-hook stop"}]}],
                      "PostToolUse": [{"hooks": [{"type": "command", "command": "~/bin/fluffle-hook drain"}]}],
                      "UserPromptSubmit": [{"hooks": [{"type": "command", "command": "~/bin/fluffle-hook drain"}]}]}}
    (home / ".claude" / "settings.json").write_text(json.dumps(data))
    code, out, err, _ = run(home, "--yes", claude=Claude(registered=True))
    assert code == 0, err
    added = fluffle_commands(settings(home)) - fluffle_commands(data)
    assert added == {("Notification", f"{HOOK} notify"), ("SessionEnd", f"{HOOK} end"), ("PreToolUse", f"{HOOK} shell")}


def test_only_missing_events_are_added(home):
    data = {"hooks": {"Stop": [{"hooks": [{"type": "command", "command": "~/bin/fluffle-hook stop"}]}]}}
    (home / ".claude" / "settings.json").write_text(json.dumps(data))
    run(home, "--yes")
    cmds = fluffle_commands(settings(home))
    assert cmds == {("Stop", "~/bin/fluffle-hook stop"), ("PostToolUse", f"{HOOK} drain"),
                    ("UserPromptSubmit", f"{HOOK} drain"), ("Notification", f"{HOOK} notify"),
                    ("SessionEnd", f"{HOOK} end"), ("PreToolUse", f"{HOOK} shell")}


def test_setup_installs_pretooluse_bash_with_group_matcher(home):
    code, out, err, _ = run(home, "--yes")
    assert code == 0, err
    data = settings(home)
    assert data["hooks"]["PreToolUse"] == [
        {"matcher": "Bash", "hooks": [{"type": "command", "command": f"{HOOK} shell", "timeout": 5}]}]
    assert setup.has_hook(data, "PreToolUse", "shell")
    assert all("matcher" not in g for event, groups in data["hooks"].items() if event != "PreToolUse" for g in groups)


def test_unreadable_settings_are_never_overwritten(home):
    path = home / ".claude" / "settings.json"
    path.write_text("{ not json")
    code, out, err, _ = run(home, "--yes")
    assert code == 1
    assert path.read_text() == "{ not json"
    assert "settings.json" in err
    assert (home / ".config" / "fluffle" / "enabled").exists()  # the other steps still run


def test_claude_config_dir_is_respected(home, monkeypatch):
    other = home / "alt-claude"
    other.mkdir()
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(other))
    run(home, "--yes")
    assert fluffle_commands(json.loads((other / "settings.json").read_text())) == EXPECTED
    assert not (home / ".claude" / "settings.json").exists()


def test_hook_paths_with_spaces_are_quoted(home):
    spaced = "/opt/my tools/fluffle-hook"
    code, out, err, _ = run(home, "--yes", which=lambda n: spaced if n == "fluffle-hook" else which_all(n))
    assert ("Stop", "'/opt/my tools/fluffle-hook' stop") in fluffle_commands(settings(home))


def test_settings_written_privately(home):
    run(home, "--yes")
    assert stat.S_IMODE((home / ".claude" / "settings.json").stat().st_mode) == 0o600


# ---- the other steps

def test_already_enabled_and_registered(home, monkeypatch):
    flag = home / "flag"
    flag.touch()
    monkeypatch.setenv("FLUFFLE_ENABLED_FILE", str(flag))
    code, out, err, claude = run(home, "--print", claude=Claude(registered=True))
    assert "ok   enabled" in out
    assert "ok   mcp" in out
    assert not (home / ".config" / "fluffle" / "enabled").exists()


def test_without_claude_on_path_it_prints_the_mcp_command(home):
    code, out, err, claude = run(home, "--yes", which=lambda n: None if n == "claude" else which_all(n))
    assert claude.calls == []
    assert f"claude mcp add --scope user fluffle -- {MCP}" in out
    assert fluffle_commands(settings(home)) == EXPECTED


def test_failed_mcp_add_is_reported(home):
    code, out, err, _ = run(home, "--yes", claude=Claude(add_rc=1))
    assert code == 1
    assert "claude mcp add" in err


def test_missing_fluffle_hook_stops_before_anything(home):
    code, out, err, _ = run(home, "--yes", which=lambda n: None if n == "fluffle-hook" else which_all(n))
    assert code == 1
    assert "fluffle-hook" in err
    assert not (home / ".config" / "fluffle" / "enabled").exists()


def test_modes_note_when_no_modes_file(home):
    code, out, err, _ = run(home, "--print")
    assert "modes.toml" in out


# ---- `fluffle setup` through the CLI

def test_cli_routes_setup(monkeypatch):
    seen = {}
    monkeypatch.setattr(setup, "main", lambda argv, **kw: seen.setdefault("argv", argv) and 0 or 0)
    assert cli.main(["setup", "--print"], call=lambda *a, **k: pytest.fail("no daemon call")) == 0
    assert seen["argv"] == ["--print"]


# ---- `fluffle status --line`

@pytest.fixture
def rt(tmp_path, monkeypatch):
    import tempfile
    d = Path(tempfile.mkdtemp(prefix="flst-", dir="/tmp"))  # AF_UNIX path length
    monkeypatch.setenv("FLUFFLE_RUNTIME_DIR", str(d))
    flag = tmp_path / "enabled"
    flag.touch()
    monkeypatch.setenv("FLUFFLE_ENABLED_FILE", str(flag))
    yield d
    import shutil
    shutil.rmtree(d, ignore_errors=True)


def make_sock(path):
    s = socket.socket(socket.AF_UNIX)
    s.bind(str(path))
    s.close()


def line(**kw):
    out, err = io.StringIO(), io.StringIO()
    code = cli.main(["status", "--line"], call=lambda *a, **k: pytest.fail("no daemon call"),
                    stdin=Tty(tty=False), stdout=out, stderr=err)
    return code, out.getvalue(), err.getvalue()


def test_status_line_shows_waiting_count(rt):
    make_sock(rt / "fluffled.sock")
    (rt / "waiting").write_text("3\n")
    assert line() == (0, "fluffle: 3 waiting\n", "")


@pytest.mark.parametrize("count", ["0\n", "abc\n", "2x\n", "", None])
def test_status_line_empty_for_no_or_bad_count(rt, count):
    make_sock(rt / "fluffled.sock")
    if count is not None:
        (rt / "waiting").write_text(count)
    assert line() == (0, "", "")


def test_status_line_empty_without_a_live_socket(rt):
    (rt / "fluffled.sock").write_text("")  # a plain file, not a socket
    (rt / "waiting").write_text("3\n")
    assert line() == (0, "", "")


def test_status_line_empty_when_disabled(rt, monkeypatch):
    make_sock(rt / "fluffled.sock")
    (rt / "waiting").write_text("3\n")
    monkeypatch.setenv("FLUFFLE_ENABLED_FILE", str(rt / "missing"))
    assert line() == (0, "", "")


def test_status_line_never_creates_the_runtime_dir(tmp_path, monkeypatch):
    missing = tmp_path / "nope" / "run"
    monkeypatch.setenv("FLUFFLE_RUNTIME_DIR", str(missing))
    assert line() == (0, "", "")
    assert not missing.exists()


def test_status_line_and_json_conflict():
    code = cli.main(["status", "--line", "--json"], call=lambda *a, **k: pytest.fail("no call"),
                    stdin=Tty(tty=False), stdout=io.StringIO(), stderr=io.StringIO())
    assert code == 2


def test_not_called_set_up_while_a_manual_step_remains(home):
    nocl = lambda n: None if n == "claude" else which_all(n)  # noqa: E731
    run(home, "--yes", which=nocl)
    code, out, err, _ = run(home, "--print", which=nocl)
    assert "already set up" not in out
    assert "left for you" in out
    assert code == 0
