"""Where a session works now: its checkout, that checkout's live branch, and the ticket key the session is on.

The single answer for glance (session-to-ticket links, worktree counts) and fluffle (orphan digests, the
switchboard's branch column). Evidence comes from the session's transcript tail and its subagents' transcripts
(see fluffle.compat for the transcript format); checkouts and branches come from the `.git` files on disk, with no
subprocess, so a caller can re-resolve on every refresh and see a branch switch at once.

Why not the launch directory: every ticket session is launched in its repo's main clone, which sits for days on some
other ticket's branch, and Claude Code resets the shell's `cd` to the launch directory. A session's tool calls and
its subagents' edits say where it works; the ticket it was started for says what it works on.
"""

import json
import os
import re
import shlex
import stat
import threading
from pathlib import Path
from typing import Literal, NamedTuple

from fluffle import compat

# --- ticket keys ----------------------------------------------------------------------------------------------------

TICKET_KEY_RE = re.compile(r"\b[A-Z][A-Z0-9]+-\d+\b")
# Standards, algorithms and the like that are written like ticket keys (UTF-8, RFC-2119, PSR-12).
NOT_TICKET_PREFIXES = frozenset({"UTF", "ISO", "SHA", "RFC", "PEP", "GPT", "CVE", "TLS", "SSL", "HTTP", "MD", "AES",
                                 "RSA", "IPV", "UTC", "GMT", "ES", "ECMA", "IEEE", "PR", "PSR"})
_BRANCH_KEY_RE = re.compile(r"(?<![A-Za-z0-9])([A-Za-z][A-Za-z0-9]*-\d+)(?![0-9])")
_ARGS_RE = re.compile(r"<command-args>(.*?)</command-args>", re.DOTALL)


def ticket_keys(text: str) -> list[str]:
    """The ticket keys in `text`, in order, without standards like UTF-8 or PSR-12."""
    return [k for k in TICKET_KEY_RE.findall(text or "") if k.split("-")[0] not in NOT_TICKET_PREFIXES]


def key_in_branch(branch: str | None) -> str | None:
    """The first ticket-shaped token in a branch name, upper-cased, that isn't a standard (`fix/utf-8`), or None.

    A version-like name ("v1-2") reads as a key too; that is harmless, since no PR or review matches it.
    """
    for match in _BRANCH_KEY_RE.finditer(branch or ""):
        key = match.group(1).upper()
        if key.split("-")[0] not in NOT_TICKET_PREFIXES:
            return key
    return None


def branch_key(branch: str | None, declared: str | None = None) -> str | None:
    """The ticket key a branch carries: `declared` when the branch names it anywhere as a whole token
    (`node-20-ABC-5` with ABC-5 declared), else key_in_branch's first key."""
    if branch and declared and re.search(rf"(?<![A-Za-z0-9]){re.escape(declared)}(?![0-9])", branch, re.IGNORECASE):
        return declared
    return key_in_branch(branch)


# --- evidence from transcripts --------------------------------------------------------------------------------------

Kind = Literal["work", "weak", "visit"]
WORK: Kind = "work"  # strong work: edited, committed, switched, pulled, made a worktree there
WEAK: Kind = "weak"  # ran a test or build runner there: as often to inspect a checkout as to work in it
VISIT: Kind = "visit"  # read, searched, looked


class Event(NamedTuple):
    ts: str  # the transcript line's ISO timestamp ("" when it has none)
    path: str  # absolute, normalized
    kind: Kind  # WORK, WEAK or VISIT


EVENTS_BUDGET = compat.TRAIL_CAP  # bytes of user/assistant lines read back before older evidence stops counting
SUBAGENT_FILES = 20  # the newest subagent transcripts read
_EDIT_TOOLS = frozenset({"Edit", "Write", "MultiEdit", "NotebookEdit"})
_READ_TOOLS = frozenset({"Read", "Grep", "Glob"})
_GIT_WORK = frozenset({"add", "commit", "checkout", "switch", "merge", "rebase", "reset", "restore", "rm", "mv",
                       "cherry-pick", "revert", "am", "apply", "pull"})
