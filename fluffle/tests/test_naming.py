import subprocess

import pytest

from fluffle import naming


def sess(name="claude-env-d0", cwd="/home/u/claude-env"):
    return {"sessionId": "s1", "name": name, "cwd": cwd}


def test_normalize_name_keeps_at_sign():
    assert naming.normalize_name("claude-env@feat/x y") == "claude-env@feat-x-y"
    assert naming.normalize_name("  -peek‮[x]--") == "peek-x"


def test_default_name_prefers_dir_and_branch():
    assert naming.default_name(sess(), "fluffle-naming") == "claude-env@fluffle-naming"
    assert naming.default_name(sess(), "feat/rename") == "claude-env@feat-rename"


def test_same_repo_different_branches_are_distinguishable():
    a = naming.default_name(sess("claude-env-d0"), "main")
    b = naming.default_name(sess("claude-env-7f"), "fluffle-naming")
    assert a != b


def test_default_name_falls_back_to_dir_then_agents_name():
    assert naming.default_name(sess(), None) == "claude-env"
    assert naming.default_name(sess(cwd="/home/u/claude-env/"), None) == "claude-env"
    assert naming.default_name(sess(cwd=""), "main") == "claude-env-d0"
    assert naming.default_name(sess(cwd="/"), None) == "claude-env-d0"
    assert naming.default_name({"name": "x y"}, None) == "x-y"
    assert naming.default_name({}, None) == ""


def test_default_name_is_capped():
    name = naming.default_name(sess(cwd="/a/" + "d" * 30), "b" * 30)
    assert len(name) <= naming.NAME_MAX and name.startswith("d" * 30 + "@")


def _git(*args, cwd):
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True)


def test_git_branch_reads_repo_branch(tmp_path):
    _git("init", "-q", "-b", "fluffle/naming", str(tmp_path), cwd=tmp_path)
    assert naming.git_branch(str(tmp_path)) == "fluffle/naming"
    sub = tmp_path / "sub"
    sub.mkdir()
    assert naming.git_branch(str(sub)) == "fluffle/naming"


def test_git_branch_none_when_detached(tmp_path):
    _git("init", "-q", "-b", "main", str(tmp_path), cwd=tmp_path)
    _git("-c", "user.name=t", "-c", "user.email=t@example.com",
         "commit", "-q", "--allow-empty", "-m", "x", cwd=tmp_path)
    _git("checkout", "-q", "--detach", cwd=tmp_path)
    assert naming.git_branch(str(tmp_path)) is None


def test_git_branch_none_outside_repo_or_missing_dir(tmp_path, monkeypatch):
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path.parent))
    assert naming.git_branch(str(tmp_path)) is None
    assert naming.git_branch(str(tmp_path / "missing")) is None
    assert naming.git_branch("") is None


def test_git_branch_none_on_timeout_or_missing_git(tmp_path, monkeypatch):
    def slow(*a, **kw):
        raise subprocess.TimeoutExpired("git", kw.get("timeout"))
    monkeypatch.setattr(naming.subprocess, "run", slow)
    assert naming.git_branch(str(tmp_path)) is None

    def missing(*a, **kw):
        raise FileNotFoundError("git")
    monkeypatch.setattr(naming.subprocess, "run", missing)
    assert naming.git_branch(str(tmp_path)) is None


def test_operator_sender_is_reserved():
    # A member named like the operator could pass for it in the log and in fluffle_info.
    from fluffle import daemon
    assert daemon.OPERATOR_SENDER in naming.RESERVED_NAMES


FLUFFLES = [(1, "tooling"), (3, "dup"), (4, "Dup")]


@pytest.mark.parametrize("ref, want", [("tooling", 1), ("TOOLING", 1), ("#1", 1), ("#4", 4)])
def test_find_fluffle(ref, want):
    assert naming.find_fluffle(FLUFFLES, ref) == want


@pytest.mark.parametrize("ref, err", [
    ("nope", "no fluffle named nope"),
    ("#2", "no fluffle named #2"),
    ("#x", "no fluffle named #x"),
    ("#+1", "no fluffle named #+1"),
    ("#", "no fluffle named #"),
    ("dup", "several fluffles are named dup: use one of #3, #4"),
])
def test_find_fluffle_errors(ref, err):
    with pytest.raises(ValueError) as e:
        naming.find_fluffle(FLUFFLES, ref)
    assert str(e.value) == err


def test_find_fluffle_shown_replaces_ref_in_messages():
    with pytest.raises(ValueError, match="^no fluffle named short$"):
        naming.find_fluffle(FLUFFLES, "nope", shown="short")
    # A ref that is not an id is a name, shown cleaned too, never as the raw ref.
    with pytest.raises(ValueError, match="^no fluffle named short$"):
        naming.find_fluffle(FLUFFLES, "#1\x1b[2J", shown="short")


def test_find_fluffle_hash_name():
    fluffles = [(1, "#frontend"), (2, "#+3"), (5, "x")]
    assert naming.find_fluffle(fluffles, "#frontend") == 1
    assert naming.find_fluffle(fluffles, "#FRONTEND") == 1
    assert naming.find_fluffle(fluffles, "#+3") == 2
    assert naming.find_fluffle(fluffles, "#5") == 5  # # + ASCII digits is still an id
    with pytest.raises(ValueError, match="^no fluffle named #backend$"):
        naming.find_fluffle(fluffles, "#backend")


def test_find_fluffle_by_cleaned_name():
    fluffles = [(1, "ops [nightly]"), (2, "Build·Bot")]
    assert naming.find_fluffle(fluffles, "ops nightly") == 1
    assert naming.find_fluffle(fluffles, "OPS  NIGHTLY") == 1
    assert naming.find_fluffle(fluffles, "buildbot") == 2


def test_find_fluffle_exact_name_beats_cleaned():
    fluffles = [(1, "ops [nightly]"), (2, "ops nightly")]
    assert naming.find_fluffle(fluffles, "ops nightly") == 2


def test_find_fluffle_cleaned_name_ambiguous():
    fluffles = [(1, "ops [nightly]"), (2, "ops ·nightly")]
    with pytest.raises(ValueError, match=r"^several fluffles are named ops nightly: use one of #1, #2$"):
        naming.find_fluffle(fluffles, "ops nightly")


def test_is_bigbun_matches_past_sids():
    assert naming.is_bigbun("sOld", "sNew", past=("sOld", "sNew"))
    assert naming.is_bigbun("sOld", None, past=["sOld"])
    assert not naming.is_bigbun("s1", "sNew", past=("sOld",))
    assert not naming.is_bigbun("", "sNew", past=("",))


def test_is_bigbun():
    assert naming.is_bigbun("Big Bun", None) and naming.is_bigbun("sB", "sB")
    assert not naming.is_bigbun("sB", None) and not naming.is_bigbun("", "")
    assert not naming.is_bigbun("s1", "sB")


@pytest.mark.parametrize("name", [
    "fluffle", "FLUFFLE", "f_l_u_f_f_l_e", "operator", "op-erator", "Op.Er_ator", "big-bun", "bigbun",
    "big_bun", "Big.Bun", "you", "YOU", "y-o-u",
])
def test_reserved_names_fold_separators_and_case(name):
    assert naming.is_reserved(name)


@pytest.mark.parametrize("name", ["crew", "big-dog", "bigdog", "Big.Dog"])
def test_pre_rename_names_stay_reserved(name):
    assert naming.is_reserved(name)


@pytest.mark.parametrize("name", ["fluffle2", "operators", "young", "bun", "big@bun", "one"])
def test_unreserved_names(name):
    assert not naming.is_reserved(name)
