"""Launch modes: where `fluffle spawn` and glance's launch shortcuts start a Claude session, and how.

Read from ~/.config/fluffle/modes.toml (FLUFFLE_MODES names another file), one table per mode, in order:

    [modes.work]
    root = "~/code"       # required: the default directory
    sub = "services"      # optional: parent of `-s NAME` subdirectories, relative to root
    command = "work"      # optional: a shell function/command to run instead of `cd DIR && exec claude`
    trust = true          # optional (default true): root counts as a pre-trust root

Without the file there is one implicit mode, `default`, rooted at the home directory, that pre-trusts nothing.
A bad mode is skipped and a bad file falls back to that default; both are reported in `problems`, never raised,
so the tools keep working.
"""

import os
import re
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

ENV = "FLUFFLE_MODES"
DEFAULT_NAME = "default"
NAME_RE = re.compile(r"[a-z][a-z0-9-]{0,15}")
COMMAND_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_-]{0,63}")
KEYS = {"root", "sub", "command", "trust"}


@dataclass(frozen=True)
class Mode:
    name: str
    root: Path
    sub: str | None = None
    command: str | None = None
    trust: bool = True

    @property
    def sub_parent(self) -> Path:
        """The directory `-s NAME` subdirectories live in."""
        return self.root / self.sub if self.sub else self.root


@dataclass(frozen=True)
class ModeSet:
    modes: tuple[Mode, ...]
    problems: tuple[str, ...] = field(default=())
    configured: bool = True

    @property
    def names(self) -> tuple[str, ...]:
        return tuple(m.name for m in self.modes)

    @property
    def default(self) -> Mode:
        return self.modes[0]

    def get(self, name: str) -> Mode | None:
        return next((m for m in self.modes if m.name == name), None)

    def trust_roots(self) -> tuple[Path, ...]:
        return tuple(m.root for m in self.modes if m.trust)


def default_mode(home: Path | None = None) -> Mode:
    return Mode(DEFAULT_NAME, Path(home or Path.home()), trust=False)


def config_path() -> Path:
    env = os.environ.get(ENV)
    return Path(env).expanduser() if env else Path.home() / ".config" / "fluffle" / "modes.toml"


def _mode(name, table, home: Path) -> tuple[Mode | None, list[str]]:
    shown = str(name)[:20]
    if not isinstance(name, str) or not NAME_RE.fullmatch(name):
        return None, [f"mode {shown!r}: the name must be lowercase letters, digits or -, at most 16"]
    if not isinstance(table, dict):
        return None, [f"mode {name}: not a table"]
    warn = [f"mode {name}: unknown key {str(k)[:20]!r}" for k in table if k not in KEYS]
    root = table.get("root")
    if not isinstance(root, str) or not root.strip():
        return None, warn + [f"mode {name}: root is required"]
    if root == "~":
        root_path = home
    elif root.startswith("~/"):
        root_path = home / root[2:]
    else:
        root_path = Path(root)
    if not root_path.is_absolute():
        return None, warn + [f"mode {name}: root must be absolute or start with ~"]
    sub = table.get("sub")
    if sub is not None:
        if not isinstance(sub, str) or sub.startswith("/") or ".." in Path(sub).parts:
            return None, warn + [f"mode {name}: sub must be a relative path without .."]
        sub = sub.strip("/") or None
    command = table.get("command")
    if command is not None and (not isinstance(command, str) or not COMMAND_RE.fullmatch(command)):
        return None, warn + [f"mode {name}: command must be a single shell word (a function or program name)"]
    trust = table.get("trust", True)
    if not isinstance(trust, bool):
        return None, warn + [f"mode {name}: trust must be true or false"]
    return Mode(name, root_path, sub, command, trust), warn


def load(path: Path | None = None, home: Path | None = None) -> ModeSet:
    """The configured modes; the implicit default when there is no file or no usable mode."""
    home = Path(home or Path.home())
    path = path or config_path()
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        return ModeSet((default_mode(home),), (), configured=False)
    except OSError as e:
        return ModeSet((default_mode(home),), (f"cannot read {path}: {e.strerror or e}",), configured=False)
    try:
        data = tomllib.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, tomllib.TOMLDecodeError) as e:
        return ModeSet((default_mode(home),), (f"{path} is not valid TOML: {e}",), configured=False)
    table = data.get("modes")
    problems = [f"unknown top-level key {str(k)[:20]!r}" for k in data if k != "modes"]
    if not isinstance(table, dict) or not table:
        problems.append(f"{path} has no [modes.NAME] tables; using the home directory")
        return ModeSet((default_mode(home),), tuple(problems), configured=False)
    modes = []
    for name, entry in table.items():
        mode, warn = _mode(name, entry, home)
        problems += warn
        if mode:
            modes.append(mode)
    if not modes:
        problems.append("no usable mode; using the home directory")
        return ModeSet((default_mode(home),), tuple(problems), configured=False)
    return ModeSet(tuple(modes), tuple(problems))
