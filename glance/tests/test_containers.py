import asyncio
import json
import subprocess
from datetime import datetime, timezone
from pathlib import Path

import pytest

from glance.config import ContainersConfig
from glance.run import Completed
from glance.snapshot import SourceError
from glance.sources import podman as podman_module
from glance.sources.containers import (
    Container,
    EngineList,
    Stack,
    fetch_list,
    fetch_lists,
    group,
    parse_docker_ps,
    parse_podman_ps,
    stack_state,
    stacks_of,
)

FIXTURES = Path(__file__).parent / "fixtures"
DOCKER_PS = (FIXTURES / "docker_ps.ndjson").read_text()
PODMAN_PS = (FIXTURES / "podman_ps.json").read_text()
DOCKER_ARGV = ["docker", "ps", "-a", "--no-trunc", "--format", "json"]
PODMAN_ARGV = ["podman", "ps", "-a", "--format", "json"]
DOCKER_DOWN = Completed(
    1, "",
    "Cannot connect to the Docker daemon at unix:///Users/example/.docker/run/docker.sock. "
    "Is the docker daemon running?\n",
)
PODMAN_DOWN = Completed(125, "", "Cannot connect to Podman. Is it running?\nsecond line")


def _docker_line(**kw) -> str:
    row = {
        "CreatedAt": "2026-12-01 10:00:00 -0500 EST", "ID": "f" * 64, "Image": "img:1", "Labels": "",
        "Mounts": "", "Names": "web", "Ports": "", "State": "running", "Status": "Up 1 hour",
    }
    row.update(kw)
    return json.dumps(row)


def _fake(responses: dict, calls: list | None = None):
    """A runner keyed by argv[0]; a value may be a Completed or an exception to raise."""

    async def runner(argv, timeout):
        if calls is not None:
            calls.append((list(argv), timeout))
        key = " ".join(argv[:2]) if " ".join(argv[:2]) in responses else argv[0]
        out = responses[key]
        if isinstance(out, BaseException):
            raise out
        return out

    return runner


# --- docker parse -----------------------------------------------------------------------------------------------


def test_parse_docker_fixture_skips_blank_and_garbage_lines():
    out = parse_docker_ps(DOCKER_PS)
    assert [c.name for c in out] == ["db", "web", "cache"]
    db = out[0]
    assert db == Container(
        name="db", image="mysql:8", state="running", status="Up 3 hours", ports=("3306→3306",),
        project="shop", started_at=None,
        created=datetime(2026, 12, 1, 15, 0, tzinfo=timezone.utc).timestamp(),
        engine="docker", id="a" * 64, service="db",
    )
    assert all(c.engine == "docker" for c in out)
    assert out[1].ports == ("8080→80", "443")
    assert out[2].project is None and out[2].ports == () and out[2].created is None
    assert out[2].state == "exited"


def test_parse_docker_full_id_kept():
    # --no-trunc: the 64-char ID is kept whole.
    assert parse_docker_ps(_docker_line(ID="0123456789abcdef" * 4))[0].id == "0123456789abcdef" * 4


@pytest.mark.parametrize("text", ["", "\n\n", "   \n"])
def test_parse_docker_empty(text):
    assert parse_docker_ps(text) == []


def test_parse_docker_odd_lines_skipped():
    text = "\n".join([
        "", "garbage {", "[1, 2]", "null", '"string"', "42", _docker_line(Names="cache"), "  ", "{broken json",
    ])
    assert [c.name for c in parse_docker_ps(text)] == ["cache"]


def test_parse_docker_only_garbage_is_an_error():
    with pytest.raises(SourceError, match="^docker ps: unreadable output$"):
        parse_docker_ps("not json\nstill not json\n")


def test_parse_docker_labels():
    def project(labels):
        return parse_docker_ps(_docker_line(Labels=labels))[0].project

    assert project("com.docker.compose.project=shop") == "shop"
    assert project("a=b,com.docker.compose.project=shop,k=v") == "shop"
    assert project("a=b,k=v") is None
    assert project("") is None
    assert project("com.docker.compose.project=") is None
    assert project("noequals,com.docker.compose.project=shop") == "shop"
    assert project(None) is None
    assert project(7) is None