_STASH_READS = frozenset({"list", "show"})  # every other `git stash` (bare, push, pop, apply, drop, -u) changes the tree
_GIT_OPTS_WITH_ARG = frozenset({"-c", "--git-dir", "--work-tree", "--namespace", "--config-env", "--super-prefix"})
_WORKTREE_ADD_OPTS_WITH_ARG = frozenset({"-b", "-B", "--reason"})
_RUNNERS = frozenset({"pytest", "npm", "npx", "pnpm", "yarn", "composer", "php", "phpunit", "make", "uv", "cargo",
                      "bats", "go"})
_PUNCTUATION = "();<>|&\n"
_ASSIGNMENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
# A heredoc's body (from the line after `<<WORD` through the line holding only WORD) is data, not commands.
_HEREDOC_RE = re.compile(r"(<<-?[ \t]*(['\"]?)(\w+)\2[^\n]*)\n.*?^[ \t]*\3[ \t]*$", re.DOTALL | re.MULTILINE)
_COMMENT_LINE_RE = re.compile(r"^[ \t]*#.*$", re.MULTILINE)


def _resolve_dir(target: str, base: str | None, home: str | None) -> str | None:
    """`target` (absolute, `~`, or relative to `base`) as a normalized absolute path; None when it can't be told."""
    if not target or target == "-" or "$" in target or "`" in target:
        return None
    if target == "~" or target.startswith("~/"):
        target = (home or os.path.expanduser("~")) + target[1:]
    elif not target.startswith("/"):
        if not base:
            return None
        target = os.path.join(base, target)
    return os.path.normpath(target)


def _words(command: str) -> list[str]:
    """`command` split into shell words; runs of `();<>|&` and newlines are their own words. Raises ValueError."""
    command = _COMMENT_LINE_RE.sub("", _HEREDOC_RE.sub(r"\1", command).replace("\\\n", " "))
    lex = shlex.shlex(command, posix=True, punctuation_chars=_PUNCTUATION)
    lex.whitespace = " \t\r"  # a newline ends a command, like `;`
    lex.whitespace_split = True
    lex.commenters = ""  # `#` inside a word (a URL fragment) isn't a comment; comment lines are gone already
    return list(lex)


def _segments(words: list[str]) -> list[list[str]]:
    """The simple commands in `words`: split at operators and redirections, leading `VAR=value`s dropped."""
    out: list[list[str]] = [[]]
    for word in words:
        if word and all(c in _PUNCTUATION for c in word):
            out.append([])
        elif out[-1] or not _ASSIGNMENT_RE.match(word):
            out[-1].append(word)
    return [seg for seg in out if seg]


def _worktree_add_path(args: list[str]) -> str | None:
    skip = False
    for word in args:
        if skip:
            skip = False
        elif word in _WORKTREE_ADD_OPTS_WITH_ARG:
            skip = True
        elif not word.startswith("-"):
            return word
    return None


def _git_events(args: list[str], here: str | None, home: str | None) -> list[tuple[Kind, str]]:
    """What one `git …` does: work or a visit at its target (`-C X`, chained, else `here`)."""
    target, i = here, 0
    while i < len(args) and args[i].startswith("-"):
        if args[i] == "-C" and i + 1 < len(args):
            target = _resolve_dir(args[i + 1], target, home)
            i += 2
        elif args[i] in _GIT_OPTS_WITH_ARG:
            i += 2
        else:
            i += 1
    if i >= len(args) or target is None:
        return []
    verb, rest = args[i], args[i + 1:]
    if verb == "worktree" and rest[:1] == ["add"]:
        path = _worktree_add_path(rest[1:])
        where = _resolve_dir(path, target, home) if path else None
        return [(WORK, where)] if where else []
    if verb == "stash":
        sub = next((w for w in rest if not w.startswith("-")), None)
        return [(VISIT if sub in _STASH_READS else WORK, target)]
    return [(WORK if verb in _GIT_WORK else VISIT, target)]


