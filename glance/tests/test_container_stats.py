import asyncio
import json
from pathlib import Path

import pytest

from glance.config import ContainersConfig
from glance.run import Completed
from glance.snapshot import SourceError
from glance.sources.containers import (
    Stats,
    fetch_stats,
    find_stats,
    parse_docker_stats,
    parse_podman_stats,
    parse_size,
)

FIXTURES = Path(__file__).parent / "fixtures"
PODMAN = (FIXTURES / "podman_stats.json").read_text()
DOCKER = (FIXTURES / "docker_stats.ndjson").read_text()
PODMAN_ARGV = ["podman", "stats", "--no-stream", "--format", "json"]
DOCKER_ARGV = ["docker", "stats", "--no-stream", "--format", "json"]


@pytest.mark.parametrize("text,expected", [
    ("28.4MB", 28_400_000),
    ("1.2GiB", round(1.2 * 1024**3)),
    ("0B", 0),
    ("10.5MiB", round(10.5 * 1024**2)),
    ("139.6MB", 139_600_000),
    ("4.095GB", 4_095_000_000),
    ("3kB", 3000),
    ("3KiB", 3072),
    ("512", 512),
    (" 7B ", 7),
])
def test_parse_size_ok(text, expected):
    assert parse_size(text) == expected


@pytest.mark.parametrize("text", [
    "", "--", "abc", "1.2e+03MB", "1e3", "nan", "inf", "-5MB", "5 parsecs", "MB", "1.2.3MB", None, 5, "12 MB extra",
    "\u0661\u0662MB", "\uff15MB", "1\u0662KiB",
])
def test_parse_size_unknown(text):
    assert parse_size(text) is None


def test_decimal_vs_binary_differ():
    assert parse_size("1MB") == 1_000_000
    assert parse_size("1MiB") == 1_048_576


def test_parse_podman_stats():
    out = parse_podman_stats(PODMAN)
    assert out["a" * 64] == Stats(cpu_pct=0.52, mem_bytes=139_600_000, mem_pct=3.41)
    assert out["b" * 64].cpu_pct == 0.0
    assert len(out) == 2


def test_parse_docker_stats():
    out = parse_docker_stats(DOCKER)
    assert out["c" * 12] == Stats(cpu_pct=0.5, mem_bytes=round(10.5 * 1024**2), mem_pct=1.2)
    assert out["d" * 12].mem_bytes == round(1.9 * 1024**3)


def test_podman_oddities_become_unknown():
    text = json.dumps([
        {"id": "a" * 64, "cpu_percent": "--", "mem_usage": "--", "mem_percent": "--"},
        {"id": "b" * 64},
        {"id": "c" * 64, "cpu_percent": "1.2e+03%", "mem_usage": "1.2e+03MB / 4GB", "mem_percent": "nan%"},
        {"id": "d" * 64, "cpu_percent": 5, "mem_usage": ["x"], "mem_percent": None},
        {"cpu_percent": "1%"},
        "garbage",
        None,
    ])
    out = parse_podman_stats(text)
    assert set(out) == {"a" * 64, "b" * 64, "c" * 64, "d" * 64}
    for stats in out.values():
        assert stats == Stats(None, None, None)


def test_podman_unreadable_raises_source_error():
    for bad in ("", "not json", '{"a": 1}'):
        with pytest.raises(SourceError):
            parse_podman_stats(bad)
    assert parse_podman_stats("[]") == {}
    assert parse_podman_stats("null") == {}


def test_docker_ndjson_skips_blank_and_garbage():
    text = "\n" + DOCKER.splitlines()[0] + "\n   \nnot json\n[1]\n" + '{"CPUPerc": "1%"}\n' + DOCKER.splitlines()[1]
    out = parse_docker_stats(text)
    assert set(out) == {"c" * 12, "d" * 12}


def test_docker_oddities_become_unknown():
    line = json.dumps({"ID": "e" * 12, "CPUPerc": "--", "MemUsage": "-- / --", "MemPerc": "--"})
    assert parse_docker_stats(line) == {"e" * 12: Stats(None, None, None)}


def test_docker_all_garbage_is_empty_or_error():
    assert parse_docker_stats("") == {}
    with pytest.raises(SourceError):
        parse_docker_stats("garbage\nmore garbage")


