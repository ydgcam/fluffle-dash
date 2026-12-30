"""Every place fluffle and glance depend on Claude Code internals, in one module.

Claude Code documents its hooks, but several things fluffle and glance rely on are not documented interfaces and can
change in any release:

- `claude agents --json`: the live-session listing (daemon, glance's sessions pane, the switchboard).
- `~/.claude.json` (`$CLAUDE_CONFIG_DIR/.claude.json` when set) `projects["<dir>"].hasTrustDialogAccepted`: workspace trust (fluffle.trust).
- `CLAUDE_CODE_SESSION_ID`: the session id in an MCP server's environment (fluffle.mcp_server).
- `<config dir>/projects/*/<sid>.jsonl`: a session's transcript, whose presence means `--resume` works (bigbun).
  Its latest main-thread line's `cwd` is where the session's shell is now, and its assistant lines' `tool_use` inputs
  (`file_path`, `path`, `notebook_path`, Bash `command`) are where it works (glance's session-to-ticket links).
  Its `user` lines and `queued_command` attachments hold what the human typed (first_prompts), and its `tool_use`
  blocks what the session did lately (recent_actions). The current turn (its start, pending tool call and the tk
  breadcrumbs in the assistant's text) comes from the `user`/`assistant` lines and their `timestamp` (read_tail).
  A `call-started` line (`toolUseId`, `timestamp`) marks when a tool call began running, after any permission
  prompt; older transcripts have none, so read_tail treats one only as evidence that a call has started.
- The hook contract: the stdin payload's `session_id` and `hook_event_name`, `hookSpecificOutput.additionalContext`
  on stdout, and exit code 2 with stderr for a Stop hook that wakes the session (fluffle.hook). A Stop payload's
  `transcript_path` and `last_assistant_message` give the turn's closing text (hook.stop_state).
  bin/fluffle-hook also reads a Notification payload's `notification_type` (`permission_prompt`,
  `elicitation_dialog`, `elicitation_url_dialog` or `agent_needs_input`; without that field, a `message` mentioning
  permission) to record a session as held (read_held).
- The orphan tagger's CLI flags (fluffle.orphans.tagger_argv): `claude -p --tools "" --strict-mcp-config
  --setting-sources "" --no-session-persistence` takes its prompt on stdin, runs with no tools and saves no
  transcript, and `--output-format json` prints one object with the text in `result` (print_result_text).

Most touchpoints have a fixture test (tests/test_compat.py) built from a scrubbed real sample. The rest are
hand-built: claude-transcript-orphan.jsonl, in the shape the peek skill reads; read_tail's turns, written in the tests
(claude-transcript-call-started.jsonl takes only its field names from a real line, with placeholder values); and the
Notification payload bin/fluffle-hook reads, written in tests/fluffle.bats. `glance doctor` reports the running Claude
Code version against TESTED_WITH. When Claude Code changes one of these, this module and its fixtures are what
changes.
"""

import json
import os
import re
import shlex
import subprocess
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import NamedTuple

# The Claude Code release these touchpoints were last checked against (`claude --version`).
TESTED_WITH = "2.1.341"

# --- claude agents --json -----------------------------------------------------------------------------------------

AGENTS_ARGV = ["claude", "agents", "--json"]
AGENTS_TIMEOUT = 30


class AgentsError(Exception):
    """`claude agents --json` failed or returned something that isn't a session listing."""


def _int(v) -> int | None:
    return v if isinstance(v, int) and not isinstance(v, bool) else None


def _num(v) -> float | None:
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else None


def normalize_agent(row: dict) -> dict | None:
    """One listing row with every field fluffle and glance read, in Claude Code's own key names and fixed types.

    `status` is an interactive session's activity (busy/idle) and `state` a background one's; `activity` holds
    whichever applies. `id` is the short id `claude attach`/`claude stop` take (background sessions only).
    A row without a string sessionId is dropped (None).
    """
    if not isinstance(row, dict) or not isinstance(row.get("sessionId"), str) or not row["sessionId"]:
        return None
    kind = row.get("kind") if isinstance(row.get("kind"), str) else ""
    first, second = ("state", "status") if kind == "background" else ("status", "state")
    activity = row.get(first) if isinstance(row.get(first), str) else row.get(second)
    return {
        "sessionId": row["sessionId"],
        "pid": _int(row.get("pid")),
        "cwd": row.get("cwd") if isinstance(row.get("cwd"), str) else "",
        "name": row.get("name") if isinstance(row.get("name"), str) else "",
        "kind": kind,
        "status": row.get("status") if isinstance(row.get("status"), str) else "",
        "state": row.get("state") if isinstance(row.get("state"), str) else "",
        "activity": activity if isinstance(activity, str) else "",
        "startedAt": _num(row.get("startedAt")),
        "id": row.get("id") if isinstance(row.get("id"), str) else "",
    }


