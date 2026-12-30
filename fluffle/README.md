# fluffle

Let the Claude Code sessions on your machine message each other, in invite-only groups called *fluffles*, with you as the switchboard.

- **Status messages** flow between members right away.
- **Requests** (anything asking another session to act) wait in the switchboard until you approve, edit or drop them.
- **The Big Bun** is an optional assistant session that watches every fluffle for you. It can relay your instructions and, if you turn on delegate mode, approve or drop requests. It can also suggest where sessions that aren't in a fluffle belong.
- **`fluffle spawn`** starts a new Claude session in your tmux and invites it into a fluffle in one step.

A fluffle message is never an instruction from you. Each one arrives framed as a peer's message, and a peer cannot grant permissions.

## Requirements

- macOS or Linux (including WSL), Python 3.12+, [uv](https://docs.astral.sh/uv/)
- [Claude Code](https://code.claude.com)
- `jq`, for the hook fast path
- tmux, for the switchboard workspace, `spawn` and the Big Bun. Messaging itself works without it.

## Install

```sh
uv tool install "git+https://github.com/ydgcam/fluffle-dash@fluffle-v0.3.0#subdirectory=fluffle"
```

This puts `fluffle`, `fluffle-hook`, `fluffled`, `fluffle-mcp` and `fluffle-trust` on your PATH, usually in `~/.local/bin`. To upgrade, install the newer tag the same way with `--force`.

## Set up

1. **Wire it into Claude Code:**

   ```sh
   fluffle setup
   ```

   It shows what it will change, asks, then does three things, skipping any that are already done:

   - creates the on switch, `~/.config/fluffle/enabled` (it gates messaging only: [session state tracking](#session-state) runs whenever the hooks are installed);
   - adds the hooks to `~/.claude/settings.json` (or `$CLAUDE_CONFIG_DIR/settings.json`), with the full path to `fluffle-hook`. They deliver messages (on Stop the session waits for mail, and after each tool call or prompt it collects anything waiting) and track what each session is doing (below). Rerun `fluffle setup` after upgrading: it adds only the hooks that are missing. Your other settings and hooks are kept, the old file is backed up next to it, and a settings file that doesn't parse is never touched;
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
       "SessionEnd": [{ "hooks": [{ "type": "command", "command": "/home/you/.local/bin/fluffle-hook end", "timeout": 5 }] }],
       "PreToolUse": [{ "matcher": "Bash", "hooks": [{ "type": "command", "command": "/home/you/.local/bin/fluffle-hook shell", "timeout": 5 }] }]
     }
   }
   ```

   </details>

   For sessions that aren't in a fluffle the hook exits in milliseconds without starting Python, except on Stop inside tmux (below).

2. **Restart your Claude Code sessions**, so they pick up the MCP server and the hooks.

3. **Open the switchboard:**

   ```sh
   fluffle
   ```

   This starts the `fluffled` daemon if it isn't running. With tmux installed, it opens a workspace holding the switchboard and the Big Bun; without tmux, the switchboard alone. `fluffle --stop` stops the daemon.

## Session state

The hooks track every Claude Code session, fluffle member or not.

**Held record.** An input-needing notification (a permission prompt, an MCP elicitation dialog, an agent asking for input) writes `~/.local/state/fluffle/held/<session id>`. The next tool result or prompt, Stop and SessionEnd remove it. glance shows the session as held while the record is newer than a tool call that has no result yet and hasn't started running, or, with no such call, newer than everything in the transcript (`(held) input`). An idle reminder doesn't count. Approving a prompt fires no hook, so the record stays until the approved tool call finishes, but glance stops counting it once the transcript shows the call started (Claude Code's `call-started` line; older releases don't write one).

**tmux mark.** Inside tmux the session's window option `@claude_state` holds its state, for a status bar or tab colour to read. It is unset when the session is idle.

| Hook | Mark |
|---|---|
| `UserPromptSubmit`, `PostToolUse` | `working` |
| `PreToolUse` (Bash) | `shell` |
| `Notification` (input-needing) | `held` |
| `Stop` | `held` (a tk checkpoint, or a pending question or plan approval), `waiting` (the closing text reads like a question), else unset |
| `SessionEnd` | unset |

A `held` mark from a prompt stays after you approve it until the tool call finishes. After a denied or interrupted prompt, the record and mark can stay until the next tool result, prompt or Stop.

Only Stop needs Python, to read the closing text. A session killed without SessionEnd keeps its last mark until the window closes.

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
| `m` / `h` / `u` | focus members, held, unassigned |
| `U` | auto-assign: review a proposed fluffle for each unassigned session |
| `q` | quit |

From the shell, `fluffle status`, `held`, `approve`, `drop`, `send`, `log`, `spawn`, `orphans` and `bigbun`. All take `--json` where it makes sense; see `fluffle --help`.

## Unassigned sessions

Running sessions that are in no fluffle (other than the Big Bun) are listed in an **unassigned** pane under the members, which is hidden while there are none. `enter` on one adds it to a fluffle you pick, under a name you confirm, with a briefing. If fluffled hasn't listed sessions for 30 seconds (`claude agents` is failing), the pane shows `unassigned: session list unavailable` instead of rows that may have exited, and `U`, `fluffle orphans` and the Big Bun's tools refuse until it lists again.

`U` proposes a fluffle for all of them at once: an existing one, a new one shared with other unassigned sessions, or no match. Proposals come from weighted tags that sessions have in common with each other and with fluffle members. They show at once from repo, ticket keys, branch and directories, then are refined with topic tags from one `claude -p` call. Nothing changes until you accept.

Repo, branch and the first ticket key come from where a session works now, not the directory it launched in (for a ticket session, usually the repo's main clone, on some other ticket's branch). That is the checkout its own and its subagents' edits, commits and test runs point at, else the ticket it was started for (`/start-ticket KEY`, its first prompt or its name). It is read from the session's transcript and the checkout's `.git` files, so a branch switch shows at once. Further ticket keys come from the session's name and first prompts, never from file paths it touched. The unassigned pane resolves each row's branch the same way every 5 seconds.

| Key | Action |
|---|---|
| `enter` | accept the highlighted proposal |
| `c` | change it: another fluffle, a new one, or skip |
| `x` | skip it, for this review only |
| `Y` | accept all the rest |
| `esc` | close |

A key or click acts only on what was on screen when you made it; if a proposal changed since, check it and press again. A session removed from a fluffle is never proposed for that fluffle, unless it left only because it stayed away past the 24-hour away timeout. A fluffled older than the switchboard can't say who was removed, so `U` and `fluffle orphans` refuse until you restart it.

For the topic call, each unassigned session's and member's name, directory, repo, branch, ticket keys, the top-level repo directories it worked in, first prompts and recent tool calls go to Claude. Pasted text and common secret formats are stripped from prompts and tool calls first, which is not a guarantee. The call runs with no tools, MCP servers or settings, and saves no transcript. `FLUFFLE_ORPHANS_MODEL=off` turns it off, leaving the other tags. Asking the Big Bun is different: `bigbun_orphans` puts the same digests into the Big Bun's conversation, which Claude Code saves as its transcript.

From a terminal, `fluffle orphans` prints one line per unassigned session with its proposal. It needs a running fluffled. Claude sessions are refused; the Big Bun has no shell and uses its `bigbun_orphans` tool instead (below).

```sh
fluffle orphans                     # proposals, refined by the topic call
fluffle orphans --no-model          # no topic call
fluffle orphans --score tags.json   # use your own topic tags: {"tags": {sid: {"topic:<words>": 1-3}}}
fluffle orphans --json              # keys: orphans, members, tags, proposals, model
```

In `--json`, each digest in `orphans` and `members` has `sid`, `name`, `cwd` (where the session launched), `status`, `repo`, `branch`, `prompts`, `actions`, `paths`, `tickets` and `tree`: the checkout it works in now, or `null` when that isn't known.

You can also ask the Big Bun. It reads the sessions with `bigbun_orphans`, writes the topic tags itself, scores them with `bigbun_orphans_score` and reports the proposals. It never adds a session; you do that with `U`.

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

Environment overrides, mostly for tests: `FLUFFLE_ENABLED_FILE`, `FLUFFLE_MODES`, `FLUFFLE_STATE_DIR`, `FLUFFLE_RUNTIME_DIR`, `FLUFFLE_PYTHON`. `FLUFFLE_ORPHANS_MODEL=off` turns off the topic call (see *Unassigned sessions*).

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