def test_find_stats_prefix_unambiguous():
    s1, s2 = Stats(1.0, 1, 1.0), Stats(2.0, 2, 2.0)
    stats = {("docker", "c" * 12): s1, ("podman", "c" * 64): s2}
    assert find_stats(stats, "docker", "c" * 64) is s1  # short stats id, full list id
    assert find_stats(stats, "podman", "c" * 64) is s2  # exact
    assert find_stats(stats, "podman", "c" * 12) is None  # list id shorter than stats id: no match
    assert find_stats(stats, "docker", "d" * 64) is None
    assert find_stats(stats, "docker", "") is None


@pytest.mark.parametrize("sid", ["a", "abc", "a" * 11])
def test_find_stats_short_prefix_never_matches(sid):
    stats = {("docker", sid): Stats(1.0, 1, 1.0)}
    assert find_stats(stats, "docker", "a" * 64) is None


def test_find_stats_twelve_char_prefix_matches():
    stats = {("docker", "a" * 12): Stats(1.0, 1, 1.0)}
    assert find_stats(stats, "docker", "a" * 64) is stats[("docker", "a" * 12)]


def test_find_stats_ambiguous_prefix_is_none():
    p12, p13 = "abcdef012345", "abcdef0123456"
    stats = {("docker", p12): Stats(1.0, 1, 1.0), ("docker", p13): Stats(2.0, 2, 2.0)}
    assert find_stats(stats, "docker", p13 + "0" * 51) is None
    assert find_stats(stats, "docker", p12 + "f" * 52) is stats[("docker", p12)]


def test_find_stats_exact_beats_ambiguity():
    stats = {("docker", "abc"): Stats(1.0, 1, 1.0), ("docker", "abcd"): Stats(2.0, 2, 2.0)}
    assert find_stats(stats, "docker", "abcd") is stats[("docker", "abcd")]


def _runner(responses, calls=None):
    async def runner(argv, timeout):
        if calls is not None:
            calls.append((list(argv), timeout))
        r = responses[argv[0]]
        if isinstance(r, Exception):
            raise r
        return r

    return runner


def test_fetch_stats_both_engines():
    calls = []
    runner = _runner({"podman": Completed(0, PODMAN, ""), "docker": Completed(0, DOCKER, "")}, calls)
    out = asyncio.run(fetch_stats(ContainersConfig(), runner))
    assert set(out) == {("podman", "a" * 64), ("podman", "b" * 64), ("docker", "c" * 12), ("docker", "d" * 12)}
    assert sorted(calls) == [(DOCKER_ARGV, 10), (PODMAN_ARGV, 5)]


def test_fetch_stats_one_engine_failing_contributes_nothing():
    for docker in (
        Completed(1, "", "Cannot connect to the Docker daemon at unix:///secret/path"),
        SourceError("docker not installed", stop=True),
        SourceError("docker timed out"),
        OSError("boom"),
        Completed(0, "garbage", ""),
    ):
        runner = _runner({"podman": Completed(0, PODMAN, ""), "docker": docker})
        out = asyncio.run(fetch_stats(ContainersConfig(), runner))
        assert set(out) == {("podman", "a" * 64), ("podman", "b" * 64)}


def test_fetch_stats_both_failing_is_empty():
    runner = _runner({"podman": Completed(125, "", "x"), "docker": SourceError("docker timed out")})
    assert asyncio.run(fetch_stats(ContainersConfig(), runner)) == {}


def test_fetch_stats_honours_enable_flags():
    calls = []
    runner = _runner({"podman": Completed(0, PODMAN, ""), "docker": Completed(0, DOCKER, "")}, calls)
    out = asyncio.run(fetch_stats(ContainersConfig(docker=False), runner))
    assert {e for e, _ in out} == {"podman"}
    assert [c[0][0] for c in calls] == ["podman"]


def test_non_ascii_digits_are_unknown():
    row = {"ID": "c" * 12, "CPUPerc": "５0%", "MemUsage": "١٢MB / 4GB", "MemPerc": "١٢%"}
    assert parse_docker_stats(json.dumps(row)) == {"c" * 12: Stats(None, None, None)}
