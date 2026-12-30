"""glance doctor, launch section: will the launch shortcuts work on this machine? Local and read-only.

Checks tmux (and, inside tmux, the two settings glance feels worst without), claude on PATH and its version against
the one fluffle.compat's touchpoints were checked with, the launch modes (fluffle.modes) and whether each mode's
command is defined in the login shell, the [launch] prompts, whether the skills those prompts name are installed (a
personal skill or the tk plugin), the superpowers plugin the ticket skills use, and the hook behind the "needs
you" badge's waiting sessions. Every external call goes through
an injected Probe, so tests never run tmux or claude. Problems here are warnings: glance itself still runs.
"""

import json
import os
import shutil
import subprocess
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from fluffle import compat
from fluffle import modes as fluffle_modes
from fluffle.setup import has_hook

from .config import LAUNCH_DEFAULTS, Config
from .render import tilde

TK = "tk"
SUPERPOWERS = "superpowers"
ESCAPE_MAX_MS = 50
TIMEOUT = 15


def _run(argv: list[str]) -> subprocess.CompletedProcess | None:
    try:
        return subprocess.run(argv, capture_output=True, text=True, timeout=TIMEOUT)
    except (OSError, subprocess.SubprocessError):
        return None


@dataclass
class Probe:
    """The outside world, injectable."""

    env: dict = field(default_factory=lambda: dict(os.environ))
    which: Callable[[str], str | None] = shutil.which
    run: Callable[[list[str]], subprocess.CompletedProcess | None] = _run
    load_modes: Callable[[], fluffle_modes.ModeSet] = fluffle_modes.load
    home: Path = field(default_factory=Path.home)


def _plugins(probe: Probe) -> list[dict] | None:
    """`claude plugin list --json`, or None when it can't be read."""
    r = probe.run(["claude", "plugin", "list", "--json"])
    if r is None or r.returncode != 0:
        return None
    try:
        data = json.loads(r.stdout)
    except ValueError:
        return None
    return [p for p in data if isinstance(p, dict)] if isinstance(data, list) else None


def _enabled(plugins: list[dict], name: str) -> bool:
    return any(str(p.get("id", "")).split("@")[0] == name and p.get("enabled") is True for p in plugins)


def _skill_of(template: str) -> str | None:
    """The skill a prompt starts, `start-ticket` for "/start-ticket {key}" or "/tk:start-ticket {key}"."""
    head = template.split(" ", 1)[0]
    if not head.startswith("/") or len(head) < 2:
        return None
    return head[1:].split(":", 1)[-1]


def _check_commands(modes, rep, probe: Probe) -> None:
    """Look up each mode's command the way a launch does (`$SHELL -lic`), so shell functions and aliases count."""
    shell = probe.env.get("SHELL") or "/bin/sh"
    checked: set[str] = set()
    for m in modes:
        c = m.command
        if not c or c in checked or not fluffle_modes.COMMAND_RE.fullmatch(c):
            continue
        checked.add(c)
        r = probe.run([shell, "-lic", f"command -v {c}"])
        if r is None:
            rep.line("skip", "launch modes", f"{m.name}: could not check the {c} command ({shell} -lic did not answer)")
        elif r.returncode != 0:
            rep.line("warn", "launch modes", f"{m.name}: the {c} command is not defined in your login shell "
                                             f"({shell} -lic), so launches in this mode fail")


