"""Small stdlib-only helpers shared by fluffle and glance.

glance depends on fluffle for these instead of importing fluffle's heavier modules
(the switchboard, the framing of messages): keep this module free of third-party
and fluffle imports.
"""
import os
import subprocess
import tempfile
import unicodedata
from pathlib import Path


def _hidden(c: str) -> bool:
    """Characters a reader cannot see but a model still reads: format
    characters (bidi controls, zero-width, soft hyphen, invisible operators),
    the whole tag block U+E0000-U+E007F (it can spell out hidden ASCII), and
    control characters other than tab and newline."""
    if c in "\n\t":
        return False
    return 0xE0000 <= ord(c) <= 0xE007F or unicodedata.category(c) in ("Cc", "Cf")


def strip_hidden(text: str) -> tuple[str, int]:
    """`text` without hidden characters, and how many were removed."""
    kept = "".join(c for c in text if not _hidden(c))
    return kept, len(text) - len(kept)


def clean(value) -> str:
    """One line of untrusted text: hidden/control characters removed, whitespace collapsed."""
    return " ".join(strip_hidden(str(value))[0].split())


def tilde(path: str) -> str:
    """`path` with the home directory shown as ~."""
    home = os.path.expanduser("~").rstrip("/")
    if home and (path == home or path.startswith(home + "/")):
        return "~" + path[len(home):]
    return path


def run_editor(body: str, *, suffix: str = ".txt", prefix: str = "edit-") -> str | None:
    """Edit `body` in $EDITOR (default vi) on a private temp file; None if the editor exited with an error."""
    fd, path = tempfile.mkstemp(suffix=suffix, prefix=prefix)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(body)
        editor = os.environ.get("EDITOR") or "vi"
        if subprocess.call([*editor.split(), path]) != 0:
            return None
        with open(path, encoding="utf-8") as f:
            return f.read()
    finally:
        os.unlink(path)


def write_atomic(path: Path, text: str, *, fsync: bool = False) -> None:
    """Replace `path` with `text` in one step. The file is mode 0600; no temp file is left behind on failure."""
    path = Path(path)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        os.chmod(tmp, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
            if fsync:
                f.flush()
                os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise
