---
tracker: github
pr_host: github
match_paths:
match_remotes: github\.com[:/]OWNER/
ticket_pattern: ^(#[0-9]+|[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+#[0-9]+)$
me: OWNER
base_branch: main
branch_pattern: <number>/<slug>
spec_location: .claude/docs/
status_claimed: In Progress
status_resume:
status_review: In Review
repo_roots: ~/personal
board_owner: OWNER
board_number: 0
---
# Notes

Copy this file to `~/.config/tk/profiles/<name>.md` and fill it in. Profiles are machine-local and never synced.

Fields:

- `tracker`: `jira` or `github`. `pr_host`: `bitbucket` or `github`. Each names an adapter in `${CLAUDE_PLUGIN_ROOT}/ticket-kit/adapters/`.
- `match_paths`: space-separated globs. `~/` is expanded and `*` crosses `/`. Repos under these paths use this profile.
- `match_remotes`: an extended regex (case-insensitive) matched against the repo's `origin` URL.
- `ticket_pattern`: an extended regex (case-insensitive) for ticket IDs this profile owns. It's used when the current directory matches no profile.
- `me`: who to assign tickets to (a GitHub login or Jira account).
- `base_branch`, `branch_pattern`: new branches start from a freshly pulled `base_branch`. `<KEY>`, `<number>` and `<slug>` are filled in.
- `spec_location`: where specs and plans go, unless the repo's own CLAUDE.md says otherwise.
- `status_claimed`, `status_resume`, `status_review`: statuses or board columns for starting, resuming and opening a PR. Leave one empty to skip that move.
- `repo_roots`: where local clones live.
- `board_owner`, `board_number`: the GitHub Projects board, if any.

Everything below the frontmatter is notes. The ticket skills read it at every step, so put workplace-specific instructions here: repo hints, spec conventions, sprint rules, PR search lists.
