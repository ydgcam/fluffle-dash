"""Live sessions in no fluffle: who they are, what each has been working on (its digest) and the tags code alone can
give it. Read-only: nothing here writes, signals or messages a session. Digest text is untrusted data."""
import os
import re
import subprocess
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from fluffle import compat, naming

STRUCTURAL_WEIGHTS = {"repo": 3.0, "ticket": 3.0, "branch": 2.0, "dir": 1.0, "path": 1.0}
TICKET_RE = re.compile(r"\b[A-Z][A-Z0-9]+-\d+\b")
# Standards, algorithms and the like that are written like ticket keys (UTF-8, RFC-2119).
NOT_TICKET_PREFIXES = frozenset({"UTF", "ISO", "SHA", "RFC", "PEP", "GPT", "CVE", "TLS", "SSL", "HTTP", "MD", "AES",
                                 "RSA", "IPV", "UTC", "GMT", "ES", "ECMA", "IEEE", "PR"})
PATH_DIRS_MAX = 8


@dataclass(frozen=True)
class View:
    """Fluffle membership and the live sessions, from either of the daemon's two replies."""
    fluffles: list[dict]  # id, name
    members: list[dict]  # fluffle_id, session_id, name, cwd
    sessions: list[dict]  # compat-normalized rows with a pid
    removed: frozenset[tuple[int, str]]  # (fluffle_id, session_id) of members removed from a fluffle
    bigbun: str | None


def _view(payload: dict, members: list[tuple[int, dict]]) -> View:
    return View(
        fluffles=[{"id": c.get("id"), "name": c.get("name")} for c in payload.get("fluffles", [])],
        members=[{"fluffle_id": fid, "session_id": m.get("session_id"), "name": m.get("name"), "cwd": m.get("cwd")}
                 for fid, m in members],
        sessions=[r for r in payload.get("sessions", []) if r.get("pid")],
        removed=frozenset((r["fluffle_id"], r["session_id"]) for r in payload.get("removed", [])),
        bigbun=payload.get("bigbun"),
    )


def view_from_state(st: dict) -> View:
    """The View in a `state` reply."""
    return _view(st, [(m.get("fluffle_id"), m) for m in st.get("members", [])])


def view_from_overview(ov: dict) -> View:
    """The View in a `bigbun_overview` reply, which nests members under their fluffle."""
    return _view(ov, [(c.get("id"), m) for c in ov.get("fluffles", []) for m in c.get("members", [])])


def orphan_sessions(view: View) -> list[dict]:
    """Running sessions that are in no fluffle and aren't the Big Bun, oldest first."""
    taken = {m["session_id"] for m in view.members} | {view.bigbun}
    loose = [r for r in view.sessions if r.get("pid") and r.get("sessionId") not in taken]
    return sorted(loose, key=lambda r: r.get("startedAt") or 0.0)


@dataclass(frozen=True)
class Digest:
    sid: str
    name: str
    cwd: str
    status: str
    repo: str | None  # the repo root's basename; a worktree's is its main repo's
    branch: str | None
    prompts: tuple[str, ...]  # the human's first prompts, oldest first
    actions: tuple[str, ...]  # recent tool calls, newest first
    paths: tuple[str, ...]  # top-level repo dirs worked in, most frequent first
    tickets: tuple[str, ...]


def repo_root(cwd: str) -> str | None:
    """The root of the repo `cwd` is in (the main one, from a worktree), or None. Blocks: call it off the UI loop."""
    if not cwd:
        return None
    try:
        out = subprocess.run(["git", "-C", cwd, "rev-parse", "--path-format=absolute", "--git-common-dir"],
                             capture_output=True, text=True, timeout=naming.GIT_TIMEOUT, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError, ValueError):  # ValueError: a NUL in cwd, or undecodable output
        return None
    common = out.stdout.strip()
    return common.removesuffix("/.git") if out.returncode == 0 and common else None


