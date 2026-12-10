"""fluffle.paths: the on/off flag's locations, and the trust lock's home."""
from fluffle import paths, trust


def test_enabled_by_the_new_or_the_older_flag(tmp_path, monkeypatch):
    monkeypatch.delenv("FLUFFLE_ENABLED_FILE", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    assert not paths.enabled()
    old = tmp_path / ".config/claude-env/fluffle.enabled"
    old.parent.mkdir(parents=True)
    old.touch()
    assert paths.enabled()
    old.unlink()
    new = tmp_path / ".config/fluffle/enabled"
    new.parent.mkdir(parents=True)
    new.touch()
    assert paths.enabled()


def test_enabled_env_file_is_the_only_one_looked_at(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    (tmp_path / ".config/fluffle").mkdir(parents=True)
    (tmp_path / ".config/fluffle/enabled").touch()
    monkeypatch.setenv("FLUFFLE_ENABLED_FILE", str(tmp_path / "nope"))
    assert not paths.enabled()


def test_trust_lock_lives_in_the_private_state_dir(tmp_path, monkeypatch):
    monkeypatch.setenv("FLUFFLE_STATE_DIR", str(tmp_path / "state"))
    assert trust.lock_path() == tmp_path / "state" / "claude-json.lock"
    assert (tmp_path / "state").stat().st_mode & 0o777 == 0o700
