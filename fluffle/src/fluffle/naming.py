"""Fluffle member names: normalization and the default name for a session."""
import os
import re
import subprocess
from collections.abc import Iterable

from fluffle.framing import inline

NAME_MAX = 40
# fluffle_send(to="fluffle") means everyone; no member may pass as the operator
# (daemon.OPERATOR_SENDER), the Big Bun (#13), or "you" (the CLI's label for the operator).
# The names from before the rename stay reserved, so no member can pass as the
# old broadcast address or the old Big Bun.
RESERVED_NAMES = ("fluffle", "operator", "big-bun", "bigbun", "you", "crew", "big-dog", "bigdog")
# What members may write in fluffle_send(to=...) to reach the Big Bun.
BIGBUN_NAMES = ("big bun", "big-bun", "bigbun")
# The sender recorded on messages the Big Bun writes into a fluffle (#14).
BIGBUN_SENDER = "Big Bun"
GIT_TIMEOUT = 2.0


def _fold(name: str) -> str:
    """`name` lowercased without '.', '_' or '-', so lookalikes compare equal."""
    return re.sub(r"[._-]", "", name.lower())


_RESERVED_FOLDED = frozenset(_fold(n) for n in RESERVED_NAMES)


def is_reserved(name: str) -> bool:
    """A member name that reads as a reserved one (`big_bun`, `Op.erator`, ...)."""
    return _fold(name) in _RESERVED_FOLDED


def is_bigbun(sid: str, bigbun_sid: str | None, past: Iterable[str] = ()) -> bool:
    """Is `sid` the Big Bun for naming: the sender id its messages carry, its
    session, or any session that was the Big Bun before (`past`). Naming only:
    authorization checks the current session alone."""
    if not sid:
        return False
    return sid == BIGBUN_SENDER or sid == bigbun_sid or sid in past


def decided_tag(decided_by: str | None) -> str:
    """"by Big Bun" for a decision the Big Bun made (#15), else ""."""
    return "by Big Bun" if decided_by == BIGBUN_SENDER else ""


def find_fluffle(fluffles: list[tuple[int, str]], ref: str, *, shown: str | None = None) -> int:
    """The id of the fluffle `ref` names: `#<id>` (`#` and ASCII digits only) or a
    case-insensitive name; any other ref, `#frontend` included, is a name. A
    name with no exact match is matched again as framing.inline shows it, so a
    fluffle `ops [nightly]` answers to `ops nightly`. Raises ValueError with the
    message to show; `shown` (a cleaned form of `ref`) replaces it in every
    message."""
    shown = ref if shown is None else shown
    if re.fullmatch(r"#[0-9]+", ref):
        want = int(ref[1:])
        found = [cid for cid, _ in fluffles if cid == want]
    else:
        found = [cid for cid, name in fluffles if name.lower() == ref.lower()]
        if not found:
            cleaned = inline(ref).lower()
            found = [cid for cid, name in fluffles if inline(name).lower() == cleaned]
    if not found:
        raise ValueError(f"no fluffle named {shown}")
    if len(found) > 1:
        ids = ", ".join(f"#{cid}" for cid in found)
        raise ValueError(f"several fluffles are named {shown}: use one of {ids}")
    return found[0]


def normalize_name(raw: str) -> str:
    """A member name safe to show in a delivery header: [A-Za-z0-9._@-] only,
    runs of anything else become one '-', no '-' at either end, at most
    NAME_MAX characters."""
    name = re.sub(r"[^A-Za-z0-9._@-]+", "-", raw)
    name = re.sub(r"-{2,}", "-", name).strip("-")
    return name[:NAME_MAX].strip("-")


def git_branch(cwd: str, timeout: float = GIT_TIMEOUT) -> str | None:
    """The branch checked out at `cwd`, or None (not a repo, detached HEAD,
    no git, missing directory, or too slow). Blocks: call it off the UI loop."""
    if not cwd:
        return None
    try:
        out = subprocess.run(["git", "-C", cwd, "symbolic-ref", "--short", "-q", "HEAD"],
                             capture_output=True, text=True, timeout=timeout,
                             stdin=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError):
        return None
    branch = out.stdout.strip()
    return branch if out.returncode == 0 and branch else None


def default_name(session: dict, branch: str | None) -> str:
    """`<dir>@<branch>` from the session's cwd and git branch; the directory
    alone outside a repo; else the `claude agents` name. Normalized."""
    base = os.path.basename(str(session.get("cwd") or "").rstrip("/"))
    if base and branch:
        name = normalize_name(f"{base}@{branch}")
    else:
        name = normalize_name(base)
    return name or normalize_name(str(session.get("name") or ""))
