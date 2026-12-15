"""Containers from podman and docker: one list per engine, grouped by compose project."""

import asyncio
import json
import os
import re
import sys
from dataclasses import dataclass
from datetime import datetime

from glance.config import ContainersConfig
from glance.run import Completed, Runner, run
from glance.snapshot import SourceError

PROJECT_LABEL = "com.docker.compose.project"
SERVICE_LABEL = "com.docker.compose.service"
WORKING_DIR_LABEL = "com.docker.compose.project.working_dir"
CONFIG_FILES_LABEL = "com.docker.compose.project.config_files"  # comma-separated
ENV_FILE_LABEL = "com.docker.compose.project.environment_file"
# docker compose sets "True" on `compose run` containers ("False" otherwise). podman-compose 1.6.0 has no
# equivalent: its run containers carry the service's labels unchanged.
ONEOFF_LABEL = "com.docker.compose.oneoff"
# podman-compose (1.6.0) sets both on every container it creates; docker compose sets neither.
# wt-serve (tk's worktree server) runs plain `docker run` containers with these labels and blanks the compose ones.
WT_SERVICE_LABEL = "wt-serve.service"
WT_WORKTREE_LABEL = "wt-serve.worktree"
WT_HOST_LABEL = "wt-serve.host"
PODMAN_COMPOSE_LABELS = ("io.podman.compose.project", "io.podman.compose.version")
ENGINES = ("podman", "docker")
PODMAN_PS = ["podman", "ps", "-a", "--format", "json"]
# --no-trunc keeps the full ID and every Mounts name (docker truncates both otherwise).
DOCKER_PS = ["docker", "ps", "-a", "--no-trunc", "--format", "json"]
TIMEOUT = 5
# Daemon unreachable. The full stderr names the socket path, so it is never shown.
_DOCKER_DOWN = re.compile(
    r"cannot connect to the docker daemon|is the docker daemon running|failed to connect to the docker api"
    r"|error during connect",
    re.I,
)
# No access to the daemon socket. Checked before _DOCKER_DOWN, whose patterns this message can also contain.
_DOCKER_DENIED = re.compile(r"permission denied.*docker", re.I)
# The podman service or machine socket is unreachable. podman's stderr names the socket path (and so the home
# directory), so it is never shown either.
_PODMAN_DOWN = re.compile(r"cannot connect to podman|unable to connect to podman", re.I)

# Fixed error texts. The first three mean the engine is simply off; the totals line already says so.
DOCKER_NOT_RUNNING = "docker: not running"
DOCKER_NO_PERMISSION = "docker: no permission"
PODMAN_NOT_RUNNING = "podman: not running"
PODMAN_STOPPED = "podman machine stopped"


def engine_off(error: str | None) -> bool:
    """The engine is simply off (not running, machine stopped, not installed); its totals line already says so."""
    return bool(error) and (
        error in (DOCKER_NOT_RUNNING, PODMAN_NOT_RUNNING, PODMAN_STOPPED) or error.endswith(" not installed")
    )


def _docker_down_text(stderr: str) -> str | None:
    """The fixed text for a docker failure that stderr identifies, else None. stderr itself is never returned."""
    if _DOCKER_DENIED.search(stderr):
        return DOCKER_NO_PERMISSION
    if _DOCKER_DOWN.search(stderr):
        return DOCKER_NOT_RUNNING
    return None


@dataclass(frozen=True)
class Container:
    name: str
    image: str
    state: str
    status: str
    ports: tuple[str, ...]
    project: str | None
    started_at: float | None
    created: float | None
    engine: str = "podman"
    id: str = ""
    service: str | None = None
    working_dir: str | None = None
    config_files: tuple[str, ...] = ()
    env_file: str | None = None
    provider: str = "compose"  # or "podman-compose": the tool that created the container
    oneoff: bool = False  # a `compose run` container: listed under its stack, never counted in its state
    wt_service: str | None = None  # a container served by wt-serve: its service conf name and worktree path
    wt_worktree: str | None = None
    wt_host: str | None = None  # the hostname wt-serve serves it at, when it set one


@dataclass(frozen=True)
class Stack:
    """A compose project on one engine."""

    engine: str
    project: str
    working_dir: str | None
    config_files: tuple[str, ...]
    env_file: str | None
    provider: str


