import json

import pytest

from glance.run import Completed
from glance.snapshot import SourceError
from glance.sources.podman import (
    Container,
    fetch_podman,
    group,
    machine_stopped,
    parse_ps,
)

SENTINEL = -62135596800


def _row(**kw):
    row = {
        "AutoRemove": False, "CIDFile": "", "Command": ["sh"], "Created": 1700000000,
        "CreatedAt": "3 hours ago", "ExitCode": 0, "Exited": False, "ExitedAt": SENTINEL,
        "ExposedPorts": None, "Id": "abcdef0123456789abcdef", "Image": "docker.io/library/web:1",
        "ImageID": "ff00", "IsInfra": False, "Labels": None, "Mounts": [],
        "Names": ["web-1"], "Namespaces": {}, "Networks": ["podman"], "Pid": 42,
        "Pod": "", "PodName": "", "Ports": None, "Restarts": 0, "Size": None,
        "StartedAt": 1700000100, "State": "running", "Status": "Up 3 hours (healthy)",
    }
    row.update(kw)
    return row


def _c(name, state="running", project=None, created=1.0):
    return Container(name, "img", state, state, (), project, None, created)


# test_parse_ps_fields moved to test_containers.py::test_parse_podman_fields (Container gained engine and id).


def test_parse_ps_bad_output():
    with pytest.raises(SourceError):
        parse_ps("not json")
    with pytest.raises(SourceError):
        parse_ps("{}")
    assert parse_ps("null") == []


def test_group_and_cap():
    cs = [
        _c("b", project="shop"), _c("a", project="shop"), _c("z"), _c("m"),
        _c("y", project="app"),
    ]
    cs += [_c(f"x{i}", state="exited", created=float(i)) for i in range(7)]
    cs.append(_c("paused", state="paused", created=100.0))
    v = group(cs)
    assert [(p, [c.name for c in cc]) for p, cc in v.running] == [
        ("app", ["y"]), ("shop", ["a", "b"]), (None, ["m", "z"]),
    ]
    assert len(v.exited) == 5 and v.more_exited == 3
    assert [c.name for c in v.exited][:2] == ["paused", "x6"]
    v2 = group(cs[:5] + [_c(f"x{i}", state="exited", created=float(i)) for i in range(7)])
    assert len(v2.exited) == 5 and v2.more_exited == 2


def test_machine_stopped():
    assert machine_stopped('[{"Running": false}]')
    assert machine_stopped("[]")
    assert not machine_stopped('[{"Running": false}, {"Running": true}]')


def _runner(ps, machine=None, calls=None):
    async def runner(argv, timeout):
        if calls is not None:
            calls.append((argv, timeout))
        if argv[:2] == ["podman", "machine"]:
            return machine
        return ps
    return runner


ERR = Completed(125, "", "Cannot connect to Podman. Is it running?\nsecond line")


async def test_fetch_ok():
    calls = []
    v = await fetch_podman(_runner(Completed(0, json.dumps([_row()]), ""), calls=calls), "linux")
    assert calls == [(["podman", "ps", "-a", "--format", "json"], 5)]
    assert v.running[0][1][0].name == "web-1"


async def test_fetch_unreachable_mac():
    m = Completed(0, '[{"Running": false}]', "")
    with pytest.raises(SourceError, match="^podman machine stopped$"):
        await fetch_podman(_runner(ERR, m), "darwin")


async def test_fetch_unreachable_mac_machine_running_or_broken():
    for m in (Completed(0, '[{"Running": true}]', ""), Completed(1, "", "boom"), Completed(0, "garbage", "")):
        with pytest.raises(SourceError, match="^podman: not running$"):
            await fetch_podman(_runner(ERR, m), "darwin")


async def test_fetch_unreachable_linux():
    calls = []
    with pytest.raises(SourceError, match="^podman: not running$"):
        await fetch_podman(_runner(ERR, calls=calls), "linux")
    assert all(a[0][:2] != ["podman", "machine"] for a in calls)


async def test_fetch_error_message_shapes():
    with pytest.raises(SourceError, match="^podman exited 7$"):
        await fetch_podman(_runner(Completed(7, "", "")), "linux")
    with pytest.raises(SourceError, match="^podman exited 1$"):
        await fetch_podman(_runner(Completed(1, "", "x" * 300)), "linux")


async def test_fetch_not_installed():
    async def runner(argv, timeout):
        raise SourceError("podman not installed", stop=True)

    with pytest.raises(SourceError) as e:
        await fetch_podman(runner, "linux")
    assert e.value.stop and "podman not installed" in str(e.value)