def bash_events(command: str, here: str | None, home: str | None = None) -> list[tuple[Kind, str]]:
    """What a Bash command shows about where the session works, in order, as (kind, absolute path).

    `here` starts at the line's cwd and follows each `cd`/`pushd` (a move is a visit; a target that needs the shell,
    like `$VAR` or `-`, forgets `here`). `git` is work at its target for mutating verbs (`stash` but not `stash
    list|show`) and `worktree add` (at the new path), else a visit (`push` included: it doesn't change the tree); a
    test or build runner is weak work at `here`. Unparsable commands give nothing.
    """
    try:
        words = _words(command)
    except ValueError:
        return []
    out: list[tuple[Kind, str]] = []
    for seg in _segments(words):
        cmd = os.path.basename(seg[0])
        if cmd in ("cd", "pushd"):
            args = [w for w in seg[1:] if w == "-" or not w.startswith("-")]
            here = _resolve_dir(args[0] if args else "~", here, home)
            if here:
                out.append((VISIT, here))
        elif cmd == "git":
            out += _git_events(seg[1:], here, home)
        elif cmd in _RUNNERS and here:
            out.append((WEAK, here))
    return out


def _line_events(entry: dict, here: str | None, home: str | None) -> list[tuple[Kind, str]]:
    """What an assistant line's tool calls show, in call order."""
    message = entry.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    if entry.get("type") != "assistant" or not isinstance(content, list):
        return []
    out: list[tuple[Kind, str]] = []
    for block in content:
        if not isinstance(block, dict) or block.get("type") != "tool_use" or not isinstance(block.get("input"), dict):
            continue
        name, args = block.get("name"), block["input"]
        if name in _EDIT_TOOLS or name in _READ_TOOLS:
            kind = WORK if name in _EDIT_TOOLS else VISIT
            out += [(kind, os.path.normpath(v)) for k in compat._PATH_ARGS
                    if isinstance(v := args.get(k), str) and v.startswith("/")]
        elif name == "Bash" and isinstance(args.get("command"), str):
            out += bash_events(args["command"], here, home)
    return out


def _ignored(path: str, config: str) -> bool:
    """Paths that say nothing about the session's work: dependencies and Claude's own files (plugin caches are git
    clones). A checkout's `.claude/` is checked in resolve, once the checkout is known."""
    return "node_modules" in path.split(os.sep) or path == config or path.startswith(config.rstrip(os.sep) + os.sep)


def _scan(path: Path, home: str | None, config: str, cap: int, budget: int, main: bool) -> list[Event]:
    """One transcript's events, newest first. `main`: the session's own transcript (skip sidechain lines, count shell
    moves as visits); else a subagent's (work only)."""
    out: list[Event] = []
    newer: tuple[str, str] | None = None  # (cwd, ts) of the newer main-thread line just read
    spent = 0
    try:
        for line in compat._lines_back(path, cap):
            try:
                entry = json.loads(line)
            except ValueError:
                continue
            if not isinstance(entry, dict) or (main and entry.get("isSidechain") is True):
                continue
            if entry.get("type") in ("user", "assistant"):  # attachments and api-request-* lines are free
                spent += len(line) + 1
                if spent > budget:
                    break
            ts = entry.get("timestamp") if isinstance(entry.get("timestamp"), str) else ""
            here = entry.get("cwd") if isinstance(entry.get("cwd"), str) and entry["cwd"].startswith("/") else None
            if main and here:
                if newer is not None and here != newer[0] and not _ignored(newer[0], config):
                    out.append(Event(newer[1], os.path.normpath(newer[0]), VISIT))  # the shell moved after this line
                newer = (here, ts)
            found = [Event(ts, p, k) for k, p in _line_events(entry, here, home)
                     if (main or k != VISIT) and not _ignored(p, config)]
            out += reversed(found)
    except OSError:
        return out
    return out


