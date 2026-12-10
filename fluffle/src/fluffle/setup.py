"""`fluffle setup`: wire fluffle into Claude Code on this machine.

Three steps, each skipped when it is already done:

1. The on switch: ~/.config/fluffle/enabled (fluffle.paths.enabled).
2. The hooks in Claude Code's settings.json: Stop runs `fluffle-hook stop` (the session waits for mail), and
   PostToolUse and UserPromptSubmit run `fluffle-hook drain` (collect anything waiting). A hook already present
   under any path counts, so claude-env's `~/bin/fluffle-hook` is never duplicated. The old file is backed up and
   the new one written in one step; a settings.json that doesn't parse is never touched.
3. The MCP server, registered at user scope with `claude mcp add`.

It prints the plan first. `--print` stops there; otherwise it asks, or applies with `--yes` (needed when stdin
isn't a terminal). When claude-env's ccsync generates settings.json, the hooks are printed for a settings fragment
instead: ccsync would otherwise see the edit as drift.
"""
import argparse
import difflib
import json
import re
import shlex
import shutil
import subprocess
import time
from collections.abc import Callable
from pathlib import Path

from . import compat, paths
from .common import tilde, write_atomic

# (event, fluffle-hook verb, extra fields of the hook entry)
HOOKS = (
    ("Stop", "stop", {"asyncRewake": True, "timeout": 7200}),
    ("PostToolUse", "drain", {"timeout": 5}),
    ("UserPromptSubmit", "drain", {"timeout": 5}),
)
MCP_NAME = "fluffle"
MCP_TIMEOUT = 60
ENABLED_FILE = Path(".config/fluffle/enabled")
MODES_FILE = Path(".config/fluffle/modes.toml")
CCSYNC_MARKER = Path(".config/claude-env/settings.last.json")


def _hook_re(verb: str) -> re.Pattern:
    # `fluffle-hook <verb>` under any path, quoted or not, as the whole command.
    return re.compile(r"""^\s*['"]?(?:\S*/|[^'"]*/)?fluffle-hook['"]?\s+""" + verb + r"\s*$")


def has_hook(settings: dict, event: str, verb: str) -> bool:
    pattern = _hook_re(verb)
    hooks = settings.get("hooks")
    groups = hooks.get(event) if isinstance(hooks, dict) else None
    for group in groups if isinstance(groups, list) else []:
        entries = group.get("hooks") if isinstance(group, dict) else None
        for hook in entries if isinstance(entries, list) else []:
            if isinstance(hook, dict) and pattern.match(str(hook.get("command", ""))):
                return True
    return False


def missing_hooks(settings: dict) -> list[tuple[str, str, dict]]:
    return [h for h in HOOKS if not has_hook(settings, h[0], h[1])]


def hook_entry(hook_path: str, verb: str, extra: dict) -> dict:
    return {"type": "command", "command": f"{shlex.quote(hook_path)} {verb}", **extra}


def with_hooks(settings: dict, hook_path: str, missing: list[tuple[str, str, dict]]) -> dict:
    """A copy of `settings` with one new hook group per missing event, appended after the existing ones."""
    new = json.loads(json.dumps(settings))
    hooks = new.setdefault("hooks", {})
    for event, verb, extra in missing:
        hooks.setdefault(event, []).append({"hooks": [hook_entry(hook_path, verb, extra)]})
    return new


def _dump(data: dict) -> str:
    return json.dumps(data, indent=2) + "\n"


def _parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="fluffle setup", description=__doc__.split("\n\n")[0])
    g = p.add_mutually_exclusive_group()
    g.add_argument("--print", action="store_true", help="show what would change, change nothing")
    g.add_argument("--yes", action="store_true", help="apply without asking (needed without a terminal)")
    return p


