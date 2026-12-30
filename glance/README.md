# glance

An always-on terminal dashboard for a developer's day, built for a tmux pane next to your Claude Code sessions. It has six panels:

| # | Panel | Shows |
|---|---|---|
| 1 | sprint | your Jira issues in the open sprint, with their branches, PRs and a swimlane check |
| 2 | reviews | Bitbucket pull requests: yours, and those waiting on your review |
| 3 | available | unassigned issues you could pick up |
| 4 | sessions | running Claude Code sessions, the ticket each one is on, and their fluffle membership if you use fluffle |
| 5 | worktrees | your local repos and worktrees: branch, dirty state, ahead/behind |
| 6 | containers | Docker and Podman containers and compose stacks, with disk use |

Rows are linked by the ticket key in their branch name. A session goes by where it works now, not the directory it launched in (usually the repo's main clone, on some other ticket's branch): the checkout its edits, commits and test runs point at, else the ticket it was started for, re-read on every refresh. Select a sprint issue and its worktree, PR, sessions and wt-serve container are marked in the other panels. The key bar shows what needs you: sessions waiting at a prompt, fluffle requests held for your approval, and news on your PRs.

From any row, glance can start a Claude session on it in a new tmux pane. For example, `t` on a sprint issue runs `/start-ticket KEY`. Every launch, Jira write and git action asks you to confirm first.

glance supports **Jira Cloud** and **Bitbucket Cloud**. Every panel is optional: one whose service isn't configured simply stays empty.

## Requirements

