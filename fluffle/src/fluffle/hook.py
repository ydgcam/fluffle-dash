"""Claude Code hook side of fluffle: long-poll for messages (Stop) or drain them (PostToolUse/UserPromptSubmit)."""
import json
import signal
import sys

from . import client

# Below the 7200s hook timeout so we exit cleanly before Claude Code kills us; the next Stop re-arms.
WAIT_SOCKET_TIMEOUT = 7000
DRAIN_BUDGET = 1  # seconds; a hung fluffled costs a member at most this per tool call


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


def _stop(payload: dict) -> int:
    try:
        resp = client.call(_request("wait", payload), timeout=WAIT_SOCKET_TIMEOUT)
    except (client.NotRunning, client.DaemonError):
        return 0
    text = resp.get("text")
    if not text:
        return 0
    print(text, file=sys.stderr)
    return 2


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
        event = payload.get("hook_event_name")
        print(json.dumps({"hookSpecificOutput": {
            "hookEventName": event if isinstance(event, str) else "PostToolUse",
            "additionalContext": text}}))
    return 0


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    event = argv[0] if argv else ""
    if event not in ("stop", "drain"):
        return 0
    try:
        payload = json.load(sys.stdin)
    except ValueError:
        return 0
    if not isinstance(payload, dict) or not isinstance(payload.get("session_id"), str):
        return 0
    return _stop(payload) if event == "stop" else _drain(payload)


if __name__ == "__main__":
    sys.exit(main())
