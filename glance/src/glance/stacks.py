"""Compose stacks glance has seen, remembered so a stack that was brought down can be brought back up."""
from __future__ import annotations

import fcntl
import json
import time
from collections.abc import Iterable
from dataclasses import replace
from pathlib import Path

from fluffle.common import write_atomic
from glance.sources.containers import Stack, resolved_config_files
from glance.ticket import state_dir

Key = tuple[str, str]


def _path() -> Path:
    return state_dir() / "stacks.json"


def _read_entries() -> list[dict]:
    try:
        data = json.loads(_path().read_text())
    except (OSError, ValueError, TypeError, AttributeError, RecursionError):
        return []
    entries = data.get("stacks") if isinstance(data, dict) else None
    return entries if isinstance(entries, list) else []


def _tombstones() -> dict[Key, float]:
    """Forgotten keys and when they were forgotten; malformed tombstones are ignored."""
    try:
        data = json.loads(_path().read_text())
    except (OSError, ValueError, TypeError, AttributeError, RecursionError):
        return {}
    raw = data.get("forgotten") if isinstance(data, dict) else None
    out: dict[Key, float] = {}
    for item in raw if isinstance(raw, list) else []:
        if not isinstance(item, dict):
            continue
        engine, project, at = item.get("engine"), item.get("project"), item.get("at")
        if isinstance(engine, str) and isinstance(project, str):
            valid = isinstance(at, (int, float)) and not isinstance(at, bool)
            out[(engine, project)] = float(at) if valid else 0.0
    return out


def _parse(entry: object) -> Stack | None:
    if not isinstance(entry, dict):
        return None
    try:
        engine, project, provider = entry["engine"], entry["project"], entry["provider"]
        files = entry.get("config_files")
        working_dir, env_file = entry.get("working_dir"), entry.get("env_file")
    except KeyError:
        return None
    if not all(isinstance(v, str) for v in (engine, project, provider)):
        return None
    if files is None:
        files = []
    if not isinstance(files, list) or not all(isinstance(f, str) for f in files):
        return None
    if not all(v is None or isinstance(v, str) for v in (working_dir, env_file)):
        return None
    return Stack(engine, project, working_dir, tuple(files), env_file, provider)


def load() -> dict[Key, Stack]:
    """Remembered stacks; a missing or corrupt file (or entry) gives nothing."""
    known: dict[Key, Stack] = {}
    for entry in _read_entries():
        stack = _parse(entry)
        if stack is not None:
            known[(stack.engine, stack.project)] = stack
    return known


def _last_seen() -> dict[Key, float]:
    seen: dict[Key, float] = {}
    for entry in _read_entries():
        if not isinstance(entry, dict):
            continue
        stack = _parse(entry)
        value = entry.get("last_seen")
        if stack is not None and isinstance(value, (int, float)) and not isinstance(value, bool):
            seen[(stack.engine, stack.project)] = float(value)
    return seen


def _entry(key: Key, stack: Stack, last: float) -> dict:
    return {
        "engine": stack.engine,
        "project": stack.project,
        "working_dir": stack.working_dir,
        "config_files": list(stack.config_files),
        "env_file": stack.env_file,
        "provider": stack.provider,
        "last_seen": last,
    }


def save(known: dict[Key, Stack], seen: Iterable[Key] = (), forgotten: Iterable[Key] = frozenset()) -> None:
    """Locked read-merge-write, atomic (0600).

    Stacks on disk that `known` lacks are kept (another glance may have added them). Keys in `forgotten` are
    stored as tombstones, and any tombstoned key is dropped from the result unless it is in `seen` (live now),
    which also clears its tombstone. A stale instance therefore cannot write a forgotten stack back.
    Keys in `seen` get last_seen = now; the others keep their stored time.
    """
    target = _path()
    fresh = set(seen)
    with open(target.parent / "stacks.json.lock", "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        now = time.time()
        stored = _last_seen()
        tombs = _tombstones()
        tombs.update({key: now for key in forgotten})
        tombs = {key: at for key, at in tombs.items() if key not in fresh}
        merged = {key: s for key, s in load().items() if key not in tombs}
        merged.update({key: s for key, s in known.items() if key not in tombs})
        entries = [_entry(key, s, now if key in fresh else stored.get(key, now)) for key, s in merged.items()]
        forgotten_out = [{"engine": e, "project": p, "at": at} for (e, p), at in tombs.items()]
        write_atomic(target, json.dumps({"stacks": entries, "forgotten": forgotten_out}, indent=2), fsync=True)


def remember(known: dict[Key, Stack], live: list[Stack]) -> dict[Key, Stack]:
    """Add or refresh every live stack."""
    merged = dict(known)
    for stack in live:
        key = (stack.engine, stack.project)
        old = merged.get(key)
        if old is not None:
            stack = replace(
                stack,
                working_dir=stack.working_dir or old.working_dir,
                config_files=stack.config_files or old.config_files,
            )
        merged[key] = stack
    return merged


def _exists(stack: Stack) -> bool:
    """The stack's compose files (or, with none recorded, its working dir) still exist on disk."""
    if not stack.config_files:
        return bool(stack.working_dir) and Path(stack.working_dir).exists()
    files = resolved_config_files(stack.working_dir, stack.config_files, stack.provider)
    return files is not None and all(Path(f).exists() for f in files)


def down_stacks(known: dict[Key, Stack], existing: list[Stack]) -> list[Stack]:
    """Remembered stacks with no containers whose compose files all still exist.

    `existing` must be the stacks of ALL existing containers (running and stopped) from a successful poll;
    a partial or failed poll would make live stacks look down.
    """
    live_keys = {(s.engine, s.project) for s in existing}
    return [s for key, s in known.items() if key not in live_keys and _exists(s)]


def prune_missing(known: dict[Key, Stack]) -> dict[Key, Stack]:
    """Drop stacks whose compose files are gone."""
    return {key: s for key, s in known.items() if _exists(s)}


def forget(known: dict[Key, Stack], stack: Stack) -> dict[Key, Stack]:
    return {key: s for key, s in known.items() if key != (stack.engine, stack.project)}