def test_parse_docker_ports():
    def ports(raw):
        return parse_docker_ps(_docker_line(Ports=raw))[0].ports

    assert ports("0.0.0.0:3306->3306/tcp, :::3306->3306/tcp") == ("3306→3306",)
    assert ports("0.0.0.0:8080->80/tcp, [::]:8080->80/tcp") == ("8080→80",)
    assert ports("443/tcp") == ("443",)
    assert ports("0.0.0.0:8000-8001->8000-8001/tcp") == ("8000-8001→8000-8001",)
    assert ports("127.0.0.1:5432->5432/tcp, 53/udp") == ("5432→5432", "53")
    assert ports("") == ()
    assert ports(" , ") == ()
    assert ports(None) == ()
    assert ports(["80"]) == ()


def test_parse_docker_names_and_missing_fields():
    c = parse_docker_ps(_docker_line(Names="web,shop-app/web"))[0]
    assert c.name == "web"
    c = parse_docker_ps(json.dumps({"ID": "abc" * 10}))[0]
    assert c.name == ("abc" * 10)[:12]
    assert (c.image, c.state, c.status, c.ports, c.project, c.created) == ("", "", "", (), None, None)
    assert c.engine == "docker" and c.id == "abc" * 10
    c = parse_docker_ps(json.dumps({}))[0]
    assert c.name == "" and c.id == ""


@pytest.mark.parametrize("raw", [
    "not a date", "", None, 12345, "2026-13-45 99:00:00 -0500 EST", "2026-12-01", "2026-12-01 10:00:00",
])
def test_parse_docker_created_unparseable(raw):
    assert parse_docker_ps(_docker_line(CreatedAt=raw))[0].created is None


def test_parse_docker_created_utc():
    c = parse_docker_ps(_docker_line(CreatedAt="2026-12-01 15:00:00 +0000 UTC"))[0]
    assert c.created == datetime(2026, 12, 1, 15, 0, tzinfo=timezone.utc).timestamp()


# --- podman parse (moved; behaviour unchanged) ------------------------------------------------------------------

SENTINEL = -62135596800


def _prow(**kw):
    row = {
        "Created": 1700000000, "Id": "abcdef0123456789abcdef", "Image": "docker.io/library/web:1",
        "Labels": None, "Names": ["web-1"], "Ports": None, "StartedAt": 1700000100, "State": "running",
        "Status": "Up 3 hours (healthy)",
    }
    row.update(kw)
    return row


def test_parse_podman_fields():
    # Moved from test_podman.py: Container gained engine and id.
    rows = [
        _prow(
            Ports=[
                {"host_ip": "", "container_port": 80, "host_port": 8080, "range": 1, "protocol": "tcp"},
                {"host_ip": "", "container_port": 3306, "host_port": 0, "range": 1, "protocol": "tcp"},
            ],
            Labels={"com.docker.compose.project": "shop"},
        ),
        _prow(
            Names=[], Id="0123456789abcdefXYZ", State="exited", Status="Exited (0) 2 hours ago",
            Exited=True, ExitedAt=1700000500, StartedAt=SENTINEL, Created=0,
        ),
        _prow(Names=["nolabels"], Labels=None, StartedAt=0),
    ]
    out = parse_podman_ps(json.dumps(rows))
    assert out[0] == Container(
        "web-1", "docker.io/library/web:1", "running", "Up 3 hours (healthy)",
        ("8080→80", "3306"), "shop", 1700000100.0, 1700000000.0, "podman", "abcdef0123456789abcdef",
    )
    assert out[1].name == "0123456789ab" and out[1].id == "0123456789abcdefXYZ"
    assert out[1].started_at is None and out[1].created is None
    assert out[1].project is None and out[1].ports == ()
    assert out[2].project is None and out[2].started_at is None


def test_parse_podman_fixture():
    out = parse_podman_ps(PODMAN_PS)
    assert [(c.name, c.state, c.project, c.engine) for c in out] == [
        ("web", "running", "shop", "podman"), ("cache", "exited", None, "podman"),
    ]
    assert out[0].id == "d" * 64


def test_parse_podman_bad_output():
    with pytest.raises(SourceError):
        parse_podman_ps("not json")
    assert parse_podman_ps("null") == []


def test_podman_module_reexports():
    from glance.sources import containers

    assert podman_module.parse_ps is containers.parse_podman_ps
    for name in ("Container", "PodmanView", "group", "machine_stopped", "fetch_podman"):
        assert getattr(podman_module, name) is getattr(containers, name)