- macOS or Linux (including WSL), Python 3.12+, [uv](https://docs.astral.sh/uv/)
- tmux, for the launch shortcuts and the sessions panel
- [fluffle](../fluffle/README.md), which installs with glance as a dependency
- a secret store for your API tokens: the macOS Keychain, the Windows Credential Manager (from WSL), or `secret-tool` (libsecret) on Linux. Without any of those, tokens are kept in private files under `~/.config/glance/secrets`
- optional:
  - the [tk plugin](../plugin/README.md), for the default launch skills
  - Docker or Podman, for the containers panel

## Install

```sh
uv tool install "git+https://github.com/ydgcam/fluffle-dash@glance-v0.2.4#subdirectory=glance"
```

This also installs fluffle. Upgrade by installing a newer tag with `--force`.

## Set up

1. **Config.** Copy the example, which ships inside the package, and edit it:

   ```sh
   mkdir -p ~/.config/glance
   GLANCE_PY="$(uv tool dir)/glance/bin/python"
   cp "$("$GLANCE_PY" -c 'import glance, pathlib; print(pathlib.Path(glance.__file__).with_name("glance.example.toml"))')" ~/.config/glance/glance.toml
   ```

   `GLANCE_PY` is the Python of glance's uv tool environment. If you installed glance another way (pip, a venv), set it to that environment's `python` instead.

2. **Tokens.** Store your Atlassian API token for Jira and your Bitbucket API token under the names the config uses. The defaults are services `jira-api-token` and `bitbucket-api-token`, with your user name as the account. glance reads them through its bundled `kc-fns.sh`:

   ```sh
   source "$("$GLANCE_PY" -c 'import glance, pathlib; print(pathlib.Path(glance.__file__).with_name("kc-fns.sh"))')"
   kc-save jira-api-token        # paste the Jira token at the hidden prompt
   kc-save bitbucket-api-token   # paste the Bitbucket token
   ```

   If your shell has a `clip` command (`clip -o` prints the clipboard), kc-save reads the token from the clipboard instead of asking.

3. **Check:**

   ```sh
   glance doctor
   ```

   doctor runs read-only checks of the config, the tokens, the Jira scopes and fields, Bitbucket access, and the launch setup (tmux, claude, launch modes, skills). It never prints a token.

4. **Run it in a tmux pane:**

   ```sh
   glance            # --dry-run: never write to Jira
   ```

## Keys

Press `?` in glance for the full list.

| Key | Action |
|---|---|
| `1`–`6` / `0` / `esc` | zoom a panel / back to the grid |
| `tab`, `↑↓`, `←→`, `s`, `g` | focus, select, sort column, flip sort, group |
| `t` / `c` / `a` (sprint) | start / resume / pr-assist session for the issue |
| `a` / `v` (reviews) | pr-assist on your PR / review someone else's |
| `i` | peek: the issue's description or the PR's comments (`e` in a description edits it in `$EDITOR`) |
| `m` | move the issue to another status |
| `e` / `A` / `C` (reviews) | edit reviewers (any open PR) / approve / request changes |
| `c` / `p` / `P` / `g` (worktrees) | checkout / pull / push / delete local branches whose upstream is gone |
| `G` (worktrees) | clean up merged tickets: remove the wt-serve container, kill idle sessions, remove the worktree (one confirm) |
| `enter` / `x` (sessions) | go to / kill a session |
| `D` / `U` / `b` / `B` / `x` (containers) | down / up / build / build no-cache / prune |
| `D` / `U` / `S` / `X` (containers outside a compose stack) | stop / start / restart / remove |
| `l` / `e` / `o` (containers) | logs (`r` reload, `f` follow) / shell in a new tmux window / open the served URL |
| `!` | what needs you; `enter` goes there |
| `n` / `o` / `r` / `R` / `q` | new ticket / open in browser / refresh / refresh all / quit |

## Launch shortcuts

A launch asks you to confirm. The confirm shows the exact command, the tmux window it will use, the directory, the mode, and whether Claude Code's trust dialog will appear. Inside it, `y` starts the session, the mode keys switch mode, and `n` or `esc` cancels.

**What it sends: `[launch]` in glance.toml.** Each value is a template with its placeholder exactly once: `{key}` for a ticket key, `{url}` for a pull request URL. Set one to `""` to turn that shortcut off.

```toml
[launch]
start = "/start-ticket {key}"     # the defaults are the tk plugin's skills
resume = "/resume-ticket {key}"
assist = "/pr-assist {key}"
review = "/review-pr {url}"
```

**Where it starts: launch modes** (`~/.config/fluffle/modes.toml`, shared with fluffle's `spawn`; see [fluffle's README](../fluffle/README.md#launch-modes)). The first mode is the default.

- glance starts the session in the issue's repo when exactly one local repo has a branch for it, or in the repo `[project_repos]` maps its project to. Otherwise it starts in the mode's root.
- Without a modes file, it starts `claude` in your home directory.

## Configuration reference

`~/.config/glance/glance.toml`. `GLANCE_CONFIG` or `--config` names another file. Every key is documented in `glance.example.toml`:

| Table | What |
|---|---|
| `[refresh]` | poll intervals per panel, in seconds, with minimums for the API-backed ones |
| `[worktrees]` | `roots` to scan for repos (default: the tk ticket profiles' `repo_roots`), and `exclude` globs |
| `[containers]` | Docker/Podman on or off, disk thresholds |
| `[jira]`, `[jira.create]` | site, account, token name, JQL for the sprint and available panels, defaults for new tickets, `dry_run` |
| `[reviews]` | Bitbucket workspace, repos, token name, `browser` (default: the system opener), staleness |
| `[sprint_flags]` | the swimlane check's column names |
| `[project_repos]` | Jira project key → repo name, for grouping and for where launches start |
| `[launch]` | the launch shortcuts' prompts (above) |
| `[needs]` | which sources the "need you" badge counts (sessions, fluffle, prs) and whether it rings the bell |

Unknown keys produce a warning, shown in glance and by doctor. A malformed file is an error that names the line.

## Files

| Path | What |
|---|---|
| `~/.config/glance/glance.toml` | config |
| `~/.local/state/glance/` | drafts (new tickets, description edits), the container action log, seen PRs for the "need you" badge (`seen.json`), debug log (`GLANCE_DEBUG=1`, redacted) |

## Troubleshooting

- **A panel stays empty:** run `glance doctor`. It names the missing config key, the token it couldn't read, or the HTTP status (never the server's error text).
- **"token missing"**: the secret isn't stored under the service and account the config names. Check with `kc-get <service>`.
- **"not inside tmux: can't start a session pane"**: run glance inside tmux.
- **A launch pane shows "the work command is not defined"**: your launch mode has `command = "work"`, but your login shell doesn't define `work`. See fluffle's launch modes.
- **A launch shortcut says it's off**: its `[launch]` value is `""`.
- **Esc feels slow, or clicks do nothing, inside tmux**: add `set -s escape-time 10` and `set -g mouse on` to your tmux.conf. `glance doctor` checks both.
- **`o` opens nothing**: set `[reviews] browser` to an argv list with one `"{url}"`. On WSL, run the Windows browser's `.exe` directly, never through `cmd.exe`.

## License

0BSD.
