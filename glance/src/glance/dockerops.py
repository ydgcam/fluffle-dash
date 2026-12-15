"""Compose actions on a stack or a single container: the exact command (argv, cwd, env, title) for down, up -d,
build and build --no-cache.

The tool is the one that created the stack: `docker compose` on docker, `podman compose` with the docker-compose
provider on podman, or `podman-compose` when the containers carry its labels. Compose commands run with the stack's
working dir as cwd, so its `.env` is found. Down is the exception: docker compose and the docker-compose provider
take a project (or one service of it) down by name, with no compose file; podman-compose needs its file. No
compose argv prunes anything or touches a volume.

A container outside any compose stack gets `container_command`: start, stop, restart or rm -f on its id (wt-serve's
containers are removed through `wt-serve down`). It never removes a volume either.

Prune: `plan_prune` lists exactly what a prune at level 1, 2 or 3 would remove, from the engine's own listings, and
`prune_steps` deletes exactly those ids and names. Nothing here runs `prune -a`, `--volumes` or `volume prune`.
"""

import json
import os
import re
from collections.abc import Callable
from dataclasses import dataclass, field

from glance.render import tilde
from glance.run import Runner, Streamer
from glance.snapshot import SourceError
from glance.sources.containers import (
    Container,
    Stack,
    compose_project,
    parse_docker_df_volumes,
    parse_docker_ps,
    parse_labels,
    parse_podman_df_volumes,
    parse_podman_ps,
    parse_size,
    resolved_config_files,
)

Row = Stack | Container

KINDS = ("down", "up", "build", "build_nc")
VERBS = {"down": "down", "up": "up", "build": "build", "build_nc": "build --no-cache"}
# Confirmed against podman-compose 1.6.0's --help: down, up -d, build and build --no-cache all exist.
PODMAN_COMPOSE_KINDS = frozenset(KINDS)

NOT_COMPOSE = "not part of a compose stack"
NOT_SUPPORTED = "not supported by podman-compose"
FORGET = "forget"  # sentinel: "down" on a stack that is already down means forget it


class OpError(Exception):
    """A container action can't run; text is shown as is."""

    def __init__(self, text: str):
        super().__init__(text)
        self.text = text


@dataclass(frozen=True)
class Command:
    argv: list[str]
    cwd: str | None
    env: dict[str, str] | None
    title: str


def _subcommand(kind: str, provider: str) -> list[str]:
    if kind == "down":
        return ["down"]
    if kind == "up":
        return ["up", "-d"]
    # --progress is a global docker compose option (not a build option); podman-compose has none.
    sub = ["build"] if provider == "podman-compose" else ["--progress", "plain", "build"]
    return sub + ["--no-cache"] if kind == "build_nc" else sub


def _config_files(row: Row) -> tuple[str, ...]:
    """The row's compose files as absolute paths; OpError when the working dir or a file is gone."""
    gone = f"compose file for {row.project} is gone: "
    if not row.working_dir or not os.path.isdir(row.working_dir):
        raise OpError(gone + (tilde(row.working_dir) if row.working_dir else "(no working dir recorded)"))
    files = resolved_config_files(row.working_dir, row.config_files, row.provider)
    if files is None:
        shown = next((f for f in row.config_files if not os.path.isabs(f)), row.working_dir)
        raise OpError(gone + f"(can't resolve {tilde(shown)})")
    for f in files:
        if not os.path.isfile(f):
            raise OpError(gone + tilde(f))
    return files


