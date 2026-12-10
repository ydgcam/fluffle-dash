from pathlib import Path

from fluffle import modes
from fluffle.modes import Mode, load


def write(tmp_path, text):
    p = tmp_path / "modes.toml"
    p.write_text(text)
    return p


def test_missing_file_gives_the_home_default(tmp_path):
    ms = load(tmp_path / "nope.toml", home=tmp_path)
    assert ms.names == ("default",)
    assert ms.default == Mode("default", tmp_path, trust=False)
    assert ms.trust_roots() == ()
    assert ms.problems == ()
    assert not ms.configured


def test_modes_in_order_with_all_keys(tmp_path):
    p = write(tmp_path, """
[modes.work]
root = "~/code"
sub = "services"
command = "work"

[modes.play]
root = "/srv/play"
trust = false
""")
    ms = load(p, home=Path("/home/u"))
    assert ms.names == ("work", "play")
    assert ms.default == Mode("work", Path("/home/u/code"), "services", "work", True)
    assert ms.get("play") == Mode("play", Path("/srv/play"), None, None, False)
    assert ms.get("nope") is None
    assert ms.trust_roots() == (Path("/home/u/code"),)
    assert ms.default.sub_parent == Path("/home/u/code/services")
    assert ms.get("play").sub_parent == Path("/srv/play")
    assert ms.problems == ()
    assert ms.configured


def test_tilde_alone_is_home(tmp_path):
    ms = load(write(tmp_path, '[modes.all]\nroot = "~"\n'), home=Path("/home/u"))
    assert ms.default.root == Path("/home/u")


def test_bad_modes_are_skipped_and_reported(tmp_path):
    p = write(tmp_path, """
[modes.ok]
root = "~/ok"
colour = "pink"

[modes.Bad]
root = "~/x"

[modes.noroot]
sub = "x"

[modes.relative]
root = "code"

[modes.otheruser]
root = "~bob/code"

[modes.escape]
root = "~/x"
sub = "../etc"

[modes.inject]
root = "~/x"
command = "work; rm -rf /"

[modes.truthy]
root = "~/x"
trust = "yes"
""")
    ms = load(p, home=Path("/home/u"))
    assert ms.names == ("ok",)
    text = "\n".join(ms.problems)
    for needle in ("unknown key 'colour'", "'Bad'", "noroot: root is required", "relative: root must be absolute",
                   "otheruser: root must be absolute", "escape: sub must be", "inject: command must be",
                   "truthy: trust must be"):
        assert needle in text


def test_bad_file_falls_back_to_default(tmp_path):
    for text in ("this is = = not toml", "[other]\nx = 1\n", '[modes.Bad]\nroot = "~"\n'):
        ms = load(write(tmp_path, text), home=tmp_path)
        assert ms.names == ("default",)
        assert ms.problems
        assert not ms.configured


def test_env_names_the_file(tmp_path, monkeypatch):
    p = write(tmp_path, '[modes.env]\nroot = "/e"\n')
    monkeypatch.setenv(modes.ENV, str(p))
    assert modes.config_path() == p
    assert load().names == ("env",)


def test_default_path(monkeypatch, tmp_path):
    monkeypatch.delenv(modes.ENV, raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    assert modes.config_path() == tmp_path / ".config" / "fluffle" / "modes.toml"