def main(argv, *, stdin, stdout, stderr, which: Callable = shutil.which, run: Callable = subprocess.run) -> int:
    try:
        args = _parser().parse_args(argv)
    except SystemExit as e:
        return 2 if e.code else 0
    home = Path.home()
    out = stdout.write

    hook_path = which("fluffle-hook")
    mcp_path = which("fluffle-mcp")
    if not hook_path or not mcp_path:
        stderr.write("fluffle setup: fluffle-hook and fluffle-mcp must be on PATH; install fluffle first "
                     "(see the README)\n")
        return 1

    steps: list[Callable[[], bool]] = []  # each returns True when it succeeded
    failed = False
    manual = False  # a step only the user can finish

    # 1. the on switch
    if paths.enabled():
        out("ok   enabled\n")
    else:
        flag = home / ENABLED_FILE
        out(f"add  enable flag: {tilde(str(flag))}\n")

        def enable(flag=flag) -> bool:
            flag.parent.mkdir(parents=True, exist_ok=True)
            flag.touch()
            return True
        steps.append(enable)

    # 2. the hooks
    settings_path = compat.config_dir() / "settings.json"
    try:
        text = settings_path.read_text() if settings_path.exists() else ""
        current = json.loads(text) if text.strip() else {}
        if not isinstance(current, dict):
            raise ValueError("not a JSON object")
    except (OSError, ValueError) as e:
        stderr.write(f"fluffle setup: can't read {tilde(str(settings_path))} ({e}); fix it, or add the hooks "
                     "by hand (see the README). It was not changed.\n")
        current, failed = None, True
    if current is not None:
        missing = missing_hooks(current)
        if not missing:
            out("ok   hooks\n")
        elif (home / CCSYNC_MARKER).exists():
            snippet = {"hooks": {event: [{"hooks": [hook_entry(hook_path, verb, extra)]}]
                                 for event, verb, extra in missing}}
            out(f"note hooks: settings.json is generated by claude-env's ccsync; add these to a settings fragment "
                f"and run ccsync:\n{_dump(snippet)}")
            manual = True
        else:
            new = with_hooks(current, hook_path, missing)
            new_text = _dump(new)
            for event, verb, _ in missing:
                out(f"add  hook {event}: {shlex.quote(hook_path)} {verb}\n")
            diff = difflib.unified_diff(text.splitlines(keepends=True), new_text.splitlines(keepends=True),
                                        tilde(str(settings_path)), tilde(str(settings_path)) + " (new)")
            out("".join(diff))

            def write_hooks(path=settings_path, old=text, new_text=new_text) -> bool:
                path.parent.mkdir(parents=True, exist_ok=True)
                if old:
                    backup = path.with_name(f"{path.name}.bak-{time.strftime('%Y%m%d-%H%M%S')}")
                    write_atomic(backup, old)
                    out(f"     backup: {tilde(str(backup))}\n")
                write_atomic(path, new_text)
                return True
            steps.append(write_hooks)

    # 3. the MCP server
    add_argv = ["claude", "mcp", "add", "--scope", "user", MCP_NAME, "--", mcp_path]
    claude = which("claude")
    if not claude:
        out(f"note mcp: `claude` isn't on PATH; register the server yourself:\n     {shlex.join(add_argv)}\n")
        manual = True
    elif _run(run, [claude, "mcp", "get", MCP_NAME]).returncode == 0:
        out("ok   mcp\n")
    else:
        out(f"add  mcp: {shlex.join(add_argv)}\n")

        def add_mcp() -> bool:
            done = _run(run, [claude, *add_argv[1:]])
            if done.returncode != 0:
                detail = " ".join((done.stderr or done.stdout or "").split())[:200]
                stderr.write(f"fluffle setup: `{shlex.join(add_argv)}` failed: {detail or done.returncode}\n")
                return False
            return True
        steps.append(add_mcp)

    if not (home / MODES_FILE).exists():
        out(f"note modes: no {tilde(str(home / MODES_FILE))}; `fluffle spawn` uses one mode at your home directory "
            "until you add one (see the README)\n")

    if not steps:
        if not failed:
            out("nothing more to apply; the step above is left for you\n" if manual else "fluffle is already set up\n")
        return 1 if failed else 0
    if args.print:
        return 1 if failed else 0
    if not args.yes:
        if not stdin.isatty():
            stderr.write("fluffle setup: not a terminal; rerun with --yes to apply, or --print to only look\n")
            return 2
        out("apply these changes? [y/N] ")
        stdout.flush()
        if stdin.readline().strip().lower() not in ("y", "yes"):
            out("nothing changed\n")
            return 1
    for step in steps:
        if not step():
            failed = True
    out("done. Restart your Claude Code sessions to load the hooks and the MCP server; start fluffle with `fluffle`.\n")
    return 1 if failed else 0


def _run(run: Callable, argv: list[str]) -> subprocess.CompletedProcess:
    try:
        return run(argv, capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=MCP_TIMEOUT)
    except (OSError, subprocess.SubprocessError) as e:
        return subprocess.CompletedProcess(argv, 1, "", str(e))