def parse_agents(text: str) -> list[dict]:
    """Normalized rows from `claude agents --json` output; AgentsError when it isn't a JSON list."""
    try:
        rows = json.loads(text)
    except ValueError as e:
        raise AgentsError("claude agents: unreadable output") from e
    if not isinstance(rows, list):
        raise AgentsError("claude agents: unexpected output")
    return [r for r in (normalize_agent(row) for row in rows) if r is not None]


def list_agents(run: Callable = subprocess.run) -> list[dict]:
    """Run `claude agents --json` and parse it; raises on any failure."""
    out = run(AGENTS_ARGV, capture_output=True, text=True, timeout=AGENTS_TIMEOUT, check=True).stdout
    return parse_agents(out)


# --- ~/.claude.json workspace trust -------------------------------------------------------------------------------

TRUST_FLAG = "hasTrustDialogAccepted"


def claude_json_path(env=None) -> Path:
    """Claude Code's global config file: `$CLAUDE_CONFIG_DIR/.claude.json` when that is set, else `~/.claude.json`."""
    env = os.environ if env is None else env
    if env.get("CLAUDE_CONFIG_DIR"):
        return Path(env["CLAUDE_CONFIG_DIR"]) / ".claude.json"
    return Path.home() / ".claude.json"


def projects_of(data) -> dict | None:
    """The `projects` object of a parsed ~/.claude.json, or None when the file isn't the expected shape."""
    if not isinstance(data, dict) or not isinstance(data.get("projects"), dict):
        return None
    return data["projects"]


# --- session identity in an MCP server ----------------------------------------------------------------------------

SESSION_ID_ENV = "CLAUDE_CODE_SESSION_ID"


def session_id_from_env(env=None) -> str:
    """The calling session's id, as Claude Code sets it for MCP servers; "" when absent."""
    return str((os.environ if env is None else env).get(SESSION_ID_ENV, "")).strip()


# --- transcripts --------------------------------------------------------------------------------------------------


