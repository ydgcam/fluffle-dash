import json
import os
import stat
import time

import pytest

from fluffle import common
from glance import stacks
from glance.sources.containers import Stack
from glance.ticket import state_dir


def make(tmp_path, project="shop", engine="docker", files=("compose.yml",), provider="compose", create=True):
    work = tmp_path / project
    work.mkdir(exist_ok=True)
    paths = tuple(str(work / f) for f in files)
    if create:
        for p in paths:
            open(p, "w").close()
    return Stack(engine, project, str(work), paths, None, provider)


def test_state_dir_from_env():
    assert str(state_dir()) == os.environ["GLANCE_STATE_DIR"]
    stacks.save({})
    assert (state_dir() / "stacks.json").exists()


def test_round_trip(tmp_path):
    s = make(tmp_path)
    known = stacks.remember({}, [s])
    stacks.save(known)
    assert stacks.load() == {("docker", "shop"): s}
    raw = json.loads((state_dir() / "stacks.json").read_text())
    assert isinstance(raw["stacks"][0]["config_files"], list)
    assert isinstance(raw["stacks"][0]["last_seen"], float)
    assert stat.S_IMODE((state_dir() / "stacks.json").stat().st_mode) == 0o600
    assert [p.name for p in state_dir().iterdir() if p.name.endswith(".tmp")] == []


def test_last_seen_kept_unless_seen(tmp_path):
    s = make(tmp_path)
    known = {("docker", "shop"): s}
    stacks.save(known, seen=[("docker", "shop")])
    path = state_dir() / "stacks.json"
    raw = json.loads(path.read_text())
    raw["stacks"][0]["last_seen"] = 5.0
    path.write_text(json.dumps(raw))
    stacks.save(known)
    assert json.loads(path.read_text())["stacks"][0]["last_seen"] == 5.0
    stacks.save(known, seen=[("docker", "shop")])
    assert json.loads(path.read_text())["stacks"][0]["last_seen"] > 5.0


def test_missing_file_is_empty():
    assert stacks.load() == {}


def test_corrupt_file_is_empty():
    (state_dir() / "stacks.json").write_text("{not json")
    assert stacks.load() == {}


def test_bad_entries_skipped(tmp_path):
    good = make(tmp_path)
    stacks.save({("docker", "shop"): good})
    path = state_dir() / "stacks.json"
    raw = json.loads(path.read_text())
    raw["stacks"] += [{"engine": "docker"}, "x", {"engine": 1, "project": "a", "provider": "p"}]
    path.write_text(json.dumps(raw))
    assert stacks.load() == {("docker", "shop"): good}


def test_remember_refreshes(tmp_path):
    old = make(tmp_path, provider="compose")
    new = Stack("docker", "shop", "/repos/shop2", ("/repos/shop2/c.yml",), "/repos/shop2/.env", "podman-compose")
    other = make(tmp_path, project="blog")
    known = stacks.remember({("docker", "shop"): old}, [new, other])
    assert known[("docker", "shop")] == new
    assert known[("docker", "blog")] == other


def test_down_excludes_live(tmp_path):
    a, b = make(tmp_path), make(tmp_path, project="blog")
    known = stacks.remember({}, [a, b])
    assert stacks.down_stacks(known, [a]) == [b]


def test_same_project_different_engine_is_separate(tmp_path):
    a = make(tmp_path, engine="docker")
    b = make(tmp_path, engine="podman")
    known = stacks.remember({}, [a, b])
    assert stacks.down_stacks(known, [a]) == [b]


def test_forget_when_compose_file_gone(tmp_path):
    a, b = make(tmp_path), make(tmp_path, project="blog")
    known = stacks.remember({}, [a, b])
    os.remove(b.config_files[0])
    assert stacks.down_stacks(known, []) == [a]
    assert stacks.prune_missing(known) == {("docker", "shop"): a}


def test_all_files_must_exist(tmp_path):
    s = make(tmp_path, files=("a.yml", "b.yml"))
    os.remove(s.config_files[1])
    assert stacks.down_stacks({("docker", "shop"): s}, []) == []


