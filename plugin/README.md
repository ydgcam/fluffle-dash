# tk: ticket workflow skills for Claude Code

Five skills that carry one ticket workflow across trackers and PR hosts (Jira, GitHub, Bitbucket):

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

## Install

```sh
claude plugin marketplace add ydgcam/fluffle-dash
claude plugin install tk@fluffle-dash
```

`tk` depends on the `superpowers` plugin from `claude-plugins-official`, which is installed with it.

## Profiles

The skills read a machine-local profile that names your tracker, PR host and conventions. Profiles live in `~/.config/tk/profiles/<name>.md`. The older `~/.config/claude-env/ticket-profiles/` is still read when it is the only one present. Start from `ticket-kit/profile-template.md`:

```sh
mkdir -p ~/.config/tk/profiles
cp "$(claude plugin path tk 2>/dev/null || echo <plugin dir>)/ticket-kit/profile-template.md" ~/.config/tk/profiles/work.md
```

Workplace details (sites, repos, emails, status names) belong in profiles, never in the skills.

## wt-serve

`wt-serve` reads per-service settings from `~/.config/tk/wt-serve/<service>.conf` (or the older `~/.config/claude-env/wt-serve/`). See the `wt-serve` skill for the format. It needs Docker.

## Requirements

`git`, `jq`, `gh` for GitHub, and the Atlassian/Bitbucket access your profile names. Docker for `wt-serve`.

## Development

```sh
bats tests/
claude plugin validate .
```