def events(path: Path, home: str | None = None, *, config: str | None = None, cap: int = compat.TRANSCRIPT_CAP,
           budget: int = EVENTS_BUDGET) -> list[Event]:
    """The main thread's evidence of where it works, newest first, from the transcript's tail.

    Edit/Write/MultiEdit/NotebookEdit paths are work; Read/Grep/Glob paths visits; Bash per bash_events, from the
    line's cwd; a shell move between lines is a visit. Reads back at most `cap` bytes, and stops once `budget` bytes
    of user/assistant lines are read. Paths in `node_modules/` or under the Claude config dir (`config`, default
    compat.config_dir()) are dropped. A missing file gives [].
    """
    config = config if config is not None else str(compat.config_dir())
    return _scan(Path(path), home, config, cap, budget, main=True)


def subagent_files(transcript: Path, limit: int = SUBAGENT_FILES) -> list[Path]:
    """The session's subagent transcripts (`<dir>/<sid>/subagents/agent-*.jsonl`), the newest `limit` by mtime."""
    found = []
    for p in (Path(transcript).parent / Path(transcript).stem / "subagents").glob("agent-*.jsonl"):
        try:
            found.append((p.stat().st_mtime_ns, p))
        except OSError:
            continue
    return [p for _, p in sorted(found, key=lambda x: x[0], reverse=True)[:limit]]


def subagent_events(transcript: Path, home: str | None = None, *, config: str | None = None,
                    limit: int = SUBAGENT_FILES) -> list[Event]:
    """Work events (strong and weak) from the session's newest subagent transcripts, newest first by timestamp. Their
    visits are dropped: subagents read other tickets' code a lot, but their edits and commits are the session's work."""
    config = config if config is not None else str(compat.config_dir())
    found = [e for p in subagent_files(transcript, limit)
             for e in _scan(p, home, config, compat.TRANSCRIPT_CAP, EVENTS_BUDGET, main=False)]
    return sorted(found, key=lambda e: e.ts, reverse=True)


# --- checkouts and live branch (no subprocess) ----------------------------------------------------------------------


class Checkout(NamedTuple):
    top: str  # the checkout's root (real path)
    main: str  # its repo's main clone (the same as `top` for the main clone itself)
    linked: bool  # a linked worktree (`git worktree add`), not the main clone


def _read(path: str) -> str | None:
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            return f.read(4096).strip()
    except OSError:
        return None


def _linked_gitdir(dot_git: str) -> str | None:
    """The git dir a `.git` file points at (`gitdir: G`, G relative to the file's directory), or None."""
    text = _read(dot_git)
    if not text or not text.startswith("gitdir:"):
        return None
    return os.path.normpath(os.path.join(os.path.dirname(dot_git), text[len("gitdir:"):].strip()))


def _checkout_at(top: str) -> Checkout | None:
    """The checkout rooted at `top` when `top/.git` is one, else None."""
    dot = os.path.join(top, ".git")
    try:
        mode = os.stat(dot).st_mode
    except OSError:
        return None
    if stat.S_ISDIR(mode):
        return Checkout(top, top, False)
    if not stat.S_ISREG(mode) or (gitdir := _linked_gitdir(dot)) is None:
        return None
    common = _read(os.path.join(gitdir, "commondir"))
    if common is None:  # a submodule: its git dir lives in the superproject, but it is its own main clone
        return Checkout(top, top, False)
    common = os.path.normpath(os.path.join(gitdir, common))
    main = os.path.dirname(common) if os.path.basename(common) == ".git" else common  # a bare repo names itself
    return Checkout(top, main, True)


def checkout_of(path: str) -> Checkout | None:
    """The git checkout `path` lies in (it need not exist), found by walking up to the first `.git`; None outside
    any, or for a relative path."""
    if not path or not path.startswith("/"):
        return None
    d = os.path.realpath(path)
    while True:
        if (hit := _checkout_at(d)) is not None:
            return hit
        parent = os.path.dirname(d)
        if parent == d:
            return None
        d = parent