def compose_command(kind: str, row: Row, *, down: bool = False) -> Command:
    """The command for `kind` (down, up, build, build_nc) on a stack or a container. `down` marks a stack that is
    no longer running; "down" on it raises OpError("forget"), which the caller handles as forgetting the stack."""
    if kind not in KINDS:
        raise ValueError(f"unknown compose action: {kind}")
    if isinstance(row, Container):
        # A container's actions act on its whole service, every replica included.
        if not row.project or not row.service:
            raise OpError(NOT_COMPOSE)
        services = ["--", row.service]  # a service may be named like a flag
        title = f"{VERBS[kind]} {row.project}/{row.service}"
    else:
        if kind == "down" and down:
            raise OpError(FORGET)
        services = []
        title = f"{VERBS[kind]} {row.project}"

    project, working_dir, provider = row.project, row.working_dir, row.provider
    if provider == "podman-compose" and kind not in PODMAN_COMPOSE_KINDS:
        raise OpError(NOT_SUPPORTED)
    if kind == "down" and provider != "podman-compose":
        return _down_by_label(row.engine, project, services, title)
    try:
        files = [a for f in _config_files(row) for a in ("-f", f)]
    except OpError as e:
        if kind != "down":
            raise
        # podman-compose can't find a project by label alone, and nothing falls back to rm -f or pod rm.
        where = e.text.removeprefix(f"compose file for {project} is gone: ")
        raise OpError(f"no compose file found for {project}; podman-compose needs one to take it down: {where}") from None

    # podman-compose keeps only the last --env-file; it never records an environment_file label itself.
    env_flags = []
    for f in (row.env_file or "").split(","):
        if f.strip():
            env_flags += ["--env-file", f.strip()]
    sub = _subcommand(kind, provider) + services

    if provider == "podman-compose":
        # No --project-directory: cwd is the working dir, so its .env is found.
        return Command(["podman-compose", "-p", project, *files, *env_flags, *sub], working_dir, None, title)

    argv = [row.engine, "compose", "-p", project, "--project-directory", working_dir, *files, *env_flags, *sub]
    env = {**os.environ, "PODMAN_COMPOSE_PROVIDER": "docker-compose"} if row.engine == "podman" else None
    return Command(argv, working_dir, env, title)


def _down_by_label(engine: str, project: str, services: list[str], title: str) -> Command:
    """`compose -p P down [-- service]` with no file: compose v2 finds the project's containers and networks by
    their com.docker.compose.project label, so it works when the compose file is gone. It runs from "/" without
    COMPOSE_FILE, so no compose file in glance's own cwd or environment is loaded in place of the labels. No -v:
    volumes survive."""
    env = None
    if engine == "podman" or "COMPOSE_FILE" in os.environ:
        env = {k: v for k, v in os.environ.items() if k != "COMPOSE_FILE"}
        if engine == "podman":
            env["PODMAN_COMPOSE_PROVIDER"] = "docker-compose"
    return Command([engine, "compose", "-p", project, "down", *services], "/", env, title)


# --- a container outside any compose stack --------------------------------------------------------------------

CONTAINER_KINDS = ("start", "stop", "restart", "rm")
COMPOSE_ROW = "use compose actions for a compose container"
NO_ID = "container has no id"


def container_command(kind: str, c: Container) -> Command:
    """The command for `kind` (start, stop, restart, rm) on one container that belongs to no compose project.

    rm is `rm -f` without -v, so its volumes survive. A container that wt-serve serves is removed through
    `wt-serve down`, which also clears the stubs and state dir it made; start, stop and restart stay plain, since
    `wt-serve up` re-derives the container's name from the worktree and would make a second one for a container
    that was served with --slug. wt-serve only drives docker, so its labels on a podman container change nothing.
    """
    if kind not in CONTAINER_KINDS:
        raise ValueError(f"unknown container action: {kind}")
    if c.project:
        raise OpError(COMPOSE_ROW)
    if not c.id:
        raise OpError(NO_ID)
    title = f"{kind} {c.name}"
    if kind == "rm" and c.engine == "docker" and c.wt_service and c.wt_worktree:
        return Command(["wt-serve", "down", c.wt_service, c.wt_worktree], None, None, title)
    sub = ["rm", "-f"] if kind == "rm" else [kind]
    return Command([c.engine, *sub, "--", c.id], None, None, title)


# --- prune ----------------------------------------------------------------------------------------------------

LEVELS = {
    1: "1  stopped containers, dangling images, unused networks, build cache",
    2: "2  everything in 1, plus unused images",
    3: "3  everything in 2, plus unused volumes",
}
LIST_TIMEOUT = 30
# States that `rm` may take away. Anything else (running, paused, restarting, stopping, removing, unknown) is live: it
# stays, and its image, volumes and networks count as used.
STOPPED_STATES = frozenset({"created", "exited", "dead", "stopped", "configured", "initialized"})
DEFAULT_NETWORKS = frozenset({"bridge", "host", "none", "podman", "docker_gwbridge", "ingress"})
_ERROR = re.compile(r"\berror\b|^\s*\*\s", re.IGNORECASE)  # podman lists each of several errors as "\t* …"
_ERROR_COUNT = re.compile(r"^Error: \d+ errors occurred:?\s*$")  # podman's header above those lines
# "Already gone" only when the line also names one of the step's own ids or names (see _gone).
_GONE = re.compile(r"no such (container|image|network|volume|object)|not found|image not known", re.IGNORECASE)
CHANGED = "{ref}: changed since preview, kept"


