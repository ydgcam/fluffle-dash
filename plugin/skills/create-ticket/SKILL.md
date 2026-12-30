---
name: create-ticket
description: Turn a plain-language feature or bug description into a succinct ticket (a Jira issue or a GitHub issue, per the resolved profile), create it, assign it to me, put it on the board or active sprint, move it to the claimed status, then hand off to the start-ticket flow to begin work. Use when the user types /create-ticket, asks to create / file / open / write up a ticket or issue for something, or describes a feature or bug and wants it ticketed and started.
---

# Create a ticket and start it

Invoked as `/create-ticket <description>`. The description can be
anything from one line to a pasted chat thread. If it's missing, ask
for it before doing anything else.
End the message that asks with `▸ tk create-ticket · held · describe what to ticket` (its last line, after the
question).

Platform calls are named as **operations**; their contract is
`${CLAUDE_PLUGIN_ROOT}/ticket-kit/operations.md` and the adapters say how to
perform them.

## Guard rails

- **Creating a ticket is outward-facing.** Nothing hits the tracker
  until the user approves the draft in Step 3.
- **Ticket text stays professional.** Summary and description are
  team- or public-visible; no chat tone, emoticons, or personality in
  them.
- **Never commit unless explicitly asked** — carries into the
  start-ticket hand-off.
- **Breadcrumbs.** glance reads these to show where this session is. Print each on a line of its own, outside code
  blocks, exactly as written. Start every reply with the current step's breadcrumb (`▸ tk create-ticket · <id> <label>`)
  until the flow ends, even a one-line reply. When you enter a step, print its breadcrumb. Right before you stop at
  a checkpoint or for any answer from the user, print `▸ tk create-ticket · held · <what you need>` as the last line of the
  reply. When the flow ends, finishes or is abandoned, print `▸ tk create-ticket · done` and stop printing breadcrumbs.
- **Follow the profile notes.** Workplace-specific rules live there.

---

## Step 1 — Pre-flight: resolve the profile

Print: `▸ tk create-ticket · 1 profile`

There's no ticket ID yet, so resolve from where you are:

```sh
"${CLAUDE_PLUGIN_ROOT}/bin/ticket-profile" resolve
```

- `PROFILE <name> <file>` — announce it in one line.
- `AMBIGUOUS`/`NONE` — if the user named a project, key or repo, run
  `"${CLAUDE_PLUGIN_ROOT}/bin/ticket-profile" resolve --ticket "<something shaped like their ticket
  IDs>"` only when that's unambiguous; otherwise list profiles
  (`"${CLAUDE_PLUGIN_ROOT}/bin/ticket-profile" list`) and ask.
  End the message that asks with `▸ tk create-ticket · held · say which profile applies` (its last line, after
  the question).

Load the fields (`tracker`, `me`, `status_claimed`, `repo_roots`), the
notes (`"${CLAUDE_PLUGIN_ROOT}/bin/ticket-profile" notes <name>`), and the tracker adapter from
`${CLAUDE_PLUGIN_ROOT}/ticket-kit/adapters/<tracker>.md`. Follow the adapter's
prerequisites (e.g. bring the server up, check auth). Don't fall back
to WebFetch or scraping.

## Step 2 — Resolve the project (or repo) and the type

Print: `▸ tk create-ticket · 2 project`

**Where the ticket goes.** Decide in order:

1. The user named it (a project key, a service name, a repo).
2. The current working directory: on a tracker that lives with the code
   (GitHub), the current repo; otherwise, per the profile notes' mapping
   from repos to projects. If the directory is a linked worktree, use
   its main checkout's repo (the parent of
   `git rev-parse --path-format=absolute --git-common-dir`); a worktree
   folder name like `<repo>-ABC-12` isn't a repo name.
3. The description clearly names an app or feature that only lives in
   one place.

If none of those settle it, or two are plausible, ask. Verify with
`list_projects_and_types` rather than trusting a mapping — never guess
a key or repo.
End the message that asks with `▸ tk create-ticket · held · say which project or repo` (its last line, after
the question).