def resolved_config_files(
    working_dir: str | None,
    config_files: tuple[str, ...],
    provider: str,
) -> tuple[str, ...] | None:
    """The config files as absolute paths, or None when they can't be resolved.

    docker compose records relative files against working_dir. podman-compose records each file as typed, relative
    to the directory it was run from, and working_dir as realpath(dirname(files[0])); that directory is rebuilt by
    stripping dirname(files[0]) from the end of working_dir.
    """
    base = working_dir
    relative = [f for f in config_files if not os.path.isabs(f)]
    if provider == "podman-compose" and relative:
        first = config_files[0]
        if os.path.isabs(first) or not working_dir:
            return None
        sub = os.path.dirname(first)
        if ".." in sub.split("/"):
            return None
        sub = os.path.normpath(sub) if sub else "."
        wd = working_dir.rstrip("/") or "/"
        if sub != ".":
            if not wd.endswith("/" + sub):
                return None
            wd = wd[: -len(sub) - 1] or "/"
        base = wd
    if relative and not base:
        return None
    return tuple(f if os.path.isabs(f) else os.path.normpath(os.path.join(base, f)) for f in config_files)


@dataclass(frozen=True)
class PodmanView:
    running: list[tuple[str | None, list[Container]]]
    exited: list[Container]
    more_exited: int


@dataclass(frozen=True)
class EngineList:
    engine: str
    containers: list[Container]
    error: str | None


def _epoch(v) -> float | None:
    if isinstance(v, bool) or not isinstance(v, (int, float)) or v <= 0:
        return None
    return float(v)


def _label(labels: dict[str, str], key: str) -> str | None:
    value = labels.get(key, "").strip()
    return value or None


def _wt_fields(labels: dict[str, str]) -> dict:
    """wt_service, wt_worktree and wt_host from wt-serve's labels; all None unless service and worktree are set."""
    service, worktree = _label(labels, WT_SERVICE_LABEL), _label(labels, WT_WORKTREE_LABEL)
    if service is None or worktree is None:
        return {"wt_service": None, "wt_worktree": None, "wt_host": None}
    return {"wt_service": service, "wt_worktree": worktree, "wt_host": _label(labels, WT_HOST_LABEL)}


def _compose_fields(labels: dict[str, str]) -> dict:
    """The Container fields read from compose labels (project excepted), plus wt-serve's."""
    files = labels.get(CONFIG_FILES_LABEL, "").split(",")
    return {
        **_wt_fields(labels),
        "service": _label(labels, SERVICE_LABEL),
        "working_dir": _label(labels, WORKING_DIR_LABEL),
        "config_files": tuple(f.strip() for f in files if f.strip()),
        "env_file": _label(labels, ENV_FILE_LABEL),
        "provider": "podman-compose" if any(k in labels for k in PODMAN_COMPOSE_LABELS) else "compose",
        "oneoff": labels.get(ONEOFF_LABEL, "").strip().lower() == "true",
    }


def _podman_labels(raw) -> dict[str, str]:
    """podman's `Labels` is a dict; only string values are kept."""
    if not isinstance(raw, dict):
        return {}
    return {k: v for k, v in raw.items() if isinstance(k, str) and isinstance(v, str)}


def _podman_ports(raw) -> tuple[str, ...]:
    out = []
    for p in raw if isinstance(raw, list) else []:
        if not isinstance(p, dict) or not p.get("container_port"):
            continue
        host = p.get("host_port")
        cport = p["container_port"]
        out.append(f"{host}→{cport}" if host else str(cport))
    return tuple(out)


def parse_podman_ps(text: str) -> list[Container]:
    """Parse `podman ps -a --format json` output (a JSON array)."""
    try:
        rows = json.loads(text)
    except ValueError as e:
        raise SourceError("podman ps: unreadable output") from e
    if rows is None:
        return []
    if not isinstance(rows, list):
        raise SourceError("podman ps: unexpected output")
    out = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        cid = str(row.get("Id") or "")
        names = row.get("Names")
        name = names[0] if isinstance(names, list) and names else cid[:12]
        labels = _podman_labels(row.get("Labels"))
        project = labels.get(PROJECT_LABEL)
        project = project if project and project.strip() else None
        out.append(Container(
            name=str(name),
            image=str(row.get("Image") or ""),
            state=str(row.get("State") or ""),
            status=str(row.get("Status") or ""),
            ports=_podman_ports(row.get("Ports")),
            project=project or None,
            started_at=_epoch(row.get("StartedAt")),
            created=_epoch(row.get("Created")),
            engine="podman",
            id=cid,
            **_compose_fields(labels),
        ))
    return out


def _str(v) -> str:
    return v if isinstance(v, str) else ""


