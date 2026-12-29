"""The Big Bun (#8): the operator's secretary session above every fluffle.

Owns its private directory (role prompt, MCP config), its persistent session
id, and the restricted `claude` command line it runs with: read-only file
tools plus the fluffle MCP server, nothing else (no Bash, edits, or other MCP
servers). User settings still load, so the statusline, hooks and slash
commands work as in any session.
"""
import json
import os
import shutil
import uuid
from pathlib import Path

from . import compat, paths

TEMPLATE = Path(__file__).resolve().with_name("bigbun_role.md")
TOOLS = "Read,Grep,Glob"
# Pre-allowed without a prompt: the Big Bun's own tools only (#14, #15), not
# every fluffle tool. bigbun_decide still refuses unless delegate mode is on.
ALLOWED = ("bigbun_overview", "bigbun_log", "bigbun_send", "bigbun_decide", "bigbun_orphans", "bigbun_orphans_score")


def bigbun_dir() -> Path:
    d = paths.state_dir() / "bigbun"
    d.mkdir(mode=0o700, parents=True, exist_ok=True)
    d.chmod(0o700)
    return d


def _sid_file() -> Path:
    return paths.state_dir() / "bigbun.sid"


def new_session_id() -> str:
    """A fresh conversation id, not yet saved."""
    return str(uuid.uuid4())


def save_session_id(sid: str) -> None:
    f = _sid_file()
    f.write_text(sid + "\n")
    f.chmod(0o600)


def session_id(new: bool = False) -> str:
    """The Big Bun's conversation id; a fresh one when there is none or `new`."""
    if not new:
        try:
            sid = _sid_file().read_text().strip()
            uuid.UUID(sid)
            return sid
        except (OSError, ValueError):
            pass
    sid = new_session_id()
    save_session_id(sid)
    return sid


def has_transcript(sid: str) -> bool:
    """Whether Claude Code has a transcript for `sid` (so --resume will work); see fluffle.compat."""
    return compat.has_transcript(sid)


def mcp_command() -> str:
    """$FLUFFLE_MCP, else the fluffle-mcp on PATH (an installed fluffle), else the bare name."""
    return os.path.expanduser(os.environ.get("FLUFFLE_MCP") or shutil.which("fluffle-mcp") or "fluffle-mcp")


def prepare() -> Path:
    """Write the role prompt and the fluffle-only MCP config; return the directory."""
    d = bigbun_dir()
    (d / "CLAUDE.md").write_text(TEMPLATE.read_text())
    (d / "mcp.json").write_text(json.dumps(
        {"mcpServers": {"fluffle": {"command": mcp_command(), "args": []}}}, indent=2) + "\n")
    return d


def argv(sid: str) -> list[str]:
    """The Big Bun's `claude` command line. Resumes when a transcript exists;
    otherwise starts the conversation under `sid`."""
    resume = ["--resume", sid] if has_transcript(sid) else ["--session-id", sid]
    return ["claude", "--tools", TOOLS, "--strict-mcp-config",
            "--mcp-config", str(bigbun_dir() / "mcp.json"),
            "--allowedTools", ",".join(f"mcp__fluffle__{t}" for t in ALLOWED), *resume]
