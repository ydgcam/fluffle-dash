"""glance doctor's launch section, with a fake Probe: no tmux, claude or real modes file is ever touched."""
import dataclasses
import io
import json
import subprocess
from pathlib import Path

from fluffle.modes import Mode, ModeSet, default_mode

from glance.config import Config, LaunchConfig, Refresh
from glance.doctor import _Report, doctor
from glance.doctor_launch import Probe, launch_checks

SUPERPOWERS = {"id": "superpowers@claude-plugins-official", "enabled": True}
TK = {"id": "tk@fluffle-glance", "enabled": True}


def cfg(prompts=None) -> Config:
    launch = LaunchConfig(prompts) if prompts is not None else LaunchConfig()
    return Config(Refresh(), None, [], None, [], Path("/x/glance.toml"), False, launch=launch)


class FakeRun:
    def __init__(self, answers):
        self.answers, self.calls = answers, []

    def __call__(self, argv):
        self.calls.append(argv)
        ans = self.answers.get(tuple(argv))
        if ans is None:
            return None
        rc, out = ans
        return subprocess.CompletedProcess(argv, rc, out, "")


def probe(tmp_path, *, tools=("tmux", "claude"), tmux_env=True, escape="10", mouse="on", plugins=(SUPERPOWERS, TK),
          modes=None, plugin_rc=0, version=None):
    from fluffle import compat
    answers = {
        ("claude", "--version"): (0, f"{version or compat.TESTED_WITH} (Claude Code)\n"),
        ("tmux", "show", "-sv", "escape-time"): (0, escape + "\n"),
        ("tmux", "show", "-gv", "mouse"): (0, mouse + "\n"),
        ("claude", "plugin", "list", "--json"): (plugin_rc, json.dumps(list(plugins)) if plugins is not None else ""),
    }
    run = FakeRun(answers)
    p = Probe(env={"TMUX": "/tmp/t,1,0"} if tmux_env else {}, which=lambda n: f"/bin/{n}" if n in tools else None,
              run=run, load_modes=lambda: modes or ModeSet((default_mode(tmp_path),), (), configured=False),
              home=tmp_path)
    return p, run


def lines(c, p) -> list[str]:
    out = io.StringIO()
    launch_checks(c, _Report(out), p)
    return out.getvalue().splitlines()


def test_all_good_with_the_tk_plugin(tmp_path):
    p, run = probe(tmp_path)
    got = lines(cfg(), p)
    assert got[0] == "ok   tmux: escape-time and mouse are fine"
    assert got[1] == "ok   claude: on PATH"
    assert got[2].startswith("ok   claude version: ") and "tested with" in got[2]
    assert got[3].startswith("ok   launch modes: no ") and "launches start claude in" in got[3]
    assert got[4] == "ok   launch prompts: start, resume, assist, review"
    assert got[5] == "ok   launch skills: from the tk plugin"
    assert got[6] == "ok   superpowers: enabled (the ticket skills use it)"
    assert all(c[0] in ("tmux", "claude") for c in run.calls)


def test_tmux_problems_are_warnings(tmp_path):
    p, _ = probe(tmp_path, escape="500", mouse="off")
    got = lines(cfg(), p)[0]
    assert got.startswith("warn tmux: escape-time is 500ms") and "mouse is off" in got
    p, _ = probe(tmp_path, tools=("claude",))
    assert lines(cfg(), p)[0].startswith("warn tmux: not found")
    p, run = probe(tmp_path, tmux_env=False)
    assert lines(cfg(), p)[0] == "ok   tmux: installed (not inside tmux now, so its settings are not checked)"
    assert not any(c[0] == "tmux" for c in run.calls)


def test_claude_missing(tmp_path):
    p, _ = probe(tmp_path, tools=("tmux",))
    assert "warn claude: not on PATH: launched panes would fail" in lines(cfg(), p)


