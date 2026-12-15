import os
import re
from pathlib import Path
from urllib.parse import urlparse

import pytest

import glance

# Located through the package and this file, so the same test runs from a checkout and from an install.
PKG = Path(glance.__file__).resolve().parent
TESTS = Path(__file__).resolve().parent
# A local, untracked list of terms that must never appear (one per line), named by PRIVACY_TERMS_FILE.
TERMS = Path(os.environ.get("PRIVACY_TERMS_FILE") or "/nonexistent")

OK_HOSTS = {"example.atlassian.net", "api.atlassian.com", "bitbucket.org", "api.bitbucket.org"}


def _ok_host(host: str | None) -> bool:
    """An allowed host, or a name RFC 6761 reserves (localhost, the .test TLD): those can't be anyone's real host."""
    return host in OK_HOSTS or host == "localhost" or bool(host and host.endswith(".test"))


OK_SLUGS = {"example-workspace", "repo-a", "repo-b", "repo-c"}
BB_PATH_RE = re.compile(
    r"bitbucket\.org/(?:2\.0/(repositories|pullrequests|workspaces)/)?([^/?#\s\"'<>)\]]+)(?:/([^/?#\s\"'<>)\]]+))?"
)
URL_RE = re.compile(r"https?://[^\s\"'<>)\]]+")
UUID_RE = re.compile(r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b")
EMAIL_RE = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
KEY_RE = re.compile(r"\b[A-Z][A-Z\d]+-\d+\b")

# Every failure names file:line only, never the matched value: a real work identifier must not reach terminal or
# CI output.


def text_files(*dirs, extra=()):
    out = list(extra)
    for d in dirs:
        out += [p for p in sorted(d.rglob("*")) if p.is_file() and not any(x == "__pycache__" or x.startswith(".") for x in p.relative_to(d).parts)]
    for p in out:
        try:
            yield p, p.read_text()
        except UnicodeDecodeError:
            continue


def _at(p: Path, text: str, pos: int) -> str:
    return f"{p.name}:{text.count(chr(10), 0, pos) + 1}"


def fake_value_problems(files) -> list[str]:
    bad = []
    for p, text in files:
        for m in URL_RE.finditer(text):
            if not _ok_host(urlparse(m.group()).hostname):
                bad.append(f"{_at(p, text, m.start())}: foreign url host")
        for m in UUID_RE.finditer(text):
            if set(m.group().replace("-", "")) != {"0"}:
                bad.append(f"{_at(p, text, m.start())}: non-zero uuid")
        for m in EMAIL_RE.finditer(text):
            if not m.group().endswith("@example.com"):
                bad.append(f"{_at(p, text, m.start())}: non-example email")
        for m in KEY_RE.finditer(text):
            if not m.group().startswith("DEMO-"):
                bad.append(f"{_at(p, text, m.start())}: non-DEMO issue key")
    return bad


def bitbucket_slug_problems(files) -> list[str]:
    bad = []
    for p, text in files:
        for m in BB_PATH_RE.finditer(text):
            prefix, first, second = m.groups()
            if prefix == "workspaces":
                slugs = [first]  # 2.0/workspaces/<ws>/<endpoint>: only the workspace is a slug
            elif first == "2.0":
                # api.bitbucket.org/2.0/user names no workspace; any other 2.0/<x> is checked as a slug.
                if second in (None, "user"):
                    continue
                slugs = [second]
            else:
                slugs = [first, second]
            for slug in slugs:
                if slug and slug not in OK_SLUGS and not slug.startswith(("{", "%")):
                    bad.append(f"{_at(p, text, m.start())}: non-placeholder bitbucket slug")
    return bad


def foreign_host_problems(files) -> list[str]:
    bad = []
    for p, text in files:
        if p.suffix not in {".py", ".toml", ".tcss", ".md", ".txt", ""}:
            continue
        for m in URL_RE.finditer(text):
            try:
                host = urlparse(m.group()).hostname
            except ValueError:
                continue
            if not _ok_host(host):
                bad.append(f"{_at(p, text, m.start())}: foreign url host")
    return bad


def test_example_and_fixtures_use_fake_values():
    bad = fake_value_problems(text_files(TESTS, extra=[PKG / "glance.example.toml"]))
    assert not bad, bad


def test_bitbucket_paths_use_placeholder_slugs():
    bad = bitbucket_slug_problems(text_files(PKG, TESTS))
    assert not bad, bad


def test_package_source_has_no_foreign_hosts():
    bad = foreign_host_problems(text_files(PKG))
    assert not bad, bad


def test_scanners_catch_synthetic_values_and_never_print_them(tmp_path):
    """Values built at runtime, so no non-placeholder literal ever sits in this file."""
    ws = "zq" + "workspace" + "x"
    repo = "zq" + "repo" + "x"
    uuid = "1234abcd" + "-1234-1234-1234-" + "1234567890ab"
    email = "someone" + "@" + "zq-corp" + ".example"
    key = "ZQ" + "-" + "12"
    host = "zq" + "-internal" + ".example"
    pkg = tmp_path / "glance"
    pkg.mkdir()
    (pkg / "client.py").write_text(
        f'"""Docs.\n\nhttps:{"//"}api.bitbucket.org/2.0/workspaces/{ws}/members\n"""\n'
        f'BROWSE = "https:{"//"}bitbucket.org/{ws}/{repo}/pull-requests/1"\n'
        f'OK = "https:{"//"}api.bitbucket.org/2.0/user"\n'
        f'HOST = "https:{"//"}{host}/x"\n',
    )
    (pkg / "fixture.json").write_text(f'{{"u": "{uuid}", "e": "{email}", "k": "{key}"}}\n')
    files = list(text_files(pkg))
    slugs = bitbucket_slug_problems(files)
    assert slugs == ["client.py:3: non-placeholder bitbucket slug", "client.py:5: non-placeholder bitbucket slug",
                     "client.py:5: non-placeholder bitbucket slug"]
    hosts = foreign_host_problems(files)
    assert hosts == ["client.py:7: foreign url host"]
    values = fake_value_problems(files)
    assert sorted(values) == sorted([
        "client.py:7: foreign url host",
        "fixture.json:1: non-zero uuid",
        "fixture.json:1: non-example email",
        "fixture.json:1: non-DEMO issue key",
    ])
    for message in slugs + hosts + values:
        for value in (ws, repo, uuid, email, key, host, "zq"):
            assert value not in message


@pytest.mark.skipif(not TERMS.is_file(), reason="PRIVACY_TERMS_FILE not set")
def test_no_local_work_terms():
    terms = [
        (n, line.strip().lower())
        for n, line in enumerate(TERMS.read_text().splitlines(), 1)
        if line.strip() and not line.lstrip().startswith("#")
    ]
    # Whole words only (letters and digits bound a word; `_`, `-` and `.` separate): a short term must not match
    # inside an ordinary longer word.
    patterns = [(n, re.compile(rf"(?<![a-z0-9]){re.escape(t)}(?![a-z0-9])")) for n, t in terms]
    hits = []
    for p, text in text_files(PKG, TESTS):
        low = text.lower()
        hits += [n for n, pat in patterns if pat.search(low)]
    # Never print the term itself: only its line number in the terms file.
    assert not hits, f"terms file lines found in glance files: {sorted(set(hits))}"
