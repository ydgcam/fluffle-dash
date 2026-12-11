"""Start a new interactive Claude session in a tmux pane, its first prompt a slash command built from a pane's row.

The prompt is a fixed slash command plus one validated argument (a Jira-style key or a PR URL that safe_pr_url
accepted); titles and summaries never reach it. The session starts in a launch mode (fluffle.modes): in the row's
repo, or in the mode's root when there is none. The first configured mode is the default and the confirm can switch
to another. The shell script that runs it, and how DIR and the prompt stay positional arguments that no shell parses,
are fluffle.launcher's.

Placement: glance's own tmux session only. A window that holds glance or the fluffle switchboard is never used; it is
recognised by the commands in its panes' process trees, never by titles. Of the other windows with fewer than
MAX_PANES panes the most recently active gets a new pane (then a tiled layout); with none, a new window is made.

Trust: before the confirm, a dry run of fluffle.trust.pretrust says whether Claude Code's workspace-trust dialog
will be waiting in the new session; after the confirm, pretrust records trust for the launch directory (only under
the modes' trust roots, never home, never over a recorded "no"). The session starts whatever it returns, and the
confirm and the notice say what happened. A launch with no repo, into the mode's root, is not pre-trusted.

The shell script, the argv, the tmux placement and the tmux calls come from fluffle.launcher, shared with fluffle's
spawn command; this module adds glance's prompts, trust and the async runner calls.

Every tmux and ps call goes through an injectable Runner, so tests never touch tmux, ps or claude; tests replace
`pretrust` so they never touch ~/.claude.json, and `load_modes` (or FLUFFLE_MODES) so they never read the real
modes file.
"""

import asyncio
import re

from fluffle import launcher, modes, trust
from fluffle.launcher import (  # noqa: F401 (re-exported for glance's callers and tests)
    FIELDS,
    MAX_PANES,
    MISSING_PAUSE,
    PS,
    WINDOW_NAME_MAX,
    LaunchError,
    Pane,
    Placement,
    fluffle_socket,
    parse_panes,
    parse_ps,
    plan,
    reserved,
    script,
    tmux_argv,
    window_name,
)
from fluffle.modes import Mode, ModeSet  # noqa: F401 (re-exported)
from fluffle.trust import TrustResult
from glance.config import LAUNCH_DEFAULTS, LaunchConfig
from glance.render import clean, tilde
from glance.run import Runner
from glance.sessionops import _run

KEY_RE = re.compile(r"[A-Z][A-Z0-9_]*-[0-9]+")
LABEL = "glance-launch"  # the launch script's $0

pretrust = trust.pretrust  # replaced in tests
load_modes = modes.load  # replaced in tests


def prompt(kind: str, arg: str, prompts: dict[str, str] | None = None) -> str:
    """The first prompt: the shortcut's template ([launch] in glance.toml; default the tk plugin's skill) with its
    placeholder filled. The arg is a Jira-style key, or for review a PR URL already validated by safe_pr_url;
    anything else is refused rather than passed on. A shortcut set to "" is off."""
    if kind not in LAUNCH_DEFAULTS:
        raise ValueError(f"unknown launch: {kind}")
    if kind != "review" and not KEY_RE.fullmatch(arg):
        raise LaunchError("no valid ticket key")
    if kind == "review" and (not arg.startswith("https://") or any(c.isspace() for c in arg)):
        raise LaunchError("no valid pull request URL")
    template = (LaunchConfig().prompts if prompts is None else prompts).get(kind, "")
    if not template:
        raise LaunchError(f"the {kind} shortcut is off ([launch] {kind} in glance.toml)")
    return template.replace(LAUNCH_DEFAULTS[kind][1], arg, 1)


def key_of(branch: str, title: str) -> str | None:
    """The ticket key of a PR: the first Jira-style key in its source branch, else in its title."""
    for text in (branch, title):
        if m := KEY_RE.search(text or ""):
            return m.group(0)
    return None


def command(shell: str | None, mode: Mode, cwd: str | None, first_prompt: str) -> list[str]:
    """The argv the new pane runs. `cwd` None starts in the mode's root. The prompt stays last."""
    return launcher.command(shell, mode, cwd, [first_prompt], label=LABEL)


def cwd_label(mode: Mode, cwd: str | None) -> str:
    """The directory for the confirm and the notice: the path, or the mode's root."""
    return tilde(cwd) if cwd else f"{tilde(str(mode.root))} ({mode.name}'s root)"


async def placement(runner: Runner, own_pane: str, own_pid: int) -> Placement:
    """Read tmux and ps and plan the target."""
    panes = parse_panes(await _run(runner, ["tmux", "list-panes", "-s", "-t", own_pane, "-F", FIELDS]))
    procs = parse_ps(await _run(runner, PS))
    return plan(panes, procs, own_pid, fluffle_socket())


async def launch(runner: Runner, where: Placement, cwd: str | None, argv: list[str], name: str, mode: Mode) -> str:
    """Run the tmux calls; the notice to show. With `cwd` None the pane opens in the mode's root."""
    for call in tmux_argv(where, cwd or str(mode.root), argv, name):
        await _run(runner, call)
    return f"started {argv[-1]} in {where.label(name)} · {mode.name} · {cwd_label(mode, cwd)}"


async def check_trust(cwd: str | None, *, dry_run: bool) -> TrustResult | None:
    """pretrust for the launch directory, off the event loop; None for the mode's root (no repo). Never raises:
    a failure comes back as an error result, and the launch goes ahead."""
    if not cwd:
        return None
    try:
        return await asyncio.to_thread(pretrust, cwd, dry_run=dry_run)
    except Exception as e:  # noqa: BLE001 (trust is best effort; the dialog shows as usual)
        return TrustResult(trust.ERROR, None, f"internal error: {type(e).__name__}")


def trust_label(result: TrustResult | None) -> str:
    """One line for the confirm and the notice: whether the trust dialog will be waiting."""
    if result is None:
        return "not pre-trusted (the mode's root): the trust dialog may show"
    key = tilde(result.key) if result.key else ""
    labels = {
        trust.ALREADY: "already trusted",
        trust.WOULD_ADD: f"will pre-trust {key}",
        trust.ADDED: f"pre-trusted {key}",
        trust.DECLINED: "declined earlier: the trust dialog will show",
        trust.OUTSIDE_ROOTS: "outside the trusted roots: the trust dialog will show",
        trust.HOME: "home directory: the trust dialog will show",
    }
    if result.status in labels:
        return clean(labels[result.status])
    detail = f" ({result.detail})" if result.detail else ""
    return clean(f"trust check failed: the trust dialog may show{detail}")