def _docker_project(raw) -> str | None:
    """`Labels` is "k=v,k=v"; return the compose project, if any."""
    for pair in _str(raw).split(","):
        key, sep, value = pair.partition("=")
        if sep and key.strip() == PROJECT_LABEL and value.strip():
            return value.strip()
    return None


# A label starts after a comma that is followed by "<key>=". Keys may contain "/" (Docker Desktop adds
# "desktop.docker.io/binds/0/Source") but never start with one, so an absolute path in a comma-separated value
# (config_files) never starts a label. A segment with no "=" before the next comma (depends_on's
# "redis:service_healthy:true", a relative "extra.yml") stays in the value. The string is inherently ambiguous: a
# third-party value such as "opts=a,b=c" splits into opts="a" and b="c". The compose labels glance reads are
# unaffected unless a relative config file name contains "=".
_DOCKER_LABEL_SPLIT = re.compile(r",(?=[^,=\s/][^,=\s]*=)")


def _docker_labels(raw) -> dict[str, str]:
    """`Labels` is "k=v,k=v", where a value may itself contain commas: "...config_files=/a.yml,/b.yml,k=v"."""
    out = {}
    for pair in _DOCKER_LABEL_SPLIT.split(_str(raw)):
        key, sep, value = pair.partition("=")
        if sep and key.strip():
            out[key.strip()] = value
    return out


def parse_labels(raw) -> dict[str, str]:
    """Labels from any listing: podman gives a dict, docker one "k=v,k=v" string."""
    return _podman_labels(raw) if isinstance(raw, dict) else _docker_labels(raw)


def compose_project(labels: dict[str, str]) -> str | None:
    """The compose project a container or volume belongs to. podman-compose sets both project labels."""
    for key in (PROJECT_LABEL, PODMAN_COMPOSE_LABELS[0]):
        value = labels.get(key, "").strip()
        if value:
            return value
    return None


def _docker_ports(raw) -> tuple[str, ...]:
    """`Ports` is "0.0.0.0:8080->80/tcp, [::]:8080->80/tcp, 443/tcp" → ("8080→80", "443")."""
    out: list[str] = []
    for part in _str(raw).split(","):
        part = part.strip()
        if not part:
            continue
        host, arrow, cport = part.rpartition("->")
        cport = cport.split("/", 1)[0].strip()
        if not cport:
            continue
        hport = host.rpartition(":")[2].strip() if arrow else ""
        label = f"{hport}→{cport}" if hport else cport
        if label not in out:
            out.append(label)
    return tuple(out)


def _docker_created(raw) -> float | None:
    """`CreatedAt` is "2026-12-01 10:00:00 -0500 EST"; the zone name is ignored, the offset is used."""
    parts = _str(raw).split()
    if len(parts) < 3:
        return None
    try:
        return datetime.strptime(" ".join(parts[:3]), "%Y-%m-%d %H:%M:%S %z").timestamp()
    except ValueError:
        return None


def parse_docker_ps(text: str) -> list[Container]:
    """Parse `docker ps -a --no-trunc --format json` output: one JSON object per line.

    Blank lines and lines that are not a JSON object are skipped. Output with non-blank lines but no
    readable object at all is an error, not an empty list.
    """
    out = []
    seen = False
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        seen = True
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if not isinstance(row, dict):
            continue
        cid = _str(row.get("ID"))
        name = _str(row.get("Names")).split(",", 1)[0].strip() or cid[:12]
        out.append(Container(
            name=name,
            image=_str(row.get("Image")),
            state=_str(row.get("State")),
            status=_str(row.get("Status")),
            ports=_docker_ports(row.get("Ports")),
            project=_docker_project(row.get("Labels")),
            started_at=None,
            created=_docker_created(row.get("CreatedAt")),
            engine="docker",
            id=cid,
            **_compose_fields(_docker_labels(row.get("Labels"))),
        ))
    if seen and not out:
        raise SourceError("docker ps: unreadable output")
    return out


def group(containers: list[Container], exited_cap: int = 5) -> PodmanView:
    """Every compose project's containers, running or not, by project; then running containers without a project
    (the None group, last). Stopped containers without a project are the exited list, newest first."""
    projects: dict[str | None, list[Container]] = {}
    exited = []
    for c in containers:
        if c.project is not None or c.state == "running":
            projects.setdefault(c.project, []).append(c)
        else:
            exited.append(c)
    running = [
        (p, sorted(cs, key=lambda c: c.name))
        for p, cs in sorted(projects.items(), key=lambda kv: (kv[0] is None, kv[0] or ""))
    ]
    exited.sort(key=lambda c: c.created or 0.0, reverse=True)
    return PodmanView(running, exited[:exited_cap], max(0, len(exited) - exited_cap))


