"""Filesystem locations for fluffle, each overridable by an env var for tests."""
import os
from pathlib import Path


ENABLED_FILES = (".config/fluffle/enabled", ".config/claude-env/fluffle.enabled")  # new, then the older location


def enabled() -> bool:
    """fluffle is on when its flag file exists: $FLUFFLE_ENABLED_FILE, else ~/.config/fluffle/enabled or the older
    ~/.config/claude-env/fluffle.enabled. bin/fluffle, bin/fluffle-hook and claude-env's statusline mirror this."""
    flag = os.environ.get("FLUFFLE_ENABLED_FILE")
    if flag:
        return Path(flag).exists()
    return any((Path.home() / rel).exists() for rel in ENABLED_FILES)


def _private_dir(d: Path) -> Path:
    d.mkdir(mode=0o700, parents=True, exist_ok=True)
    d.chmod(0o700)
    return d


def state_dir() -> Path:
    """fluffled's private state (the DB holds message bodies), mode 0700."""
    override = os.environ.get("FLUFFLE_STATE_DIR")
    return _private_dir(Path(override) if override
                        else Path.home() / ".local" / "state" / "fluffle")


def runtime_dir() -> Path:
    """Socket, lock, members and waiting files, mode 0700.

    One fixed location, independent of XDG_RUNTIME_DIR, so the daemon, hooks,
    launcher and statusline always agree. bin/fluffle, bin/fluffle-hook and
    claude/statusline.sh mirror this logic.
    """
    return _private_dir(runtime_path())


def runtime_path() -> Path:
    """Where runtime_dir() is, without creating it (for readers such as `fluffle status --line`)."""
    override = os.environ.get("FLUFFLE_RUNTIME_DIR")
    return Path(override) if override else Path.home() / ".local" / "state" / "fluffle" / "run"


def socket_path() -> Path:
    return runtime_dir() / "fluffled.sock"


def members_file() -> Path:
    return runtime_dir() / "members"


def count_file() -> Path:
    return runtime_dir() / "waiting"


def db_path() -> Path:
    return state_dir() / "fluffle.db"
