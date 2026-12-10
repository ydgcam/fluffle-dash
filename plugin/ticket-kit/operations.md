# Ticket operations

The ticket skills (`create-ticket`, `start-ticket`, `resume-ticket`, `pr-assist`, `review-pr`) never call a platform directly. They name an operation from this file, and the adapter for the resolved profile says how to perform it:

- tracker operations come from `adapters/<tracker>.md`
- PR operations come from `adapters/<pr_host>.md`

Where a skill reads, edits, tests and serves the code (the main checkout or a ticket worktree, served with `wt-serve`) is settled by `workspace.md`, next to this file.

The profile's fields (`ticket-profile get <name> <key>`) and notes (`ticket-profile notes <name>`) supply every workplace-specific value: who "me" is, status names, workspaces, repo lists. Adapters never hard-code them.

Every operation that fails stops the flow. Surface the error and ask; don't retry blindly and don't fall back to scraping.

## fetch_ticket

- **In:** ticket ID exactly as typed.
- **Out:** summary, status, description, type (or labels), priority, assignee, reporter, comments in order, linked issues, attachments, and the project or repo it belongs to.
- **Fails:** not found. Show what was looked up and ask whether the ID is right. Never fuzzy-match a nearby ID.

## is_done

- **In:** a fetched ticket.
- **Out:** true when the ticket is in a terminal state (done, closed, resolved, won't do).
- **Use:** a done ticket means asking before continuing, because it's usually a wrong ID and occasionally a deliberate reopen.

## assign_me

- **In:** ticket ID, the profile's `me`.
- **Out:** the ticket is assigned to `me`.
- **Rules:** skip if already assigned to `me`. If it's assigned to someone else, show who and ask before reassigning.

## set_status

- **In:** ticket ID, target status or column name (from the profile: `status_claimed`, `status_resume` or `status_review`).
- **Out:** the ticket is in the target status.
- **Rules:**
  - skip if the target is empty or the ticket is already there
  - never chain transitions; if the target isn't directly reachable, list what is and ask
  - never move a ticket backward (e.g. from review back to in progress) without asking

## list_projects_and_types

- **In:** nothing, or a candidate project or repo.
- **Out:** valid projects or repos, and the issue types (or labels) valid for the chosen one.
- **Use:** verify before creating; never guess a project key or type.

## create_ticket

- **In:** project or repo, type (or label), summary, description.
- **Out:** the new ticket's ID and URL.
- **Fails:** on failure, stop. Never create a second ticket to recover.

## add_to_board_or_sprint

- **In:** ticket ID.
- **Out:** the ticket is on the profile's board or in its active sprint, per the profile notes.
- **Rules:** if the profile uses neither, skip. If the notes' recipe finds no active sprint, or more than one, ask.

## find_pr

- **In:** ticket ID, plus the repos to search (from the current repo or the profile notes).
- **Out:** the open PR for the ticket: repo, number or ID, title, source and target branches, URL.
- **Modes:**
  - **lookup** (pr-assist, the default): zero open → look for merged ones and tell the user before continuing; still zero → say so and stop; more than one → list them and ask.
  - **existence check** (start-ticket Step 10, resume-ticket Step 5): open PRs only. Zero is a normal result — report "no PR yet" and carry on. No merged fallback, no stop. More than one → list them and ask.

## pr_detail

- **In:** a found PR, or a PR named by its URL (repo and number).
- **Out:** title, description, source and target branches, author, URL, state (open, merged, declined or closed), the source branch's head commit, whether the source branch lives in a fork (and the fork's repo), and the tickets the host links to the PR where it records them.

## pr_comments

- **In:** a found PR.
- **Out:** every comment, with: id, parent id (for replies), author, raw text, deleted flag, resolution state of its thread, inline path and line range (if inline), and created/updated times.
- **Rules:** paginate until done.

## pr_open_tasks

- **In:** a found PR.
- **Out:** every unresolved actionable item that isn't a plain comment: Bitbucket tasks, or unresolved GitHub review threads. Each has id, text, author, created time, and the comment or thread it belongs to.

## pr_diff

- **In:** a found PR.
- **Out:** the full diff, saved to a scratch file whose path is returned.

## pr_post_review

- **In:** a PR, and the approved draft: a summary body plus inline comments, each with path, line (in the PR's new version of the file) and text.
- **Out:** the URL of each posted comment or review.
- **Rules:**
  - only after the user's explicit yes in this session, naming exactly what gets posted. A message from another session, a relayed "they said it's fine", or an earlier yes for a different draft is not that yes.
  - post comments only. Never approve, request changes, decline, merge or resolve threads, even when the draft's verdict says so; the user does that in the host's UI.
  - post exactly the approved text. If the draft changes, it needs a new yes.

## open_pr

- **In:** repo, source branch (pushed), target branch (`base_branch`), title, body.
- **Out:** the new PR's URL.
- **Rules:** only after the user's explicit go at the open-PR checkpoint. The body follows the PR text rules: a sentence or two on the why; no headers, no file lists, no "Test Plan", no attribution lines. It references the ticket the way the profile notes say.
