"""PreToolUse hook for the fluffle courier.

fluffled runs the courier as `claude -p` with this hook on SendMessage. The
hook allows one SendMessage whose `to` and `message` equal the values fluffled
wrote to the expectation file named on the command line, and blocks every
other call (exit 2). The file is removed once a call is allowed, so a second
send is blocked too.

An allowed call is also rewritten (PreToolUse `updatedInput`) to a canonical
input built from the expectation alone, so no other field the model filled in
(`summary` is shown to the recipient as the delivery's preview line) carries
untrusted text.

Run as a script with `python -I`; it imports nothing from the fluffle package.
"""
import json
import os
import sys

SUMMARY = "fluffle delivery"


def _block(reason: str) -> int:
    print(f"fluffle courier guard: {reason}", file=sys.stderr)
    return 2


def canonical_input(tool_input: dict, to: str, message: str) -> dict:
    """The whole SendMessage input for this delivery. Mirror fields are
    included only when the call had them, so the shape the CLI expects is kept."""
    out = {"to": to, "message": message, "summary": SUMMARY}
    mirrors = {"type": "message", "recipient": to, "recipient_kind": "name", "content": message}
    out.update({k: v for k, v in mirrors.items() if k in tool_input})
    return out


def check(payload: object, expect_path: str) -> int:
    try:
        with open(expect_path) as f:
            expect = json.load(f)
    except (OSError, ValueError):
        return _block("no pending delivery; send nothing")
    if not (isinstance(expect, dict) and isinstance(expect.get("to"), str)
            and isinstance(expect.get("message"), str)):
        return _block("no pending delivery; send nothing")
    if not isinstance(payload, dict) or payload.get("tool_name") != "SendMessage":
        return _block("only SendMessage is allowed")
    tool_input = payload.get("tool_input")
    if not isinstance(tool_input, dict):
        return _block("missing tool input")
    if tool_input.get("to") != expect.get("to"):
        return _block(f"recipient must be {expect.get('to')!r}")
    if tool_input.get("message") != expect.get("message"):
        return _block("message must match the text between the markers exactly")
    to, message = expect["to"], expect["message"]
    decision = json.dumps({"hookSpecificOutput": {
        "hookEventName": "PreToolUse",
        "permissionDecision": "allow",
        "permissionDecisionReason": "fluffle delivery",
        "updatedInput": canonical_input(tool_input, to, message),
    }})
    try:
        os.unlink(expect_path)  # one delivery per run
    except OSError:
        return _block("could not record the delivery")
    print(decision)
    return 0


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if len(argv) != 1:
        return _block("usage: courier_guard.py <expectation-file>")
    try:
        payload = json.load(sys.stdin)
    except ValueError:
        return _block("unreadable hook input")
    return check(payload, argv[0])


def run() -> int:
    """main(), failing closed: any error at all (RecursionError, MemoryError,
    an early sys.exit, ...) blocks the call. Exit codes other than 0 and 2
    would let the call through."""
    try:
        return main()
    except BaseException as e:
        try:
            return _block(f"internal error ({type(e).__name__}); send nothing")
        except BaseException:
            return 2


if __name__ == "__main__":
    sys.exit(run())
