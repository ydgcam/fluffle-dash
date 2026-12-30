"""Claude Code hook side of fluffle: long-poll for messages (Stop) or drain them (PostToolUse/UserPromptSubmit).

Inside tmux it also keeps the session's window option @claude_state current: "waiting" on Stop, "working" on
PostToolUse and UserPromptSubmit. glance's "needs you" badge reads it. claude-env's claude-tmux sets the same option
with the same values, so both can run.

Notification and SessionEnd stop in bin/fluffle-hook and don't reach this module. There, for every session,
Notification records a permission prompt in the held dir (compat.held_dir), and SessionEnd, Stop, PostToolUse and
UserPromptSubmit remove that record.
"""
import json
import os
import signal
import subprocess
import sys

from . import client, compat

# Below the 7200s hook timeout so we exit cleanly before Claude Code kills us; the next Stop re-arms.
WAIT_SOCKET_TIMEOUT = 7000
DRAIN_BUDGET = 1  # seconds; a hung fluffled costs a member at most this per tool call
STATE_OPTION = "@claude_state"
TMUX_TIMEOUT = 2
EVENTS = ("stop", "drain", "notify", "end")
# Put before mail drained in a turn that a courier wake started: the wake line says to end the turn when the mail is
# not shown, and a session must not take that as the order while the mail is right here.
WAKE_DELIVERED = ("[fluffle] This is the mail the fluffle wake line in this turn refers to, delivered now. Act on it "
                  "in this turn; ending the turn brings nothing more.")


class _Budget(Exception):
    pass


def _on_alarm(signum, frame):
    raise _Budget()


def _request(op: str, payload: dict) -> dict:
    req = {"op": op, "sid": payload.get("session_id", "")}
    mode = payload.get("permission_mode")
    if isinstance(mode, str) and mode:
        req["mode"] = mode
    return req


def tmux_state(state: str | None, env=None, run=subprocess.run) -> None:
    """Set this session's tmux window to `state` (waiting, working), or clear it (None). A no-op outside tmux; never
    raises, so a missing or slow tmux never holds up the hook."""
    env = os.environ if env is None else env
    pane = env.get("TMUX_PANE")
    if not env.get("TMUX") or not pane:
        return
    if state:
        argv = ["tmux", "set-option", "-w", "-t", pane, STATE_OPTION, state]
    else:
        argv = ["tmux", "set-option", "-wu", "-t", pane, STATE_OPTION]
    try:
        run(argv, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            timeout=TMUX_TIMEOUT, check=False)
    except (OSError, subprocess.SubprocessError):
        pass


def _stop(payload: dict) -> int:
    try:
        resp = client.call(_request("wait", payload), timeout=WAIT_SOCKET_TIMEOUT)
    except (client.NotRunning, client.DaemonError):
        return 0
    text = resp.get("text")
    if not text:
        return 0
    print(text, file=sys.stderr)
    return compat.STOP_WAKE_EXIT


def _drain(payload: dict) -> int:
    try:
        signal.signal(signal.SIGALRM, _on_alarm)
        signal.alarm(DRAIN_BUDGET)
    except ValueError:  # not the main thread (tests); the socket timeout still applies
        pass
    try:
        resp = client.call(_request("drain", payload), timeout=DRAIN_BUDGET)
    except (client.NotRunning, client.DaemonError, _Budget):
        return 0
    finally:
        signal.alarm(0)
    text = resp.get("text")
    if text:
        if compat.is_wake(payload.get("prompt")):
            text = f"{WAKE_DELIVERED}\n\n{text}"
        print(compat.hook_context_output(payload, text))
    return 0


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    event = argv[0] if argv else ""
    if event not in EVENTS:
        return 0
    try:
        payload = json.load(sys.stdin)
    except ValueError:
        return 0
    if compat.hook_session_id(payload) is None:
        return 0
    tmux_state({"stop": "waiting", "drain": "working", "notify": "waiting", "end": None}[event])
    if event == "stop":
        return _stop(payload)
    if event == "drain":
        return _drain(payload)
    return 0


if __name__ == "__main__":
    sys.exit(main())