def test_container_defaults_keep_old_positional_form():
    c = Container("web", "img", "running", "Up", (), None, None, 1.0)
    assert c.engine == "podman" and c.id == ""


# --- fetch_list ----------------------------------------------------------------------------------------------------


async def test_fetch_list_docker_ok():
    calls = []
    got = await fetch_list("docker", _fake({"docker": Completed(0, DOCKER_PS, "")}, calls), "darwin")
    assert calls == [(DOCKER_ARGV, 5)]
    assert got == EngineList("docker", parse_docker_ps(DOCKER_PS), None)


async def test_fetch_list_docker_not_running_hides_socket_path():
    got = await fetch_list("docker", _fake({"docker": DOCKER_DOWN}), "darwin")
    assert got == EngineList("docker", [], "docker: not running")


@pytest.mark.parametrize("stderr", [
    DOCKER_DOWN.stderr,
    "Cannot connect to the Docker daemon at unix:///var/run/docker.sock. Is the docker daemon running?",
    "failed to connect to the docker API at unix:///Users/example/.docker/run/docker.sock; "
    "check if the path is correct and if the daemon is running: dial unix /Users/example/.docker/run/docker.sock: "
    "connect: no such file or directory",
    "FAILED TO CONNECT TO THE DOCKER API at unix:///var/run/docker.sock",
    "error during connect: open //./pipe/docker_engine: The system cannot find the file specified.",
])
async def test_fetch_list_docker_daemon_down_exact_text(stderr):
    got = await fetch_list("docker", _fake({"docker": Completed(1, "", stderr)}), "darwin")
    assert got == EngineList("docker", [], "docker: not running")


@pytest.mark.parametrize("stderr", [
    "some new failure at /Users/example/.docker/thing",
    "",
])
async def test_fetch_list_docker_other_errors_never_echo_stderr(stderr):
    got = await fetch_list("docker", _fake({"docker": Completed(3, "", stderr)}), "darwin")
    assert got == EngineList("docker", [], "docker exited 3")


@pytest.mark.parametrize("stderr", [
    "permission denied while trying to connect to the Docker daemon socket at unix:///var/run/docker.sock",
    "Got permission denied while trying to connect to the Docker daemon socket at "
    "unix:///Users/example/.docker/run/docker.sock: connect: permission denied",
])
async def test_fetch_list_docker_permission_denied_fixed_text(stderr):
    got = await fetch_list("docker", _fake({"docker": Completed(1, "", stderr)}), "darwin")
    assert got == EngineList("docker", [], "docker: no permission")


async def test_fetch_list_docker_unreadable_output():
    got = await fetch_list("docker", _fake({"docker": Completed(0, "garbage\n", "")}), "darwin")
    assert got == EngineList("docker", [], "docker ps: unreadable output")


@pytest.mark.parametrize("engine", ["docker", "podman"])
async def test_fetch_list_not_installed(engine):
    runner = _fake({engine: SourceError(f"{engine} not installed", stop=True)})
    assert await fetch_list(engine, runner, "darwin") == EngineList(engine, [], f"{engine} not installed")


@pytest.mark.parametrize("engine", ["docker", "podman"])
async def test_fetch_list_timeout(engine):
    runner = _fake({engine: SourceError(f"{engine} timed out")})
    assert await fetch_list(engine, runner, "darwin") == EngineList(engine, [], f"{engine} timed out")


async def test_fetch_list_permission_error_does_not_raise():
    got = await fetch_list("docker", _fake({"docker": PermissionError(13, "denied")}), "darwin")
    assert got.engine == "docker" and got.containers == [] and got.error == "docker not runnable"


async def test_fetch_list_podman_ok():
    calls = []
    got = await fetch_list("podman", _fake({"podman": Completed(0, PODMAN_PS, "")}, calls), "darwin")
    assert calls == [(PODMAN_ARGV, 5)]
    assert got == EngineList("podman", parse_podman_ps(PODMAN_PS), None)


async def test_fetch_list_podman_machine_stopped():
    runner = _fake({"podman": PODMAN_DOWN, "podman machine": Completed(0, '[{"Running": false}]', "")})
    assert await fetch_list("podman", runner, "darwin") == EngineList("podman", [], "podman machine stopped")