def stack_state(cs: list[Container]) -> str:
    """running, partly running or stopped, from the stack's service containers; one-off containers don't count."""
    cs = [c for c in cs if not c.oneoff]
    running = sum(1 for c in cs if c.state == "running")
    if running == 0:
        return "stopped"
    return "running" if running == len(cs) else "partly running"


def stacks_of(containers: list[Container]) -> list[Stack]:
    """One Stack per (engine, project), sorted by project. When containers disagree, the newest one wins."""
    newest: dict[tuple[str, str], Container] = {}
    for c in containers:
        if c.project is None:
            continue
        key = (c.engine, c.project)
        held = newest.get(key)
        if held is None or (c.created or 0.0) > (held.created or 0.0):
            newest[key] = c
    return [
        Stack(engine, project, c.working_dir, c.config_files, c.env_file, c.provider)
        for (engine, project), c in sorted(newest.items(), key=lambda kv: (kv[0][1], kv[0][0]))
    ]


def machine_stopped(text: str) -> bool:
    """True when `podman machine list --format json` shows no running machine."""
    machines = json.loads(text)
    return not any(isinstance(m, dict) and m.get("Running") is True for m in machines)


async def _podman_list(runner: Runner, platform: str) -> list[Container]:
    done = await runner(PODMAN_PS, TIMEOUT)
    if done.rc != 0:
        # stderr names the socket path (the home directory); only a fixed message is surfaced.
        message = PODMAN_NOT_RUNNING if _PODMAN_DOWN.search(done.stderr) else f"podman exited {done.rc}"
        if platform == "darwin":
            try:
                machine = await runner(["podman", "machine", "list", "--format", "json"], TIMEOUT)
                if machine.rc == 0 and machine_stopped(machine.stdout):
                    message = PODMAN_STOPPED
            except (SourceError, ValueError, TypeError):
                pass
        raise SourceError(message)
    return parse_podman_ps(done.stdout)


async def _docker_list(runner: Runner) -> list[Container]:
    done = await runner(DOCKER_PS, TIMEOUT)
    if done.rc != 0:
        # docker's stderr carries socket paths and URLs; only a fixed message is surfaced.
        raise SourceError(_docker_down_text(done.stderr) or f"docker exited {done.rc}")
    return parse_docker_ps(done.stdout)


async def fetch_podman(runner: Runner = run, platform: str = sys.platform) -> PodmanView:
    """The podman-only view the app uses today; raises SourceError on failure."""
    return group(await _podman_list(runner, platform))


async def fetch_list(engine: str, runner: Runner = run, platform: str = sys.platform) -> EngineList:
    """One engine's containers. A failure becomes `error`; it never raises (except for an unknown engine)."""
    if engine not in ENGINES:
        raise ValueError(f"unknown container engine: {engine!r}")
    try:
        if engine == "podman":
            containers = await _podman_list(runner, platform)
        else:
            containers = await _docker_list(runner)
    except SourceError as e:
        return EngineList(engine, [], str(e))
    except OSError:
        return EngineList(engine, [], f"{engine} not runnable")
    return EngineList(engine, containers, None)


async def fetch_lists(cfg: ContainersConfig, runner: Runner = run, platform: str = sys.platform) -> list[EngineList]:
    """Every enabled engine's list, fetched concurrently, in ENGINES order."""
    enabled = [e for e in ENGINES if getattr(cfg, e)]
    return list(await asyncio.gather(*(fetch_list(e, runner, platform) for e in enabled)))


# --- stats -------------------------------------------------------------------------------------------------------

PODMAN_STATS = ["podman", "stats", "--no-stream", "--format", "json"]
DOCKER_STATS = ["docker", "stats", "--no-stream", "--format", "json"]
STATS_TIMEOUT = {"podman": 5, "docker": 10}  # docker stats takes ~2 s
_UNITS = {
    "": 1, "B": 1,
    "kB": 1000, "KB": 1000, "MB": 1000**2, "GB": 1000**3, "TB": 1000**4,
    "KiB": 1024, "MiB": 1024**2, "GiB": 1024**3, "TiB": 1024**4,
}
# ASCII: \d would otherwise accept any Unicode digit (and float() would read it).
_SIZE = re.compile(r"(\d+(?:\.\d+)?)\s*([A-Za-z]*)", re.ASCII)
_PCT = re.compile(r"(\d+(?:\.\d+)?)\s*%", re.ASCII)