def _checkout_of(path: Path, repo: Path) -> Path | None:
    """The checkout of `repo` holding `path`: the repo itself or one of its worktrees, wherever that is."""
    for folder in (path, *path.parents):
        if folder == repo:
            return folder
        link = folder / ".git"  # in a worktree, a file: "gitdir: <repo>/.git/worktrees/<name>"
        try:
            if link.is_file():
                gitdir = link.read_text(errors="replace").removeprefix("gitdir:").strip()
                if Path(os.path.realpath(folder / gitdir)).parent == repo / ".git" / "worktrees":
                    return folder
        except (OSError, ValueError):
            continue  # can't tell what this is: keep looking further up
    return None


def _top_dir(path: Path, repo: Path) -> str | None:
    """The top-level directory of a checkout of `repo` that `path` falls in, or None. `.claude` never counts: it
    holds Claude Code's own files, and the worktrees under it that are gone can't be told apart from it."""
    checkout = _checkout_of(path, repo)
    if checkout is None:
        return None
    parts = path.relative_to(checkout).parts
    if not parts or parts[0] == ".claude":
        return None
    return parts[0] if len(parts) > 1 or path.is_dir() else None  # a file at the root is in no directory


def _top_dirs(paths: tuple[str, ...], root: str) -> tuple[str, ...]:
    """The top-level directories of `root`'s checkouts that `paths` fall in, the most frequent first."""
    repo = Path(os.path.realpath(root))
    dirs: Counter[str] = Counter()
    for raw in paths:
        try:
            name = _top_dir(Path(os.path.realpath(raw)), repo)
        except (OSError, ValueError):  # one odd path (a NUL byte, say) loses only itself
            continue
        if name:
            dirs[name] += 1
    return tuple(name for name, _ in dirs.most_common(PATH_DIRS_MAX))


def _ticket_keys(text: str) -> list[str]:
    return [k for k in TICKET_RE.findall(text) if k.split("-")[0] not in NOT_TICKET_PREFIXES]


def _safe(read: Callable, default):
    """`read()`, or `default` on any failure: a digest loses a field rather than raising."""
    try:
        return read()
    except Exception:
        return default


def digest(session: dict, *, git_root: Callable[[str], str | None] = repo_root,
           branch: Callable[[str], str | None] = naming.git_branch, env=None) -> Digest:
    """What `session` (a listing row) is working on. Never raises. Blocks: call it off the UI loop."""
    sid, name, cwd = (str(session.get(k) or "") for k in ("sessionId", "name", "cwd"))
    transcript = _safe(lambda: compat.transcript_path(sid, env), None)
    root = _safe(lambda: git_root(cwd), None)
    head = _safe(lambda: branch(cwd), None)
    prompts, actions, touched, paths = (), (), (), ()
    if transcript:
        prompts = _safe(lambda: tuple(compat.first_prompts(transcript)), ())
        actions = _safe(lambda: tuple(compat.recent_actions(transcript)), ())
        touched = _safe(lambda: compat.work_trail(transcript).paths, ())
        if root:
            paths = _safe(lambda: _top_dirs(touched, root), ())
    tickets = dict.fromkeys(t for text in (head or "", name, *prompts, *touched) for t in _ticket_keys(text))
    return Digest(sid=sid, name=name, cwd=cwd, status=str(session.get("activity") or session.get("status") or ""),
                  repo=os.path.basename(root) if root else None, branch=head, prompts=prompts, actions=actions,
                  paths=paths, tickets=tuple(tickets))


def structural_tags(d: Digest, home: str | None = None) -> dict[str, float]:
    """`d`'s `<kind>:<value>` tags and their weights. The home directory and its direct children say nothing about
    the work, so they give no `dir:` tag."""
    home = os.path.normpath(home or str(Path.home()))
    cwd = os.path.normpath(d.cwd) if d.cwd else ""
    generic = cwd == home or os.path.dirname(cwd) == home
    found = [("repo", d.repo), ("branch", d.branch), ("dir", "" if generic else os.path.basename(cwd)),
             *(("ticket", t) for t in d.tickets), *(("path", p) for p in d.paths)]
    tags = {}
    for kind, raw in found:
        value = naming.normalize_name((raw or "").lower())
        if value:
            tags[f"{kind}:{value}"] = STRUCTURAL_WEIGHTS[kind]
    return tags
