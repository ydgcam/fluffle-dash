import asyncio
import json
from pathlib import Path

import pytest

from glance.config import ContainersConfig
from glance.run import Completed
from glance.snapshot import SourceError
from glance.sources.containers import (
    Disk,
    EngineTotals,
    fetch_disk,
    parse_docker_df,
    parse_docker_df_volumes,
    parse_docker_ps_size,
    parse_podman_df,
    parse_podman_df_volumes,
    parse_podman_inspect,
    parse_podman_ps_size,
)

FIXTURES = Path(__file__).parent / "fixtures"


def _fx(name):
    return (FIXTURES / name).read_text()


A, B, C, D, E = ("a" * 64, "b" * 64, "c" * 64, "d" * 64, "e" * 64)
GIB = 1024**3

DOCKER_PS_SIZE = ["docker", "ps", "-a", "--no-trunc", "--size", "--format", "json"]
DOCKER_DF = ["docker", "system", "df", "--format", "json"]
DOCKER_DF_V = ["docker", "system", "df", "-v", "--format", "json"]
PODMAN_PS_SIZE = ["podman", "ps", "-a", "--size", "--format", "json"]
PODMAN_DF = ["podman", "system", "df", "--format", "json"]
PODMAN_DF_V = ["podman", "system", "df", "-v"]
PODMAN_MACHINE = ["podman", "machine", "inspect"]
PODMAN_INSPECT_PREFIX = ["podman", "inspect", "--format", "json"]


def _ok(text):
    return Completed(0, text, "")


def _good():
    return {
        tuple(DOCKER_PS_SIZE): _ok(_fx("docker_ps_size.ndjson")),
        tuple(DOCKER_DF): _ok(_fx("docker_system_df.ndjson")),
        tuple(DOCKER_DF_V): _ok(_fx("docker_system_df_v.json")),
        tuple(PODMAN_PS_SIZE): _ok(_fx("podman_ps_size.json")),
        tuple(PODMAN_DF): _ok(_fx("podman_system_df.json")),
        tuple(PODMAN_DF_V): _ok(_fx("podman_system_df_v.txt")),
        tuple(PODMAN_MACHINE): _ok(_fx("podman_machine_inspect.json")),
        tuple(PODMAN_INSPECT_PREFIX): _ok(_fx("podman_inspect.json")),
    }


def _runner(responses, calls=None):
    async def runner(argv, timeout):
        if calls is not None:
            calls.append((list(argv), timeout))
        key = tuple(argv[:4]) if argv[:4] == PODMAN_INSPECT_PREFIX else tuple(argv)
        r = responses[key]
        if isinstance(r, Exception):
            raise r
        return r

    return runner


def _fetch(responses, cfg=None, platform="darwin", calls=None):
    return asyncio.run(fetch_disk(cfg or ContainersConfig(), _runner(responses, calls), platform))


# --- parsers -----------------------------------------------------------------------------------------------------


def test_docker_size_string_is_layer_only():
    out = parse_docker_ps_size(_fx("docker_ps_size.ndjson"))
    assert out[A][0] == 28_400_000  # "28.4MB (virtual 202MB)": the virtual size is never used
    assert out[B][0] == 1500
    assert out[C][0] == 0


def test_docker_mounts_long_names_and_binds_excluded():
    out = parse_docker_ps_size(_fx("docker_ps_size.ndjson"))
    assert out[A][1] == ("shop-database-volume-long", "vol-a")
    assert out[B][1] == ("vol-a",)  # host path is a bind mount
    assert out[C][1] == ()


@pytest.mark.parametrize("size", ["--", "1.2e+03MB (virtual 2GB)", "", None, 5, "(virtual 2GB)"])
def test_docker_odd_size_is_unknown(size):
    out = parse_docker_ps_size(json.dumps({"ID": A, "Size": size, "Mounts": "vol-a"}))
    assert out[A] == (None, ("vol-a",))


def test_docker_ps_size_skips_blank_and_garbage_lines():
    lines = _fx("docker_ps_size.ndjson").splitlines()
    text = "\n".join(["", "garbage", "[1]", '{"Size": "1MB"}', lines[0], "  "])
    assert set(parse_docker_ps_size(text)) == {A}
    assert parse_docker_ps_size("") == {}
    with pytest.raises(SourceError):
        parse_docker_ps_size("garbage\nmore")


