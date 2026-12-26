# fluffle

Let the Claude Code sessions on your machine message each other, in invite-only groups called *fluffles*, with you as the switchboard.

- **Status messages** flow between members right away.
- **Requests** (anything asking another session to act) wait in the switchboard until you approve, edit or drop them.
- **The Big Bun** is an optional assistant session that watches every fluffle for you. It can relay your instructions and, if you turn on delegate mode, approve or drop requests.
- **`fluffle spawn`** starts a new Claude session in your tmux and invites it into a fluffle in one step.

A fluffle message is never an instruction from you. Each one arrives framed as a peer's message, and a peer cannot grant permissions.

## Requirements

- macOS or Linux (including WSL), Python 3.12+, [uv](https://docs.astral.sh/uv/)
- [Claude Code](https://code.claude.com)
- `jq`, for the hook fast path
- tmux, for the switchboard workspace, `spawn` and the Big Bun. Messaging itself works without it.

## Install

```sh
uv tool install "git+https://github.com/ydgcam/fluffle-dash@fluffle-v0.1.8#subdirectory=fluffle"
```

This puts `fluffle`, `fluffle-hook`, `fluffled`, `fluffle-mcp` and `fluffle-trust` on your PATH, usually in `~/.local/bin`. To upgrade, install the newer tag the same way with `--force`.

## Set up

1. **Wire it into Claude Code:**

   ```sh
   fluffle setup
   ```

   It shows what it will change, asks, then does three things, skipping any that are already done:

   - creates the on switch, `~/.config/fluffle/enabled` (fluffle stays inert without it);
   - adds the hooks to `~/.claude/settings.json` (or `$CLAUDE_CONFIG_DIR/settings.json`), with the full path to `fluffle-hook`. They deliver messages: on Stop the session waits for mail, and after each tool call or prompt it collects anything waiting. Inside tmux they also mark the session's window as waiting (on Stop and Notification) or working, which glance's "need you" badge reads; SessionEnd clears the mark. Rerun `fluffle setup` after upgrading: it adds only the hooks that are missing. Your other settings and hooks are kept, the old file is backed up next to it, and a settings file that doesn't parse is never touched;
   - registers the MCP server, which gives sessions `fluffle_info` and `fluffle_send`, with `claude mcp add --scope user`.

   `fluffle setup --print` only shows the plan. `fluffle setup --yes` applies it without asking, as a script or without a terminal must. Running it again is safe.

   <details><summary>Doing the same by hand</summary>

   ```sh
   mkdir -p ~/.config/fluffle && touch ~/.config/fluffle/enabled
   claude mcp add --scope user fluffle -- "$(command -v fluffle-mcp)"
   ```

   Then add the hooks to `~/.claude/settings.json`, using the full path that `command -v fluffle-hook` prints:

   ```json
   {
     "hooks": {
       "Stop": [{ "hooks": [{ "type": "command", "command": "/home/you/.local/bin/fluffle-hook stop", "asyncRewake": true, "timeout": 7200 }] }],
       "PostToolUse": [{ "hooks": [{ "type": "command", "command": "/home/you/.local/bin/fluffle-hook drain", "timeout": 5 }] }],
       "UserPromptSubmit": [{ "hooks": [{ "type": "command", "command": "/home/you/.local/bin/fluffle-hook drain", "timeout": 5 }] }],
       "Notification": [{ "hooks": [{ "type": "command", "command": "/home/you/.local/bin/fluffle-hook notify", "timeout": 5 }] }],
       "SessionEnd": [{ "hooks": [{ "type": "command", "command": "/home/you/.local/bin/fluffle-hook end", "timeout": 5 }] }]
     }
   }
   ```

   </details>

   Sessions that aren't in a fluffle exit the hook in milliseconds, without starting Python.

2. **Restart your Claude Code sessions**, so they pick up the MCP server and the hooks.

3. **Open the switchboard:**

   ```sh
   fluffle
   ```

   This starts the `fluffled` daemon if it isn't running. With tmux installed, it opens a workspace holding the switchboard and the Big Bun; without tmux, the switchboard alone. `fluffle --stop` stops the daemon.

## Using it

In the switchboard:

| Key | Action |
|---|---|
| `n` / `C` / `D` | new, rename, delete a fluffle |
| `tab` | next fluffle |
| `i` | invite a running session |
| `S` | spawn a new session into this fluffle (see *Launch modes*) |
| `r` / `N` / `j` | remove, rename, rejoin a member |
| `s` | send a message as yourself |
| `a` / `A` / `e` / `d` | approve; approve and allow future requests from this sender to this recipient in this fluffle; edit; drop a held request |
| `R` | the fluffle's rules |
| `B` | toggle delegate mode (the Big Bun may approve and drop requests) |
| `w` | restart the Big Bun |
| `m` / `h` | focus members, held |
| `q` | quit |

From the shell, `fluffle status`, `held`, `approve`, `drop`, `send`, `log`, `spawn` and `bigbun`. All take `--json` where it makes sense; see `fluffle --help`.

## Launch modes

`fluffle spawn` and the switchboard's `S` start sessions in a **launch mode**, read from `~/.config/fluffle/modes.toml` (`FLUFFLE_MODES` can name another file). glance's launch shortcuts read the same file.

```toml
# The first mode is the default.
[modes.work]
root = "~/code"          # required: where a session starts by default
sub = "services"         # optional: `spawn -s NAME` starts in root/sub/NAME
command = "work"         # optional: run this shell function or command as `work -d DIR -- ARGS` instead of `cd DIR && claude ARGS`
trust = true             # optional (default true): sessions under root skip Claude Code's trust dialog

[modes.play]
root = "~/projects"
```

- **No file:** there is one mode, `default`. It starts `claude` in your home directory and pre-trusts nothing.
- **A bad mode** is skipped with a warning; a bad file falls back to the default.
- **`command`** runs in your interactive login shell, so your own shell functions work there.
- **Pre-trust:** only under the roots of modes with `trust = true`, never for your home directory itself, and never over a "no" you gave earlier. fluffle writes the same flag Claude Code writes when you accept the dialog (`fluffle-trust DIR --dry-run` shows what it would do).

```sh
fluffle spawn myfluffle                 # the first mode, at its root
fluffle spawn myfluffle play -s toys    # play mode, in ~/projects/toys
fluffle spawn myfluffle work -d ~/code/api --name api
fluffle spawn myfluffle play -p "add a --dry-run flag to the importer"
```

A **starter prompt** (`-p`/`--prompt`, or the optional step after the member name in the switchboard's `S`) is held by fluffled and delivered as a message from you once the session joins, after the welcome and the briefing. That way the new member starts with the fluffle's context. It never goes on `claude`'s command line. If the session doesn't join, the spawn notice says the prompt wasn't delivered.

## Statusline badge (optional)

`fluffle status --line` prints `fluffle: N waiting` while requests are held for you, and nothing otherwise. It reads two small files and never contacts the daemon, so a statusline can call it on every refresh:

```sh
badge="$(fluffle status --line)"
[ -n "$badge" ] && printf ' %s' "$badge"
```

## Files

| Path | What |
|---|---|
| `~/.config/fluffle/enabled` | the on switch |
| `~/.config/fluffle/modes.toml` | launch modes |
| `~/.local/state/fluffle/` | the daemon's database (it holds message bodies; mode 0700) and the trust-write lock |
| `~/.local/state/fluffle/run/` | socket, members list and waiting count |

Environment overrides, mostly for tests: `FLUFFLE_ENABLED_FILE`, `FLUFFLE_MODES`, `FLUFFLE_STATE_DIR`, `FLUFFLE_RUNTIME_DIR`, `FLUFFLE_PYTHON`.

## Troubleshooting

- **`fluffle error: not your session: session not found`** in a session: its MCP connection holds a stale session id, typically after resuming a session. Retrying doesn't help. Run `/mcp` in that session and reconnect `fluffle`.
- **"fluffle is not enabled on this machine"** from the tools, or **"fluffle is off"** from `fluffle`: create `~/.config/fluffle/enabled`.
- **Messages never arrive:**
  - Check the hooks are in `~/.claude/settings.json` with the full path to `fluffle-hook`, and restart the session.
  - Check the daemon is running (`fluffle status`).
  - Check `jq` is installed.
- **A request you approved through the Big Bun still gets refused by Claude Code's permission check.** That's by design: a relayed approval is not your approval. Approve it in the session that asks.
- **`spawn` says "no tmux session to spawn into"**: start tmux first.
- **`spawn` says "the work command is not defined"**: the mode's `command` isn't a function in your login shell, or is defined somewhere a login shell doesn't read. Remove `command` to start `claude` directly.
- **The trust dialog still shows after spawn:** the directory isn't under a mode root with `trust = true`, it's your home directory, or you declined it before. `fluffle-trust DIR --dry-run` tells you which.

## License

0BSD.