async def test_fetch_list_podman_other_error_linux():
    calls = []
    got = await fetch_list("podman", _fake({"podman": PODMAN_DOWN}, calls), "linux")
    assert got == EngineList("podman", [], "podman: not running")
    assert all(argv[:2] != ["podman", "machine"] for argv, _ in calls)


PODMAN_SOCKET_DOWN = (
    "Error: unable to connect to Podman socket: dial unix "
    "/Users/example/.local/share/containers/podman/machine/podman.sock: connect: no such file or directory\n"
)
PODMAN_OTHER = (
    "Error: something unexpected happened\n"
    "while reading /Users/example/.local/share/containers/podman/machine/podman.sock\n"
)


@pytest.mark.parametrize("platform", ["linux", "darwin"])
async def test_fetch_list_podman_socket_down_never_echoes_stderr(platform):
    runner = _fake({"podman": Completed(125, "", PODMAN_SOCKET_DOWN),
                    "podman machine": Completed(0, '[{"Running": true}]', "")})
    got = await fetch_list("podman", runner, platform)
    assert got == EngineList("podman", [], "podman: not running")


@pytest.mark.parametrize("platform", ["linux", "darwin"])
async def test_fetch_list_podman_unknown_error_is_fixed_text(platform):
    runner = _fake({"podman": Completed(125, "", PODMAN_OTHER),
                    "podman machine": Completed(0, '[{"Running": true}]', "")})
    got = await fetch_list("podman", runner, platform)
    assert got == EngineList("podman", [], "podman exited 125")
    for line in PODMAN_OTHER.splitlines():
        for word in line.split():
            assert word not in got.error


async def test_fetch_list_podman_socket_down_machine_stopped_wins():
    runner = _fake({"podman": Completed(125, "", PODMAN_SOCKET_DOWN),
                    "podman machine": Completed(0, '[{"Running": false}]', "")})
    assert await fetch_list("podman", runner, "darwin") == EngineList("podman", [], "podman machine stopped")


async def test_fetch_list_unknown_engine():
    with pytest.raises(ValueError):
        await fetch_list("lxc", _fake({}), "linux")


# --- fetch_lists ---------------------------------------------------------------------------------------------------


async def test_fetch_lists_both_engines_one_failing():
    runner = _fake({"docker": DOCKER_DOWN, "podman": Completed(0, PODMAN_PS, "")})
    got = await fetch_lists(ContainersConfig(), runner, platform="linux")
    assert [e.engine for e in got] == ["podman", "docker"]
    assert got[0].error is None and [c.name for c in got[0].containers] == ["web", "cache"]
    assert got[1] == EngineList("docker", [], "docker: not running")


async def test_fetch_lists_reverse_failure():
    runner = _fake({"docker": Completed(0, DOCKER_PS, ""), "podman": SourceError("podman not installed", stop=True)})
    got = await fetch_lists(ContainersConfig(), runner, platform="linux")
    assert got[0] == EngineList("podman", [], "podman not installed")
    assert got[1].error is None and len(got[1].containers) == 3


@pytest.mark.parametrize(("podman", "docker", "engines"), [
    (True, True, ["podman", "docker"]),
    (True, False, ["podman"]),
    (False, True, ["docker"]),
    (False, False, []),
])
async def test_fetch_lists_honours_enable_flags(podman, docker, engines):
    calls = []
    runner = _fake({"docker": Completed(0, "", ""), "podman": Completed(0, "[]", "")}, calls)
    got = await fetch_lists(ContainersConfig(podman=podman, docker=docker), runner, platform="linux")
    assert [e.engine for e in got] == engines
    assert sorted({argv[0] for argv, _ in calls}) == sorted(engines)


async def test_fetch_lists_runs_engines_concurrently():
    started = []
    release = asyncio.Event()

    async def runner(argv, timeout):
        started.append(argv[0])
        if len(started) == 2:
            release.set()
        await asyncio.wait_for(release.wait(), 1)
        return Completed(0, "[]" if argv[0] == "podman" else "", "")

    got = await fetch_lists(ContainersConfig(), runner, platform="linux")
    assert sorted(started) == ["docker", "podman"] and all(e.error is None for e in got)


# --- the real-binary guard (conftest) -----------------------------------------------------------------------------