def test_podman_layer_is_rwsize():
    out = parse_podman_ps_size(_fx("podman_ps_size.json"))
    assert out == {D: 25455, E: 1_000_000, C: 0}


def test_podman_odd_sizes_are_unknown():
    text = json.dumps([
        {"Id": A, "Size": {"rootFsSize": 5}},
        {"Id": B, "Size": None},
        {"Id": C, "Size": {"rwSize": "12"}},
        {"Id": D, "Size": {"rwSize": True}},
        {"Id": E, "Size": {"rwSize": -1}},
        {"Size": {"rwSize": 5}},
        "garbage",
    ])
    assert parse_podman_ps_size(text) == {A: None, B: None, C: None, D: None, E: None}
    for bad in ("", "nope", '{"a": 1}'):
        with pytest.raises(SourceError):
            parse_podman_ps_size(bad)
    assert parse_podman_ps_size("null") == {}


def test_podman_inspect_named_volumes_only():
    out = parse_podman_inspect(_fx("podman_inspect.json"))
    assert out == {D: ("vol-b",), E: ("vol-b", "shop-database-volume-long"), C: ()}


def test_podman_inspect_oddities():
    text = json.dumps([
        {"Id": A, "Mounts": [{"Type": "volume"}, {"Type": "volume", "Name": ""}, {"Type": "tmpfs", "Name": "x"}, "junk"]},
        {"Id": B, "Mounts": None},
        {"Mounts": [{"Type": "volume", "Name": "vol-a"}]},
    ])
    assert parse_podman_inspect(text) == {A: (), B: ()}
    with pytest.raises(SourceError):
        parse_podman_inspect("not json")


def test_docker_df_totals():
    used, reclaimable = parse_docker_df(_fx("docker_system_df.ndjson"))
    assert used == 19_710_000_000 + 28_400_000 + 1_505_000_000 + 1_200_000_000
    assert reclaimable == 5_173_000_000 + 0 + 5_000_000 + 1_200_000_000


def test_docker_df_odd_values_are_unknown_not_partial():
    lines = _fx("docker_system_df.ndjson").splitlines()
    odd = json.dumps({"Type": "Images", "Size": "1.2e+03GB", "Reclaimable": "--"})
    used, reclaimable = parse_docker_df("\n".join([odd, *lines[1:], "", "garbage"]))
    assert used is None and reclaimable is None


def test_docker_df_missing_type_is_unknown():
    lines = _fx("docker_system_df.ndjson").splitlines()
    assert parse_docker_df("\n".join(lines[:3])) == (None, None)


def test_docker_df_unreadable_raises():
    for bad in ("", "garbage", "[1, 2]"):
        with pytest.raises(SourceError):
            parse_docker_df(bad)


def test_podman_df_totals():
    used, reclaimable = parse_podman_df(_fx("podman_system_df.json"))
    assert used == 3_445_079_923 + 1_025_455 + 650_000_000
    assert reclaimable == 2_616_612_955


def test_podman_df_odd_values_are_unknown():
    rows = json.loads(_fx("podman_system_df.json"))
    rows[0]["RawSize"] = "3GB"
    rows[1]["RawReclaimable"] = None
    assert parse_podman_df(json.dumps(rows)) == (None, None)
    assert parse_podman_df(json.dumps(rows[2:])) == (None, None)  # missing types
    for bad in ("", "nope", '{"a": 1}', "null"):
        with pytest.raises(SourceError):
            parse_podman_df(bad)


def test_docker_df_volumes():
    out = parse_docker_df_volumes(_fx("docker_system_df_v.json"))
    assert out == {"shop-database-volume-long": 300_000_000, "vol-a": 1_200_000_000, "vol-b": 5_000_000}


def test_docker_df_volumes_odd():
    text = json.dumps({"Volumes": [{"Name": "vol-a", "Size": "N/A"}, {"Size": "1MB"}, "junk"]})
    assert parse_docker_df_volumes(text) == {"vol-a": None}
    assert parse_docker_df_volumes(json.dumps({"Volumes": None})) == {}
    for bad in ("", "nope", "[]"):
        with pytest.raises(SourceError):
            parse_docker_df_volumes(bad)


