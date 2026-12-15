import json
import os

import pytest

from glance import dockerops
from glance.dockerops import Command, OpError, compose_command
from glance.sources.containers import (
    Container,
    Stack,
    parse_docker_ps,
    parse_podman_ps,
    resolved_config_files,
    stacks_of,
)

KINDS = ("down", "up", "build", "build_nc")


def podman_env() -> dict[str, str]:
    return {**os.environ, "PODMAN_COMPOSE_PROVIDER": "docker-compose"}


@pytest.fixture
def wd(tmp_path):
    work = tmp_path / "shop"
    work.mkdir()
    (work / "compose.yml").write_text("services: {}\n")
    (work / "compose.override.yml").write_text("services: {}\n")
    return str(work)


def stack(wd, engine="docker", provider="compose", files=None, env_file=None) -> Stack:
    if files is None:
        files = (f"{wd}/compose.yml", f"{wd}/compose.override.yml")
    return Stack(engine, "shop", wd, tuple(files), env_file, provider)


def container(wd, engine="docker", provider="compose", files=None, env_file=None, project="shop") -> Container:
    if files is None:
        files = (f"{wd}/compose.yml", f"{wd}/compose.override.yml")
    return Container(
        name="shop-web-1", image="example.com/shop:latest", state="running", status="Up", ports=(),
        project=project, started_at=None, created=None, engine=engine, id="abc123", service="web",
        working_dir=wd, config_files=tuple(files), env_file=env_file, provider=provider,
    )


def compose_base(wd, engine="docker"):
    return [
        engine, "compose", "-p", "shop", "--project-directory", wd,
        "-f", f"{wd}/compose.yml", "-f", f"{wd}/compose.override.yml",
    ]


SUBS = {
    "down": ["down"],
    "up": ["up", "-d"],
    "build": ["--progress", "plain", "build"],
    "build_nc": ["--progress", "plain", "build", "--no-cache"],
}
PC_SUBS = {
    "down": ["down"],
    "up": ["up", "-d"],
    "build": ["build"],
    "build_nc": ["build", "--no-cache"],
}
VERBS = {"down": "down", "up": "up", "build": "build", "build_nc": "build --no-cache"}


# --- docker compose -------------------------------------------------------------------------------------------


@pytest.mark.parametrize("kind", ["up", "build", "build_nc"])
def test_docker_stack(wd, kind):
    cmd = compose_command(kind, stack(wd))
    assert cmd == Command(compose_base(wd) + SUBS[kind], wd, None, f"{VERBS[kind]} shop")


@pytest.mark.parametrize("kind", ["up", "build", "build_nc"])
def test_docker_container(wd, kind):
    cmd = compose_command(kind, container(wd))
    assert cmd == Command(compose_base(wd) + SUBS[kind] + ["--", "web"], wd, None, f"{VERBS[kind]} shop/web")


@pytest.fixture
def no_compose_file_env(monkeypatch):
    monkeypatch.delenv("COMPOSE_FILE", raising=False)


def test_docker_stack_down_by_project_name(wd, no_compose_file_env):
    cmd = compose_command("down", stack(wd))
    assert cmd == Command(["docker", "compose", "-p", "shop", "down"], "/", None, "down shop")


def test_docker_container_down_takes_its_service_down(wd, no_compose_file_env):
    cmd = compose_command("down", container(wd))
    assert cmd == Command(["docker", "compose", "-p", "shop", "down", "--", "web"], "/", None, "down shop/web")


@pytest.mark.parametrize("engine", ["docker", "podman"])
def test_down_needs_no_compose_file(tmp_path, engine, no_compose_file_env):
    """Compose v2 finds the project's containers by label: no -f, no working dir, nothing on disk."""
    gone = str(tmp_path / "gone")
    for row, tail in ((stack(gone, engine), []), (container(gone, engine), ["--", "web"]),
                      (Stack(engine, "shop", None, (), None, "compose"), [])):
        cmd = compose_command("down", row)
        assert cmd.argv == [engine, "compose", "-p", "shop", "down", *tail]
        assert cmd.cwd == "/"


def test_down_ignores_compose_file_from_the_environment(wd, monkeypatch):
    """A COMPOSE_FILE in glance's own environment would make compose load that file instead of the labels."""
    monkeypatch.setenv("COMPOSE_FILE", "/elsewhere/compose.yml")
    docker = compose_command("down", stack(wd))
    assert docker.env is not None and "COMPOSE_FILE" not in docker.env
    podman = compose_command("down", stack(wd, engine="podman"))
    assert "COMPOSE_FILE" not in podman.env and podman.env["PODMAN_COMPOSE_PROVIDER"] == "docker-compose"
    assert compose_command("up", stack(wd)).env is None  # other actions run with the file, as before


# --- podman compose (docker-compose provider) -----------------------------------------------------------------


@pytest.mark.parametrize("kind", ["up", "build", "build_nc"])
def test_podman_compose_provider_stack(wd, kind):
    cmd = compose_command(kind, stack(wd, engine="podman"))
    assert cmd == Command(compose_base(wd, "podman") + SUBS[kind], wd, podman_env(), f"{VERBS[kind]} shop")
    assert cmd.env["PODMAN_COMPOSE_PROVIDER"] == "docker-compose"


def test_podman_compose_provider_down_by_project_and_service(wd, no_compose_file_env):
    s = compose_command("down", stack(wd, engine="podman"))
    assert s == Command(["podman", "compose", "-p", "shop", "down"], "/", podman_env(), "down shop")
    c = compose_command("down", container(wd, engine="podman"))
    assert c == Command(["podman", "compose", "-p", "shop", "down", "--", "web"], "/", podman_env(), "down shop/web")


@pytest.mark.parametrize("kind", ["up", "build", "build_nc"])
def test_podman_compose_provider_container(wd, kind):
    cmd = compose_command(kind, container(wd, engine="podman"))
    assert cmd == Command(
        compose_base(wd, "podman") + SUBS[kind] + ["--", "web"], wd, podman_env(), f"{VERBS[kind]} shop/web",
    )


# --- podman-compose -------------------------------------------------------------------------------------------


@pytest.mark.parametrize("kind", KINDS)
def test_podman_compose_stack(wd, kind):
    s = stack(wd, engine="podman", provider="podman-compose", files=("compose.yml",))
    cmd = compose_command(kind, s)
    argv = ["podman-compose", "-p", "shop", "-f", f"{wd}/compose.yml"] + PC_SUBS[kind]
    assert cmd == Command(argv, wd, None, f"{VERBS[kind]} shop")


@pytest.mark.parametrize("kind", ["up", "build", "build_nc"])
def test_podman_compose_container(wd, kind):
    c = container(wd, engine="podman", provider="podman-compose", files=("compose.yml", "compose.override.yml"))
    cmd = compose_command(kind, c)
    argv = ["podman-compose", "-p", "shop", "-f", f"{wd}/compose.yml", "-f", f"{wd}/compose.override.yml"]
    assert cmd == Command(argv + PC_SUBS[kind] + ["--", "web"], wd, None, f"{VERBS[kind]} shop/web")