@dataclass(frozen=True)
class Item:
    id: str
    label: str
    size: int | None
    # An image with several tags is removed by its tags: `rmi <id>` refuses it without -f. Empty: removed by id.
    refs: tuple[str, ...] = ()


@dataclass(frozen=True)
class PrunePlan:
    engine: str
    level: int
    containers: list[Item]
    images: list[Item]
    networks: list[Item]
    volumes: list[Item]
    cache_bytes: int | None
    # Unused volumes of remembered down stacks: shown, never removed (`U` would need them back).
    kept_volumes: list[Item] = field(default_factory=list)


@dataclass(frozen=True)
class _Refs:
    """What one container references, from `container inspect`."""

    image: str
    volumes: tuple[str, ...]
    networks: tuple[str, ...]


def _rows(text: str, what: str) -> list[dict]:
    """JSON objects from a JSON array (podman), a single object, or NDJSON (docker)."""
    if not text.strip():
        return []
    try:
        doc = json.loads(text)
    except ValueError:
        rows = []
        for line in text.splitlines():
            try:
                row = json.loads(line) if line.strip() else None
            except ValueError as e:
                raise OpError(f"{what}: unreadable output") from e
            if isinstance(row, dict):
                rows.append(row)
        return rows
    if doc is None:
        return []
    if isinstance(doc, dict):
        return [doc]
    if not isinstance(doc, list):
        raise OpError(f"{what}: unexpected output")
    return [r for r in doc if isinstance(r, dict)]


def _bare(image_id: str) -> str:
    return image_id.removeprefix("sha256:")


async def _list(runner: Runner, argv: list[str]) -> str:
    """stdout of a read-only listing; any failure aborts the plan (a partial listing could widen what is removed)."""
    what = " ".join(argv[:3])
    try:
        done = await runner(argv, LIST_TIMEOUT, new_session=True)
    except SourceError as e:
        raise OpError(f"{what}: {e}") from e
    if done.rc != 0:
        # stderr can carry socket paths; only fixed text is surfaced.
        raise OpError(f"{what} exited {done.rc}")
    return done.stdout


async def _containers(runner: Runner, engine: str) -> tuple[list[Container], dict[str, _Refs]]:
    ps = [engine, "ps", "-a", "--no-trunc", "--format", "json"] if engine == "docker" else [
        engine, "ps", "-a", "--format", "json",
    ]
    text = await _list(runner, ps)
    try:
        containers = parse_docker_ps(text) if engine == "docker" else parse_podman_ps(text)
    except SourceError as e:
        raise OpError(str(e)) from e
    containers = [c for c in containers if c.id]
    if not containers:
        return [], {}
    refs = {}
    inspect = await _list(runner, [engine, "container", "inspect", "--", *(c.id for c in containers)])
    for row in _rows(inspect, f"{engine} container inspect"):
        mounts = row.get("Mounts")
        settings = row.get("NetworkSettings")
        networks = settings.get("Networks") if isinstance(settings, dict) else None
        refs[str(row.get("Id") or "")] = _Refs(
            _bare(str(row.get("Image") or "")),
            tuple(
                str(m.get("Name"))
                for m in (mounts if isinstance(mounts, list) else [])
                if isinstance(m, dict) and m.get("Type") == "volume" and m.get("Name")
            ),
            tuple(networks) if isinstance(networks, dict) else (),
        )
    missing = [c.name for c in containers if c.id not in refs]
    if missing:
        # Without its mounts a volume it uses would look unused: never guess.
        raise OpError(f"{engine}: containers changed while listing ({', '.join(missing)}), try again")
    return containers, refs


def _images(text: str, engine: str) -> list[Item]:
    """One item per image id, in listing order; docker lists one row per tag. Dangling is not decided here: it is
    the engine's own `--filter dangling=true` listing."""
    by_id: dict[str, tuple[list[str], int | None]] = {}
    for row in _rows(text, f"{engine} image ls"):
        if engine == "docker":
            iid = str(row.get("ID") or "")
            repo, tag = str(row.get("Repository") or "<none>"), str(row.get("Tag") or "<none>")
            names = [f"{repo}:{tag}"] if repo != "<none>" and tag != "<none>" else []
            size = parse_size(row.get("Size"))
        else:
            iid = str(row.get("Id") or "")
            raw = row.get("Names")
            names = [str(n) for n in raw] if isinstance(raw, list) else []
            size = row.get("Size") if isinstance(row.get("Size"), int) and row.get("Size") >= 0 else None
        if not iid:
            continue
        if iid in by_id:
            by_id[iid][0].extend(n for n in names if n not in by_id[iid][0])
        else:
            by_id[iid] = (names, size)
    return [
        Item(iid, names[0] if names else _bare(iid)[:12], size, tuple(names) if len(names) > 1 else ())
        for iid, (names, size) in by_id.items()
    ]


