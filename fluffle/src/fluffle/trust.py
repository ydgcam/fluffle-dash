"""Pre-trust a directory for Claude Code's workspace-trust dialog.

Claude Code records an accepted trust dialog as
``projects["<path>"].hasTrustDialogAccepted = true`` in ``~/.claude.json``,
where ``<path>`` is the git repository root (a worktree uses its main
checkout's root), or the folder itself outside a repository. Trust on a
folder covers its subfolders but not a git repository nested inside it.
See https://code.claude.com/docs/en/permissions.md (workspace trust).

``pretrust`` writes that flag for one directory so a session launched there
starts without the dialog, and only when:

- the trust key is at or under one of the allowed roots (by default the roots
  of the launch modes that allow it, fluffle.modes; none when no modes are
  configured) and is not the home directory, whose trust is never persisted;
- the entry is not already recorded as false (the operator saw the dialog
  and did not accept it; that is left alone).

Any other outcome writes nothing, and the session shows the dialog as usual.

Running Claude Code sessions rewrite ~/.claude.json from memory, and there is
no documented lock. So the write is: take our own lock (serializing spawn and
glance), re-read the file, change only the one flag, write a temp file in the
same directory and rename it over the original, but only if the file has not
changed since it was read. Then read back to confirm, and retry when another
writer got in between.
"""
import argparse
import fcntl
import json
import os
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path

from . import modes, paths

FLAG = "hasTrustDialogAccepted"
RETRIES = 3

ALREADY = "already"            # trusted: the key's entry, or an ancestor's for a non-repo dir
ADDED = "added"                # we wrote the flag and read it back
WOULD_ADD = "would_add"        # dry run: allowed, not written
DECLINED = "declined"          # the entry says false: left alone
OUTSIDE_ROOTS = "outside_roots"
HOME = "home"
UNEXPECTED_SHAPE = "unexpected_shape"  # the file is not what we expect: nothing written
ERROR = "error"

OK_STATUSES = (ALREADY, ADDED, WOULD_ADD)


@dataclass(frozen=True)
class TrustResult:
    status: str
    key: str | None
    detail: str = ""

    @property
    def ok(self) -> bool:
        return self.status in OK_STATUSES


def default_roots() -> tuple[Path, ...]:
    """The trust roots of the configured launch modes; () without a modes file."""
    return modes.load().trust_roots()


def claude_json_path() -> Path:
    return Path.home() / ".claude.json"


def lock_path() -> Path:
    """Serializes fluffle spawn and glance launch; in fluffle's private state dir."""
    return paths.state_dir() / "claude-json.lock"