def test_configured_modes_and_their_problems(tmp_path):
    (tmp_path / "code").mkdir()
    ms = ModeSet((Mode("work", tmp_path / "code", command="work"), Mode("play", tmp_path / "gone")),
                 ("mode Bad: the name must be lowercase",))
    p, _ = probe(tmp_path, modes=ms)
    got = lines(cfg(), p)
    assert "warn launch modes: mode Bad: the name must be lowercase" in got
    assert any(line.startswith("warn launch modes: play: root") and "not found" in line for line in got)
    shown = next(line for line in got if line.startswith("ok   launch modes:"))
    assert "work (" in shown and "runs work)" in shown and "play (" in shown and "runs claude)" in shown


def test_mode_commands_are_looked_up_in_the_login_shell(tmp_path):
    ms = ModeSet((Mode("work", tmp_path, command="work"), Mode("alt", tmp_path, command="work"),
                  Mode("play", tmp_path, command="play"), Mode("plain", tmp_path)), ())
    p, run = probe(tmp_path, modes=ms)
    p.env["SHELL"] = "/bin/zsh"
    run.answers[("/bin/zsh", "-lic", "command -v work")] = (0, "work\n")
    run.answers[("/bin/zsh", "-lic", "command -v play")] = (1, "")
    got = lines(cfg(), p)
    assert [c for c in run.calls if c[0] == "/bin/zsh"] == [["/bin/zsh", "-lic", "command -v work"],
                                                             ["/bin/zsh", "-lic", "command -v play"]]
    assert ("warn launch modes: play: the play command is not defined in your login shell (/bin/zsh -lic), "
            "so launches in this mode fail") in got
    assert not any("work command" in line for line in got)


def test_mode_command_check_falls_back_to_sh_and_skips_when_the_shell_fails(tmp_path):
    ms = ModeSet((Mode("work", tmp_path, command="work"),), ())
    p, run = probe(tmp_path, modes=ms)
    got = lines(cfg(), p)
    assert ["/bin/sh", "-lic", "command -v work"] in run.calls
    assert "skip launch modes: work: could not check the work command (/bin/sh -lic did not answer)" in got


def test_personal_skills_count_and_missing_ones_warn(tmp_path):
    for s in ("start-ticket", "resume-ticket", "pr-assist", "review-pr"):
        (tmp_path / ".claude/skills" / s).mkdir(parents=True)
        (tmp_path / ".claude/skills" / s / "SKILL.md").write_text("x")
    p, _ = probe(tmp_path, plugins=(SUPERPOWERS,))
    assert "ok   launch skills: personal skills" in lines(cfg(), p)
    (tmp_path / ".claude/skills/pr-assist/SKILL.md").unlink()
    got = lines(cfg(), p)
    assert any(line.startswith("warn launch skills: not installed: pr-assist") for line in got)


def test_superpowers_missing_warns_and_unlistable_plugins_skip(tmp_path):
    p, _ = probe(tmp_path, plugins=(TK,))
    assert any(line.startswith("warn superpowers: not enabled") for line in lines(cfg(), p))
    p, _ = probe(tmp_path, plugin_rc=1)
    got = lines(cfg(), p)
    assert any(line.startswith("skip launch skills: could not list plugins") for line in got)
    assert "skip superpowers: could not list plugins" in got


def test_custom_and_off_prompts(tmp_path):
    (tmp_path / ".claude/skills/my-flow").mkdir(parents=True)
    (tmp_path / ".claude/skills/my-flow/SKILL.md").write_text("x")
    prompts = {"start": "/my-flow {key}", "resume": "", "assist": "", "review": ""}
    p, _ = probe(tmp_path, plugins=())
    got = lines(cfg(prompts), p)
    assert "ok   launch prompts: start (off: resume, assist, review)" in got
    assert "ok   launch skills: personal skills" in got
    assert not any(line.startswith(("warn superpowers", "ok   superpowers")) for line in got)  # not a ticket skill
    off = {k: "" for k in prompts}
    assert "ok   launch prompts: every shortcut is off" in lines(cfg(off), p)