def _networks(text: str, engine: str) -> list[tuple[str, str]]:
    """(id, name) per network; docker says ID/Name, podman id/name. Without an id the name stands in."""
    out = []
    for row in _rows(text, f"{engine} network ls"):
        name = row.get("Name") or row.get("name")
        nid = row.get("ID") or row.get("id") or name
        if isinstance(name, str) and name and isinstance(nid, str) and (nid, name) not in out:
            out.append((nid, name))
    return out


def _volumes(text: str, what: str) -> dict[str, str | None]:
    """`volume ls` names, in order, each with its compose project (None when it has none)."""
    out: dict[str, str | None] = {}
    for row in _rows(text, what):
        name = row.get("Name") or row.get("name")
        if isinstance(name, str) and name and name not in out:
            out[name] = compose_project(parse_labels(row.get("Labels")))
    return out


async def _cache_bytes(runner: Runner, engine: str) -> int | None:
    """Docker's reclaimable build cache from `system df`. Podman has none to list: its `system df` reports no build
    cache, and `image prune --build-cache` would also prune images the preview never showed."""
    if engine != "docker":
        return None
    try:
        text = await _list(runner, [engine, "system", "df", "--format", "json"])
        rows = _rows(text, f"{engine} system df")
    except OpError:
        return None
    for row in rows:
        if row.get("Type") == "Build Cache":
            # Reclaimable ("1.2GB (80%)"), not Size: `builder prune -f` frees only what no build holds.
            size = row.get("Reclaimable")
            return parse_size(size.split("(", 1)[0] if isinstance(size, str) else None)
    return None


async def _volume_sizes(runner: Runner, engine: str) -> dict[str, int | None]:
    argv = [engine, "system", "df", "-v", "--format", "json"] if engine == "docker" else [engine, "system", "df", "-v"]
    try:
        text = await _list(runner, argv)
        return parse_docker_df_volumes(text) if engine == "docker" else parse_podman_df_volumes(text)
    except (OpError, SourceError):
        return {}


async def plan_prune(
    runner: Runner,
    engine: str,
    level: int,
    *,
    protected_projects: frozenset[str] = frozenset(),
) -> PrunePlan:
    """Exactly what a prune at `level` removes, read before anything runs. OpError when a listing fails.

    Images used only by stopped containers count as unused, since those containers are removed in the same run.
    Volumes and networks don't: one referenced by any container, running or stopped, is kept. Volumes are listed
    only at level 3; an unused one whose compose project is in `protected_projects` (the remembered stacks) goes in
    `kept_volumes`, never in `volumes`, when that project has no container in this plan's own listing: a stack
    brought down a moment ago is protected before any poll lists it as down, and a live one is not.
    """
    if engine not in ("docker", "podman"):
        raise ValueError(f"unknown engine: {engine}")
    if level not in LEVELS:
        raise ValueError(f"unknown prune level: {level}")
    # One pass, in order, before anything runs; a failed listing stops the rest.
    containers, refs = await _containers(runner, engine)
    images_text = await _list(runner, [engine, "image", "ls", "--no-trunc", "--format", "json"])
    dangling_text = await _list(runner, [engine, "image", "ls", "--filter", "dangling=true", "--no-trunc", "--format",
                                         "json"])
    networks_text = await _list(runner, [engine, "network", "ls", "--no-trunc", "--format", "json"])
    cache = await _cache_bytes(runner, engine)
    stopped = [c for c in containers if c.state.lower() in STOPPED_STATES]
    gone = {c.id for c in stopped}
    staying = [refs[c.id] for c in containers if c.id not in gone]
    down_projects = protected_projects - {c.project for c in containers if c.project}

    used_images = {r.image for r in staying}
    dangling = {_bare(i.id) for i in _images(dangling_text, engine)}
    images = [
        item
        for item in _images(images_text, engine)
        if _bare(item.id) not in used_images and (level >= 2 or _bare(item.id) in dangling)
    ]
    # Removed by id (a name can be reused by a new network after the preview), shown by name.
    attached = {n for r in refs.values() for n in r.networks}
    networks = [
        Item(nid, name, None) for nid, name in _networks(networks_text, engine)
        if name not in DEFAULT_NETWORKS and name not in attached and nid not in attached
    ]
    volumes, kept = [], []
    if level >= 3:
        listed = _volumes(await _list(runner, [engine, "volume", "ls", "--format", "json"]), f"{engine} volume ls")
        mounted = {v for r in refs.values() for v in r.volumes}
        unused = [n for n in listed if n not in mounted]
        sizes = await _volume_sizes(runner, engine) if unused else {}
        for n in unused:
            project = listed[n]
            if project is not None and project in down_projects:
                kept.append(Item(n, f"{n}  (down stack {project})", sizes.get(n)))
            else:
                volumes.append(Item(n, n, sizes.get(n)))
    return PrunePlan(
        engine,
        level,
        [Item(c.id, c.name, None) for c in stopped],
        images,
        networks,
        volumes,
        cache,
        kept,
    )