@dataclass(frozen=True)
class Stats:
    cpu_pct: float | None
    mem_bytes: int | None
    mem_pct: float | None


def parse_size(text) -> int | None:
    """"28.4MB" (decimal) or "1.2GiB" (binary) → bytes; anything else (exponents, "--", negatives) → None."""
    if not isinstance(text, str):
        return None
    m = _SIZE.fullmatch(text.strip())
    factor = _UNITS.get(m.group(2)) if m else None
    if factor is None:
        return None
    return round(float(m.group(1)) * factor)


def _pct(raw) -> float | None:
    m = _PCT.fullmatch(raw.strip()) if isinstance(raw, str) else None
    return float(m.group(1)) if m else None


def _mem_used(raw) -> int | None:
    """"139.6MB / 4.095GB" → bytes used."""
    return parse_size(raw.split("/", 1)[0]) if isinstance(raw, str) else None


def parse_podman_stats(text: str) -> dict[str, Stats]:
    """Parse `podman stats --no-stream --format json` (a JSON array), keyed by container id."""
    try:
        rows = json.loads(text)
    except ValueError as e:
        raise SourceError("podman stats: unreadable output") from e
    if rows is None:
        return {}
    if not isinstance(rows, list):
        raise SourceError("podman stats: unexpected output")
    out = {}
    for row in rows:
        cid = _str(row.get("id")) if isinstance(row, dict) else ""
        if not cid:
            continue
        out[cid] = Stats(_pct(row.get("cpu_percent")), _mem_used(row.get("mem_usage")), _pct(row.get("mem_percent")))
    return out


def parse_docker_stats(text: str) -> dict[str, Stats]:
    """Parse `docker stats --no-stream --format json` (one object per line), keyed by (short) container id.

    Blank and garbage lines are skipped; non-blank output with no readable row is an error.
    """
    out = {}
    seen = False
    readable = False
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        seen = True
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if not isinstance(row, dict):
            continue
        readable = True
        cid = _str(row.get("ID"))
        if cid:
            out[cid] = Stats(_pct(row.get("CPUPerc")), _mem_used(row.get("MemUsage")), _pct(row.get("MemPerc")))
    if seen and not readable:
        raise SourceError("docker stats: unreadable output")
    return out


async def _engine_stats(engine: str, runner: Runner) -> dict[str, Stats]:
    argv = PODMAN_STATS if engine == "podman" else DOCKER_STATS
    done = await runner(argv, STATS_TIMEOUT[engine])
    if done.rc != 0:  # stderr is never surfaced (socket paths, URLs)
        raise SourceError(f"{engine} stats exited {done.rc}")
    return parse_podman_stats(done.stdout) if engine == "podman" else parse_docker_stats(done.stdout)


async def _safe_stats(engine: str, runner: Runner) -> dict[tuple[str, str], Stats]:
    try:
        rows = await _engine_stats(engine, runner)
    except (SourceError, OSError):
        return {}
    return {(engine, cid): s for cid, s in rows.items()}


async def fetch_stats(cfg: ContainersConfig, runner: Runner = run) -> dict[tuple[str, str], Stats]:
    """Stats for every enabled engine, keyed by (engine, id as the engine printed it). Never raises."""
    enabled = [e for e in ENGINES if getattr(cfg, e)]
    parts = await asyncio.gather(*(_safe_stats(e, runner) for e in enabled))
    merged: dict[tuple[str, str], Stats] = {}
    for part in parts:
        merged.update(part)
    return merged


MIN_ID_PREFIX = 12  # docker's short id


def find_stats(stats: dict[tuple[str, str], Stats], engine: str, container_id: str) -> Stats | None:
    """Stats for a (full) list id. Stats ids may be short, so a stats id of at least MIN_ID_PREFIX characters that
    is a prefix of the list id matches, but only when exactly one does; an exact id always wins."""
    if not container_id:
        return None
    if (engine, container_id) in stats:
        return stats[(engine, container_id)]
    hits = [
        s for (e, sid), s in stats.items()
        if e == engine and len(sid) >= MIN_ID_PREFIX and container_id.startswith(sid)
    ]
    return hits[0] if len(hits) == 1 else None


# --- disk --------------------------------------------------------------------------------------------------------