def branch_of(top: str) -> str | None:
    """The branch checked out at `top`, read from its HEAD file now; None when detached or not a checkout."""
    dot = os.path.join(top, ".git")
    gitdir = dot if os.path.isdir(dot) else _linked_gitdir(dot) if os.path.isfile(dot) else None
    head = _read(os.path.join(gitdir, "HEAD")) if gitdir else None
    if not head or not head.startswith("ref: refs/heads/"):
        return None
    return head[len("ref: refs/heads/"):].strip() or None


# --- declared key ---------------------------------------------------------------------------------------------------

OPENING_LINES = 3  # slash-command arguments are read until this many real prompts have gone by
_OPENING_CAP = compat.TRAIL_CAP
_COMMAND_NAME = "<command-name>"


def _user_line_text(entry: dict) -> str | None:
    """A main-thread user line's text (string content or text blocks), or None for tool results and the like."""
    message = entry.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    if isinstance(content, list):
        content = "\n".join(b["text"] for b in content if isinstance(b, dict)
                            and b.get("type") == "text" and isinstance(b.get("text"), str))
    return content if isinstance(content, str) and content.strip() else None


def _opening_command_key(path: Path) -> str | None:
    """The first key in a slash command's `<command-args>` among the session's opening user lines.

    Only real prompts count toward OPENING_LINES. Lines Claude Code writes itself (isMeta skill expansions and the
    local-command caveat, `<local-command-stdout>`, system reminders, task notifications) don't count, and neither
    does a slash command whose arguments carry no key (`/model opus`, `/mcpup jira`), so a session that starts with
    a few of those still finds its `/start-ticket ABC-2`."""
    prompts = 0
    try:
        with open(path, "rb") as f:
            left = _OPENING_CAP
            while prompts < OPENING_LINES and left > 0 and (line := f.readline(left)):
                left -= len(line)
                entry = compat._main_entry(line)
                if (not entry or entry.get("type") != "user" or entry.get("isMeta")
                        or entry.get("isCompactSummary") or (text := _user_line_text(entry)) is None):
                    continue
                if _COMMAND_NAME in text:
                    for args in _ARGS_RE.findall(text):
                        if keys := ticket_keys(args):
                            return keys[0]
                elif compat._user_text(entry) is not None:
                    prompts += 1
    except (OSError, ValueError):
        return None
    return None


def declared_key(transcript: Path | None, name: str | None) -> str | None:
    """The ticket the session was started for: the first key in its first user lines' `<command-args>` (as in
    `/start-ticket ABC-2`), else in its first real prompt (pastes excluded), else in its `claude agents` name."""
    if transcript is not None:
        if key := _opening_command_key(transcript):
            return key
        for prompt in compat.first_prompts(transcript, n=1, clip_at=2000):
            if keys := ticket_keys(prompt):
                return keys[0]
    keys = ticket_keys(name or "")
    return keys[0] if keys else None


# --- resolution -----------------------------------------------------------------------------------------------------

Source = Literal["work", "declared", "visit", "shell", "launch", "none"]


class Worksite(NamedTuple):
    tree: str | None  # the checkout the session works in (real path), or None
    main: str | None  # that checkout's main clone; for a declared key with no tree, the shell/launch dir's
    branch: str | None  # the tree's live branch
    key: str | None  # the ticket key: the live branch's for work/visit/shell/launch, the declared key for declared
    source: Source  # which rule decided


NOWHERE = Worksite(None, None, None, None, "none")