@pytest.mark.parametrize("argv", [["docker", "ps"], ["podman", "ps"], ["/usr/local/bin/docker", "ps"]])
def test_guard_refuses_real_engine_exec(argv, no_engine_exec):
    with pytest.raises(AssertionError, match="real container engine"):
        subprocess.Popen(argv, stdin=subprocess.DEVNULL)
    no_engine_exec.calls.clear()


async def test_guard_refuses_default_runner(no_engine_exec):
    with pytest.raises(AssertionError, match="real container engine"):
        await fetch_list("docker", platform="linux")
    assert no_engine_exec.calls == [["docker", "ps", "-a", "--no-trunc", "--format", "json"]]
    no_engine_exec.calls.clear()


def test_guard_lets_other_binaries_through():
    done = subprocess.run(["true"], stdin=subprocess.DEVNULL, check=False)
    assert done.returncode == 0


# --- compose labels and stacks ------------------------------------------------------------------------------------

_COMPOSE = {
    "com.docker.compose.project": "shop",
    "com.docker.compose.service": "web",
    "com.docker.compose.project.working_dir": "/repos/shop",
    "com.docker.compose.project.config_files": "/repos/shop/compose.yml,/repos/shop/compose.override.yml",
    "com.docker.compose.project.environment_file": "/repos/shop/.env",
}
_FILES = ("/repos/shop/compose.yml", "/repos/shop/compose.override.yml")


def _docker_labels(labels: dict) -> str:
    return ",".join(f"{k}={v}" for k, v in labels.items())


def test_parse_podman_compose_labels():
    c = parse_podman_ps(json.dumps([_prow(Labels=_COMPOSE)]))[0]
    assert (c.project, c.service, c.working_dir, c.config_files, c.env_file, c.provider) == (
        "shop", "web", "/repos/shop", _FILES, "/repos/shop/.env", "compose",
    )


def test_parse_docker_compose_labels_two_config_files():
    # config_files holds a comma, so a naive split on "," would cut it apart.
    labels = {"maintainer": "a@example.com", **_COMPOSE, "com.docker.compose.version": "2.30.0", "z": "1"}
    c = parse_docker_ps(_docker_line(Labels=_docker_labels(labels)))[0]
    assert (c.project, c.service, c.working_dir, c.config_files, c.env_file, c.provider) == (
        "shop", "web", "/repos/shop", _FILES, "/repos/shop/.env", "compose",
    )


def test_parse_docker_config_files_last_and_relative():
    labels = "com.docker.compose.project=shop,com.docker.compose.project.config_files=compose.yml,extra.yml"
    c = parse_docker_ps(_docker_line(Labels=labels))[0]
    assert c.config_files == ("compose.yml", "extra.yml")
    assert c.working_dir is None and c.env_file is None and c.service is None


@pytest.mark.parametrize("labels", [None, "", "a=b", 7, ["x"]])
def test_parse_docker_no_compose_labels(labels):
    c = parse_docker_ps(_docker_line(Labels=labels))[0]
    assert (c.service, c.working_dir, c.config_files, c.env_file, c.provider) == (None, None, (), None, "compose")


@pytest.mark.parametrize("labels", [None, {}, {"com.docker.compose.service": 7, "x": None}, "k=v", [1]])
def test_parse_podman_no_or_odd_compose_labels(labels):
    c = parse_podman_ps(json.dumps([_prow(Labels=labels)]))[0]
    assert (c.service, c.working_dir, c.config_files, c.env_file, c.provider) == (None, None, (), None, "compose")


def test_parse_blank_label_values_are_none():
    labels = {
        "com.docker.compose.service": " ", "com.docker.compose.project.working_dir": "",
        "com.docker.compose.project.config_files": " , ", "com.docker.compose.project.environment_file": "",
    }
    for c in (
        parse_podman_ps(json.dumps([_prow(Labels=labels)]))[0],
        parse_docker_ps(_docker_line(Labels=_docker_labels(labels)))[0],
    ):
        assert (c.service, c.working_dir, c.config_files, c.env_file) == (None, None, (), None)


# podman-compose 1.6.0 sets io.podman.compose.project and io.podman.compose.version on every container it creates.
@pytest.mark.parametrize("key", ["io.podman.compose.project", "io.podman.compose.version"])
def test_provider_podman_compose_from_labels(key):
    labels = {**_COMPOSE, key: "shop" if key.endswith("project") else "1.6.0"}
    assert parse_podman_ps(json.dumps([_prow(Labels=labels)]))[0].provider == "podman-compose"
    assert parse_docker_ps(_docker_line(Labels=_docker_labels(labels)))[0].provider == "podman-compose"