def _git(d: Path, *args: str) -> str | None:
    try:
        r = subprocess.run(["git", "-C", str(d), *args], capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return r.stdout.strip() if r.returncode == 0 and r.stdout.strip() else None


def trust_key(d: Path) -> tuple[Path, bool]:
    """The path Claude Code keys trust on for directory d, and whether it is a repo root.

    In a worktree the key is the main checkout's root (the parent of the shared
    .git directory). In a submodule, whose git dir lives inside the
    superproject's .git/modules, the key is the submodule's own top level.
    """
    d = d.resolve()
    common = _git(d, "rev-parse", "--path-format=absolute", "--git-common-dir")
    if common is None:
        return d, False
    common_dir = Path(common).resolve()
    if common_dir.name == ".git":
        return common_dir.parent, True
    top = _git(d, "rev-parse", "--show-toplevel")
    if top is None:
        return d, False
    return Path(top).resolve(), True


def _under(p: Path, root: Path) -> bool:
    return p == root or root in p.parents


def _stamp(path: Path) -> tuple[int, int, int]:
    st = path.stat()
    return st.st_ino, st.st_mtime_ns, st.st_size


def _read(path: Path) -> dict | None:
    """The parsed file, or None when it is not a JSON object with a projects object."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or not isinstance(data.get("projects"), dict):
        return None
    return data


def _flag(data: dict, key: str):
    entry = data["projects"].get(key)
    return entry.get(FLAG) if isinstance(entry, dict) else None


def _inherited(data: dict, key: Path, home: Path) -> bool:
    """A trusted ancestor covers a non-repo dir (home's entry never counts)."""
    return any(p != home and _flag(data, str(p)) is True for p in key.parents)


def _replace_if_unchanged(path: Path, data: dict, stamp: tuple[int, int, int]) -> bool:
    """Write data over path atomically, unless path changed since stamp was taken."""
    mode = path.stat().st_mode & 0o777
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.fluffle-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2, ensure_ascii=False)
            f.flush()
            os.fchmod(f.fileno(), mode)
            os.fsync(f.fileno())
        if _stamp(path) != stamp:
            return False
        os.replace(tmp, path)
        tmp = None
        return True
    finally:
        if tmp is not None:
            os.unlink(tmp)


def pretrust(
    directory,
    roots=None,
    *,
    dry_run: bool = False,
    claude_json: Path | None = None,
    lock: Path | None = None,
    retries: int = RETRIES,
    settle: float = 0.2,
) -> TrustResult:
    """Make sure a Claude Code session started in directory skips the trust dialog, if allowed.

    roots: directories the key must be at or under; None means the modes' trust roots (default_roots).
    settle: seconds to wait before reading back, scaled by the attempt number.
    """
    d = Path(directory).expanduser()
    if not d.is_dir():
        return TrustResult(ERROR, None, f"not a directory: {d}")
    home = Path.home().resolve()
    key, is_repo = trust_key(d)
    k = str(key)
    if key == home:
        return TrustResult(HOME, k, "home trust is session-only; it cannot be recorded")
    allowed = [Path(r).expanduser().resolve() for r in (default_roots() if roots is None else roots)]
    if not any(_under(key, r) for r in allowed):
        return TrustResult(OUTSIDE_ROOTS, k)

    path = claude_json or claude_json_path()
    lock = lock or lock_path()
    lock.parent.mkdir(parents=True, exist_ok=True)
    with open(lock, "a") as lf:
        fcntl.flock(lf, fcntl.LOCK_EX)
        wrote = False
        for attempt in range(1, retries + 1):
            try:
                stamp = _stamp(path)
            except OSError as e:
                return TrustResult(ERROR, k, f"cannot read {path}: {e}")
            data = _read(path)
            if data is None:
                return TrustResult(UNEXPECTED_SHAPE, k, f"{path} is not a JSON object with a projects object")
            entry = data["projects"].get(k)
            if entry is not None and not isinstance(entry, dict):
                return TrustResult(UNEXPECTED_SHAPE, k, f"projects entry for {k} is not an object")
            flag = _flag(data, k)
            if flag is True:
                return TrustResult(ADDED if wrote else ALREADY, k)
            if not is_repo and _inherited(data, key, home):
                return TrustResult(ALREADY, k, "covered by a trusted parent")
            if flag is False:
                return TrustResult(DECLINED, k, "the trust dialog was not accepted here; left as is")
            if dry_run:
                return TrustResult(WOULD_ADD, k)
            data["projects"][k] = {**(entry or {}), FLAG: True}
            try:
                wrote = _replace_if_unchanged(path, data, stamp) or wrote
            except OSError as e:
                return TrustResult(ERROR, k, f"cannot write {path}: {e}")
            time.sleep(settle * attempt)
        if wrote and _flag(_read(path) or {"projects": {}}, k) is True:
            return TrustResult(ADDED, k)
        return TrustResult(ERROR, k, f"another writer kept replacing {path}; gave up after {retries} tries")


def main(argv=None, *, stdout=None) -> int:
    stdout = stdout or sys.stdout
    p = argparse.ArgumentParser(
        prog="fluffle trust",
        description="Record Claude Code workspace trust for one directory under a launch mode's root "
                    "(see fluffle.modes), so a session started there skips the trust dialog.",
    )
    p.add_argument("dir")
    p.add_argument("--dry-run", action="store_true", help="report what would happen; write nothing")
    try:
        args = p.parse_args(argv)
    except SystemExit as e:
        return 2 if e.code else 0
    r = pretrust(args.dir, dry_run=args.dry_run)
    line = f"{r.status} {r.key or '-'}"
    stdout.write(f"{line}: {r.detail}\n" if r.detail else f"{line}\n")
    return 0 if r.ok else 1


if __name__ == "__main__":
    sys.exit(main())