DOCKER_PS_SIZE = ["docker", "ps", "-a", "--no-trunc", "--size", "--format", "json"]
PODMAN_PS_SIZE = ["podman", "ps", "-a", "--size", "--format", "json"]
DOCKER_DF = ["docker", "system", "df", "--format", "json"]
PODMAN_DF = ["podman", "system", "df", "--format", "json"]
DOCKER_DF_V = ["docker", "system", "df", "-v", "--format", "json"]
PODMAN_DF_V = ["podman", "system", "df", "-v"]  # no JSON mode: the text table is parsed
PODMAN_INSPECT = ["podman", "inspect", "--format", "json"]  # + container ids
PODMAN_MACHINE_INSPECT = ["podman", "machine", "inspect"]
DISK_TIMEOUT = 10  # --size, df -v and inspect walk the storage
GIB = 1024**3  # podman machine DiskSize and Docker Desktop's disk limit are GiB
# Every type `system df` reports; a total with one missing would understate, so it becomes unknown instead.
DF_TYPES = {
    "docker": frozenset({"Images", "Containers", "Local Volumes", "Build Cache"}),
    "podman": frozenset({"Images", "Containers", "Local Volumes"}),
}
_VOLUME_HEADER = ["VOLUME", "NAME", "LINKS", "SIZE"]
_VOLUME_ROW = re.compile(r"(\S+)\s+(\d+)\s+(.+?)\s*")


@dataclass(frozen=True)
class Disk:
    layer: int | None
    volumes: int | None  # None: "vol ?" (a named volume's size is unknown)
    shared: bool  # a named volume is also mounted by another container of the same engine


@dataclass(frozen=True)
class EngineTotals:
    engine: str
    used: int | None
    reclaimable: int | None
    capacity: int | None
    error: str | None


def _count(v) -> int | None:
    """A non-negative JSON integer, else None."""
    return v if isinstance(v, int) and not isinstance(v, bool) and v >= 0 else None


def _ndjson_objects(text: str, what: str) -> list[dict]:
    """The JSON objects of NDJSON output; blank and garbage lines are skipped. Non-blank output with no object is an
    error."""
    rows = []
    seen = False
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        seen = True
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict):
            rows.append(row)
    if seen and not rows:
        raise SourceError(f"{what}: unreadable output")
    return rows


def _json_array(text: str, what: str) -> list:
    try:
        rows = json.loads(text)
    except ValueError as e:
        raise SourceError(f"{what}: unreadable output") from e
    if rows is None:
        return []
    if not isinstance(rows, list):
        raise SourceError(f"{what}: unexpected output")
    return rows


def _before_paren(raw) -> str | None:
    """"28.4MB (virtual 202MB)" / "5.173GB (26%)" → the part before the parenthesis."""
    return raw.split("(", 1)[0] if isinstance(raw, str) else None


def parse_docker_ps_size(text: str) -> dict[str, tuple[int | None, tuple[str, ...]]]:
    """`docker ps -a --no-trunc --size --format json` → {id: (writable layer bytes, named volumes)}.

    `Mounts` lists volume names and bind-mount host paths; host paths (anything with a "/") are dropped.
    """
    out = {}
    for row in _ndjson_objects(text, "docker ps"):
        cid = _str(row.get("ID"))
        if not cid:
            continue
        names = [m.strip() for m in _str(row.get("Mounts")).split(",")]
        volumes = tuple(dict.fromkeys(m for m in names if m and "/" not in m))
        out[cid] = (parse_size(_before_paren(row.get("Size"))), volumes)
    return out


def parse_podman_ps_size(text: str) -> dict[str, int | None]:
    """`podman ps -a --size --format json` → {id: writable layer bytes (`Size.rwSize`)}."""
    out = {}
    for row in _json_array(text, "podman ps"):
        cid = _str(row.get("Id")) if isinstance(row, dict) else ""
        if not cid:
            continue
        size = row.get("Size")
        out[cid] = _count(size.get("rwSize")) if isinstance(size, dict) else None
    return out


def parse_podman_inspect(text: str) -> dict[str, tuple[str, ...]]:
    """`podman inspect --format json <ids>` → {id: named volumes}. Only `Type == "volume"` mounts count."""
    out = {}
    for row in _json_array(text, "podman inspect"):
        cid = _str(row.get("Id")) if isinstance(row, dict) else ""
        if not cid:
            continue
        mounts = row.get("Mounts")
        names = (
            _str(m.get("Name"))
            for m in (mounts if isinstance(mounts, list) else [])
            if isinstance(m, dict) and m.get("Type") == "volume"
        )
        out[cid] = tuple(dict.fromkeys(n for n in names if n))
    return out


def _sum_known(values: list[int | None]) -> int | None:
    return None if any(v is None for v in values) else sum(values)