def test_podman_df_volumes_text():
    out = parse_podman_df_volumes(_fx("podman_system_df_v.txt"))
    assert out == {"vol-b": 150_000_000, "shop-database-volume-long": 500_000_000}


def test_podman_df_volumes_table_last_or_followed_by_section():
    text = "Local Volumes space usage:\n\nVOLUME NAME  LINKS  SIZE\nvol-a  1  2GB\nweird row\nvol-b 0 1.2e+03MB\n\nOther:\nx 1 5GB\n"
    assert parse_podman_df_volumes(text) == {"vol-a": 2_000_000_000, "vol-b": None}
    assert parse_podman_df_volumes("VOLUME NAME   LINKS   SIZE\n") == {}


@pytest.mark.parametrize("text", ["", "garbage", "Images space usage:\n\nREPOSITORY TAG\n", "VOLUME NAME SIZE\nvol-a 1GB\n"])
def test_podman_df_volumes_unparseable_raises(text):
    with pytest.raises(SourceError):
        parse_podman_df_volumes(text)


# --- fetch_disk --------------------------------------------------------------------------------------------------


def test_fetch_disk_joins_volumes_and_marks_shared():
    disks, totals = _fetch(_good())
    # docker: vol-a is mounted by db and web → counted toward both, both marked shared
    assert disks[("docker", A)] == Disk(layer=28_400_000, volumes=300_000_000 + 1_200_000_000, shared=True)
    assert disks[("docker", B)] == Disk(layer=1500, volumes=1_200_000_000, shared=True)
    assert disks[("docker", C)] == Disk(layer=0, volumes=0, shared=False)
    # podman: vol-b is mounted by web and db
    assert disks[("podman", D)] == Disk(layer=25455, volumes=150_000_000, shared=True)
    assert disks[("podman", E)] == Disk(layer=1_000_000, volumes=150_000_000 + 500_000_000, shared=True)
    assert disks[("podman", C)] == Disk(layer=0, volumes=0, shared=False)
    assert [t.engine for t in totals] == ["podman", "docker"]


def test_bind_mounts_never_count_or_mark_shared():
    responses = _good()
    two_binds = "\n".join([
        json.dumps({"ID": A, "Size": "1MB", "Mounts": "/Users/example/site"}),
        json.dumps({"ID": B, "Size": "1MB", "Mounts": "/Users/example/site"}),
    ])
    responses[tuple(DOCKER_PS_SIZE)] = _ok(two_binds)
    inspect = json.dumps([
        {"Id": D, "Mounts": [{"Type": "bind", "Name": "vol-b", "Source": "/x", "Destination": "/y"}]},
        {"Id": E, "Mounts": [{"Type": "bind", "Name": "vol-b", "Source": "/x", "Destination": "/y"}]},
        {"Id": C, "Mounts": []},
    ])
    responses[tuple(PODMAN_INSPECT_PREFIX)] = _ok(inspect)
    disks, _ = _fetch(responses)
    for key in (("docker", A), ("docker", B), ("podman", D), ("podman", E)):
        assert disks[key].volumes == 0
        assert disks[key].shared is False


def test_totals_come_from_system_df_not_the_per_container_sum():
    disks, totals = _fetch(_good())
    by = {t.engine: t for t in totals}
    docker_sum = sum((d.layer or 0) + (d.volumes or 0) for (e, _), d in disks.items() if e == "docker")
    podman_sum = sum((d.layer or 0) + (d.volumes or 0) for (e, _), d in disks.items() if e == "podman")
    assert by["docker"].used == 19_710_000_000 + 28_400_000 + 1_505_000_000 + 1_200_000_000
    assert by["docker"].used != docker_sum
    assert by["podman"].used == 3_445_079_923 + 1_025_455 + 650_000_000
    assert by["podman"].used != podman_sum
    assert by["docker"].reclaimable == 6_378_000_000
    assert by["podman"].reclaimable == 2_616_612_955
    assert by["docker"].error is None and by["podman"].error is None


