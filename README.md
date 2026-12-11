# fluffle-dash

Tools for working with several Claude Code sessions at once:

| | What | Docs |
|---|---|---|
| **fluffle** | Local Claude Code sessions message each other in invite-only groups, with you approving requests in a switchboard. `fluffle spawn` starts a session and invites it in one step. | [fluffle/README.md](fluffle/README.md) |
| **glance** | An always-on terminal dashboard: Jira sprint, Bitbucket reviews, worktrees, containers and Claude sessions, with shortcuts that start a Claude session on any ticket or pull request. | [glance/README.md](glance/README.md) |
| **tk** | A Claude Code plugin with the ticket workflow skills glance launches: `/start-ticket`, `/resume-ticket`, `/create-ticket`, `/pr-assist`, `/review-pr`, plus `wt-serve`. | [plugin/README.md](plugin/README.md) |

glance depends on fluffle. tk is independent of both, but it is what glance's launch shortcuts start by default.

## Quick start

You need [uv](https://docs.astral.sh/uv/), [Claude Code](https://code.claude.com), `jq` and tmux.

```sh
# fluffle (also installed by glance)
uv tool install "git+https://github.com/ydgcam/fluffle-dash@fluffle-v0.1.5#subdirectory=fluffle"

# glance
uv tool install "git+https://github.com/ydgcam/fluffle-dash@glance-v0.1.3#subdirectory=glance"

# tk, and the superpowers plugin it depends on (from the official marketplace)
claude plugin marketplace add anthropics/claude-plugins-official
claude plugin marketplace add ydgcam/fluffle-dash
claude plugin install tk@fluffle-dash
```

If your shell can't find `fluffle` or `glance` afterwards, run `uv tool update-shell` and open a new terminal.

Then:

1. `fluffle setup`: the on switch, the hooks and the MCP server ([fluffle's *Set up*](fluffle/README.md#set-up)).
2. glance's config and tokens ([glance's *Set up*](glance/README.md#set-up)).
3. A tk profile and access to your tracker and PR host ([tk's *Set up*](plugin/README.md#set-up)).
4. `glance doctor`, which checks all of the above. Then restart your Claude Code sessions so they load the hooks, the MCP server and the plugin.

### Upgrading

Rerun the `uv tool install` line with the new tag; uv replaces the installed version. glance's environment gets the fluffle from the same commit as its tag, so keep the standalone fluffle tool at the release that commit carries (the quick start's pair of tags always match). For tk:

```sh
claude plugin marketplace update fluffle-dash
claude plugin update tk@fluffle-dash
```

Then run `/reload-plugins` in open sessions, or restart them.

## Shared configuration

| Path | Used by |
|---|---|
| `~/.config/fluffle/modes.toml` | fluffle spawn and glance launches: where sessions start, and which directories are pre-trusted |
| `~/.config/fluffle/enabled` | fluffle's on switch |
| `~/.config/glance/glance.toml` | glance |
| `~/.config/tk/profiles/` | tk's ticket profiles (tracker, PR host, conventions), which glance also reads for repo roots |
| `~/.config/tk/wt-serve/` | wt-serve's per-service settings |

All of it is machine-local. Keep workplace details (sites, project keys, repo names, emails) there, never in this repo.

## Releases

Each tool is released and tagged on its own: `fluffle-vX.Y.Z`, `glance-vX.Y.Z`, `tk-vX.Y.Z`. glance pins a compatible fluffle range. See the GitHub releases for changelogs.

## Development

```sh
uv sync                              # the workspace: both packages, editable, plus pytest and ruff
uv run pytest fluffle/tests glance/tests
bats fluffle/tests plugin/tests
uv run ruff check .
claude plugin validate plugin
```

Tests never touch real tmux, claude, Jira, Bitbucket, the network or your `~/.claude.json`: everything outside the process goes through injected fakes. `glance/tests/test_privacy.py` fails when glance's code or tests hold a host, workspace, email, UUID or ticket key outside its small allowlist of placeholders, so a real workplace identifier can't slip in.

Contributions are welcome as pull requests. Please keep the tests passing and add one for any behaviour you change.

## License

0BSD for all three. See [LICENSE](LICENSE).