def _df_totals(by_type: dict[str, tuple[int | None, int | None]], engine: str) -> tuple[int | None, int | None]:
    if not DF_TYPES[engine] <= by_type.keys():
        return None, None
    rows = [by_type[t] for t in DF_TYPES[engine]]
    return _sum_known([u for u, _ in rows]), _sum_known([r for _, r in rows])


def parse_docker_df(text: str) -> tuple[int | None, int | None]:
    """`docker system df --format json` (one object per type) → (used, reclaimable) bytes over every type.

    Any type missing or unparseable makes that figure unknown rather than a partial sum.
    """
    by_type = {}
    for row in _ndjson_objects(text, "docker system df"):
        by_type[_str(row.get("Type"))] = (
            parse_size(_before_paren(row.get("Size"))),
            parse_size(_before_paren(row.get("Reclaimable"))),
        )
    if not by_type:
        raise SourceError("docker system df: unreadable output")
    return _df_totals(by_type, "docker")


def parse_podman_df(text: str) -> tuple[int | None, int | None]:
    """`podman system df --format json` (array) → (used, reclaimable) bytes from `RawSize` / `RawReclaimable`."""
    try:
        rows = json.loads(text)
    except ValueError as e:
        raise SourceError("podman system df: unreadable output") from e
    if not isinstance(rows, list):
        raise SourceError("podman system df: unexpected output")
    by_type = {
        _str(row.get("Type")): (_count(row.get("RawSize")), _count(row.get("RawReclaimable")))
        for row in rows
        if isinstance(row, dict)
    }
    return _df_totals(by_type, "podman")


def parse_docker_df_volumes(text: str) -> dict[str, int | None]:
    """`docker system df -v --format json` (one object) → {volume name: bytes}."""
    try:
        doc = json.loads(text)
    except ValueError as e:
        raise SourceError("docker system df: unreadable output") from e
    if not isinstance(doc, dict):
        raise SourceError("docker system df: unexpected output")
    volumes = doc.get("Volumes")
    out = {}
    for v in volumes if isinstance(volumes, list) else []:
        name = _str(v.get("Name")) if isinstance(v, dict) else ""
        if name:
            out[name] = parse_size(v.get("Size"))
    return out


def parse_podman_df_volumes(text: str) -> dict[str, int | None]:
    """The VOLUME NAME / LINKS / SIZE table of `podman system df -v` (text) → {volume name: bytes}.

    Rows run from the header to the next blank line; rows that do not read as name, count, size are skipped. No
    header at all is an error (the caller shows "vol ?").
    """
    lines = text.splitlines()
    try:
        start = next(i for i, line in enumerate(lines) if line.split() == _VOLUME_HEADER)
    except StopIteration:
        raise SourceError("podman system df -v: no volume table") from None
    out = {}
    for line in lines[start + 1:]:
        if not line.strip():
            break
        m = _VOLUME_ROW.fullmatch(line.strip())
        if m:
            out[m.group(1)] = parse_size(m.group(3))
    return out


def _join(
    layers: dict[str, int | None],
    mounts: dict[str, tuple[str, ...]] | None,
    sizes: dict[str, int | None] | None,
) -> dict[str, Disk]:
    """Per-container disk. A volume mounted by several containers counts toward each and marks them all shared.

    `mounts` None (unknown) or `sizes` None (unreadable) makes the volume figure unknown, except for a container
    known to mount no named volume.
    """
    users: dict[str, int] = {}
    for names in (mounts or {}).values():
        for n in names:
            users[n] = users.get(n, 0) + 1
    out = {}
    for cid, layer in layers.items():
        names = mounts.get(cid) if mounts is not None else None
        if names is None:
            out[cid] = Disk(layer, None, False)
            continue
        shared = any(users[n] > 1 for n in names)
        if not names:
            volumes = 0
        elif sizes is None:
            volumes = None
        else:
            volumes = _sum_known([sizes.get(n) for n in names])
        out[cid] = Disk(layer, volumes, shared)
    return out


def _df_error(engine: str, done: Completed) -> SourceError:
    # stderr carries socket paths and URLs; only fixed text is surfaced.
    known = _docker_down_text(done.stderr) if engine == "docker" else None
    return SourceError(known or f"{engine} system df exited {done.rc}")


async def _output(runner: Runner, argv: list[str], timeout: float) -> str:
    done = await runner(argv, timeout)
    if done.rc != 0:
        raise SourceError(f"{argv[0]} {argv[1]} exited {done.rc}")
    return done.stdout