def test_container_new_fields_default():
    c = Container("web", "img", "running", "Up", (), None, None, 1.0)
    assert (c.service, c.working_dir, c.config_files, c.env_file, c.provider) == (None, None, (), None, "compose")


def _sc(name, project, created, state="running", engine="podman", **kw):
    return Container(name, "img", state, state, (), project, None, created, engine, name, **kw)


def test_stacks_of_one_per_engine_and_project_sorted():
    cs = [
        _sc("w", "web", 1.0, working_dir="/repos/web"),
        _sc("s1", "shop", 1.0, engine="docker", working_dir="/repos/shop", config_files=("/repos/shop/c.yml",)),
        _sc("s2", "shop", 2.0, state="exited", working_dir="/repos/shop2", provider="podman-compose"),
        _sc("loose", None, 9.0),
    ]
    assert stacks_of(cs) == [
        Stack("docker", "shop", "/repos/shop", ("/repos/shop/c.yml",), None, "compose"),
        Stack("podman", "shop", "/repos/shop2", (), None, "podman-compose"),
        Stack("podman", "web", "/repos/web", (), None, "compose"),
    ]


def test_stacks_of_newest_container_wins():
    cs = [
        _sc("old", "shop", 1.0, working_dir="/repos/old", env_file="/repos/old/.env"),
        _sc("new", "shop", 5.0, working_dir="/repos/shop", config_files=_FILES, provider="podman-compose"),
        _sc("unknown", "shop", None, working_dir="/repos/unknown"),
    ]
    assert stacks_of(cs) == [Stack("podman", "shop", "/repos/shop", _FILES, None, "podman-compose")]
    assert stacks_of(list(reversed(cs))) == stacks_of(cs)


def test_stacks_of_empty():
    assert stacks_of([]) == []
    assert stacks_of([_sc("loose", None, 1.0)]) == []


def test_group_stopped_only_project_gets_a_group_not_exited():
    cs = [
        _sc("db", "shop", 1.0, state="exited"), _sc("web", "shop", 2.0, state="exited"),
        _sc("api", "app", 3.0), _sc("worker", "app", 4.0, state="exited"),
        _sc("loose", None, 5.0), _sc("old", None, 6.0, state="exited"),
    ]
    v = group(cs)
    assert [(p, [c.name for c in cc]) for p, cc in v.running] == [
        ("app", ["api", "worker"]), ("shop", ["db", "web"]), (None, ["loose"]),
    ]
    assert [c.name for c in v.exited] == ["old"] and v.more_exited == 0


def test_group_exited_cap_counts_only_projectless():
    cs = [_sc(f"s{i}", "shop", float(i), state="exited") for i in range(8)]
    cs += [_sc(f"x{i}", None, float(i), state="exited") for i in range(6)]
    v = group(cs)
    assert [c.name for c in v.exited] == ["x5", "x4", "x3", "x2", "x1"] and v.more_exited == 1
    assert len(v.running) == 1 and len(v.running[0][1]) == 8


@pytest.mark.parametrize("states, want", [
    (["running", "running"], "running"),
    (["exited", "created", "paused"], "stopped"),
    (["running", "exited"], "partly running"),
    ([], "stopped"),
])
def test_stack_state(states, want):
    assert stack_state([_sc(f"c{i}", "shop", 1.0, state=s) for i, s in enumerate(states)]) == want


# Docker prints labels from a map, so their order changes between runs. Docker Desktop adds keys with "/".
WORKING_DIR = "com.docker.compose.project.working_dir"
CONFIG_FILES = "com.docker.compose.project.config_files"