def launch_checks(cfg: Config, rep, probe: Probe | None = None) -> None:
    """Write the launch section's lines to `rep` (doctor's _Report)."""
    probe = probe or Probe()

    # tmux
    if probe.which("tmux") is None:
        rep.line("warn", "tmux", "not found: the launch shortcuts and the sessions pane need it")
    elif not probe.env.get("TMUX"):
        rep.line("ok", "tmux", "installed (not inside tmux now, so its settings are not checked)")
    else:
        notes = []
        r = probe.run(["tmux", "show", "-sv", "escape-time"])
        if r is not None and r.returncode == 0 and r.stdout.strip().isdigit():
            ms = int(r.stdout.strip())
            if ms > ESCAPE_MAX_MS:
                notes.append(f"escape-time is {ms}ms, so Esc lags in glance (set -s escape-time 10)")
        r = probe.run(["tmux", "show", "-gv", "mouse"])
        if r is not None and r.returncode == 0 and r.stdout.strip() == "off":
            notes.append("mouse is off, so clicks in glance do nothing (set -g mouse on)")
        rep.line("warn" if notes else "ok", "tmux", "; ".join(notes) if notes else "escape-time and mouse are fine")

    # claude
    if probe.which("claude") is None:
        rep.line("warn", "claude", "not on PATH: launched panes would fail")
    else:
        rep.line("ok", "claude", "on PATH")
        r = probe.run(["claude", "--version"])
        parsed = compat.parse_version(r.stdout) if r is not None and r.returncode == 0 else None
        status, detail = compat.version_note(".".join(map(str, parsed)) if parsed else None)
        rep.line(status, "claude version", detail)

    # launch modes
    ms = probe.load_modes()
    for problem in ms.problems:
        rep.line("warn", "launch modes", problem)
    if not ms.configured:
        rep.line("ok", "launch modes", f"no {tilde(str(fluffle_modes.config_path()))}: launches start claude in "
                                       f"{tilde(str(ms.default.root))} and pre-trust nothing")
    else:
        shown = []
        for m in ms.modes:
            how = f"runs {m.command}" if m.command else "runs claude"
            shown.append(f"{m.name} ({tilde(str(m.root))}, {how})")
            if not m.root.is_dir():
                rep.line("warn", "launch modes", f"{m.name}: root {tilde(str(m.root))} not found")
        _check_commands(ms.modes, rep, probe)
        rep.line("ok", "launch modes", ", ".join(shown))

    # [launch] prompts and the skills they start
    prompts = cfg.launch.prompts
    off = [k for k in LAUNCH_DEFAULTS if not prompts.get(k)]
    on = [k for k in LAUNCH_DEFAULTS if prompts.get(k)]
    rep.line("ok", "launch prompts", ", ".join(on) + (f" (off: {', '.join(off)})" if off else "") if on
             else "every shortcut is off")
    skills = {s for k in on if (s := _skill_of(prompts[k]))}
    if not skills:
        return
    plugins = _plugins(probe)
    tk_on = plugins is not None and _enabled(plugins, TK)
    personal = probe.home / ".claude" / "skills"
    missing = sorted(s for s in skills if not tk_on and not (personal / s / "SKILL.md").is_file())
    if plugins is None and missing:
        rep.line("skip", "launch skills", "could not list plugins (claude plugin list --json); "
                                          f"not found as personal skills: {', '.join(missing)}")
    elif missing:
        rep.line("warn", "launch skills", f"not installed: {', '.join(missing)} "
                                          f"(install the tk plugin, or point [launch] at your own skills)")
    else:
        rep.line("ok", "launch skills", "from the tk plugin" if tk_on else "personal skills")

    defaults = {LAUNCH_DEFAULTS[k][0].split(" ", 1)[0][1:] for k in LAUNCH_DEFAULTS}
    if skills & defaults:
        if plugins is None:
            rep.line("skip", "superpowers", "could not list plugins")
        elif _enabled(plugins, SUPERPOWERS):
            rep.line("ok", "superpowers", "enabled (the ticket skills use it)")
        else:
            rep.line("warn", "superpowers", "not enabled: the ticket skills hand steps to it "
                                            "(claude plugin install superpowers@claude-plugins-official)")

    needs_checks(cfg, rep, probe)


def _settings(probe: Probe) -> dict | None:
    """Claude Code's user settings.json ($CLAUDE_CONFIG_DIR or ~/.claude), or None when it can't be read."""
    base = Path(probe.env["CLAUDE_CONFIG_DIR"]) if probe.env.get("CLAUDE_CONFIG_DIR") else probe.home / ".claude"
    try:
        data = json.loads((base / "settings.json").read_text())
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _claude_tmux(settings: dict) -> bool:
    """claude-env's claude-tmux on Notification: it marks the tmux window, but records no held prompt for glance."""
    hooks = settings.get("hooks")
    groups = hooks.get("Notification") if isinstance(hooks, dict) else None
    for group in groups if isinstance(groups, list) else []:
        entries = group.get("hooks") if isinstance(group, dict) else None
        for hook in entries if isinstance(entries, list) else []:
            if isinstance(hook, dict) and "claude-tmux" in str(hook.get("command", "")):
                return True
    return False


def needs_checks(cfg: Config, rep, probe: Probe) -> None:
    """Will the "needs you" badge see permission and other input prompts as held? fluffle-hook notify records them."""
    if not cfg.needs.sessions:
        return
    settings = _settings(probe)
    fix = "run `fluffle setup` (it adds `fluffle-hook notify`)"
    if settings is None:
        rep.line("skip", "needs you", "could not read Claude Code's settings.json")
    elif has_hook(settings, "Notification", "notify"):
        rep.line("ok", "needs you", "fluffle-hook notify records input prompts as held")
    elif _claude_tmux(settings):
        rep.line("warn", "needs you", f"input prompts won't show as held: {fix}")
    else:
        rep.line("warn", "needs you", f"no Notification hook, so input prompts won't show as held: {fix}")