async def _optional(coro):
    """The awaited value, or None when the engine call fails in an expected way."""
    try:
        return await coro
    except (SourceError, OSError):
        return None


async def _totals(engine: str, runner: Runner) -> tuple[int | None, int | None]:
    argv = PODMAN_DF if engine == "podman" else DOCKER_DF
    done = await runner(argv, TIMEOUT)
    if done.rc != 0:
        raise _df_error(engine, done)
    return parse_podman_df(done.stdout) if engine == "podman" else parse_docker_df(done.stdout)


async def _podman_capacity(runner: Runner, platform: str) -> int | None:
    if platform != "darwin":
        return None
    try:
        machines = json.loads(await _output(runner, PODMAN_MACHINE_INSPECT, TIMEOUT))
    except (SourceError, OSError, ValueError):
        return None
    first = machines[0] if isinstance(machines, list) and machines else None
    resources = first.get("Resources") if isinstance(first, dict) else None
    gb = _count(resources.get("DiskSize")) if isinstance(resources, dict) else None
    return gb * GIB if gb else None


async def _podman_containers(runner: Runner) -> dict[str, Disk]:
    layers = parse_podman_ps_size(await _output(runner, PODMAN_PS_SIZE, DISK_TIMEOUT))
    if not layers:
        return {}
    inspect, sizes = await asyncio.gather(
        _optional(_output(runner, [*PODMAN_INSPECT, "--", *layers], DISK_TIMEOUT)),
        _optional(_output(runner, PODMAN_DF_V, DISK_TIMEOUT)),
    )
    mounts = _optional_parse(parse_podman_inspect, inspect)
    return _join(layers, mounts, _optional_parse(parse_podman_df_volumes, sizes))


async def _docker_containers(runner: Runner) -> dict[str, Disk]:
    ps, sizes = await asyncio.gather(
        _output(runner, DOCKER_PS_SIZE, DISK_TIMEOUT),
        _optional(_output(runner, DOCKER_DF_V, DISK_TIMEOUT)),
    )
    rows = parse_docker_ps_size(ps)
    layers = {cid: layer for cid, (layer, _) in rows.items()}
    mounts = {cid: names for cid, (_, names) in rows.items()}
    return _join(layers, mounts, _optional_parse(parse_docker_df_volumes, sizes))


def _optional_parse(parse, text):
    if text is None:
        return None
    try:
        return parse(text)
    except SourceError:
        return None


async def _engine_disk(
    engine: str, cfg: ContainersConfig, runner: Runner, platform: str,
) -> tuple[dict[tuple[str, str], Disk], EngineTotals]:
    if engine == "podman":
        containers, totals, capacity = await asyncio.gather(
            _optional(_podman_containers(runner)),
            _totals(engine, runner),
            _podman_capacity(runner, platform),
            return_exceptions=True,
        )
    else:
        containers, totals = await asyncio.gather(
            _optional(_docker_containers(runner)),
            _totals(engine, runner),
            return_exceptions=True,
        )
        capacity = round(cfg.docker_disk_gb * GIB) if cfg.docker_disk_gb > 0 else None
    for part in (containers, totals, capacity):
        if isinstance(part, BaseException) and not isinstance(part, (SourceError, OSError)):
            raise part
    disks = {(engine, cid): d for cid, d in containers.items()} if isinstance(containers, dict) else {}
    if isinstance(capacity, BaseException):
        capacity = None
    if isinstance(totals, SourceError):
        return disks, EngineTotals(engine, None, None, capacity, str(totals))
    if isinstance(totals, OSError):
        return disks, EngineTotals(engine, None, None, capacity, f"{engine} not runnable")
    used, reclaimable = totals
    return disks, EngineTotals(engine, used, reclaimable, capacity, None)


async def fetch_disk(
    cfg: ContainersConfig, runner: Runner = run, platform: str = sys.platform,
) -> tuple[dict[tuple[str, str], Disk], list[EngineTotals]]:
    """Per-container disk keyed by (engine, id) and one EngineTotals per enabled engine (ENGINES order).

    Engine totals come only from `system df`, never from the per-container figures. Never raises for an engine
    failure: totals carry a fixed error text and that engine's containers are simply absent.
    """
    enabled = [e for e in ENGINES if getattr(cfg, e)]
    parts = await asyncio.gather(*(_engine_disk(e, cfg, runner, platform) for e in enabled))
    disks: dict[tuple[str, str], Disk] = {}
    for part, _ in parts:
        disks.update(part)
    return disks, [t for _, t in parts]