def test_podman_compose_container_down_takes_its_service_down(wd):
    c = container(wd, engine="podman", provider="podman-compose", files=("compose.yml",))
    argv = ["podman-compose", "-p", "shop", "-f", f"{wd}/compose.yml", "down", "--", "web"]
    assert compose_command("down", c) == Command(argv, wd, None, "down shop/web")


def test_podman_compose_down_without_compose_file_refuses(tmp_path, monkeypatch):
    """podman-compose can't find a project by label alone; there is no rm -f or pod rm fallback."""
    monkeypatch.setenv("HOME", str(tmp_path))
    work = tmp_path / "shop"
    work.mkdir()
    need = "no compose file found for shop; podman-compose needs one to take it down: "
    for row in (stack(str(work), "podman", "podman-compose", ("compose.yml",)),
                container(str(work), "podman", "podman-compose", ("compose.yml",))):
        with pytest.raises(OpError) as e:
            compose_command("down", row)
        assert e.value.text == need + "~/shop/compose.yml"
    with pytest.raises(OpError) as e:
        compose_command("down", stack(str(tmp_path / "gone"), "podman", "podman-compose", ("compose.yml",)))
    assert e.value.text == need + "~/gone"


def test_podman_compose_has_no_progress_or_project_directory(wd):
    s = stack(wd, engine="podman", provider="podman-compose", files=("compose.yml",))
    for kind in KINDS:
        argv = compose_command(kind, s).argv
        assert "--progress" not in argv
        assert "--project-directory" not in argv


def test_podman_compose_unsupported_subcommand(wd, monkeypatch):
    monkeypatch.setattr(dockerops, "PODMAN_COMPOSE_KINDS", frozenset({"down", "up", "build"}))
    s = stack(wd, engine="podman", provider="podman-compose", files=("compose.yml",))
    with pytest.raises(OpError) as e:
        compose_command("build_nc", s)
    assert e.value.text == "not supported by podman-compose"
    # docker compose is unaffected
    assert compose_command("build_nc", stack(wd)).argv[-1] == "--no-cache"


# --- files, env files -----------------------------------------------------------------------------------------


def test_relative_files_resolved_for_docker_compose(wd):
    cmd = compose_command("up", stack(wd, files=("compose.yml",)))
    assert cmd.argv == [
        "docker", "compose", "-p", "shop", "--project-directory", wd, "-f", f"{wd}/compose.yml", "up", "-d",
    ]


def test_env_files_one_flag_each_in_order(wd):
    env = f"{wd}/.env,{wd}/.env.local"
    cmd = compose_command("up", stack(wd, env_file=env))
    assert cmd.argv == compose_base(wd) + ["--env-file", f"{wd}/.env", "--env-file", f"{wd}/.env.local", "up", "-d"]
    pc = compose_command("up", stack(wd, engine="podman", provider="podman-compose", files=("compose.yml",),
                                     env_file=f"{wd}/.env"))
    assert pc.argv == [
        "podman-compose", "-p", "shop", "-f", f"{wd}/compose.yml", "--env-file", f"{wd}/.env", "up", "-d",
    ]


