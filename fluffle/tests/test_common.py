import os
import stat

import pytest

from fluffle import common


def test_strip_hidden_counts_what_it_removed():
    assert common.strip_hidden("o​k‮\U000e0041\x07­") == ("ok", 5)
    assert common.strip_hidden("a\tb\nc") == ("a\tb\nc", 0)


def test_framing_reexports_strip_hidden():
    from fluffle import framing
    assert framing.strip_hidden is common.strip_hidden


def test_tilde(monkeypatch):
    monkeypatch.setenv("HOME", "/Users/someone")
    assert common.tilde("/Users/someone") == "~"
    assert common.tilde("/Users/someone/code") == "~/code"
    assert common.tilde("/Users/someoneelse/code") == "/Users/someoneelse/code"
    assert common.tilde("") == ""


def test_run_editor_nonzero_exit_returns_none(monkeypatch):
    monkeypatch.setenv("EDITOR", "sh -c 'exit 1' --")
    assert common.run_editor("hello\n") is None


def test_run_editor_true_returns_text_unchanged(monkeypatch):
    monkeypatch.setenv("EDITOR", "true")
    assert common.run_editor("hello\n") == "hello\n"


def test_run_editor_uses_suffix_and_removes_the_file(monkeypatch, tmp_path):
    seen = tmp_path / "seen"
    script = tmp_path / "ed.sh"
    script.write_text(f'#!/bin/sh\necho "$1" > {seen}\nprintf edited > "$1"\n')
    script.chmod(0o700)
    monkeypatch.setenv("EDITOR", str(script))
    assert common.run_editor("x", suffix=".md", prefix="t-") == "edited"
    used = seen.read_text().strip()
    assert used.endswith(".md") and os.path.basename(used).startswith("t-")
    assert not os.path.exists(used)


def test_run_editor_round_trips_utf8(monkeypatch):
    monkeypatch.setenv("EDITOR", "true")
    assert common.run_editor("héllo · ✓\n") == "héllo · ✓\n"


def test_write_atomic_writes_private_file(tmp_path):
    target = tmp_path / "f.txt"
    common.write_atomic(target, "one\n")
    common.write_atomic(target, "two\n", fsync=True)
    assert target.read_text() == "two\n"
    assert stat.S_IMODE(target.stat().st_mode) == 0o600
    assert [p.name for p in tmp_path.iterdir()] == ["f.txt"]


def test_write_atomic_leaves_no_temp_file_on_error(tmp_path, monkeypatch):
    target = tmp_path / "f.txt"
    target.write_text("old")

    def boom(*a):
        raise OSError("replace failed")

    monkeypatch.setattr(common.os, "replace", boom)
    with pytest.raises(OSError):
        common.write_atomic(target, "new")
    assert target.read_text() == "old"
    assert [p.name for p in tmp_path.iterdir()] == ["f.txt"]


def test_common_is_stdlib_only():
    src = open(common.__file__).read()
    imports = [line.split()[1].split(".")[0] for line in src.splitlines()
               if line.startswith(("import ", "from "))]
    assert set(imports) <= {"os", "subprocess", "tempfile", "unicodedata", "pathlib", "__future__"}


def test_clean_is_one_line_without_hidden_characters():
    assert common.clean("a​ b\n\tc\x07") == "a b c"
    assert common.clean(None) == "None"


def test_launcher_shares_clean():
    from fluffle import launcher
    assert launcher.clean is common.clean