def test_relative_config_resolves_against_working_dir(tmp_path):
    s = make(tmp_path)
    rel = Stack("podman", "shop", s.working_dir, ("compose.yml",), None, "podman-compose")
    assert stacks.down_stacks({("podman", "shop"): rel}, []) == [rel]
    os.remove(s.config_files[0])
    assert stacks.down_stacks({("podman", "shop"): rel}, []) == []


def test_podman_compose_subdir_file_resolves_against_run_dir(tmp_path):
    """podman-compose records working_dir = dirname(files[0]) but files relative to where it was run."""
    (tmp_path / "docker").mkdir()
    (tmp_path / "docker" / "compose.yml").write_text("services: {}\n")
    s = Stack("podman", "shop", str(tmp_path / "docker"), ("docker/compose.yml",), None, "podman-compose")
    assert stacks.down_stacks({("podman", "shop"): s}, []) == [s]
    os.remove(tmp_path / "docker" / "compose.yml")
    assert stacks.down_stacks({("podman", "shop"): s}, []) == []


def test_relative_config_without_working_dir_is_missing():
    s = Stack("podman", "shop", None, ("compose.yml",), None, "podman-compose")
    assert stacks.prune_missing({("podman", "shop"): s}) == {}


def test_empty_config_files_needs_working_dir(tmp_path):
    work = tmp_path / "w"
    work.mkdir()
    here = Stack("docker", "shop", str(work), (), None, "compose")
    gone = Stack("docker", "blog", str(tmp_path / "nope"), (), None, "compose")
    none = Stack("docker", "x", None, (), None, "compose")
    known = {("docker", "shop"): here, ("docker", "blog"): gone, ("docker", "x"): none}
    assert stacks.down_stacks(known, []) == [here]


def test_forget(tmp_path):
    a, b = make(tmp_path), make(tmp_path, project="blog")
    known = stacks.remember({}, [a, b])
    assert stacks.forget(known, a) == {("docker", "blog"): b}
    assert ("docker", "shop") in known


@pytest.mark.parametrize("content", [
    b"[" * 200000, b"[]", b"null", b'{"stacks": "x"}', b"", b"\xff\xfe\x00bad", b'{"stacks": {"a": 1}}',
])
def test_any_corrupt_file_is_empty(content):
    (state_dir() / "stacks.json").write_bytes(content)
    assert stacks.load() == {}


def _entry(**over):
    base = {"engine": "docker", "project": "shop", "working_dir": "/repos/shop", "config_files": ["c.yml"],
            "env_file": None, "provider": "compose", "last_seen": 1.0}
    base.update(over)
    return base


def _load_entry(entry):
    (state_dir() / "stacks.json").write_text(json.dumps({"stacks": [entry]}))
    return stacks.load()


@pytest.mark.parametrize("over", [
    {"config_files": "compose.yml"}, {"config_files": {"a": 1}}, {"config_files": 0}, {"config_files": False},
    {"config_files": [1]}, {"working_dir": 5}, {"working_dir": ["x"]}, {"env_file": 5}, {"provider": None},
    {"provider": 3},
])
def test_malformed_entry_rejected(over):
    assert _load_entry(_entry(**over)) == {}


def test_null_or_missing_config_files_is_empty():
    assert _load_entry(_entry(config_files=None))[("docker", "shop")].config_files == ()
    e = _entry()
    del e["config_files"]
    assert _load_entry(e)[("docker", "shop")].config_files == ()


def test_save_merges_other_instances(tmp_path):
    x, y = make(tmp_path, project="x"), make(tmp_path, project="y")
    a_known, b_known = stacks.load(), stacks.load()
    b_known = stacks.remember(b_known, [x])
    stacks.save(b_known)
    a_known = stacks.remember(a_known, [y])
    stacks.save(a_known)
    assert set(stacks.load()) == {("docker", "x"), ("docker", "y")}


def test_forgotten_not_merged_back(tmp_path):
    x = make(tmp_path, project="x")
    stacks.save({("docker", "x"): x})
    stacks.save({}, forgotten={("docker", "x")})
    assert stacks.load() == {}


