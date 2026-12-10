"""Rendering untrusted peer text for the operator: what they read is what a
session gets (control, format and tag characters removed)."""
from .framing import strip_hidden


def _clean(s: str) -> str:
    # Control, format (bidi, zero-width, soft hyphen, ...) and tag
    # characters: the text an operator reads must be the text a session gets.
    return strip_hidden(s)[0]


def plain(s: str, limit: int = 100) -> str:
    """One-line, control-free rendering of untrusted peer text."""
    s = _clean(" ".join(str(s).split()))
    return s if len(s) <= limit else s[: limit - 1] + "…"


def _lines(s: str) -> list[str]:
    return [line.expandtabs(4) for line in str(s).splitlines()]


def full_text(s: str) -> str:
    """All of untrusted peer text, line breaks kept, control and invisible
    characters removed: what the operator approves is what they can see."""
    return "\n".join(_clean(line) for line in _lines(s))


def hidden_count(s: str) -> int:
    """How many characters full_text(s) leaves out."""
    return sum(strip_hidden(line)[1] for line in _lines(s))