def _steps(plan: PrunePlan) -> list[tuple[list[str], list[str]]]:
    """(argv, the ids and names it removes) per step, in order; an empty category has no step."""
    e = plan.engine
    steps = []
    if plan.containers:
        # No -f: a container restarted after the preview is refused, not killed.
        ids = [c.id for c in plan.containers]
        steps.append(([e, "rm", *ids], ids))
    if plan.images:
        # --no-prune: untagged parents the preview didn't list stay.
        refs = [r for i in plan.images for r in (i.refs or (i.id,))]
        steps.append(([e, "rmi", "--no-prune", *refs], refs))
    if plan.networks:
        ids = [n.id for n in plan.networks]
        steps.append(([e, "network", "rm", *ids], ids))
    if plan.level >= 3 and plan.volumes:
        names = [v.id for v in plan.volumes]
        steps.append(([e, "volume", "rm", *names], names))
    if plan.cache_bytes and e == "docker":
        steps.append(([e, "builder", "prune", "-f"], []))
    return steps


def prune_steps(plan: PrunePlan) -> list[list[str]]:
    """argv lists that delete exactly the plan's items, in order; an empty category has no step."""
    return [argv for argv, _targets in _steps(plan)]


async def _unmoved(runner: Runner, plan: PrunePlan) -> tuple[list[Item], list[str]]:
    """The plan's images whose tags still point at the previewed id, and a line per tag that doesn't.

    An image removed by its tags is kept whole when any tag moved or can't be resolved any more.
    """
    kept, notes = [], []
    for item in plan.images:
        changed = []
        for ref in item.refs:
            argv = [plan.engine, "image", "inspect", "--format", "{{.Id}}", ref]
            try:
                done = await runner(argv, LIST_TIMEOUT, new_session=True)
            except SourceError:
                done = None
            if done is None or done.rc != 0 or _bare(done.stdout.strip()) != _bare(item.id):
                changed.append(ref)
        if changed:
            notes += [CHANGED.format(ref=r) for r in changed]
        else:
            kept.append(item)
    return kept, notes


def _gone(line: str, targets: list[str]) -> bool:
    """An error that says one of this step's own items no longer exists."""
    if not _GONE.search(line):
        return False
    return any(t in line or _bare(t) in line for t in targets)


async def run_prune(
    streamer: Streamer,
    plan: PrunePlan,
    on_line: Callable[[str], None],
    *,
    runner: Runner,
) -> list[str]:
    """Run every step, passing each output line to on_line; returns the failure lines.

    Right before `rmi`, each tag is resolved again through `runner`; an image whose tag moved since the preview is
    kept and reported. A step that fails doesn't stop the rest. An error that names one of the step's own items as
    already gone ("No such …", "not found", "image not known") is not a failure.
    """
    failures = []
    for argv, targets in _steps(plan):
        if argv[1] == "rmi":
            images, notes = await _unmoved(runner, plan)
            for note in notes:
                on_line(note)
            failures += notes
            pruned = _steps(PrunePlan(plan.engine, plan.level, [], images, [], [], None))
            if not pruned:
                continue
            argv, targets = pruned[0]
        lines: list[str] = []

        def collect(line: str) -> None:
            lines.append(line)  # noqa: B023 (only called while this iteration's step runs)
            on_line(line)

        try:
            rc = await streamer(argv, collect)
        except SourceError as e:
            failures.append(str(e))
            continue
        if rc == 0:
            continue
        errors = [line for line in lines if _ERROR.search(line)]
        if not errors:
            verb = argv[:3] if argv[1] in ("network", "volume", "builder") else argv[:2]
            failures.append(f"{' '.join(verb)} exited {rc}")
            continue
        failures += [line for line in errors if not _gone(line, targets) and not _ERROR_COUNT.match(line)]
    return failures