def test_env_file_path_not_tilded_in_argv(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    work = tmp_path / "shop"
    work.mkdir()
    (work / "compose.yml").write_text("")
    s = stack(str(work), files=(str(work / "compose.yml"),), env_file=str(work / ".env"))
    argv = compose_command("up", s).argv
    assert not any(a.startswith("~") for a in argv)
    assert str(work / ".env") in argv


def test_missing_compose_file_errors(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    work = tmp_path / "shop"
    work.mkdir()
    s = stack(str(work), files=(str(work / "compose.yml"),))
    for kind in ("up", "build", "build_nc"):  # down goes by project name and needs no file
        with pytest.raises(OpError) as e:
            compose_command(kind, s)
        assert e.value.text == "compose file for shop is gone: ~/shop/compose.yml"
    with pytest.raises(OpError) as e:
        compose_command("up", container(str(work), files=(str(work / "compose.yml"),)))
    assert e.value.text == "compose file for shop is gone: ~/shop/compose.yml"


def test_missing_relative_compose_file_errors(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    work = tmp_path / "shop"
    work.mkdir()
    s = stack(str(work), engine="podman", provider="podman-compose", files=("compose.yml",))
    with pytest.raises(OpError) as e:
        compose_command("up", s)
    assert e.value.text == "compose file for shop is gone: ~/shop/compose.yml"


def test_missing_working_dir_errors(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    s = stack(str(tmp_path / "shop"), files=("compose.yml",))
    with pytest.raises(OpError) as e:
        compose_command("build", s)
    assert e.value.text == "compose file for shop is gone: ~/shop"
    with pytest.raises(OpError) as e:
        compose_command("up", Stack("docker", "shop", None, (), None, "compose"))
    assert e.value.text.startswith("compose file for shop is gone: ")


# --- non-compose, down stack ----------------------------------------------------------------------------------


@pytest.mark.parametrize("kind", KINDS)
def test_non_compose_container(wd, kind):
    with pytest.raises(OpError) as e:
        compose_command(kind, container(wd, project=None))
    assert e.value.text == "not part of a compose stack"
    assert str(e.value) == "not part of a compose stack"


def test_down_stack_down_is_forget_sentinel(tmp_path):
    s = stack(str(tmp_path / "gone"), files=("compose.yml",))
    with pytest.raises(OpError) as e:
        compose_command("down", s, down=True)
    assert e.value.text == "forget"


def test_down_stack_other_kinds_are_stack_commands(wd):
    for kind in ("up", "build", "build_nc"):
        assert compose_command(kind, stack(wd), down=True) == compose_command(kind, stack(wd))


def test_unknown_kind(wd):
    with pytest.raises(ValueError):
        compose_command("prune", stack(wd))


# --- provider detection through the parsers -------------------------------------------------------------------


def test_provider_detection_both_engines(wd):
    dc_labels = {
        "com.docker.compose.project": "shop",
        "com.docker.compose.service": "web",
        "com.docker.compose.project.working_dir": wd,
        "com.docker.compose.project.config_files": f"{wd}/compose.yml",
    }
    pc_labels = {
        "io.podman.compose.project": "shop",
        "io.podman.compose.version": "1.6.0",
        "com.docker.compose.project": "shop",
        "com.docker.compose.service": "web",
        "com.docker.compose.project.working_dir": wd,
        "com.docker.compose.project.config_files": "compose.yml",
    }
    docker_line = json.dumps({
        "ID": "d1", "Names": "shop-web-1", "Image": "example.com/shop", "State": "running", "Status": "Up",
        "Labels": ",".join(f"{k}={v}" for k, v in dc_labels.items()),
    })
    [dc] = parse_docker_ps(docker_line + "\n")
    [pdc, ppc] = parse_podman_ps(json.dumps([
        {"Id": "p1", "Names": ["shop-web-1"], "Image": "example.com/shop", "State": "running", "Labels": dc_labels},
        {"Id": "p2", "Names": ["shop-web-1"], "Image": "example.com/shop", "State": "running", "Labels": pc_labels},
    ]))

    up_dc = compose_command("up", dc)
    assert up_dc.argv[:2] == ["docker", "compose"] and up_dc.env is None and up_dc.cwd == wd
    up_pdc = compose_command("up", pdc)
    assert up_pdc.argv[:2] == ["podman", "compose"] and up_pdc.env == podman_env() and up_pdc.cwd == wd
    up_ppc = compose_command("up", ppc)
    assert up_ppc.argv == ["podman-compose", "-p", "shop", "-f", f"{wd}/compose.yml", "up", "-d", "--", "web"]
    assert up_ppc.env is None and up_ppc.cwd == wd

    [sdc] = stacks_of([dc])
    assert compose_command("build", sdc).argv[:2] == ["docker", "compose"]
    [sppc] = stacks_of([ppc])
    assert compose_command("build", sppc).argv[0] == "podman-compose"


# --- safety ---------------------------------------------------------------------------------------------------


def test_no_argv_prunes_or_touches_volumes(wd):
    rows = []
    for engine, provider in (("docker", "compose"), ("podman", "compose"), ("podman", "podman-compose")):
        files = ("compose.yml",) if provider == "podman-compose" else None
        rows += [stack(wd, engine, provider, files), container(wd, engine, provider, files)]
    for row in rows:
        for kind in KINDS:
            argv = compose_command(kind, row).argv
            # Paths are checked from the working dir on: tmp_path itself holds this test's name.
            words = [a[len(wd):] if a.startswith(wd) else a for a in argv]
            assert not any("prune" in a or "volume" in a for a in words), argv
            assert "-v" not in argv, argv
            assert "--volumes" not in argv and "rm" not in argv, argv  # down is compose down, never rm
            if kind == "down" and row.provider != "podman-compose":
                assert "-f" not in argv, argv  # compose finds the project by label, not by file


def test_compose_container_without_service(wd):
    c = Container(
        name="shop-web-1", image="", state="running", status="", ports=(), project="shop", started_at=None,
        created=None, engine="docker", id="abc123", service=None, working_dir=wd, config_files=("compose.yml",),
    )
    with pytest.raises(OpError) as e:
        compose_command("up", c)
    assert e.value.text == "not part of a compose stack"
    with pytest.raises(OpError) as e:  # no service to take down, and no rm -f fallback
        compose_command("down", c)
    assert e.value.text == "not part of a compose stack"


def test_empty_project_is_not_compose(wd):
    with pytest.raises(OpError) as e:
        compose_command("up", container(wd, project=""))
    assert e.value.text == "not part of a compose stack"


def test_podman_compose_run_from_parent_dir(tmp_path):
    # `cd shop && podman-compose -f docker/compose.yml up`: WD is shop/docker, the file is recorded as typed.
    run_dir = tmp_path / "shop"
    (run_dir / "docker").mkdir(parents=True)
    (run_dir / "docker" / "compose.yml").write_text("")
    wd = str(run_dir / "docker")
    s = Stack("podman", "shop", wd, ("docker/compose.yml",), None, "podman-compose")
    cmd = compose_command("up", s)
    assert cmd == Command(["podman-compose", "-p", "shop", "-f", f"{wd}/compose.yml", "up", "-d"], wd, None, "up shop")


def test_unresolvable_files_error(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    work = tmp_path / "shop"
    work.mkdir()
    s = Stack("podman", "shop", str(work), ("docker/compose.yml",), None, "podman-compose")
    with pytest.raises(OpError) as e:
        compose_command("up", s)
    assert e.value.text == "compose file for shop is gone: (can't resolve docker/compose.yml)"


# --- resolved_config_files ------------------------------------------------------------------------------------


def test_resolve_podman_compose_subdir():
    got = resolved_config_files("/repos/shop/docker", ("docker/compose.yml", "docker/extra.yml"), "podman-compose")
    assert got == ("/repos/shop/docker/compose.yml", "/repos/shop/docker/extra.yml")


def test_resolve_podman_compose_default_file():
    assert resolved_config_files("/repos/shop", ("compose.yml",), "podman-compose") == ("/repos/shop/compose.yml",)
    assert resolved_config_files("/repos/shop", ("./compose.yml",), "podman-compose") == ("/repos/shop/compose.yml",)


def test_resolve_podman_compose_other_files_join_run_dir():
    got = resolved_config_files("/repos/shop/docker", ("docker/compose.yml", "override.yml"), "podman-compose")
    assert got == ("/repos/shop/docker/compose.yml", "/repos/shop/override.yml")


def test_resolve_podman_compose_mismatched_suffix():
    assert resolved_config_files("/repos/shop/other", ("docker/compose.yml",), "podman-compose") is None
    assert resolved_config_files("/repos/xdocker", ("docker/compose.yml",), "podman-compose") is None


def test_resolve_podman_compose_dotdot():
    assert resolved_config_files("/repos/other", ("../other/compose.yml",), "podman-compose") is None


def test_resolve_absolute_unchanged():
    files = ("/repos/shop/compose.yml", "/repos/shop/compose.override.yml")
    for provider in ("compose", "podman-compose"):
        assert resolved_config_files("/repos/shop", files, provider) == files
        assert resolved_config_files(None, files, provider) == files


def test_resolve_compose_relative_joins_working_dir():
    got = resolved_config_files("/repos/shop", ("compose.yml", "/repos/shop/extra.yml"), "compose")
    assert got == ("/repos/shop/compose.yml", "/repos/shop/extra.yml")


def test_resolve_no_working_dir_relative_is_none():
    assert resolved_config_files(None, ("compose.yml",), "compose") is None
    assert resolved_config_files(None, ("compose.yml",), "podman-compose") is None


def test_resolve_podman_compose_absolute_first_relative_rest_is_none():
    # The directory podman-compose was run from can't be rebuilt from an absolute first file.
    files = ("/repos/shop/compose.yml", "override.yml")
    assert resolved_config_files("/repos/shop", files, "podman-compose") is None


# --- prune ----------------------------------------------------------------------------------------------------

from glance.dockerops import LEVELS, Item, PrunePlan, plan_prune, prune_steps, run_prune  # noqa: E402
from glance.run import Completed  # noqa: E402

RUN, STOP, CREATED, PAUSED = "a" * 64, "b" * 64, "c" * 64, "d" * 64
I_RUN, I_STOP, I_TAGGED, I_DANGLE, I_DANGLE_USED, I_MULTI = ("1" * 64, "2" * 64, "3" * 64, "4" * 64, "5" * 64,
                                                             "6" * 64)
I_PINNED = "7" * 64  # pulled by digest: no tag, but not dangling either
NETS = ["bridge", "host", "none", "docker_gwbridge", "ingress", "shop_default", "shop_old", "unused_net", "podman"]
NET_ID = {n: f"{i:x}" * 64 for i, n in enumerate(NETS, start=8)}


def _ndjson(rows: list[dict]) -> str:
    return "".join(json.dumps(r) + "\n" for r in rows)


def _inspect(cid, image, volumes=(), binds=(), networks=()):
    mounts = [{"Type": "volume", "Name": v, "Destination": f"/data/{v}"} for v in volumes]
    mounts += [{"Type": "bind", "Source": b, "Destination": "/src"} for b in binds]
    return {"Id": cid, "Image": image, "Mounts": mounts, "NetworkSettings": {"Networks": {n: {} for n in networks}}}


def _containers(prefix: str) -> list[dict]:
    return [
        _inspect(RUN, prefix + I_RUN, ["shop_data"], ["/repos/shop"], ["shop_default"]),
        _inspect(STOP, prefix + I_STOP, ["shop_logs"], (), ["shop_old"]),
        _inspect(CREATED, prefix + I_STOP),
        _inspect(PAUSED, prefix + I_DANGLE_USED, ["shop_cache"], (), ["shop_default"]),
    ]


STATES = {RUN: "running", STOP: "exited", CREATED: "created", PAUSED: "paused"}
NAMES = {RUN: "shop-web-1", STOP: "shop-worker-1", CREATED: "shop-init-1", PAUSED: "shop-cache-1"}
IDS = (RUN, STOP, CREATED, PAUSED)

DOCKER = {
    ("docker", "ps", "-a", "--no-trunc", "--format", "json"): _ndjson(
        [{"ID": c, "Names": NAMES[c], "State": STATES[c], "Image": "example.com/shop:latest"} for c in IDS],
    ),
    ("docker", "container", "inspect", "--", *IDS): json.dumps(_containers("sha256:")),
    ("docker", "image", "ls", "--no-trunc", "--format", "json"): _ndjson([
        {"ID": "sha256:" + I_RUN, "Repository": "example.com/shop", "Tag": "latest", "Size": "120MB"},
        {"ID": "sha256:" + I_STOP, "Repository": "example.com/shop-worker", "Tag": "1.0", "Size": "80MB"},
        {"ID": "sha256:" + I_TAGGED, "Repository": "example.com/tool", "Tag": "latest", "Size": "10MB"},
        {"ID": "sha256:" + I_DANGLE, "Repository": "<none>", "Tag": "<none>", "Size": "5MB"},
        {"ID": "sha256:" + I_DANGLE_USED, "Repository": "<none>", "Tag": "<none>", "Size": "6MB"},
        {"ID": "sha256:" + I_MULTI, "Repository": "example.com/multi", "Tag": "a", "Size": "1MB"},
        {"ID": "sha256:" + I_MULTI, "Repository": "example.com/multi", "Tag": "b", "Size": "1MB"},
        {"ID": "sha256:" + I_PINNED, "Repository": "example.com/pinned", "Tag": "<none>", "Size": "2MB"},
    ]),
    ("docker", "image", "ls", "--filter", "dangling=true", "--no-trunc", "--format", "json"): _ndjson([
        {"ID": "sha256:" + I_DANGLE, "Repository": "<none>", "Tag": "<none>", "Size": "5MB"},
        {"ID": "sha256:" + I_DANGLE_USED, "Repository": "<none>", "Tag": "<none>", "Size": "6MB"},
    ]),
    ("docker", "network", "ls", "--no-trunc", "--format", "json"): _ndjson(
        [{"Name": n, "ID": NET_ID[n]} for n in NETS[:-1]],
    ),
    ("docker", "volume", "ls", "--format", "json"): _ndjson(
        [{"Name": v, "Driver": "local", "Size": "N/A"} for v in ("shop_data", "shop_logs", "shop_cache", "orphan_vol")],
    ),
    ("docker", "system", "df", "--format", "json"): _ndjson([
        {"Type": "Images", "Size": "200MB", "Reclaimable": "50MB (25%)"},
        {"Type": "Build Cache", "Size": "1.5GB", "Reclaimable": "1.2GB (80%)"},
    ]),
    ("docker", "system", "df", "-v", "--format", "json"): json.dumps(
        {"Volumes": [{"Name": "orphan_vol", "Size": "20MB"}, {"Name": "shop_logs", "Size": "3MB"}]},
    ),
}

PODMAN = {
    ("podman", "ps", "-a", "--format", "json"): json.dumps(
        [{"Id": c, "Names": [NAMES[c]], "State": STATES[c], "Image": "example.com/shop:latest"} for c in IDS],
    ),
    ("podman", "container", "inspect", "--", *IDS): json.dumps(_containers("")),
    # dangling comes only from the engine's own filter below, never from these rows
    ("podman", "image", "ls", "--no-trunc", "--format", "json"): json.dumps([
        {"Id": I_RUN, "Names": ["example.com/shop:latest"], "Size": 120_000_000},
        {"Id": I_STOP, "Names": ["example.com/shop-worker:1.0"], "Size": 80_000_000},
        {"Id": I_TAGGED, "Names": ["example.com/tool:latest"], "Size": 10_000_000},
        {"Id": I_DANGLE, "Names": None, "Size": 5_000_000},
        {"Id": I_DANGLE_USED, "Size": 6_000_000},
        {"Id": I_MULTI, "Names": ["example.com/multi:a", "example.com/multi:b"], "Size": 1},
        {"Id": I_PINNED, "Names": [], "Size": 2_000_000},
    ]),
    ("podman", "image", "ls", "--filter", "dangling=true", "--no-trunc", "--format", "json"): json.dumps([
        {"Id": I_DANGLE, "Names": None, "Size": 5_000_000},
        {"Id": I_DANGLE_USED, "Size": 6_000_000},
    ]),
    ("podman", "network", "ls", "--no-trunc", "--format", "json"): json.dumps(
        [{"name": n, "id": NET_ID[n]} for n in ("podman", "shop_default", "shop_old", "unused_net")],
    ),
    ("podman", "volume", "ls", "--format", "json"): json.dumps(
        [{"Name": v, "Driver": "local"} for v in ("shop_data", "shop_logs", "shop_cache", "orphan_vol")],
    ),
    ("podman", "system", "df", "-v"): (
        "Images space usage:\n\nREPOSITORY TAG\n\nLocal Volumes space usage:\n\n"
        "VOLUME NAME   LINKS   SIZE\norphan_vol    0       20MB\nshop_logs     1       3MB\n"
    ),
}


class FakeRunner:
    def __init__(self, outputs: dict[tuple, str], rc: dict[tuple, int] | None = None,
                 stderr: dict[tuple, str] | None = None):
        self.outputs = outputs
        self.rc = rc or {}
        self.stderr = stderr or {}
        self.calls: list[tuple[list[str], float, dict]] = []

    async def __call__(self, argv, timeout, **kw):
        self.calls.append((list(argv), timeout, kw))
        key = tuple(argv)
        assert key in self.outputs, f"unexpected command: {argv}"
        return Completed(self.rc.get(key, 0), self.outputs[key], self.stderr.get(key, ""))

    def argvs(self) -> list[list[str]]:
        return [c[0] for c in self.calls]


def _ids(items: list[Item]) -> list[str]:
    return [i.id for i in items]


def test_levels_exact_copy():
    assert LEVELS == {
        1: "1  stopped containers, dangling images, unused networks, build cache",
        2: "2  everything in 1, plus unused images",
        3: "3  everything in 2, plus unused volumes",
    }


@pytest.mark.parametrize("engine,outputs,prefix", [("docker", DOCKER, "sha256:"), ("podman", PODMAN, "")])
async def test_prune_level1(engine, outputs, prefix):
    runner = FakeRunner(outputs)
    plan = await plan_prune(runner, engine, 1)
    assert plan.engine == engine and plan.level == 1
    # running and paused containers stay; exited and created go
    assert _ids(plan.containers) == [STOP, CREATED]
    assert [c.label for c in plan.containers] == ["shop-worker-1", "shop-init-1"]
    # only dangling, and not the one the paused container uses; never an unused-but-tagged image
    # dangling is the engine's own filter: the digest-only pinned image is not dangling
    assert _ids(plan.images) == [prefix + I_DANGLE]
    assert plan.images[0].size == 5_000_000
    assert [engine, "image", "ls", "--filter", "dangling=true", "--no-trunc", "--format", "json"] in runner.argvs()
    # networks are removed by id, shown by name
    assert _ids(plan.networks) == [NET_ID["unused_net"]]
    assert [n.label for n in plan.networks] == ["unused_net"]
    assert plan.volumes == []
    assert not any("volume" in a for a in runner.argvs())


@pytest.mark.parametrize("engine,outputs,prefix", [("docker", DOCKER, "sha256:"), ("podman", PODMAN, "")])
async def test_prune_level2_unused_images(engine, outputs, prefix):
    plan = await plan_prune(FakeRunner(outputs), engine, 2)
    # the stopped containers' image counts as unused, since those containers are removed in the same run
    assert sorted(_ids(plan.images)) == sorted(prefix + i for i in (I_STOP, I_TAGGED, I_DANGLE, I_MULTI, I_PINNED))
    labels = {i.id: i.label for i in plan.images}
    assert labels[prefix + I_TAGGED] == "example.com/tool:latest"
    assert labels[prefix + I_DANGLE] == I_DANGLE[:12]
    assert plan.volumes == []


@pytest.mark.parametrize("engine,outputs,prefix", [("docker", DOCKER, "sha256:"), ("podman", PODMAN, "")])
async def test_prune_volume_used_by_stopped_container_kept(engine, outputs, prefix):
    plan = await plan_prune(FakeRunner(outputs), engine, 3)
    # volumes: referenced by any container, running or stopped, are kept, though the stopped container is removed
    assert _ids(plan.volumes) == ["orphan_vol"]
    assert plan.volumes[0].size == 20_000_000
    # images follow the other rule: the stopped container's image goes
    assert prefix + I_STOP in _ids(plan.images)
    assert STOP in _ids(plan.containers)


async def test_prune_docker_build_cache_and_podman_none():
    assert (await plan_prune(FakeRunner(DOCKER), "docker", 1)).cache_bytes == 1_200_000_000  # reclaimable
    runner = FakeRunner(PODMAN)
    assert (await plan_prune(runner, "podman", 1)).cache_bytes is None
    assert not any(a[1:3] == ["system", "df"] for a in runner.argvs())


async def test_prune_listings_timeout_and_session():
    runner = FakeRunner(DOCKER)
    await plan_prune(runner, "docker", 3)
    assert runner.calls
    for _argv, timeout, kw in runner.calls:
        assert timeout == 30
        assert kw.get("new_session") is True


async def test_prune_volume_sizes_optional():
    outputs = {k: v for k, v in DOCKER.items() if k[1:4] != ("system", "df", "-v")}
    outputs[("docker", "system", "df", "-v", "--format", "json")] = "garbage"
    plan = await plan_prune(FakeRunner(outputs), "docker", 3)
    assert plan.volumes == [Item("orphan_vol", "orphan_vol", None)]


@pytest.mark.parametrize("key", [
    ("docker", "ps", "-a", "--no-trunc", "--format", "json"),
    ("docker", "container", "inspect", "--", *IDS),
    ("docker", "image", "ls", "--no-trunc", "--format", "json"),
    ("docker", "image", "ls", "--filter", "dangling=true", "--no-trunc", "--format", "json"),
    ("docker", "network", "ls", "--no-trunc", "--format", "json"),
    ("docker", "volume", "ls", "--format", "json"),
])
async def test_prune_listing_failure_aborts(key):
    with pytest.raises(OpError):
        await plan_prune(FakeRunner(DOCKER, {key: 1}), "docker", 3)


async def test_prune_inspect_missing_a_container_aborts():
    outputs = dict(DOCKER)
    outputs[("docker", "container", "inspect", "--", *IDS)] = json.dumps(_containers("sha256:")[:3])
    with pytest.raises(OpError):
        await plan_prune(FakeRunner(outputs), "docker", 3)


async def test_prune_no_containers_skips_inspect():
    outputs = dict(DOCKER)
    outputs[("docker", "ps", "-a", "--no-trunc", "--format", "json")] = ""
    runner = FakeRunner(outputs)
    plan = await plan_prune(runner, "docker", 3)
    assert plan.containers == []
    assert not any(a[1:3] == ["container", "inspect"] for a in runner.argvs())
    assert sorted(_ids(plan.volumes)) == ["orphan_vol", "shop_cache", "shop_data", "shop_logs"]


async def test_prune_bad_level_or_engine():
    with pytest.raises(ValueError):
        await plan_prune(FakeRunner(DOCKER), "docker", 4)
    with pytest.raises(ValueError):
        await plan_prune(FakeRunner(DOCKER), "lxc", 1)


async def test_prune_steps_docker_level3_exact():
    plan = await plan_prune(FakeRunner(DOCKER), "docker", 3)
    steps = prune_steps(plan)
    # no -f: a container restarted after the preview is refused, not killed
    assert steps[0] == ["docker", "rm", STOP, CREATED]
    assert steps[1][:3] == ["docker", "rmi", "--no-prune"]
    # a multi-tagged image is removed by its tags (rmi by id refuses it without -f); others by id
    assert sorted(steps[1][3:]) == sorted([
        "sha256:" + I_STOP, "sha256:" + I_TAGGED, "sha256:" + I_DANGLE, "sha256:" + I_PINNED,
        "example.com/multi:a", "example.com/multi:b",
    ])
    assert steps[2:] == [
        ["docker", "network", "rm", NET_ID["unused_net"]],
        ["docker", "volume", "rm", "orphan_vol"],
        ["docker", "builder", "prune", "-f"],
    ]


async def test_prune_steps_podman_has_no_builder_step():
    steps = prune_steps(await plan_prune(FakeRunner(PODMAN), "podman", 3))
    assert steps[0] == ["podman", "rm", STOP, CREATED]
    assert steps[1][:3] == ["podman", "rmi", "--no-prune"]
    assert sorted(steps[1][3:]) == sorted(
        [I_STOP, I_TAGGED, I_DANGLE, I_PINNED, "example.com/multi:a", "example.com/multi:b"],
    )
    assert steps[2:] == [
        ["podman", "network", "rm", NET_ID["unused_net"]], ["podman", "volume", "rm", "orphan_vol"],
    ]


@pytest.mark.parametrize("engine,outputs", [("docker", DOCKER), ("podman", PODMAN)])
@pytest.mark.parametrize("level", [1, 2, 3])
async def test_prune_steps_never_widen(engine, outputs, level):
    for step in prune_steps(await plan_prune(FakeRunner(outputs), engine, level)):
        text = " ".join(step)
        assert "prune -a" not in text and "--volumes" not in text and "volume prune" not in text, step
        assert "--all" not in step and "-a" not in step and "-f" not in step[:3], step
        if "prune" in step:
            assert step == ["docker", "builder", "prune", "-f"], step
        if level < 3:
            assert "volume" not in step, step


def test_prune_steps_skip_empty_categories():
    empty = PrunePlan("docker", 3, [], [], [], [], None)
    assert prune_steps(empty) == []
    assert prune_steps(PrunePlan("docker", 1, [], [], [], [], 0)) == []
    only_net = PrunePlan("docker", 1, [], [], [Item("unused_net", "unused_net", None)], [], None)
    assert prune_steps(only_net) == [["docker", "network", "rm", "unused_net"]]


def test_prune_steps_level_below_3_never_removes_volumes():
    plan = PrunePlan("docker", 2, [], [], [], [Item("orphan_vol", "orphan_vol", None)], None)
    assert prune_steps(plan) == []


class FakeStreamer:
    def __init__(self, results: dict[str, tuple[int, list[str]]]):
        self.results = results  # keyed by the step's verb ("rm", "rmi", "network", "volume", "builder")
        self.calls: list[list[str]] = []

    async def __call__(self, argv, on_line, **kw):
        self.calls.append(list(argv))
        rc, lines = self.results.get(argv[1], (0, []))
        for line in lines:
            on_line(line)
        return rc


async def test_prune_removes_exact_ids_and_tolerates_gone():
    plan = PrunePlan(
        "docker", 3,
        [Item(STOP, "shop-worker-1", None), Item(CREATED, "shop-init-1", None)],
        [Item("sha256:" + I_TAGGED, "example.com/tool:latest", 10), Item("sha256:" + I_DANGLE, "4444", 5)],
        [Item("unused_net", "unused_net", None)],
        [Item("orphan_vol", "orphan_vol", 20)],
        1000,
    )
    in_use = f"Error response from daemon: conflict: unable to remove repository reference (image {I_TAGGED[:12]})"
    streamer = FakeStreamer({
        "rm": (1, [STOP, f"Error response from daemon: No such container: {CREATED}"]),
        "rmi": (1, [f"Deleted: sha256:{I_DANGLE}", in_use]),
        "network": (1, ["Error response from daemon: network unused_net not found"]),
        "volume": (1, ["Error response from daemon: get orphan_vol: no such volume"]),
        "builder": (0, ["Total:\t1kB"]),
    })
    seen = []
    failures = await run_prune(streamer, plan, seen.append, runner=FakeRunner({}))
    assert streamer.calls == [
        ["docker", "rm", STOP, CREATED],
        ["docker", "rmi", "--no-prune", "sha256:" + I_TAGGED, "sha256:" + I_DANGLE],
        ["docker", "network", "rm", "unused_net"],
        ["docker", "volume", "rm", "orphan_vol"],
        ["docker", "builder", "prune", "-f"],
    ]
    assert failures == [in_use]
    assert in_use in seen and "Total:\t1kB" in seen


async def test_run_prune_podman_gone_messages():
    plan = PrunePlan("podman", 3, [Item(STOP, "w", None)], [Item(I_DANGLE, "i", None)],
                     [Item("unused_net", "unused_net", None)], [Item("orphan_vol", "orphan_vol", None)], None)
    streamer = FakeStreamer({
        "rm": (1, [f'Error: no container with name or ID "{STOP}" found: no such container']),
        "rmi": (1, [f"Error: {I_DANGLE}: image not known"]),
        "network": (1, ["Error: unable to find network with name or ID unused_net: network not found"]),
        "volume": (1, ['Error: no volume with name "orphan_vol" found: no such volume']),
    })
    assert await run_prune(streamer, plan, lambda _l: None, runner=FakeRunner({})) == []


async def test_run_prune_nonzero_without_error_text_fails():
    plan = PrunePlan("docker", 1, [], [], [Item("unused_net", "unused_net", None)], [], None)
    streamer = FakeStreamer({"network": (125, [])})
    failures = await run_prune(streamer, plan, lambda _l: None, runner=FakeRunner({}))
    assert failures == ["docker network rm exited 125"]


async def test_run_prune_continues_after_failure_and_zero_rc_is_success():
    plan = PrunePlan("docker", 2, [Item(STOP, "w", None)], [Item(I_DANGLE, "i", None)], [], [], None)
    streamer = FakeStreamer({"rm": (1, ["Error response from daemon: cannot remove container: permission denied"]),
                             "rmi": (0, ["Error-free line", "Deleted: sha256:" + I_DANGLE])})
    failures = await run_prune(streamer, plan, lambda _l: None, runner=FakeRunner({}))
    assert [c[1] for c in streamer.calls] == ["rm", "rmi"]
    assert failures == ["Error response from daemon: cannot remove container: permission denied"]


async def test_run_prune_engine_missing_is_a_failure():
    from glance.snapshot import SourceError

    async def missing(argv, on_line, **kw):
        raise SourceError(f"{argv[0]} not installed")

    plan = PrunePlan("docker", 1, [Item(STOP, "w", None)], [], [], [], None)
    assert await run_prune(missing, plan, lambda _l: None, runner=FakeRunner({})) == ["docker not installed"]


async def test_run_prune_podman_multi_error_lines():
    plan = PrunePlan("podman", 2, [], [Item(I_DANGLE, "i", None), Item(I_TAGGED, "t", None)], [], [], None)
    in_use = f"\t* image used by {STOP}: image is in use by a container"
    streamer = FakeStreamer({"rmi": (2, [
        "Error: 2 errors occurred:",
        f"\t* {I_DANGLE}: image not known",
        in_use,
    ])})
    assert await run_prune(streamer, plan, lambda _l: None, runner=FakeRunner({})) == [in_use]


async def test_run_prune_all_gone_multi_error_is_not_a_failure():
    plan = PrunePlan("podman", 2, [], [Item(I_DANGLE, "i", None), Item(I_TAGGED, "t", None)], [], [], None)
    streamer = FakeStreamer({"rmi": (2, [
        "Error: 2 errors occurred:",
        f"\t* {I_DANGLE}: image not known",
        f"\t* {I_TAGGED}: image not known",
    ])})
    assert await run_prune(streamer, plan, lambda _l: None, runner=FakeRunner({})) == []


def _inspect_key(engine, ref):
    return (engine, "image", "inspect", "--format", "{{.Id}}", ref)


async def test_run_prune_keeps_image_whose_tag_moved():
    multi = Item("sha256:" + I_MULTI, "example.com/multi:a", 1, ("example.com/multi:a", "example.com/multi:b"))
    tool = Item("sha256:" + I_TAGGED, "example.com/tool:latest", 10, ("example.com/tool:latest", "example.com/tool:1"))
    plan = PrunePlan("docker", 2, [], [multi, tool, Item("sha256:" + I_DANGLE, "4444", 5)], [], [], None)
    runner = FakeRunner({
        _inspect_key("docker", "example.com/multi:a"): "sha256:" + I_MULTI + "\n",
        # retagged after the preview: now points at the running container's image
        _inspect_key("docker", "example.com/multi:b"): "sha256:" + I_RUN + "\n",
        _inspect_key("docker", "example.com/tool:latest"): "sha256:" + I_TAGGED + "\n",
        _inspect_key("docker", "example.com/tool:1"): "sha256:" + I_TAGGED + "\n",
    })
    streamer = FakeStreamer({})
    seen = []
    failures = await run_prune(streamer, plan, seen.append, runner=runner)
    # the whole moved image is kept (neither of its tags removed); the others go as previewed
    assert streamer.calls == [
        ["docker", "rmi", "--no-prune", "example.com/tool:latest", "example.com/tool:1", "sha256:" + I_DANGLE],
    ]
    assert failures == ["example.com/multi:b: changed since preview, kept"]
    assert "example.com/multi:b: changed since preview, kept" in seen
    for _argv, timeout, kw in runner.calls:
        assert timeout == 30 and kw.get("new_session") is True


async def test_run_prune_podman_tag_check_without_prefix():
    item = Item(I_MULTI, "example.com/multi:a", 1, ("example.com/multi:a", "example.com/multi:b"))
    plan = PrunePlan("podman", 2, [], [item], [], [], None)
    runner = FakeRunner({
        _inspect_key("podman", "example.com/multi:a"): I_MULTI + "\n",
        _inspect_key("podman", "example.com/multi:b"): I_MULTI + "\n",
    })
    streamer = FakeStreamer({})
    assert await run_prune(streamer, plan, lambda _l: None, runner=runner) == []
    assert streamer.calls == [["podman", "rmi", "--no-prune", "example.com/multi:a", "example.com/multi:b"]]


async def test_run_prune_tag_gone_since_preview_keeps_image():
    item = Item("sha256:" + I_MULTI, "example.com/multi:a", 1, ("example.com/multi:a", "example.com/multi:b"))
    plan = PrunePlan("docker", 2, [], [item], [], [], None)
    key_b = _inspect_key("docker", "example.com/multi:b")
    runner = FakeRunner(
        {_inspect_key("docker", "example.com/multi:a"): "sha256:" + I_MULTI + "\n", key_b: ""},
        rc={key_b: 1},
        stderr={key_b: "Error: No such image: example.com/multi:b"},
    )
    streamer = FakeStreamer({})
    failures = await run_prune(streamer, plan, lambda _l: None, runner=runner)
    # it can't be confirmed as the previewed image any more: nothing about it is removed
    assert streamer.calls == []
    assert failures == ["example.com/multi:b: changed since preview, kept"]


async def test_run_prune_not_found_without_own_id_is_a_failure():
    plan = PrunePlan("docker", 1, [Item(STOP, "w", None)], [], [Item(NET_ID["unused_net"], "unused_net", None)], [],
                     None)
    exe = "Error: exec: \"docker-credential-x\": executable file not found in $PATH"
    other = "Error response from daemon: No such container: " + "e" * 64
    streamer = FakeStreamer({"rm": (1, [exe, other]),
                             "network": (1, [f"Error response from daemon: network {NET_ID['unused_net']} not found"])})
    failures = await run_prune(streamer, plan, lambda _l: None, runner=FakeRunner({}))
    assert failures == [exe, other]


async def test_run_prune_runner_is_required():
    plan = PrunePlan("docker", 1, [], [], [], [], None)
    with pytest.raises(TypeError):
        await run_prune(FakeStreamer({}), plan, lambda _l: None)


# --- volumes of remembered down stacks are kept

V_LS = {e: (e, "volume", "ls", "--format", "json") for e in ("docker", "podman")}


def _with_stack_volumes(engine: str) -> dict:
    """The engine's listings plus unused volumes labelled for projects "cart" and "blog" (no container uses them)."""
    if engine == "docker":
        # docker's Labels is one "k=v,k=v" string
        rows = [{"Name": v, "Driver": "local", "Labels": ""} for v in ("shop_data", "shop_logs", "shop_cache",
                                                                         "orphan_vol")]
        rows += [
            {"Name": "cart_db", "Driver": "local",
             "Labels": "com.docker.compose.config-hash=abc,com.docker.compose.project=cart,"
                       "com.docker.compose.version=2.30.0,com.docker.compose.volume=db"},
            {"Name": "blog_db", "Driver": "local", "Labels": "com.docker.compose.project=blog"},
        ]
        return {**DOCKER, V_LS[engine]: _ndjson(rows)}
    # podman's Labels is a dict; podman-compose 1.6.0 sets both project labels on the volumes it creates
    rows = [{"Name": v, "Driver": "local", "Labels": {}} for v in ("shop_data", "shop_logs", "shop_cache",
                                                                     "orphan_vol")]
    rows += [
        {"Name": "cart_db", "Driver": "local",
         "Labels": {"io.podman.compose.project": "cart", "com.docker.compose.project": "cart"}},
        {"Name": "blog_db", "Driver": "local", "Labels": {"io.podman.compose.project": "blog"}},
    ]
    return {**PODMAN, V_LS[engine]: json.dumps(rows)}


@pytest.mark.parametrize("engine", ["docker", "podman"])
async def test_prune_keeps_volumes_of_down_stacks(engine):
    plan = await plan_prune(FakeRunner(_with_stack_volumes(engine)), engine, 3, protected_projects=frozenset({"cart"}))
    assert _ids(plan.volumes) == ["orphan_vol", "blog_db"]
    assert [(v.id, v.label) for v in plan.kept_volumes] == [("cart_db", "cart_db  (down stack cart)")]
    assert not any("cart_db" in step for step in prune_steps(plan))
    assert [engine, "volume", "rm", "orphan_vol", "blog_db"] in prune_steps(plan)


@pytest.mark.parametrize("engine", ["docker", "podman"])
async def test_prune_volumes_of_forgotten_stack_are_removable(engine):
    plan = await plan_prune(FakeRunner(_with_stack_volumes(engine)), engine, 3)
    assert _ids(plan.volumes) == ["orphan_vol", "cart_db", "blog_db"]
    assert plan.kept_volumes == []
    assert [engine, "volume", "rm", "orphan_vol", "cart_db", "blog_db"] in prune_steps(plan)


@pytest.mark.parametrize("engine", ["docker", "podman"])
async def test_prune_either_project_label_protects(engine):
    # blog_db carries only io.podman.compose.project on podman; on docker only com.docker.compose.project
    plan = await plan_prune(FakeRunner(_with_stack_volumes(engine)), engine, 3, protected_projects=frozenset({"blog"}))
    assert [v.id for v in plan.kept_volumes] == ["blog_db"]
    assert _ids(plan.volumes) == ["orphan_vol", "cart_db"]


@pytest.mark.parametrize("level", [1, 2])
async def test_prune_kept_volumes_only_at_level3(level):
    plan = await plan_prune(FakeRunner(_with_stack_volumes("docker")), "docker", level,
                            protected_projects=frozenset({"cart"}))
    assert plan.volumes == [] and plan.kept_volumes == []


async def test_run_prune_never_touches_kept_volumes():
    plan = await plan_prune(FakeRunner(_with_stack_volumes("docker")), "docker", 3,
                            protected_projects=frozenset({"cart"}))
    streamer = FakeStreamer({})
    await run_prune(streamer, plan, lambda line: None, runner=FakeRunner({
        ("docker", "image", "inspect", "--format", "{{.Id}}", ref): "sha256:" + I_MULTI
        for ref in ("example.com/multi:a", "example.com/multi:b")
    }))
    assert streamer.calls and not any("cart_db" in argv for argv in streamer.calls)


def _with_stack_containers(engine: str, project: str) -> dict:
    """`_with_stack_volumes`, with the running container labelled for compose project `project`."""
    listings = _with_stack_volumes(engine)
    ps = next(key for key in listings if key[1:3] == ("ps", "-a"))
    rows = dockerops._rows(listings[ps], "ps")
    for row in rows:
        if row.get("ID", row.get("Id")) == RUN:
            row["Labels"] = (f"com.docker.compose.project={project}" if engine == "docker"
                             else {"com.docker.compose.project": project})
    listings[ps] = _ndjson(rows) if engine == "docker" else json.dumps(rows)
    return listings


@pytest.mark.parametrize("engine", ["docker", "podman"])
async def test_prune_remembered_project_with_a_container_is_not_down(engine):
    # Protection is for stacks that are down now, by this listing: one with a container is live.
    runner = FakeRunner(_with_stack_containers(engine, "cart"))
    plan = await plan_prune(runner, engine, 3, protected_projects=frozenset({"cart", "blog"}))
    assert _ids(plan.volumes) == ["orphan_vol", "cart_db"]
    assert [v.id for v in plan.kept_volumes] == ["blog_db"]


@pytest.mark.parametrize("engine", ["docker", "podman"])
async def test_prune_remembered_project_with_no_container_is_down(engine):
    # No poll needed: a remembered project whose containers are gone from this listing is kept.
    runner = FakeRunner(_with_stack_containers(engine, "shop"))
    plan = await plan_prune(runner, engine, 3, protected_projects=frozenset({"cart", "blog", "shop"}))
    assert _ids(plan.volumes) == ["orphan_vol"]
    assert [v.id for v in plan.kept_volumes] == ["cart_db", "blog_db"]


def test_prune_plan_kept_volumes_default_empty():
    assert PrunePlan("docker", 3, [], [], [], [], None).kept_volumes == []


# --- actions on a container outside any compose stack -----------------------------------------------------------


def plain(engine="docker", state="exited", wt=None) -> Container:
    service, worktree = wt or (None, None)
    return Container(
        name="scratch", image="alpine:3", state=state, status="Exited (0)", ports=(), project=None,
        started_at=None, created=None, engine=engine, id="def456", wt_service=service, wt_worktree=worktree,
    )


WT = ("shop", "/Users/example/wt/shop-12")


@pytest.mark.parametrize("engine", ["docker", "podman"])
@pytest.mark.parametrize(("kind", "sub"), [
    ("start", ["start"]),
    ("stop", ["stop"]),
    ("restart", ["restart"]),
    ("rm", ["rm", "-f"]),
])
def test_container_command_plain(engine, kind, sub):
    cmd = dockerops.container_command(kind, plain(engine))
    assert cmd == Command([engine, *sub, "--", "def456"], None, None, f"{kind} scratch")


def test_container_command_rm_keeps_volumes():
    assert "-v" not in dockerops.container_command("rm", plain()).argv


def test_container_command_wt_serve_rm_goes_through_the_script():
    cmd = dockerops.container_command("rm", plain(wt=WT))
    assert cmd == Command(["wt-serve", "down", "shop", "/Users/example/wt/shop-12"], None, None, "rm scratch")


@pytest.mark.parametrize("kind", ["start", "stop", "restart"])
def test_container_command_wt_serve_lifecycle_stays_plain(kind):
    # `wt-serve up` re-derives the slug, so a container served with --slug would get a second container.
    cmd = dockerops.container_command(kind, plain(wt=WT))
    assert cmd.argv == ["docker", kind, "--", "def456"]


def test_container_command_wt_serve_on_podman_is_plain():
    # wt-serve only drives docker; a podman container that happens to carry its labels is a plain container.
    assert dockerops.container_command("rm", plain("podman", wt=WT)).argv == ["podman", "rm", "-f", "--", "def456"]


def test_container_command_refuses_compose_rows(wd):
    with pytest.raises(OpError) as e:
        dockerops.container_command("stop", container(wd))
    assert e.value.text == dockerops.COMPOSE_ROW


@pytest.mark.parametrize("kind", ["up", "down", "build", "build_nc", "prune", ""])
def test_container_command_unknown_kind(kind):
    with pytest.raises(ValueError):
        dockerops.container_command(kind, plain())


def test_container_command_without_id():
    with pytest.raises(OpError):
        dockerops.container_command("stop", Container("x", "", "exited", "", (), None, None, None, "docker", ""))


def test_compose_command_still_refuses_plain_containers():
    with pytest.raises(OpError) as e:
        compose_command("up", plain())
    assert e.value.text == dockerops.NOT_COMPOSE
