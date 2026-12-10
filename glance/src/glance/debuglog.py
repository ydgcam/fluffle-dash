"""Opt-in traceback log (GLANCE_DEBUG=1): appended to <state dir>/debug.log with secrets redacted.

Nothing is ever written to stderr: the terminal belongs to Textual while the app runs.
"""

import os
import re
import time
import traceback
from urllib.parse import quote, urlsplit

MAX_BYTES = 1_048_576
REDACTED = "<redacted>"
_AUTH_RE = re.compile(r"(?i)authorization[^\n]*")
# Case-insensitive, and any separator (or none) after the word: "basic x", "Basic:x", b'Basic'+b'x' all go.
_BASIC_RE = re.compile(r"(?i)\bbasic\b[^\n]*")

# A literal without "/" or "@" (a repo slug, a host, a uuid) only matches as a whole token, so a short slug can't
# blank part of an ordinary word. Before it: not a token char, unless that char ends a %XX escape ("%2Frepo-a").
# After it: not a token char other than ".", so "repo-a.git" and "ws.bitbucket.io" still redact.
_BEFORE = r"(?:(?<![A-Za-z0-9._-])|(?<=%[0-9A-Fa-f]{2}))"
_AFTER = r"(?![A-Za-z0-9_-])"
_BRACED = re.compile(r"\{([^{}]+)\}")

_literals: set[str] = set()
_projects: set[str] = set()  # Jira project keys: blanked bare and as issue keys (PROJ-123)
_literal_re: re.Pattern[str] | None = None


def _forms(value: str) -> set[str]:
    """Every spelling of one configured value that may turn up in a traceback."""
    out = {value}
    if value.startswith(("http://", "https://")):
        out |= {value.rstrip("/"), value.rstrip("/") + "/"}
        try:
            host = urlsplit(value).hostname
        except ValueError:
            host = None
        if host:
            out.add(host)  # tracebacks sometimes name the host without a scheme
    braced = _BRACED.fullmatch(value)
    if braced:
        out.add(braced.group(1))  # a uuid without its braces
    out |= {quote(x, safe="") for x in list(out)}  # URL-quoted, as in a query string or a %2F-joined path
    out.discard("")
    return out


def _compile() -> None:
    global _literal_re
    # Longest first, so a value that contains another is replaced whole.
    parts = [
        re.escape(x) if "/" in x or "@" in x else _BEFORE + re.escape(x) + _AFTER
        for x in sorted(_literals, key=len, reverse=True)
    ] + [_BEFORE + re.escape(p) + r"(?:-[0-9]+)?" + _AFTER for p in sorted(_projects, key=len, reverse=True)]
    _literal_re = re.compile("|".join(parts), re.IGNORECASE) if parts else None


def configure(redact: list[str], projects: list[str] | None = None) -> None:
    """Set the literal strings (api_base, browse_base, email, slugs) to blank out of every entry, and the Jira project
    keys, which are blanked on their own and inside issue keys."""
    global _literals, _projects
    _literals = set()
    for r in redact:
        if r:
            _literals |= _forms(r)
    _projects = {p for p in projects or [] if p}
    _compile()


def add_literal(value: str) -> None:
    """Add one more value to blank out, learned at run time (the operator's uuid from /2.0/user)."""
    if value:
        _literals.update(_forms(value))
        _compile()


def redact(text: str) -> str:
    """Blank Authorization lines and Basic credentials first, then the configured literals."""
    text = _AUTH_RE.sub(f"Authorization: {REDACTED}", text)
    text = _BASIC_RE.sub(f"Basic {REDACTED}", text)
    if _literal_re is not None:
        text = _literal_re.sub(REDACTED, text)
    return text


def enabled() -> bool:
    return os.environ.get("GLANCE_DEBUG") == "1"


def log_exception(exc: BaseException) -> None:
    """Append exc's traceback to debug.log when GLANCE_DEBUG=1. Never raises."""
    if not enabled():
        return
    try:
        from glance.ticket import state_dir  # late import: ticket pulls in the Jira client

        body = redact("".join(traceback.format_exception(exc)))
        stamp = time.strftime("%Y-%m-%dT%H:%M:%S%z")
        data = f"--- {stamp} {type(exc).__name__}\n{body}\n".encode(errors="replace")[:MAX_BYTES - 1]
        path = state_dir() / "debug.log"
        try:
            if path.stat().st_size + len(data) >= MAX_BYTES:
                os.replace(path, path.with_name("debug.log.1"))  # keeps one old file
        except FileNotFoundError:
            pass
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        try:
            os.fchmod(fd, 0o600)
            os.write(fd, data)
        finally:
            os.close(fd)
    except Exception:
        pass