**Type.** Bug when the description reports broken existing behavior;
otherwise a feature/story (or a task for chores with no user-facing
change). Use what `list_projects_and_types` offers: an issue type on
trackers that have them, or the `bug` / `enhancement` label on those
that don't. If the expected one isn't offered, pick the closest and say
so in the draft.

## Step 3 — Draft the ticket (checkpoint)

Print: `▸ tk create-ticket · 3 draft`

Write a draft that someone else could pick up cold. Succinct over
thorough — say what needs done, not how to build it.

- **Summary** — imperative, under ~80 chars, specific
  (e.g. "Fix username validation when SSO is disabled", not
  "Username bug").
- **Description** (Markdown):
  - **Bug:** a sentence of context, *Steps to reproduce*, *Expected*,
    *Actual*. Omit any section the user gave no basis for rather than
    inventing details.
  - **Feature:** a sentence or two on the problem/why, then a short
    *Acceptance criteria* checklist.
  - Include any URLs, error text, or ticket references the user gave,
    verbatim.

Do not fabricate repro steps, error messages, or acceptance criteria
the description doesn't support. If something essential is missing
(e.g. a bug with no observable symptom), ask instead of filling it in.
End the message that asks with `▸ tk create-ticket · held · fill in the missing details` (its last line, after
the question).

**Checkpoint:** show the user where it goes (project key or repo), the
type or label, summary, and description, then **stop and wait** for
approval or edits. Revise until they approve.

End the message that asks with `▸ tk create-ticket · held · approve the draft` (its last line, after the
question). If they drop the ticket, print
`▸ tk create-ticket · done`.

## Step 4 — Create, assign, board or sprint, claim

Print: `▸ tk create-ticket · 4 create`

Run these in order; each depends on the created ticket.

1. **Create.** `create_ticket` with the destination, type or label,
   summary and description. Then `assign_me` with the profile's `me`
   (the adapter may do both in one call).
2. **Board or sprint.** `add_to_board_or_sprint`, per the profile
   notes (e.g. the active sprint on Jira, the issues board on GitHub).
   If neither applies, skip.
3. **Claim.** If `status_claimed` is set, `set_status` to it. If it
   isn't directly reachable, list the options and ask — don't chain
   transitions.

If creation fails, surface the error and stop. If a later call fails,
the ticket already exists — report its ID, what succeeded, and what
didn't, and ask whether to continue. Don't retry blindly and never
create a second ticket to recover.

End the message that asks about an unreachable status with
`▸ tk create-ticket · held · pick the status to move to`, and the one that
asks whether to continue after a failed call with `▸ tk create-ticket · held · say whether to continue` (its
last line, after the
question). If creation itself failed, print
`▸ tk create-ticket · done`.

Confirm in one line, e.g.
"created ABC-512 (Bug), assigned to you, added to Sprint 42, moved to
In Progress" or "created owner/repo#31 (bug), assigned, on the board in
In Progress".

## Step 5 — Hand off to start-ticket

Print: `▸ tk create-ticket · 5 handoff`

Before invoking, print `▸ tk create-ticket · done`; start-ticket's breadcrumbs take over from there.

Invoke the `start-ticket` skill in this session with the new ticket
(e.g. `Skill: start-ticket, args: ABC-512` or `owner/repo#31`) and
follow it from there.

Run it inline rather than in a subagent: start-ticket halts at user
checkpoints (dirty working tree, spec review, plan review, commits, the
PR), and a background agent can't stop and ask. Its claim step will see
the ticket is already assigned and claimed and skip straight past it.

Don't touch the working tree before the hand-off: no checkout, stash
or `cd` into a worktree. start-ticket's Step 3 picks the workspace,
either the main checkout if it's free or a new ticket worktree
(`${CLAUDE_PLUGIN_ROOT}/ticket-kit/workspace.md`).