def test_totals_present_even_when_per_container_calls_fail():
    responses = _good()
    responses[tuple(DOCKER_PS_SIZE)] = Completed(1, "", "boom")
    responses[tuple(PODMAN_PS_SIZE)] = Completed(125, "", "boom")
    disks, totals = _fetch(responses)
    assert disks == {}
    assert all(t.used is not None and t.error is None for t in totals)


def test_podman_df_v_unparseable_gives_vol_unknown_totals_still_present():
    responses = _good()
    responses[tuple(PODMAN_DF_V)] = _ok("something podman printed that has no volume table\n")
    disks, totals = _fetch(responses)
    assert disks[("podman", D)] == Disk(layer=25455, volumes=None, shared=True)
    assert disks[("podman", E)].volumes is None
    assert disks[("podman", C)].volumes == 0  # no named volumes: nothing unknown
    assert disks[("docker", A)].volumes == 1_500_000_000  # the other engine is untouched
    podman = next(t for t in totals if t.engine == "podman")
    assert podman.used == 3_445_079_923 + 1_025_455 + 650_000_000
    assert podman.error is None


def test_podman_df_v_failing_rc_gives_vol_unknown():
    responses = _good()
    responses[tuple(PODMAN_DF_V)] = Completed(125, "", "Error: something")
    disks, _ = _fetch(responses)
    assert disks[("podman", E)].volumes is None


def test_podman_inspect_failure_gives_vol_unknown():
    responses = _good()
    responses[tuple(PODMAN_INSPECT_PREFIX)] = SourceError("podman timed out")
    disks, _ = _fetch(responses)
    assert {disks[("podman", i)].volumes for i in (D, E, C)} == {None}
    assert {disks[("podman", i)].shared for i in (D, E, C)} == {False}
    assert disks[("podman", D)].layer == 25455


def test_unmatched_volume_is_unknown():
    responses = _good()
    responses[tuple(DOCKER_DF_V)] = _ok(json.dumps({"Volumes": [{"Name": "vol-a", "Size": "1.2GB"}]}))
    disks, _ = _fetch(responses)
    assert disks[("docker", A)].volumes is None  # shop-database-volume-long has no size
    assert disks[("docker", B)].volumes == 1_200_000_000


def test_podman_inspect_is_one_call_with_all_ids_and_10s():
    calls = []
    _fetch(_good(), calls=calls)
    inspects = [c for c in calls if c[0][:4] == PODMAN_INSPECT_PREFIX]
    assert len(inspects) == 1
    argv, timeout = inspects[0]
    assert argv[4] == "--"  # ids can never be read as options
    assert sorted(argv[5:]) == sorted([D, E, C])
    assert timeout == 10


def test_argv_and_timeouts():
    calls = []
    _fetch(_good(), calls=calls)
    timeouts = {tuple(a[:4]) if a[:4] == PODMAN_INSPECT_PREFIX else tuple(a): t for a, t in calls}
    assert timeouts == {
        tuple(DOCKER_PS_SIZE): 10,
        tuple(PODMAN_PS_SIZE): 10,
        tuple(DOCKER_DF_V): 10,
        tuple(PODMAN_DF_V): 10,
        tuple(PODMAN_INSPECT_PREFIX): 10,
        tuple(DOCKER_DF): 5,
        tuple(PODMAN_DF): 5,
        tuple(PODMAN_MACHINE): 5,
    }
    for argv, _ in calls:
        if argv[:2] == ["docker", "ps"]:
            assert "--no-trunc" in argv


def test_no_podman_inspect_without_containers():
    responses = _good()
    responses[tuple(PODMAN_PS_SIZE)] = _ok("[]")
    calls = []
    disks, _ = _fetch(responses, calls=calls)
    assert not [c for c in calls if c[0][:2] == ["podman", "inspect"]]
    assert not [k for k in disks if k[0] == "podman"]


def test_capacity_podman_machine_on_darwin_and_docker_config():
    _, totals = _fetch(_good(), cfg=ContainersConfig(docker_disk_gb=128))
    by = {t.engine: t for t in totals}
    assert by["podman"].capacity == 100 * GIB
    assert by["docker"].capacity == 128 * GIB


