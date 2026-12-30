# tk: ticket workflow skills for Claude Code

Five skills that carry one ticket workflow across trackers and PR hosts (Jira, GitHub, Bitbucket), plus `wt-serve`, which they use:

| Skill | What it does |
|---|---|
| `/create-ticket` | Turn a plain description into a ticket, assign and claim it, then hand off to `/start-ticket` |
| `/start-ticket <KEY>` | Fetch and claim a ticket, land on a fresh branch or worktree, investigate, then spec → plan → execute (or a streamlined bug path), review, and optionally open the PR |
| `/resume-ticket <KEY>` | Reconstruct where a ticket's work stands and pick it back up |
| `/pr-assist <KEY>` | Turn the review feedback on your own PR into an ordered plan |
| `/review-pr <URL>` | Review someone else's PR in a detached worktree and draft comments; nothing is posted without your yes |
| `/wt-serve` | Serve a worktree of a docker-compose app in its own container (used by the skills above) |

Every step stops at a checkpoint, and nothing is committed, pushed or posted without your say-so.

If another skill of yours has the same name, the bare name runs yours; `/tk:start-ticket` (and so on) always reaches this plugin.

## Breadcrumbs

While a flow runs, its skill prints one-line breadcrumbs, so you can see where it is:

```
▸ tk start-ticket · 7 plan
▸ tk start-ticket · held · approve the plan
▸ tk start-ticket · done
```

Every reply in a flow starts with the current step. A `held` line comes last when the skill stops for your answer, and `done` ends the flow. [glance](../glance/README.md#session-states) reads them to show each session's step, and [fluffle's Stop hook](../fluffle/README.md#session-state) reads `held` lines to mark the tmux window held at a checkpoint. `wt-serve` prints none.

## Install

`tk` depends on the `superpowers` plugin, which comes from the official marketplace. Add both marketplaces, then install:

```sh
claude plugin marketplace add anthropics/claude-plugins-official
claude plugin marketplace add ydgcam/fluffle-dash
claude plugin install tk@fluffle-dash
```

`superpowers` is installed along with `tk`. Restart Claude Code (or run `/reload-plugins`) to load them. `claude plugin list` should show both as enabled.

## Set up

### 1. A profile

The skills read a machine-local profile that names your tracker, PR host and conventions. Profiles live in `~/.config/tk/profiles/<name>.md`. Start from the template that comes with the plugin:

```sh
mkdir -p ~/.config/tk/profiles
cp "${CLAUDE_CONFIG_DIR:-$HOME/.claude}/plugins/marketplaces/fluffle-dash/plugin/ticket-kit/profile-template.md" \
  ~/.config/tk/profiles/work.md
```

Then edit it: every field is explained in the template. Workplace details (sites, repos, emails, status names) belong in profiles, never in the skills. With several profiles, each one's `match_remotes` and `repo_roots` decide which applies; when that's unclear, the skills ask.

### 2. Access to your tracker and PR host

Set up the tools your profile's `tracker` and `pr_host` name:

| Profile value | Needs |
|---|---|
| `github` (tracker or PR host) | [`gh`](https://cli.github.com/), logged in (`gh auth login`). Board operations also need `gh auth refresh -s project`. |
| `jira` (tracker) | An MCP server registered as `jira` that provides the [mcp-atlassian](https://github.com/sooperset/mcp-atlassian) tools (`mcp__jira__*`). |
| `bitbucket` (PR host) | An MCP server registered as `bitbucket` that provides the [mcp-server-atlassian-bitbucket](https://github.com/aashari/mcp-server-atlassian-bitbucket) tools (`mcp__bitbucket__bb_get`, `bb_post`). |

Each MCP server's own README covers its credentials. Register it at user scope (`claude mcp add --scope user <name> ...`) so every session sees it.

### 3. Try it

In a repo your profile covers, run `/start-ticket <KEY>` (or a GitHub issue number). It announces the profile it picked, then fetches the ticket.

## wt-serve

`wt-serve` reads per-service settings from `~/.config/tk/wt-serve/<service>.conf`. See the `wt-serve` skill for the format. It needs Docker.

## Requirements

`git` and `jq`, plus what your profile's tracker and PR host need (above). Docker for `wt-serve`.

## Development

```sh
bats tests/
claude plugin validate .
```