class _Disk:
    """checkout_of and branch_of, each asked at most once per path during one resolve."""

    def __init__(self):
        self._checkouts: dict[str, Checkout | None] = {}
        self._branches: dict[str, str | None] = {}

    def land(self, path: str | None) -> Checkout | None:
        """The checkout `path` lies in, unless it lies in that checkout's `.claude/` (specs and notes, kept in the main
        clone for every ticket)."""
        if not path:
            return None
        if path not in self._checkouts:
            hit = checkout_of(path)
            if hit is not None:
                rel = os.path.relpath(os.path.realpath(path), hit.top)
                if rel.split(os.sep)[0] == ".claude":
                    hit = None
            self._checkouts[path] = hit
        return self._checkouts[path]

    def branch(self, top: str) -> str | None:
        if top not in self._branches:
            self._branches[top] = branch_of(top)
        return self._branches[top]

    def siblings(self, main: str) -> list[Checkout]:
        """The live linked worktrees of the main clone `main`, from `<main>/.git/worktrees/*/gitdir` (each holds the
        path of `<worktree>/.git`), the most recently moved HEAD first. Worktrees whose directory is gone are left
        out."""
        found = []
        try:
            entries = list(os.scandir(os.path.join(main, ".git", "worktrees")))
        except OSError:
            return []
        for entry in entries:
            dot = _read(os.path.join(entry.path, "gitdir"))
            if not dot:
                continue
            top = os.path.realpath(os.path.dirname(os.path.join(entry.path, dot)))
            if not os.path.isdir(top) or (co := self.land(top)) is None or co.top != top:
                continue
            try:
                moved = os.stat(os.path.join(entry.path, "HEAD")).st_mtime_ns
            except OSError:
                moved = 0
            found.append((moved, co))
        return [co for _, co in sorted(found, key=lambda x: x[0], reverse=True)]

    def key(self, co: Checkout, declared: str | None) -> str | None:
        return branch_key(self.branch(co.top), declared)

    def site(self, co: Checkout, source: Source, declared: str | None = None) -> Worksite:
        return Worksite(co.top, co.main, self.branch(co.top), self.key(co, declared), source)


def resolve(events: list[Event], declared: str | None, shell_cwd: str | None, launch_cwd: str | None) -> Worksite:
    """Where the session works, from its events (newest first; main thread and subagents merged by timestamp), its
    declared key, its shell's cwd and its launch dir. Branches are read live. First match wins:

    1. work: the newest work event (strong or weak) that lands in a checkout; the key is that checkout's branch's
       (branch_key: the declared key when the branch names it anywhere). With a declared key, only work that points
       at a ticket counts:
       - work in a checkout whose branch carries the declared key;
       - strong work in a linked worktree whose branch carries another key: the session moved on to that ticket.
       So these are skipped: work in a main clone on another key (a session started for a ticket runs tests or
       `git pull` in the main clone before it makes its worktree), work in any checkout whose branch carries no key
       (master, a detached HEAD, a review checkout on `pr-17`), and weak work (a test or build runner, often run just
       to inspect) in another ticket's worktree.
    2. declared: the declared key, in the newest checkout (from the events, then the shell and launch dirs) whose
       live branch carries it, else in a linked worktree of the shell or launch dir's repo whose branch does (the
       most recently moved HEAD), else with no tree.
    3. visit: the newest visit that lands in a linked worktree.
    4. shell, then launch: the checkout of the shell's cwd, else of the launch dir.
    """
    disk = _Disk()
    for e in events:
        if e.kind == VISIT or (co := disk.land(e.path)) is None:
            continue
        if declared:
            key = disk.key(co, declared)
            if key != declared and (key is None or not co.linked or e.kind == WEAK):
                continue
        return disk.site(co, "work", declared)
    shell, launch = disk.land(shell_cwd), disk.land(launch_cwd)
    if declared:
        candidates = [co for e in events if (co := disk.land(e.path)) is not None] + [shell, launch]
        for co in candidates:
            if co is not None and disk.key(co, declared) == declared:
                return disk.site(co, "declared", declared)
        fallback = shell or launch
        for co in disk.siblings(fallback.main) if fallback else ():
            if disk.key(co, declared) == declared:
                return disk.site(co, "declared", declared)
        return Worksite(None, fallback.main if fallback else None, None, declared, "declared")
    for e in events:
        if e.kind == VISIT and (co := disk.land(e.path)) is not None and co.linked:
            return disk.site(co, "visit")
    if shell is not None:
        return disk.site(shell, "shell")
    if launch is not None:
        return disk.site(launch, "launch")
    return NOWHERE


# --- Resolver -------------------------------------------------------------------------------------------------------

