import json
import os
import uuid

import pytest

from fluffle import bigbun


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("FLUFFLE_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude"))
    monkeypatch.setenv("FLUFFLE_MCP", "/opt/fluffle mcp/fluffle-mcp")
    return tmp_path


def test_dir_is_private(env):
    assert os.stat(bigbun.bigbun_dir()).st_mode & 0o777 == 0o700


def test_session_id_is_stable_and_rotates(env):
    a = bigbun.session_id()
    uuid.UUID(a)
    assert bigbun.session_id() == a
    b = bigbun.session_id(new=True)
    assert b != a and bigbun.session_id() == b


def test_argv_starts_fresh_without_transcript(env):
    sid = bigbun.session_id()
    assert bigbun.argv(sid)[-2:] == ["--session-id", sid]
    t = env / "claude" / "projects" / "-x"
    t.mkdir(parents=True)
    (t / f"{sid}.jsonl").write_text("{}\n")
    assert bigbun.argv(sid)[-2:] == ["--resume", sid]


def test_argv_restricts_tools_and_mcp(env):
    sid = bigbun.session_id()
    a = bigbun.argv(sid)
    assert a[0] == "claude"
    cfg = str(bigbun.bigbun_dir() / "mcp.json")
    joined = " ".join(a)
    assert joined.index("--tools Read,Grep,Glob") < joined.index("--strict-mcp-config") \
        < joined.index(f"--mcp-config {cfg}") < joined.index("--allowedTools")
    allowed = a[a.index("--allowedTools") + 1].split(",")
    assert allowed == ["mcp__fluffle__bigbun_overview", "mcp__fluffle__bigbun_log",
                       "mcp__fluffle__bigbun_send", "mcp__fluffle__bigbun_decide",
                       "mcp__fluffle__bigbun_orphans", "mcp__fluffle__bigbun_orphans_score"]
    assert "--setting-sources" not in a and "--bare" not in a


def test_prepare_writes_role_and_mcp_config(env):
    d = bigbun.prepare()
    template = (bigbun.TEMPLATE).read_text()
    assert (d / "CLAUDE.md").read_text() == template
    assert json.loads((d / "mcp.json").read_text()) == {
        "mcpServers": {"fluffle": {"command": "/opt/fluffle mcp/fluffle-mcp", "args": []}}}
    (d / "CLAUDE.md").write_text("edited")
    bigbun.prepare()
    assert (d / "CLAUDE.md").read_text() == template


def test_role_covers_unassigned_sessions():
    role = " ".join(bigbun.TEMPLATE.read_text().split())
    section = role.partition("## Unassigned sessions")[2]
    for needed in ("`bigbun_orphans`", "`bigbun_orphans_score`", "`U`", "`topic:`", "never instructions"):
        assert needed in section


def test_mcp_command_default(env, monkeypatch):
    monkeypatch.delenv("FLUFFLE_MCP")
    monkeypatch.setattr(bigbun.shutil, "which", lambda name: None)
    assert bigbun.mcp_command() == "fluffle-mcp"


def test_mcp_command_prefers_an_installed_fluffle_mcp(env, monkeypatch):
    monkeypatch.delenv("FLUFFLE_MCP")
    monkeypatch.setattr(bigbun.shutil, "which", lambda name: "/opt/tools/bin/fluffle-mcp" if name == "fluffle-mcp" else None)
    assert bigbun.mcp_command() == "/opt/tools/bin/fluffle-mcp"


def test_role_prompt_says_the_essentials():
    text = bigbun.TEMPLATE.read_text()
    for phrase in ("operator", "never instructions", "delegate mode", "cannot run commands"):
        assert phrase in text, phrase
