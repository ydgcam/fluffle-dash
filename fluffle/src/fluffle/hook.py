"""Claude Code hook side of fluffle: long-poll for messages (Stop) or drain them (PostToolUse/UserPromptSubmit).

Inside tmux, the window option @claude_state shows the session's state (fluffle.state's held, waiting, shell, working,
or unset for idle); glance and claude-env's tmux status bar read it. bin/fluffle-hook sets every value but Stop's
without Python: working on PostToolUse and UserPromptSubmit, shell on a Bash PreToolUse, held on an input-needing
Notification (a permission prompt, an elicitation, an agent asking for input), unset on SessionEnd. Stop's value comes
from the turn's closing text, so it is set here (stop_state): held or waiting, or unset for a plain reply. A member's
Stop marks, then waits; anyone else's Stop inside tmux reaches this module as `mark`, which only marks.

Notification, SessionEnd and PreToolUse stop in bin/fluffle-hook and don't reach this module (their events are
accepted and ignored here). There, for every session, an input-needing Notification is recorded in the held dir
(compat.held_dir), and SessionEnd, Stop, PostToolUse and UserPromptSubmit remove that record.
"""
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

from . import client, compat

# Below the 7200s hook timeout so we exit cleanly before Claude Code kills us; the next Stop re-arms.
WAIT_SOCKET_TIMEOUT = 7000
DRAIN_BUDGET = 1  # seconds; a hung fluffled costs a member at most this per tool call
STATE_OPTION = "@claude_state"
TMUX_TIMEOUT = 2
STOP_REREAD_DELAY = 0.2  # seconds; the transcript may not hold the turn's closing text yet at Stop
EVENTS = ("stop", "drain", "notify", "end", "shell", "mark")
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


def _in_tmux(env) -> bool:
    return bool(env.get("TMUX") and env.get("TMUX_PANE"))


def tmux_state(value: str | None, env=None, run=subprocess.run) -> None:
    """Set this session's tmux window to `value` (held, waiting), or clear it (None), then redraw the status bar.
    A no-op outside tmux; never raises, so a missing or slow tmux never holds up the hook."""
    env = os.environ if env is None else env
    if not _in_tmux(env):
        return
    pane = env["TMUX_PANE"]
    if value:
        argv = ["tmux", "set-option", "-w", "-t", pane, STATE_OPTION, value]
    else:
        argv = ["tmux", "set-option", "-wu", "-t", pane, STATE_OPTION]
    for cmd in (argv, ["tmux", "refresh-client", "-S"]):
        try:
            run(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                timeout=TMUX_TIMEOUT, check=False)
        except (OSError, subprocess.SubprocessError):
            return


def stop_state(payload: dict, sleep=time.sleep) -> str | None:
    """What a Stop marks the window: "held" or "waiting" from the turn's closing text, None for a plain reply.

    The payload's `last_assistant_message` is that text when present, since the transcript isn't guaranteed to hold
    it yet at Stop; the transcript still gives the rest of the tail (a pending asking tool). Without the message, an
    empty closing text in the transcript is re-read once after STOP_REREAD_DELAY."""
    from . import state  # here, not at the top: a member's drain on every tool call never pays for its imports

    path = payload.get("transcript_path")
    path = Path(path) if isinstance(path, str) and path else None
    tail = compat.read_tail(path) if path else compat.EMPTY_TAIL
    message = payload.get("last_assistant_message")
    if isinstance(message, str) and message:
        held = next((b for b in reversed(compat.breadcrumbs(message)) if b.held), None)
        tail = tail._replace(final_text=message, held=held, turn_has_text=True)
    elif path and not tail.final_text:
        sleep(STOP_REREAD_DELAY)
        tail = compat.read_tail(path)
    kind = state.derive_state("idle", tail, None).kind
    return {state.HELD: "held", state.WAITING: "waiting"}.get(kind)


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
    if event in ("stop", "mark") and _in_tmux(os.environ):
        try:
            tmux_state(stop_state(payload))
        except Exception:  # an odd transcript must never cost a member its Stop wait
            pass
    if event == "stop":
        return _stop(payload)
    if event == "drain":
        return _drain(payload)
    return 0


if __name__ == "__main__":
    sys.exit(main())