Stamp = tuple[int, int]


def _stamp(path: Path) -> Stamp | None:
    try:
        st = path.stat()
    except OSError:
        return None
    return st.st_mtime_ns, st.st_size


class _Session(NamedTuple):
    path: Path
    stamp: Stamp
    declared: str | None  # from the transcript only; the name is applied per call (it can change)
    shell: str | None
    files: tuple[Path, ...]  # the transcript and the subagent files last read


class Resolver:
    """Worksites for live sessions. Parsed events are cached per transcript file (the session's and each of its
    newest subagents') by mtime and size, so an unchanged session costs a few stats; every call re-runs resolve, so
    checkouts and branches are always read live. `tail` gives the session's transcript tail from the same kind of
    cache. Call it on every refresh; `keep` forgets sessions that are gone. Safe to share between threads (calls run
    one at a time)."""

    def __init__(self, env=None):
        self._lock = threading.Lock()
        self._env = env
        self._config = str(compat.config_dir(env))
        self._sessions: dict[str, _Session] = {}
        self._files: dict[Path, tuple[Stamp, list[Event]]] = {}
        self._tails: dict[Path, tuple[Stamp, compat.Tail]] = {}

    def _events(self, path: Path, stamp: Stamp, main: bool) -> list[Event]:
        hit = self._files.get(path)
        if hit and hit[0] == stamp:
            return hit[1]
        found = _scan(path, None, self._config, compat.TRANSCRIPT_CAP, EVENTS_BUDGET, main)
        self._files[path] = (stamp, found)
        return found

    def _transcript(self, sid: str) -> tuple[Path, Stamp] | None:
        known = self._sessions.get(sid)
        for path in ((known.path,) if known else ()) + (None,):
            path = path or compat.transcript_path(sid, self._env)
            if path is not None and (stamp := _stamp(path)) is not None:
                return path, stamp
        return None

    def __call__(self, sid: str, launch_cwd: str | None, name: str | None) -> Worksite:
        with self._lock:
            return self._resolve(sid, launch_cwd, name)

    def _resolve(self, sid: str, launch_cwd: str | None, name: str | None) -> Worksite:
        found = self._transcript(sid)
        if found is None:
            self._sessions.pop(sid, None)
            return resolve([], declared_key(None, name), None, launch_cwd)
        path, stamp = found
        s = self._sessions.get(sid)
        if s is None or s.path != path or s.stamp != stamp:
            s = _Session(path, stamp, declared_key(path, None), compat.last_cwd(path), ())
        evs = list(self._events(path, stamp, main=True))
        files = [path]
        for sub in subagent_files(path):
            if (sub_stamp := _stamp(sub)) is not None:
                evs += self._events(sub, sub_stamp, main=False)
                files.append(sub)
        self._sessions[sid] = s._replace(files=tuple(files))
        evs.sort(key=lambda e: e.ts, reverse=True)  # stable: same-second events keep their transcript order
        return resolve(evs, s.declared or declared_key(None, name), s.shell, launch_cwd)

    def tail(self, sid: str) -> compat.Tail | None:
        """compat.read_tail of the session's own transcript, re-read only when its mtime or size changed; None without
        a transcript. Subagent transcripts are never read: the tail describes the main thread's turn."""
        with self._lock:
            found = self._transcript(sid)
            if found is None:
                return None
            path, stamp = found
            hit = self._tails.get(path)
            if hit and hit[0] == stamp:
                return hit[1]
            tail = compat.read_tail(path)
            self._tails[path] = (stamp, tail)
            return tail

    def keep(self, sids: set[str]) -> None:
        """Forget sessions that are gone, and their cached files and tails."""
        with self._lock:
            self._forget(set(sids))

    def _forget(self, sids: set[str]) -> None:
        for sid in self._sessions.keys() - sids:
            del self._sessions[sid]
        live = {p for s in self._sessions.values() for p in s.files}
        for p in self._files.keys() - live:
            del self._files[p]
        for p in self._tails.keys() - live:
            del self._tails[p]