async def test_doctor_runs_launch_checks_only_when_given_a_probe(tmp_path):
    out = io.StringIO()
    await doctor(cfg(), None, out)
    assert "launch" not in out.getvalue()
    p, _ = probe(tmp_path)
    out = io.StringIO()
    code = await doctor(cfg(), None, out, launch=p)
    assert "ok   launch skills: from the tk plugin" in out.getvalue()
    p, _ = probe(tmp_path, tools=())
    code_warn = await doctor(cfg(), None, io.StringIO(), launch=p)
    assert code_warn == code  # launch warnings never change the exit code


def test_an_untested_claude_version_warns(tmp_path):
    from fluffle import compat
    major, minor, _ = compat.parse_version(compat.TESTED_WITH)
    p, _ = probe(tmp_path, version=f"{major}.{minor + 1}.0")
    line = next(x for x in lines(cfg(), p) if "claude version" in x)
    assert line.startswith("warn claude version: ") and compat.TESTED_WITH in line


def test_no_version_line_without_claude(tmp_path):
    p, run = probe(tmp_path, tools=("tmux",))
    assert not any("claude version" in x for x in lines(cfg(), p))
    assert ["claude", "--version"] not in run.calls


# ---- the "needs you" hook


def settings_file(home, hooks) -> None:
    (home / ".claude").mkdir(exist_ok=True)
    (home / ".claude" / "settings.json").write_text(json.dumps({"hooks": hooks}))


def needs_line(c, p) -> str:
    return next(line for line in lines(c, p) if "needs you" in line)


def test_needs_hook_from_fluffle_setup_is_ok(tmp_path):
    p, _ = probe(tmp_path)
    settings_file(tmp_path, {"Notification": [{"hooks": [{"type": "command", "command": "~/bin/fluffle-hook notify"}]}]})
    assert needs_line(cfg(), p) == "ok   needs you: fluffle-hook notify records permission prompts as held"


def test_needs_hook_claude_tmux_only_warns(tmp_path):
    p, _ = probe(tmp_path)
    command = "[ -x ~/bin/claude-tmux ] && ~/bin/claude-tmux set waiting || true"
    settings_file(tmp_path, {"Notification": [{"hooks": [{"type": "command", "command": command}]}]})
    assert needs_line(cfg(), p) == ("warn needs you: permission prompts won't show as held: run `fluffle setup` "
                                    "(it adds `fluffle-hook notify`)")


def test_needs_hook_missing_warns_with_the_fix(tmp_path):
    p, _ = probe(tmp_path)
    settings_file(tmp_path, {"Stop": [{"hooks": [{"type": "command", "command": "~/bin/fluffle-hook stop"}]}]})
    got = needs_line(cfg(), p)
    assert got.startswith("warn needs you: no Notification hook") and "fluffle setup" in got


def test_needs_hook_unreadable_settings_skip_and_claude_config_dir(tmp_path):
    p, _ = probe(tmp_path)
    assert needs_line(cfg(), p) == "skip needs you: could not read Claude Code's settings.json"
    other = tmp_path / "cfgdir"
    other.mkdir()
    (other / "settings.json").write_text(json.dumps(
        {"hooks": {"Notification": [{"hooks": [{"command": "fluffle-hook notify"}]}]}}))
    p.env["CLAUDE_CONFIG_DIR"] = str(other)
    assert needs_line(cfg(), p).startswith("ok   needs you")


def test_needs_check_off_when_sessions_are_not_counted(tmp_path):
    from glance.config import NeedsConfig

    p, _ = probe(tmp_path)
    c = dataclasses.replace(cfg(), needs=NeedsConfig(sessions=False))
    assert not any("needs you" in line for line in lines(c, p))
