import os
from pathlib import Path

import pytest

from glance.secret import SecretMissing, read_token

from glance import secret as _secret

KC_FNS = _secret.BUNDLED_KC_FNS
# claude-env's own copy, which the bundled one must match; absent in the release layout.
SHARED_KC_FNS = Path(__file__).resolve().parents[2] / "bin" / "kc-fns.sh"


@pytest.fixture
def store(tmp_path, monkeypatch):
    d = tmp_path / "secrets"
    d.mkdir()
    os.chmod(d, 0o700)
    monkeypatch.setenv("KC_BACKEND", "file")
    monkeypatch.setenv("KC_FILE_DIR", str(d))
    monkeypatch.setenv("GLANCE_KC_FNS", str(KC_FNS))
    return d


def test_read_token_file_backend(store):
    f = store / "jira-api-token.alice"
    f.write_text("t0k")
    os.chmod(f, 0o600)
    assert read_token("jira-api-token", "alice") == "t0k"


def test_read_token_missing(store):
    with pytest.raises(SecretMissing) as ei:
        read_token("jira-api-token", "nobody")
    assert "t0k" not in str(ei.value)
    assert "jira-api-token" in str(ei.value)


def test_read_token_loose_perms_refused(store):
    f = store / "jira-api-token.bob"
    f.write_text("t0k")
    os.chmod(f, 0o644)
    with pytest.raises(SecretMissing) as ei:
        read_token("jira-api-token", "bob")
    assert "t0k" not in str(ei.value) and "t0k" not in repr(ei.value)


def test_read_token_unreadable_script(store, monkeypatch):
    monkeypatch.setenv("GLANCE_KC_FNS", str(store / "nope.sh"))
    with pytest.raises(SecretMissing):
        read_token("jira-api-token", "alice")


def test_kc_fns_path_prefers_env(monkeypatch, tmp_path):
    from glance import secret
    monkeypatch.setenv("GLANCE_KC_FNS", str(tmp_path / "x.sh"))
    assert secret.kc_fns_path() == str(tmp_path / "x.sh")


def test_kc_fns_path_uses_the_bundled_copy(monkeypatch):
    from glance import secret
    monkeypatch.delenv("GLANCE_KC_FNS", raising=False)
    bundled = Path(secret.__file__).with_name("kc-fns.sh")
    assert bundled.is_file()
    assert secret.kc_fns_path() == str(bundled)


def test_kc_fns_path_falls_back_to_bin(monkeypatch, tmp_path):
    from glance import secret
    monkeypatch.delenv("GLANCE_KC_FNS", raising=False)
    monkeypatch.setattr(secret, "BUNDLED_KC_FNS", tmp_path / "missing.sh")
    assert secret.kc_fns_path() == os.path.expanduser("~/bin/kc-fns.sh")


@pytest.mark.skipif(not SHARED_KC_FNS.is_file(), reason="only inside claude-env")
def test_bundled_kc_fns_is_the_shared_script():
    assert KC_FNS.read_bytes() == SHARED_KC_FNS.read_bytes()