def config_dir(env=None) -> Path:
    env = os.environ if env is None else env
    return Path(env.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude")


def transcript_path(sid: str, env=None) -> Path | None:
    """`sid`'s transcript file, or None when it has none (or `sid` isn't a plain id)."""
    if not sid or "/" in sid or sid.startswith("."):
        return None
    return next((config_dir(env) / "projects").glob(f"*/{sid}.jsonl"), None)


def has_transcript(sid: str, env=None) -> bool:
    """Whether Claude Code has a transcript for `sid`, so `claude --resume sid` works."""
    return transcript_path(sid, env) is not None


TRANSCRIPT_CHUNK = 64 * 1024
TRANSCRIPT_CAP = 4 * 1024 * 1024  # a single tool result can run to ~100 KiB; past this, give up


def _cwd_of(line: bytes) -> str | None:
    try:
        entry = json.loads(line)
    except ValueError:
        return None
    if not isinstance(entry, dict) or entry.get("isSidechain") is True:
        return None
    cwd = entry.get("cwd")
    return cwd if isinstance(cwd, str) and cwd.startswith("/") else None


def _lines_back(path: Path, cap: int):
    """The transcript's non-blank lines, newest first, reading back from the end at most `cap` bytes. Raises OSError."""
    with open(path, "rb") as f:
        end = f.seek(0, os.SEEK_END)
        pos, carry = end, b""
        while pos > 0 and end - pos < cap:
            step = min(TRANSCRIPT_CHUNK, pos, cap - (end - pos))
            pos -= step
            f.seek(pos)
            lines = (f.read(step) + carry).split(b"\n")
            carry = lines.pop(0) if pos > 0 else b""  # may start mid-line: finish it with the next chunk
            for line in reversed(lines):
                if line.strip():
                    yield line


def last_cwd(path: Path, cap: int = TRANSCRIPT_CAP) -> str | None:
    """The `cwd` of the transcript's latest main-thread line that has one: where the session's shell is now, which
    `claude agents --json` (the launch directory) doesn't follow. Reads back from the end, at most `cap` bytes."""
    try:
        for line in _lines_back(path, cap):
            if cwd := _cwd_of(line):
                return cwd
    except OSError:
        return None
    return None


class Trail(NamedTuple):
    cwd: str | None  # last_cwd: where the session's shell is now
    paths: tuple[str, ...]  # absolute paths it aimed at or moved to, newest first


TRAIL_LIMIT = 32
TRAIL_CAP = 1024 * 1024  # paths older than this many bytes back say little about where the session works now
_PATH_ARGS = ("file_path", "path", "notebook_path")  # Read/Write/Edit, Grep/Glob, NotebookEdit
_FILE_TOOLS = {"Read", "Write", "Edit", "MultiEdit", "NotebookEdit", "Grep", "Glob"}  # MCP tools' `path` isn't a file
_SHELL_OPS = {"&&", "||", ";", "|", "(", "&", ";;"}


def _command_paths(command: str, home: str | None) -> list[str]:
    """The directories a Bash command moves to or points git at (`cd X`, `git -C X`), in order; absolute only."""
    try:
        lex = shlex.shlex(command, posix=True, punctuation_chars=True)
        lex.whitespace_split = True
        words = list(lex)
    except ValueError:
        return []
    out = []
    for i, word in enumerate(words[:-1]):
        prev = words[i - 1] if i else None
        moves = word == "cd" and (prev is None or prev in _SHELL_OPS)
        if moves or (word == "-C" and prev in ("git", "/usr/bin/git")):
            target = words[i + 1]
            if target == "~" or target.startswith("~/"):
                target = (home or os.path.expanduser("~")) + target[1:]
            if target.startswith("/"):
                out.append(target)
    return out


def _tool_paths(entry: dict, home: str | None) -> list[str]:
    """The absolute paths an assistant line's tool calls aim at, in call order."""
    message = entry.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    if entry.get("type") != "assistant" or not isinstance(content, list):
        return []
    out = []
    for block in content:
        if not isinstance(block, dict) or block.get("type") != "tool_use" or not isinstance(block.get("input"), dict):
            continue
        args = block["input"]
        if block.get("name") in _FILE_TOOLS:
            out += [v for k in _PATH_ARGS if isinstance(v := args.get(k), str) and v.startswith("/")]
        if block.get("name") == "Bash" and isinstance(args.get("command"), str):
            out += _command_paths(args["command"], home)
    return out


def work_trail(path: Path, cap: int = TRANSCRIPT_CAP, limit: int = TRAIL_LIMIT, trail_cap: int = TRAIL_CAP,
               home: str | None = None) -> Trail:
    """Where the session's shell is now (last_cwd) and, newest first, the paths its main thread worked on: what its
    tool calls aimed at (file paths, `cd X`, `git -C X`) and each move of its shell, ranked where the move shows.

    A session can work in a folder its shell never enters: Claude Code resets `cd` outside its working directories, so
    a sibling worktree shows up only as tool-call paths. Stops at `limit` paths, or once the cwd is known and
    `trail_cap` bytes are read."""
    cwd: str | None = None
    newer: str | None = None  # the cwd of the newer line just read
    paths: list[str] = []
    seen = 0
    try:
        for line in _lines_back(path, cap):
            seen += len(line) + 1
            if cwd is not None and (len(paths) >= limit or seen > trail_cap):
                break
            try:
                entry = json.loads(line)
            except ValueError:
                continue
            if not isinstance(entry, dict) or entry.get("isSidechain") is True:
                continue
            here = entry.get("cwd")
            if isinstance(here, str) and here.startswith("/"):
                if cwd is None:
                    cwd = here
                if newer is not None and here != newer:
                    paths.append(newer)  # the shell moved to `newer` after this line
                newer = here
            paths += reversed(_tool_paths(entry, home))
    except OSError:
        return Trail(None, ())
    return Trail(cwd, tuple(paths[:limit]))


def transcript_cwd(sid: str, env=None, cap: int = TRANSCRIPT_CAP) -> str | None:
    """Where session `sid` is working now, from its transcript; None when that can't be told."""
    path = transcript_path(sid, env)
    return last_cwd(path, cap) if path else None


# --- transcripts: first prompts and recent actions (filters ported from the peek skill) ---------------------------

# User-role text Claude Code writes itself: not something the human asked.
_NOISE_PREFIXES = ("<task-notification", "<system-reminder", "<command-", "<local-command-", "<bash-",
                   "Another Claude session sent a message", "Base directory for this skill:", "Caveat:",
                   "[Request interrupted")
# A paste is either an inline block (its closing tag carries attributes; an unclosed block runs to the end of the
# message) or the input box's `[Pasted text #1 +40 lines]` placeholder.
_PASTED_RE = re.compile(r"<pasted_content\b[^>]*>.*?(?:</pasted_content\b[^>]*>|\Z)"
                        r"|\[Pasted text #\d+(?: \+\d+ lines)?\]", re.DOTALL | re.IGNORECASE)
_SECRET_RES = (
    (re.compile(r"(?i)\bbearer\s+\S+"), "Bearer [redacted]"),
    (re.compile(r"\bsk-[A-Za-z0-9_-]{8,}"), "[redacted]"),
    (re.compile(r"\bgh[pousr]_[A-Za-z0-9]{8,}"), "[redacted]"),
    (re.compile(r"\bxox[abprs]-[A-Za-z0-9-]{8,}"), "[redacted]"),
    (re.compile(r"(?i)\b(password|passwd|token|secret|api[_-]?key)(\s*[=:]\s*)\S+"), r"\1\2[redacted]"),
)
# First match wins: `command` is ahead of `description` so a Bash call shows what it ran.
_TOOL_SUMMARY_KEYS = ("file_path", "path", "notebook_path", "command", "description", "pattern", "url", "query",
                      "skill")
ACTION_TARGET_CLIP = 80


def _clip(text: str, limit: int) -> str:
    """`text` on one line with secrets redacted, at most `limit` characters (the last one `…` when cut)."""
    text = " ".join(text.split())
    for pattern, repl in _SECRET_RES:
        text = pattern.sub(repl, text)
    return text[: limit - 1] + "…" if len(text) > limit else text


def _clean_user_text(text: str) -> str | None:
    text = text.strip()
    if not text or text.startswith(_NOISE_PREFIXES):
        return None
    return _PASTED_RE.sub("[pasted]", text)


def _user_text(entry: dict) -> str | None:
    """What the human typed on this main-thread line, or None."""
    if entry.get("type") == "attachment":  # typed while the session was busy
        att = entry.get("attachment")
        if (isinstance(att, dict) and att.get("type") == "queued_command"
                and att.get("humanTurn") and isinstance(att.get("prompt"), str)):
            return _clean_user_text(att["prompt"])
        return None
    if entry.get("type") != "user":
        return None
    if entry.get("isMeta") or entry.get("isCompactSummary") or entry.get("isVisibleInTranscriptOnly"):
        return None
    origin = entry.get("origin")
    if isinstance(origin, dict) and origin.get("kind") != "human":
        return None
    message = entry.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    if isinstance(content, list):
        content = "\n".join(b["text"] for b in content
                            if isinstance(b, dict) and b.get("type") == "text" and isinstance(b.get("text"), str))
    return _clean_user_text(content) if isinstance(content, str) else None


def _tool_target(args) -> str:
    """What a tool call aimed at, on one clipped line; "" when its input doesn't say."""
    if isinstance(args, dict):
        for key in _TOOL_SUMMARY_KEYS:
            value = args.get(key)
            if isinstance(value, str) and value.strip():
                return _clip(value, ACTION_TARGET_CLIP)
    return ""


def _tool_summary(name: str, args) -> str:
    target = _tool_target(args)
    return f"{name} {target}" if target else name


def _main_entry(line: bytes) -> dict | None:
    """A transcript line parsed, or None when it isn't a main-thread entry (or is cut off mid-write)."""
    try:
        entry = json.loads(line)
    except ValueError:
        return None
    return entry if isinstance(entry, dict) and entry.get("isSidechain") is not True else None


def first_prompts(path: Path, n: int = 3, clip_at: int = 300, cap: int = TRANSCRIPT_CAP) -> list[str]:
    """The human's first `n` prompts, oldest first, each clipped to `clip_at`. Reads at most `cap` bytes."""
    prompts: list[str] = []
    try:
        with open(path, "rb") as f:
            left = cap
            while len(prompts) < n and left > 0 and (line := f.readline(left)):
                left -= len(line)
                entry = _main_entry(line)
                if entry and (text := _user_text(entry)):
                    prompts.append(_clip(text, clip_at))
    except (OSError, ValueError):
        return []
    return prompts


def recent_actions(path: Path, n: int = 10, cap: int = TRANSCRIPT_CAP) -> list[str]:
    """The last `n` tool calls as `"<Tool> <target>"`, newest first. Reads back from the end, at most `cap` bytes."""
    actions: list[str] = []
    try:
        for line in _lines_back(path, cap):
            if len(actions) >= n:
                break
            entry = _main_entry(line)
            if not entry or entry.get("type") != "assistant":
                continue
            message = entry.get("message")
            content = message.get("content") if isinstance(message, dict) else None
            if isinstance(content, list):
                actions += [_tool_summary(str(b.get("name") or "?"), b.get("input"))
                            for b in reversed(content) if isinstance(b, dict) and b.get("type") == "tool_use"]
    except (OSError, ValueError):
        return []
    return actions[: max(n, 0)]


# --- transcripts: the live tail and tk breadcrumbs ----------------------------------------------------------------

# A tk skill marks where it is with a line of its own: `▸ tk <skill> · <step id> <label>`,
# `▸ tk <skill> · held · <what's needed>` or `▸ tk <skill> · done`.
BREADCRUMB_RE = re.compile(
    r"^▸ tk (?P<skill>[\w-]+) · "
    r"(?:(?P<held>held) · (?P<need>\S.*?)|(?P<done>done)|(?P<step>\d[\w.]*) (?P<label>\S.*?))[ \t]*$", re.M)
_FENCE_RE = re.compile(r"^\s*(`{3,})([^`]*)$")
# Markdown a reply may put around a whole breadcrumb line: one pair of backticks or of `**`.
_WRAPPED_RE = re.compile(r"^(?:`(?P<code>▸ [^`]*)`|\*\*(?P<bold>▸ .*?)\*\*)[ \t]*$")

# User-role text that doesn't start a turn. Unlike _NOISE_PREFIXES, wakes, task notifications and skill or prompt
# commands (`<command-message>` first) do: the session works on them. A local command such as /mcp (`<command-name>`
# first) runs in the CLI and leaves the session where it was.
_NOT_A_TURN_PREFIXES = ("<system-reminder", "Caveat:", "Base directory for this skill:", "<bash-", "<local-command-",
                        "<command-name>", "[Request interrupted")


class Breadcrumb(NamedTuple):
    skill: str
    step: str  # "" when held or done
    label: str  # when held, what's needed; "" when done
    held: bool
    done: bool


def unfenced_lines(text: str):
    """The lines of `text` outside ``` fences, without the fence marks; an unclosed fence runs to the end."""
    fence = 0  # the open fence's length; 0 outside one
    for line in text.splitlines():
        if mark := _FENCE_RE.match(line):
            if not fence:
                fence = len(mark[1])
            elif len(mark[1]) >= fence and not mark[2].strip():
                fence = 0
        elif not fence:
            yield line


def breadcrumb_match(line: str) -> re.Match | None:
    """BREADCRUMB_RE's match of one line, which may be wrapped whole in one pair of backticks or `**`."""
    wrapped = _WRAPPED_RE.match(line)
    return BREADCRUMB_RE.match(wrapped["code"] or wrapped["bold"] if wrapped else line)


def breadcrumbs(text: str) -> list[Breadcrumb]:
    """The breadcrumb lines in `text`, in order, skipping any quoted inside a ``` fence or mentioned mid-line."""
    return [Breadcrumb(m["skill"], m["step"] or "", m["need"] or m["label"] or "", bool(m["held"]), bool(m["done"]))
            for line in unfenced_lines(text) if (m := breadcrumb_match(line))]


def final_hold(text: str) -> Breadcrumb | None:
    """The hold `text` ends on: its newest breadcrumb when that is a hold, else None (a later step or done means the
    flow moved past it)."""
    bs = breadcrumbs(text)
    return bs[-1] if bs and bs[-1].held else None


class PendingTool(NamedTuple):
    name: str
    head: str  # what it aimed at, clipped and redacted
    at: float
    started_at: float | None = None  # when it began running (its `call-started` line); None when not recorded


class Tail(NamedTuple):
    """The end of a transcript: the newest turn, plus the last step of the one before. Times are epoch seconds."""

    turn_start: float | None  # None when no turn start is within reach
    oldest: float | None  # the oldest time read: the fallback when turn_start is None
    final_at: float | None
    final_text: str  # the newest turn's latest assistant text
    pending: PendingTool | None  # its newest tool call with no result yet
    step: Breadcrumb | None  # its newest breadcrumb that isn't a hold
    held: Breadcrumb | None  # the hold final_text ends on (final_hold)
    prev_step: Breadcrumb | None  # the turn before's newest breadcrumb that isn't a hold
    turn_has_text: bool


EMPTY_TAIL = Tail(None, None, None, "", None, None, None, None, False)


def _epoch(stamp) -> float | None:
    try:
        return datetime.fromisoformat(stamp).timestamp()
    except (TypeError, ValueError, OverflowError):
        return None


def _starts_turn(entry: dict, content) -> bool:
    if entry.get("isMeta") or entry.get("isCompactSummary") or entry.get("isVisibleInTranscriptOnly"):
        return False
    if isinstance(content, list):
        if any(isinstance(b, dict) and b.get("type") == "tool_result" for b in content):
            return False
        content = _joined_text(content)
    if not isinstance(content, str):
        return False
    text = content.strip()
    return bool(text) and not text.startswith(_NOT_A_TURN_PREFIXES)


def _joined_text(blocks: list) -> str:
    return "\n".join(b["text"] for b in blocks
                     if isinstance(b, dict) and b.get("type") == "text" and isinstance(b.get("text"), str))


def read_tail(path: Path, cap: int = TRANSCRIPT_CAP) -> Tail:
    """The newest turn's state, read back from the end to the previous turn's start or at most `cap` bytes.
    EMPTY_TAIL when the transcript can't be read."""
    turn_start = oldest = final_at = pending = step = prev_step = None
    final_text = ""
    in_previous = False  # walked past the newest turn's start
    answered: set[str] = set()  # tool_use ids with a result, which is always newer than the call
    started: dict[str, float] = {}  # tool_use id -> when it began running, also newer than the call
    try:
        for line in _lines_back(path, cap):
            entry = _main_entry(line)
            if entry and entry.get("type") == "call-started":
                tool_id, at = entry.get("toolUseId"), _epoch(entry.get("timestamp"))
                if isinstance(tool_id, str) and at is not None:
                    started.setdefault(tool_id, at)
                continue
            if not entry or entry.get("type") not in ("user", "assistant"):
                continue
            at = _epoch(entry.get("timestamp"))
            if at is not None:
                oldest = at if oldest is None else min(oldest, at)
            message = entry.get("message")
            content = message.get("content") if isinstance(message, dict) else None
            blocks = [b for b in content if isinstance(b, dict)] if isinstance(content, list) else []
            if entry["type"] == "user":
                answered.update(i for b in blocks
                                if b.get("type") == "tool_result" and isinstance(i := b.get("tool_use_id"), str))
                if _starts_turn(entry, content):
                    if in_previous:
                        break
                    turn_start, in_previous = at, True
                continue
            text = content if isinstance(content, str) else _joined_text(blocks)
            latest = next((b for b in reversed(breadcrumbs(text)) if not b.held), None)
            if in_previous:
                prev_step = prev_step or latest
                continue
            step = step or latest
            if text.strip() and not final_text:
                final_text, final_at = text, at
            for block in reversed(blocks):
                if pending or block.get("type") != "tool_use":
                    continue
                tool_id = block.get("id")
                if isinstance(tool_id, str) and tool_id not in answered:
                    # `at` may be None here: settled below, once the final text's time is known.
                    pending = PendingTool(str(block.get("name") or "?"), _tool_target(block.get("input")), at,
                                          started.get(tool_id))
    except (OSError, ValueError, RecursionError):
        return EMPTY_TAIL
    if pending and pending.at is None:
        # A call with no readable time: the turn's closing text is the nearest; with neither, it can't be placed.
        pending = pending._replace(at=final_at) if final_at is not None else None
    return Tail(turn_start, oldest, final_at, final_text, pending, step, final_hold(final_text), prev_step,
                bool(final_text))


# --- claude -p --output-format json -------------------------------------------------------------------------------


def print_result_text(stdout: str) -> str | None:
    """The model's text from a `claude -p --output-format json` run: the `result` of the last line that is a JSON
    object with that key (warnings may surround it). None when there's no such line, `result` isn't text, or
    `is_error` is set (an expired sign-in or an API error can exit 0 with the message as `result`)."""
    for line in reversed(stdout.splitlines()):
        try:
            envelope = json.loads(line)
        except (ValueError, RecursionError):
            continue
        if isinstance(envelope, dict) and "result" in envelope:
            result = envelope["result"]
            return result if isinstance(result, str) and not envelope.get("is_error") else None
    return None


# --- the hook contract --------------------------------------------------------------------------------------------

STOP_WAKE_EXIT = 2  # a Stop hook (asyncRewake) that exits 2 hands its stderr to the session as its next input
WAKE_RE = re.compile(r"\[fluffle\] \d+ new fluffle messages? ")  # fluffled's courier wake line (daemon.wake_text)


def is_wake(prompt) -> bool:
    """Whether a prompt carries fluffled's courier wake line."""
    return isinstance(prompt, str) and WAKE_RE.search(prompt) is not None


def hook_session_id(payload) -> str | None:
    """The session id from a hook's stdin payload, or None when the payload isn't one."""
    if isinstance(payload, dict) and isinstance(payload.get("session_id"), str) and payload["session_id"]:
        return payload["session_id"]
    return None


def hook_context_output(payload, text: str, default_event: str = "PostToolUse") -> str:
    """The stdout JSON that adds `text` to the session's context from a PostToolUse/UserPromptSubmit hook."""
    event = payload.get("hook_event_name") if isinstance(payload, dict) else None
    return json.dumps({"hookSpecificOutput": {
        "hookEventName": event if isinstance(event, str) else default_event,
        "additionalContext": text}})


# --- held records ---------------------------------------------------------------------------------------------------

_HELD_SID_RE = re.compile(r"[A-Za-z0-9-]+")


def held_dir(env=None) -> Path:
    """Where bin/fluffle-hook records sessions held on an input-needing notification: $FLUFFLE_HELD_DIR, else
    ~/.local/state/fluffle/held. Not created here."""
    env = os.environ if env is None else env
    return Path(env.get("FLUFFLE_HELD_DIR") or Path.home() / ".local" / "state" / "fluffle" / "held")


def read_held(sid: str, env=None) -> float | None:
    """When session `sid` was last held on an input-needing notification (epoch seconds), or None when it has no
    readable record (or `sid` isn't a plain id)."""
    if not _HELD_SID_RE.fullmatch(sid):
        return None
    try:
        with open(held_dir(env) / sid, "rb") as f:
            return float(f.readline())
    except (OSError, ValueError):
        return None


# --- version --------------------------------------------------------------------------------------------------------

_VERSION_RE = re.compile(r"^(\d+)\.(\d+)\.(\d+)\b")


def parse_version(text: str) -> tuple[int, int, int] | None:
    m = _VERSION_RE.match(text.strip())
    return (int(m[1]), int(m[2]), int(m[3])) if m else None


def claude_version(run: Callable = subprocess.run) -> str | None:
    """`claude --version`'s X.Y.Z, or None when it can't be read."""
    try:
        out = run(["claude", "--version"], capture_output=True, text=True, timeout=15).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    v = parse_version(out or "")
    return ".".join(map(str, v)) if v else None


def version_note(version: str | None) -> tuple[str, str]:
    """(status, detail) for doctor: ok for the tested minor line, warn for another, skip when unknown."""
    if version is None:
        return "skip", "could not read `claude --version`"
    got, tested = parse_version(version), parse_version(TESTED_WITH)
    if got is None or tested is None:
        return "skip", f"unrecognised version {version!r}"
    if got[:2] == tested[:2]:
        return "ok", f"{version} (tested with {TESTED_WITH})"
    return "warn", (f"{version}, but the internals glance and fluffle rely on were checked against {TESTED_WITH}; "
                    "if sessions, trust or the hooks misbehave, see fluffle.compat")