@pytest.mark.parametrize("order", [
    ["wd", "bind", "cf", "port"],
    ["cf", "bind", "wd", "port"],
    ["wd", "port", "cf", "bind"],
    ["cf", "port", "bind", "wd"],
    ["bind", "port", "wd", "cf"],
    ["port", "cf", "bind", "wd"],
])
def test_parse_docker_desktop_slash_keys_any_order(order):
    pairs = {
        "wd": f"{WORKING_DIR}=/repos/shop",
        "cf": f"{CONFIG_FILES}=/repos/shop/compose.yml,/repos/shop/compose.override.yml",
        "bind": "desktop.docker.io/binds/0/Source=/repos/shop/data",
        "port": "desktop.docker.io/ports/80/tcp=:8080",
    }
    labels = ",".join(["com.docker.compose.project=shop", *(pairs[k] for k in order)])
    c = parse_docker_ps(_docker_line(Labels=labels))[0]
    assert c.working_dir == "/repos/shop"
    assert c.config_files == _FILES


def test_docker_label_string_edge_cases():
    from glance.sources.containers import _docker_labels

    raw = ",".join([
        "com.docker.compose.depends_on=db:service_started:false,redis:service_healthy:true",
        "com.docker.compose.image=sha256:" + "ab" * 32,
        "opts=a=b",
        "empty=",
        f"{CONFIG_FILES}=compose.yml,/repos/shop/x=y.yml",
        "desktop.docker.io/binds/0/Source=/repos/shop/data",
        "z=1",
    ])
    assert _docker_labels(raw) == {
        "com.docker.compose.depends_on": "db:service_started:false,redis:service_healthy:true",
        "com.docker.compose.image": "sha256:" + "ab" * 32,
        "opts": "a=b",
        "empty": "",
        CONFIG_FILES: "compose.yml,/repos/shop/x=y.yml",
        "desktop.docker.io/binds/0/Source": "/repos/shop/data",
        "z": "1",
    }


# --- one-off containers (`compose run`)


@pytest.mark.parametrize("value, want", [("True", True), ("true", True), ("False", False), ("", False), (None, False)])
def test_parse_oneoff_label_both_engines(value, want):
    labels = dict(_COMPOSE)
    if value is not None:
        labels["com.docker.compose.oneoff"] = value
    assert parse_podman_ps(json.dumps([_prow(Labels=labels)]))[0].oneoff is want
    assert parse_docker_ps(_docker_line(Labels=_docker_labels(labels)))[0].oneoff is want


def test_container_oneoff_defaults_false():
    assert Container("web", "img", "running", "Up", (), None, None, 1.0).oneoff is False


def test_stack_state_ignores_oneoff_containers():
    web = _sc("web", "shop", 1.0)
    run = _sc("shop-web-run-1", "shop", 2.0, state="exited", oneoff=True)
    assert stack_state([web, run]) == "running"
    assert stack_state([_sc("db", "shop", 1.0, state="exited"), _sc("r", "shop", 2.0, oneoff=True)]) == "stopped"
    assert stack_state([web, _sc("db", "shop", 1.0, state="exited"), run]) == "partly running"


WT_LABELS = (
    "com.docker.compose.project=,com.docker.compose.service=,wt-serve.service=shop,"
    "wt-serve.worktree=/Users/example/wt/shop-12,wt-serve.host=shop-12.localhost"
)


def test_parse_docker_wt_serve_labels():
    c = parse_docker_ps(_docker_line(Labels=WT_LABELS))[0]
    assert c.project is None and c.service is None
    assert c.wt_service == "shop"
    assert c.wt_worktree == "/Users/example/wt/shop-12"
    assert c.wt_host == "shop-12.localhost"


def test_parse_podman_wt_serve_labels():
    labels = {"wt-serve.service": "shop", "wt-serve.worktree": "/Users/example/wt/shop-12"}
    c = parse_podman_ps(json.dumps([_prow(Labels=labels)]))[0]
    assert (c.wt_service, c.wt_worktree) == ("shop", "/Users/example/wt/shop-12")


@pytest.mark.parametrize("labels", ["", "a=b", "wt-serve.service=,wt-serve.worktree= ", "wt-serve.service=shop"])
def test_wt_serve_fields_need_both_labels(labels):
    c = parse_docker_ps(_docker_line(Labels=labels))[0]
    assert (c.wt_service, c.wt_worktree) == (None, None)


def test_wt_host_optional_and_ignored_without_service():
    labels = {"wt-serve.service": "shop", "wt-serve.worktree": "/w"}
    assert parse_podman_ps(json.dumps([_prow(Labels=labels)]))[0].wt_host is None
    assert parse_podman_ps(json.dumps([_prow(Labels={"wt-serve.host": "h.localhost"})]))[0].wt_host is None
