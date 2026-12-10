import stat

import pytest

from glance import debuglog

API = "https://api.atlassian.com/ex/jira/00000000-0000-0000-0000-000000000000"
BROWSE = "https://example.atlassian.net/browse/"


@pytest.fixture(autouse=True)
def redactions():
    debuglog.configure([API, BROWSE, "you@example.com"])
    yield
    debuglog.configure([])


def boom() -> Exception:
    try:
        raise RuntimeError(
            f"GET {API}/rest/api/3/myself for you@example.com see {BROWSE}DEMO-1\n"
            "Authorization: Basic Zm9vOmJhcg==\n"
            "header was Basic Zm9v and more\n",
        )
    except RuntimeError as e:
        return e


def test_debug_log_is_redacted_private_and_appended(glance_state, monkeypatch, capsys):
    monkeypatch.setenv("GLANCE_DEBUG", "1")
    debuglog.log_exception(boom())
    debuglog.log_exception(boom())
    path = glance_state / "debug.log"
    text = path.read_text()
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert stat.S_IMODE(glance_state.stat().st_mode) == 0o700
    assert text.count("RuntimeError") >= 2
    assert text.count("--- ") >= 2
    for secret in (API, BROWSE, "atlassian", "you@example.com", "Zm9v"):
        assert secret not in text
    assert "<redacted>" in text
    captured = capsys.readouterr()
    assert captured.err == "" and captured.out == ""


def test_debug_log_off_by_default(glance_state, monkeypatch, capsys):
    monkeypatch.delenv("GLANCE_DEBUG", raising=False)
    debuglog.log_exception(boom())
    assert not (glance_state / "debug.log").exists()
    assert capsys.readouterr().err == ""


def test_debug_log_never_raises(glance_state, monkeypatch):
    monkeypatch.setenv("GLANCE_DEBUG", "1")
    glance_state.mkdir(parents=True, exist_ok=True)
    (glance_state / "debug.log").mkdir()  # opening it as a file fails
    debuglog.log_exception(boom())


def test_redacts_with_and_without_trailing_slash(glance_state):
    text = f"see {BROWSE[:-1]} and {BROWSE}DEMO-1"
    assert "example.atlassian.net" not in debuglog.redact(text)


def test_rotates_at_cap(glance_state, monkeypatch):
    monkeypatch.setenv("GLANCE_DEBUG", "1")
    monkeypatch.setattr(debuglog, "MAX_BYTES", 200)
    for _ in range(6):
        debuglog.log_exception(boom())
    log, old = glance_state / "debug.log", glance_state / "debug.log.1"
    assert old.exists() and not (glance_state / "debug.log.2").exists()
    assert log.stat().st_size < 200
    assert stat.S_IMODE(log.stat().st_mode) == 0o600
    assert stat.S_IMODE(old.stat().st_mode) == 0o600


SHORT_SLUGS = ["a", "as", "or", "io", "auth", "Basic"]
CRED = "Zm9vOmJhcg=="


@pytest.mark.parametrize("slug", SHORT_SLUGS)
@pytest.mark.parametrize("line", [
    f"Authorization: Basic {CRED}",
    f'Illegal header value b"Basic {CRED}"',
    f"authorization header was Basic {CRED} and more",
])
def test_short_slug_cannot_disable_credential_redaction(glance_state, slug, line):
    debuglog.configure([slug])
    assert CRED not in debuglog.redact(line)
    debuglog.configure(["a", "as", "or", "io"])
    assert CRED not in debuglog.redact(line)


def test_short_slug_matches_only_on_boundaries(glance_state):
    debuglog.configure(["as", "a", "io", "auth"])
    text = "class radio author data"
    assert debuglog.redact(text) == text
    assert debuglog.redact("Basic Zm9v") == "Basic <redacted>"  # never B<redacted>ic
    out = debuglog.redact("GET /2.0/repositories/example-workspace/as/pullrequests?q=a for as.")
    assert out == "GET /2.0/repositories/example-workspace/<redacted>/pullrequests?q=<redacted> for <redacted>."


def test_slug_redacted_inside_url_paths(glance_state):
    debuglog.configure(["example-workspace", "repo-a"])
    out = debuglog.redact("https://bitbucket.org/example-workspace/repo-a/pull-requests/7 repo-ab")
    assert out == "https://bitbucket.org/<redacted>/<redacted>/pull-requests/7 repo-ab"


def test_url_literal_hostname_redacted_without_scheme(glance_state):
    out = debuglog.redact("ConnectError: example.atlassian.net. and api.atlassian.com:443 unreachable")
    assert "atlassian" not in out


# ---- archritect B1 / B3


@pytest.mark.parametrize("line", [
    f"basic {CRED}",
    f"BASIC {CRED}",
    f"Basic:{CRED}",
    f"b'Basic'+b'{CRED}'",
    f"header (b'authorization', b'Basic {CRED}')",
    f"Proxy-Authorization: Basic {CRED}",
])
def test_basic_credential_forms_never_survive(glance_state, line):
    debuglog.configure([])
    assert CRED not in debuglog.redact(line)
    debuglog.configure(["as", "a"])
    assert CRED not in debuglog.redact(line)


def test_literals_match_case_insensitively(glance_state):
    debuglog.configure(["example-workspace", "repo-a", "You@" + "Example.com"])
    out = debuglog.redact("Example-Workspace/Repo-A by you@example.com")
    assert "orkspace" not in out.lower() and "repo" not in out.lower() and "example.com" not in out


def test_slug_followed_by_a_suffix_is_redacted(glance_state):
    debuglog.configure(["example-workspace", "repo-a"])
    out = debuglog.redact("clone repo-a.git from example-workspace.bitbucket.io")
    assert "repo-a" not in out and "example-workspace" not in out
    assert debuglog.redact("repo-ab and xrepo-a") == "repo-ab and xrepo-a"


def test_url_quoted_and_bare_uuid_forms_are_redacted(glance_state):
    uuid = "{00000000-0000-0000-0000-000000000000}"
    debuglog.configure(["example-workspace", "repo-a", uuid, "you@example.com"])
    out = debuglog.redact(
        "q=repositories%2Fexample-workspace%2Frepo-a&u=%7B00000000-0000-0000-0000-000000000000%7D "
        "bare 00000000-0000-0000-0000-000000000000 mail you%40example.com",
    )
    assert "example-workspace" not in out and "repo-a" not in out
    assert "00000000" not in out and "example.com" not in out


def test_add_literal_extends_the_configured_set(glance_state):
    debuglog.configure(["example-workspace"])
    debuglog.add_literal("{00000000-0000-0000-0000-000000000000}")
    out = debuglog.redact("example-workspace user {00000000-0000-0000-0000-000000000000}")
    assert "example-workspace" not in out and "00000000" not in out
    debuglog.add_literal("")  # ignored
    debuglog.configure([])
    assert debuglog.redact("example-workspace") == "example-workspace"