def test_save_uses_lock_file(tmp_path):
    stacks.save({})
    assert (state_dir() / "stacks.json.lock").exists()


def test_remember_keeps_non_live_and_does_not_mutate(tmp_path):
    a, b = make(tmp_path), make(tmp_path, project="blog")
    known = {("docker", "blog"): b}
    out = stacks.remember(known, [a])
    assert set(out) == {("docker", "shop"), ("docker", "blog")}
    assert known == {("docker", "blog"): b}


def test_remember_does_not_blank_paths():
    old = Stack("docker", "shop", "/repos/shop", ("/repos/shop/c.yml",), ".env", "compose")
    new = Stack("docker", "shop", None, (), None, "compose")
    out = stacks.remember({("docker", "shop"): old}, [new])[("docker", "shop")]
    assert out.working_dir == "/repos/shop"
    assert out.config_files == ("/repos/shop/c.yml",)


def test_down_stacks_param_named_existing(tmp_path):
    a = make(tmp_path)
    assert stacks.down_stacks({("docker", "shop"): a}, existing=[a]) == []


def test_failed_replace_leaves_old_file_and_no_temp(tmp_path, monkeypatch):
    a, b = make(tmp_path), make(tmp_path, project="blog")
    stacks.save({("docker", "shop"): a})
    before = (state_dir() / "stacks.json").read_text()

    def boom(*args, **kwargs):
        raise OSError("nope")

    monkeypatch.setattr(common.os, "replace", boom)
    with pytest.raises(OSError):
        stacks.save({("docker", "blog"): b})
    assert (state_dir() / "stacks.json").read_text() == before
    assert [p.name for p in state_dir().iterdir() if p.name.endswith(".tmp")] == []


def test_save_fsyncs_before_replace(tmp_path, monkeypatch):
    calls = []
    real_fsync, real_replace = os.fsync, os.replace
    monkeypatch.setattr(common.os, "fsync", lambda fd: (calls.append("fsync"), real_fsync(fd))[1])
    monkeypatch.setattr(common.os, "replace", lambda *a: (calls.append("replace"), real_replace(*a))[1])
    stacks.save({("docker", "shop"): make(tmp_path)})
    assert calls == ["fsync", "replace"]


@pytest.mark.parametrize("bad", ["x", None, True, [1]])
def test_bad_last_seen_falls_back_to_now(bad):
    (state_dir() / "stacks.json").write_text(json.dumps({"stacks": [_entry(last_seen=bad)]}))
    stacks.save(stacks.load())
    assert json.loads((state_dir() / "stacks.json").read_text())["stacks"][0]["last_seen"] > time.time() - 60


@pytest.mark.parametrize("content", ['{"stacks": ["x"]}', '[1, null]', '{"stacks": [1, null, ["a"]]}'])
def test_save_over_non_dict_entries(content):
    (state_dir() / "stacks.json").write_text(content)
    stacks.save({})
    assert json.loads((state_dir() / "stacks.json").read_text())["stacks"] == []


def test_forget_sticks_across_instances(tmp_path):
    x = make(tmp_path, project="x")
    key = ("docker", "x")
    stacks.save({key: x})
    a_known, b_known = stacks.load(), stacks.load()
    stacks.save(stacks.forget(b_known, x), forgotten=[key])
    stacks.save(a_known)
    assert stacks.load() == {}
    raw = json.loads((state_dir() / "stacks.json").read_text())
    assert [(t["engine"], t["project"]) for t in raw["forgotten"]] == [key]
    assert isinstance(raw["forgotten"][0]["at"], float)
    stacks.save({key: x}, seen=[key])
    assert stacks.load() == {key: x}
    assert json.loads((state_dir() / "stacks.json").read_text())["forgotten"] == []


def test_bad_tombstones_ignored(tmp_path):
    x = make(tmp_path, project="x")
    (state_dir() / "stacks.json").write_text(json.dumps({"stacks": [], "forgotten": ["x", None, {"engine": 1}]}))
    stacks.save({("docker", "x"): x})
    assert stacks.load() == {("docker", "x"): x}