def test_capacity_unknown():
    calls = []
    _, totals = _fetch(_good(), cfg=ContainersConfig(docker_disk_gb=0), platform="linux", calls=calls)
    by = {t.engine: t for t in totals}
    assert by["docker"].capacity is None
    assert by["podman"].capacity is None
    assert not [c for c in calls if c[0][:3] == PODMAN_MACHINE]  # machine inspect is darwin-only


@pytest.mark.parametrize("machine", [
    Completed(125, "", "no machine"),
    _ok("garbage"),
    _ok("[]"),
    _ok(json.dumps([{"Resources": {"DiskSize": "100"}}])),
    _ok(json.dumps([{"Resources": {"DiskSize": 0}}])),
    _ok(json.dumps([{"Resources": None}])),
    SourceError("podman timed out"),
])
def test_podman_capacity_unknown_on_odd_machine_inspect(machine):
    responses = _good()
    responses[tuple(PODMAN_MACHINE)] = machine
    _, totals = _fetch(responses)
    podman = next(t for t in totals if t.engine == "podman")
    assert podman.capacity is None
    assert podman.used is not None and podman.error is None


def test_docker_down_podman_up():
    responses = _good()
    down = Completed(1, "", "Cannot connect to the Docker daemon at unix:///Users/example/.docker/run/docker.sock.")
    for argv in (DOCKER_PS_SIZE, DOCKER_DF, DOCKER_DF_V):
        responses[tuple(argv)] = down
    disks, totals = _fetch(responses, cfg=ContainersConfig(docker_disk_gb=64))
    by = {t.engine: t for t in totals}
    assert by["docker"] == EngineTotals("docker", None, None, 64 * GIB, "docker: not running")
    assert "sock" not in by["docker"].error
    assert by["podman"].error is None and by["podman"].used is not None
    assert {k[0] for k in disks} == {"podman"}


def test_podman_failing_docker_intact():
    responses = _good()
    for key in list(responses):
        if key[0] == "podman":
            responses[key] = Completed(125, "", "Error: secret /Users/example/path")
    disks, totals = _fetch(responses)
    by = {t.engine: t for t in totals}
    assert by["podman"].used is None and by["podman"].reclaimable is None
    assert by["podman"].error == "podman system df exited 125"
    assert by["docker"].error is None and by["docker"].used is not None
    assert {k[0] for k in disks} == {"docker"}


@pytest.mark.parametrize("exc,expected", [
    (SourceError("docker not installed", stop=True), "docker not installed"),
    (SourceError("docker timed out"), "docker timed out"),
    (OSError("permission denied /secret"), "docker not runnable"),
])
def test_engine_exceptions_never_raise(exc, expected):
    responses = _good()
    for argv in (DOCKER_PS_SIZE, DOCKER_DF, DOCKER_DF_V):
        responses[tuple(argv)] = exc
    disks, totals = _fetch(responses)
    docker = next(t for t in totals if t.engine == "docker")
    assert docker.error == expected and docker.used is None
    assert next(t for t in totals if t.engine == "podman").error is None


def test_docker_df_unreadable_is_fixed_error_text():
    responses = _good()
    responses[tuple(DOCKER_DF)] = _ok("garbage only")
    _, totals = _fetch(responses)
    docker = next(t for t in totals if t.engine == "docker")
    assert docker.error == "docker system df: unreadable output"
    assert docker.used is None


def test_docker_df_permission_denied_is_fixed_text():
    responses = _good()
    responses[tuple(DOCKER_DF)] = Completed(
        1, "", "permission denied while trying to connect to the Docker daemon socket at unix:///var/run/docker.sock",
    )
    _, totals = _fetch(responses)
    assert next(t for t in totals if t.engine == "docker").error == "docker: no permission"


def test_docker_df_other_failure_is_fixed_text():
    responses = _good()
    responses[tuple(DOCKER_DF)] = Completed(2, "", "some error with tcp://localhost:2375 refused")
    _, totals = _fetch(responses)
    assert next(t for t in totals if t.engine == "docker").error == "docker system df exited 2"


def test_disabled_engine_not_run():
    calls = []
    disks, totals = _fetch(_good(), cfg=ContainersConfig(docker=False), calls=calls)
    assert [t.engine for t in totals] == ["podman"]
    assert not [c for c in calls if c[0][0] == "docker"]
    assert {k[0] for k in disks} == {"podman"}
