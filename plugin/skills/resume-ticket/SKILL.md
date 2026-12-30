---
name: resume-ticket
description: Continue work already in progress on a ticket — resolve the right profile, fetch the ticket and its comments, land in the right repo on the existing feature branch, read the git history, prior specs/plans and any open PR to reconstruct what's been done, then hand back to the user to pick where to jump in (investigate, spec, plan, execute, review, or open the PR). Use when the user types /resume-ticket, asks to resume / continue / pick up / keep working on / get back to a ticket or issue, or names a ticket (a Jira-style key like ABC-123, or a GitHub issue like #12 or owner/repo#12) they've already been working on.
---

# Resume a ticket already in progress

Same shape as `/start-ticket`, but scoped for a ticket that already has
a branch, some commits, and probably a spec or plan sitting in the
repo. Instead of cutting a fresh branch and starting from zero, this
skill reconstructs the current state — from git, from ticket comments,
from any spec/plan files, from an open PR — surfaces it to the user,
and lets them choose which phase to re-enter.

Invoked as `/resume-ticket <TICKET>` (e.g. `/resume-ticket ABC-493`,
`/resume-ticket #12`). If the ticket is missing, ask for it before
doing anything else. Preserve the exact casing and prefix the user
typed — it drives the branch lookup and any spec-file naming.

End the message that asks with `▸ tk resume-ticket · held · give me the ticket ID` (its last line, after the question).

Platform calls are named as **operations**; their contract is
`${CLAUDE_PLUGIN_ROOT}/ticket-kit/operations.md` and the adapters say how to
perform them.

## Guard rails (apply throughout)

- **Never commit unless the user explicitly says so.** Same rule as
  `/start-ticket`. Finding half-done work on the branch is not a signal
  to tidy and commit.
- **Never push or open a PR without an explicit go.**
- **Halt at every checkpoint marked below.** Surface state, ask, stop.
- **Follow the profile notes.** Workplace-specific rules live there.
- **Work in the workspace Step 4 picks.** It's either the main
  checkout or a ticket worktree (`${CLAUDE_PLUGIN_ROOT}/ticket-kit/workspace.md`).
  Every command, file path, subagent brief, test run and browser check
  targets that workspace. Tests and served pages go through
  `"${CLAUDE_PLUGIN_ROOT}/bin/wt-serve"`.
- **Read the instruction files, and pass them on.** Once Step 4 picks
  the workspace, read the CLAUDE.md and AGENTS.md files that apply to it
  (section 4 of `workspace.md`). Start every subagent brief, including
  hand-offs through superpowers skills, by listing them for the
  subagent to read and follow first.
- **Breadcrumbs.** glance reads these to show where this session is. Print each on a line of its own, outside code
  blocks, exactly as written. Start every reply with the current step's breadcrumb (`▸ tk resume-ticket · <id> <label>`)
  until the flow ends, even a one-line reply. When you enter a step, print its breadcrumb. Right before you stop at
  a checkpoint or for any answer from the user, print `▸ tk resume-ticket · held · <what you need>` as the last line of the
  reply. When the flow ends, finishes or is abandoned, print `▸ tk resume-ticket · done` and stop printing breadcrumbs.
- **Reach for superpowers freely.** `brainstorming`,
  `systematic-debugging`, `writing-plans`, `subagent-driven-development`,
  `executing-plans`, `test-driven-development`,
  `dispatching-parallel-agents` — invoke whichever fits the phase the
  user chooses to re-enter.

---

## Step 0 — Resolve the profile

Print: `▸ tk resume-ticket · 0 profile`

Same as `/start-ticket` Step 0:

```sh
"${CLAUDE_PLUGIN_ROOT}/bin/ticket-profile" resolve --ticket "<TICKET>"
```

`PROFILE` → announce it; `AMBIGUOUS`/`NONE` → list profiles and ask.
End the message that asks with `▸ tk resume-ticket · held · say which profile applies` (its last line, after
the question).
Load the fields (`tracker`, `pr_host`, `me`, `base_branch`,
`branch_pattern`, `spec_location`, `status_resume`, `status_review`,
`repo_roots`), the notes (`"${CLAUDE_PLUGIN_ROOT}/bin/ticket-profile" notes <name>`), and the
adapters for `tracker` and `pr_host` from `${CLAUDE_PLUGIN_ROOT}/ticket-kit/adapters/`.

---

## Step 1 — Fetch the ticket

Print: `▸ tk resume-ticket · 1 fetch`

Run `fetch_ticket` with the ticket exactly as the user typed it, the
same fields as `/start-ticket`.

Pay particular attention to **comments** on a resume — they're usually
the first place status updates land after work has begun ("blocked on
X", "waiting for review", "this needs a schema migration too"). Read
them in order; that's the closest thing the ticket has to a work log,
and its latest entry is often the exact "where we left off" signal the
user is trying to recover.

If the adapter's prerequisites fail, follow its recovery, then retry.
No web-scraping fallback — the ticket data has to come from the tracker
to be trustworthy.

### If the ticket can't be located, or is already done

Two cases to double-check with the user before proceeding:

1. `fetch_ticket` reports not found — probably a typo.
2. `is_done` is true. On a resume this warrants an extra beat — the
   user may be reopening it deliberately, or may have grabbed the wrong
   ID. Show what you found and ask.

End the message that asks with `▸ tk resume-ticket · held · confirm the ticket ID` (its last line, after the question).

### Claim the ticket — assign to me, move to the resume status

Once the ticket is confirmed real and not done, claim it before any
repo work.

1. **Assign.** `assign_me` with the profile's `me`. Skip if already
   assigned to `me`. If it's assigned to someone else, show who and ask
   before reassigning.
2. **Move.** Only if `status_resume` is set. Skip if it's already
   there. Resume-specific carve-out: if the ticket is past that status
   in the workflow (in progress, in review, blocked, QA, etc.), ask
   before moving it — moving it back would undo board progress.
   Otherwise `set_status` to `status_resume`; if it isn't directly
   reachable, list the options and ask — don't chain transitions.

Confirm both in one line. If either call fails, surface the error and
ask whether to continue without it.

End the message that asks each of these questions with its held line (its last line, after the question):

- reassigning: `▸ tk resume-ticket · held · say whether to reassign the ticket`
- moving a ticket that is past the resume status: `▸ tk resume-ticket · held · say whether to move the ticket`
- choosing a status: `▸ tk resume-ticket · held · pick the status to move to`
- a failed claim: `▸ tk resume-ticket · held · say whether to continue without the claim`

Note that Step 5's "Ticket state" summary should report the status
from *before* this step — that's the signal of where work left off.

---

## Step 2 — Navigate to the right codebase

Print: `▸ tk resume-ticket · 2 codebase`

Same as `/start-ticket` Step 2: stay put if already in the ticket's
repo; for a tracker that names the repo (GitHub), find its clone under
`repo_roots`; otherwise follow the profile notes' repo hints, verifying
the directory exists; ask if unclear.
End the message that asks with `▸ tk resume-ticket · held · say which repo to work in` (its last line, after
the question).

`cd` into the repo. If you landed in one of its worktrees, that's
fine: Steps 3–4 work from the main checkout either way
(`main="$(dirname "$(git rev-parse --path-format=absolute --git-common-dir)")"`).

---

## Step 3 — Find the ticket's branch

Print: `▸ tk resume-ticket · 3 branch`

Don't touch any working tree yet. Refresh remote refs first so the
search sees pushed-only branches:

```sh
git -C "$main" fetch --prune
```

Then list every branch — local and remote — whose name contains the
ticket key as typed (Jira-style) or starts with `<number>/` (GitHub),
and every worktree:

```sh
git -C "$main" branch --list "*<TICKET>*"
git -C "$main" branch -r --list "*<TICKET>*"
git -C "$main" worktree list
```

(For a GitHub issue, search `"<number>/*"` and `"origin/<number>/*"`.)

A local branch and its own `origin/` counterpart are one branch, not
two matches. Count each name once. Then handle the three cases.

### Exactly one match — the ordinary case

Announce which branch you found and go to Step 4.

### Two or more matches — ask

Show each candidate with its last commit date and subject, and the
worktree it's checked out in if any, so the user can tell them apart:

```sh
git -C "$main" for-each-ref --sort=-committerdate \
  --format='%(refname:short)  %(committerdate:short)  %(subject)  %(worktreepath)' \
  refs/heads refs/remotes | grep "<TICKET or number/>"
```

Ask which one to resume. Don't guess — multiple branches usually
means an abandoned attempt plus a live one, or a WIP plus a review
branch, and the user knows which is which.

End the message that asks with `▸ tk resume-ticket · held · pick which branch to resume` (its last line, after
the question).

### No matches — ask, don't fall through silently

Two live possibilities, and the difference matters:

1. **A branch exists under a different name.** Naming drift, or work
   started before the ticket was filed. Ask the user for the branch
   name.
2. **There is genuinely no branch yet.** The ticket may have comments
   or linked work but nothing landed in git locally. In that case the
   user probably wants `/start-ticket`, not `/resume-ticket`. Say so
   and ask whether to fall through to the start-ticket flow (from its
   Step 3, which picks the workspace and cuts a fresh branch) or point
   you at an existing branch you missed.

Either way, **prompt the user**. Silently branching from the base here
would erase the "resume" intent entirely and quietly start a parallel
attempt.

End the message that asks with `▸ tk resume-ticket · held · name the branch or say to start fresh` (its last
line, after the question). If they choose the start-ticket
flow, follow start-ticket's breadcrumb rules from there.

---

## Step 4 — Pick the workspace and land on the branch

Print: `▸ tk resume-ticket · 4 workspace`

Follow sections 1–3 of `${CLAUDE_PLUGIN_ROOT}/ticket-kit/workspace.md` with the
branch from Step 3. In order:

1. **A worktree already has the branch checked out** → work there.
   This is the usual resume after an earlier session made one. Its
   uncommitted changes are this ticket's own in-flight work. Don't
   stash, commit or reset them unless the user asks; default to keeping
   them and list them in Step 5. The whole point of a resume is not to
   lose in-flight thoughts.
2. **The main checkout has the branch checked out** → work there, and
   keep its changes for the same reason.
3. **The main checkout is free** (`git status --porcelain` empty, on
   `base_branch`) → claim it: `git checkout <branch>` for a local
   branch, `git checkout -b <branch> <origin/branch>` for a remote-only
   one.
4. **Otherwise the main checkout is busy** (another branch, or
   uncommitted or untracked changes) → leave it exactly as it is and
   add a ticket worktree for the branch at `<main>-<TICKET>`
   (section 3 of `workspace.md`).

Announce the choice in one line with the reason and the path. Never
stash, commit, reset or switch branches in a busy main checkout to make
room. If the user asks for one of those moves anyway, show the real
diff first and confirm a reset once more.
End the message that asks with `▸ tk resume-ticket · held · confirm the reset` (its last line, after the question).

Then, in the workspace: if the branch has an upstream and the tree is
clean, `git -C <workspace> pull --ff-only` to sync. Announce it first,
since a pull can surprise even fast-forward-only. If the tree has
uncommitted changes, don't pull: report how far behind the upstream it
is (`git -C <workspace> rev-list --count HEAD..@{u}`) and let the user
decide. If the pull fails (diverged, no upstream configured), stop and
ask; don't force it.
If you stop for the user's decision, end that message with `▸ tk resume-ticket · held · say whether to pull`
when the tree
has uncommitted changes, or `▸ tk resume-ticket · held · resolve the failed pull` when the pull failed (its last line,
after the question).

Confirm with `git -C <workspace> rev-parse --abbrev-ref HEAD`. If the
workspace is a worktree, also check `"${CLAUDE_PLUGIN_ROOT}/bin/wt-serve" ls` for a container
already serving it, and note its URL for Step 5.

Then read the workspace's instruction files (section 4 of
`workspace.md`): the `cd` in Step 2 didn't load them.

---

## Step 5 — Reconstruct the current status

Print: `▸ tk resume-ticket · 5 status`

Run every lookup below in the workspace from Step 4
(`git -C <workspace> …`), and tell subagents its path and the
instruction files to read first. Now that you're
on the branch, pull together a snapshot of what's
already been done. This is the reason the skill exists — the user is
picking up context they lost and needs it back before deciding what
to do next. Fan these lookups out in parallel where they're
independent (follow `superpowers:dispatching-parallel-agents` when the
work splits into 2+ real lookups).

**From git:**

- Commits on this branch not on the base:
  ```sh
  git log --no-merges <base_branch>..HEAD --pretty=format:'%h %ad %s' --date=short
  ```
  Read the subjects in order; they usually narrate the work.
- Files changed vs. the base, with churn:
  ```sh
  git diff --stat <base_branch>...HEAD
  ```
- Any uncommitted changes still in the working tree
  (`git status --short`, `git diff`) — these are usually the most
  recent thoughts the user had before stepping away.
- Any stashes for the ticket: `git stash list | grep "<TICKET>"`.

**From the tracker:**

- Status (in progress, in review, blocked, etc.).
- Comments, in order. Call out the most recent one specifically —
  it's the most likely to say what "next" was, or what someone else
  is waiting on.
- Any linked issues that got added since the ticket was filed.

**From the PR host:**

- `find_pr` for this ticket, in **existence check** mode (no PR yet is a normal answer, not a stop). If a PR is open, note its URL, state and
  how much unresolved review feedback it has (`pr_open_tasks` count).
- **If a PR is open and `status_review` is set but the ticket isn't
  there yet**, `set_status` to `status_review` — unless that would move
  the ticket backward, in which case ask. Say so in one line.
  End the message that asks with `▸ tk resume-ticket · held · say whether to move the ticket` (its last line,
  after the question).

**From the repo:**

- Spec and plan files. Read the repo's CLAUDE.md first to know where
  they should be — project conventions override defaults. Look in the
  main checkout first, then in the worktree if you're in one: specs
  belong in the main checkout (section 4 of `workspace.md`), but an
  earlier session may have written them inside the worktree. If you
  find any there, say so and offer to move them to the main checkout.
  Check:
  - the repo's CLAUDE.md-defined location
  - the profile notes' spec convention, if any
  - the profile's `spec_location` (`<TICKET>-spec.md` /
    `<TICKET>-plan.md`, with `#` and `/` replaced by `-`)
  - also look for a `handoff.md` in the same directory — that file is
    the highest-signal artifact if it exists; a prior session wrote it
    specifically to bootstrap this one.
- **Prior related work on disk.** Peers of this ticket often
  established conventions or decisions that constrain what's
  reasonable here. *Inventory* — do not read — every prior spec /
  plan / brief / handoff already on disk:
  - For prefixed keys (Jira-style), files under `spec_location` whose
    name starts with `<PREFIX>-` (the prefix is everything before the
    first hyphen, uppercased), plus any directories the profile notes'
    spec convention uses for that prefix.
  - For GitHub issues, every spec / plan / brief / handoff under the
    repo's `spec_location`.

  For each hit, capture: the ticket, the filename, and the first `#`
  heading (cheap `grep -m1 '^# '` — do not read the whole file).
  Exclude the current ticket's own files. Sort by mtime, newest first.
  If there are more than ~15 hits, list the 15 newest and note how many
  were elided.
- If the repo has a test suite, run at least the touched subset so the
  resume snapshot includes "green / red right now". Run it through
  `wt-serve` (section 5 of `workspace.md`). In a worktree, run `up`
  first if it isn't served, then `wt-serve test <service> <worktree>`.
  If the workspace has uncommitted changes or is behind its upstream,
  say the result reflects that local state. Skip this when the repo
  has no tests.

Then write the summary in chat — not to a file. Structure it as:

- **Ticket state:** status (from before Step 1's move), most recent
  comment, blockers.
- **Workspace:** the main checkout or the worktree path, why, and the
  served URL if there is one.
- **Branch state:** commits so far (short list), uncommitted diff
  summary, stashes.
- **PR state:** open PR (URL) and unresolved feedback count, or "no PR
  yet".
- **Spec / plan state:** which files exist, what they say at a glance,
  whether the plan looks executed, partially executed, or untouched.
- **Prior related work on disk:** one-line inventory
  (`ticket → filename → first heading`). Not loaded, just listed — the
  user says which, if any, are worth pulling in.
- **Open questions:** anything that doesn't add up — commits that
  don't match the spec, a plan step that looks half-done, a comment
  asking for something that isn't in the diff, tests that are
  currently red.

**Checkpoint:** show the summary and ask the user where to jump in.
Offer the natural re-entry points explicitly, mapped to
`/start-ticket` phases:

- **Investigate more** — read more code / linked tickets to close
  open questions.
- **Revise the spec** — scope or approach has shifted; open the
  existing spec and edit.
- **Revise the plan** — spec is fine, plan needs adjusting.
- **Keep executing the plan** — pick up at the next unchecked step.
- **Review pass** — work looks done, run `/simplify`, `/code-review`,
  and (if applicable) `/security-review`.
- **Open the PR** — work is reviewed and committed; push and open it.
- **Address PR feedback** — a PR is open with feedback; hand off to
  `/pr-assist`.
- **Something else** — user names it.

Wait for the answer. Do not pick a re-entry point on your own read of
the summary; the user has context you don't, and picking wrong wastes
their time in exactly the way this skill is meant to prevent.

End the message that asks with `▸ tk resume-ticket · held · pick where to jump in` (its last line, after the question).

---

## Step 6 — Re-enter the chosen phase

Based on the user's answer, hand off to the corresponding phase of
`/start-ticket`, but skip the setup steps you've already done
(profile, fetch, `cd`, workspace, branch). Every phase runs in the
Step 4 workspace, including tests and served pages (section 5 of
`workspace.md`). Concretely:

From here, print start-ticket's breadcrumb for the phase you re-enter instead of resume-ticket's, and follow
start-ticket's breadcrumb rules (start of every reply, held lines at its stops, done at the end):

- Investigate more: `▸ tk start-ticket · 5 investigate`
- Revise the spec: `▸ tk start-ticket · 6 spec`
- Revise the plan: `▸ tk start-ticket · 7 plan`
- Keep executing: `▸ tk start-ticket · 8 execute`
- Keep executing a streamlined bug fix: `▸ tk start-ticket · 6b bugfix`
- Review pass: `▸ tk start-ticket · 9 review`
- Open the PR: `▸ tk start-ticket · 10 pr`

Handing off to `/pr-assist` instead: print `▸ tk resume-ticket · done`, then pr-assist's breadcrumbs take over.

- **Investigate more** → mirror `/start-ticket` Step 5, fan-out
  included: one fork per data source (code, schema and data, logs and
  runtime, history, docs and prior work, tracker). Launch in a single
  message with multiple `Agent({...})` tool_use blocks. Do not spawn
  them sequentially. Each fork gets >=1500 words of output budget. Never
  cap below 400. If a source is N/A the fork still reports N/A — that's
  independent evidence, not a skip. Single-thread only when the
  investigation genuinely touches one source — state explicitly and
  why. Give each fork the instruction files to read first, and what
  Step 5 already established so it doesn't redo it.
- **Revise the spec** → mirror Step 6. Invoke
  `superpowers:brainstorming` if the design has real open questions.
  Edit the existing spec in place rather than creating a new one,
  unless the change is large enough that a `spec-2.md` is warranted.
  Checkpoint before moving on.
- **Revise the plan** → mirror Step 7. Invoke
  `superpowers:writing-plans`. Same edit-in-place rule as the spec.
  Checkpoint before executing.
- **Keep executing** → mirror Step 8. Invoke
  `superpowers:subagent-driven-development` for in-session execution
  or `superpowers:executing-plans` for handoff to a separate session.
  Lean on `superpowers:test-driven-development` for new functionality
  and `superpowers:systematic-debugging` when something breaks. Halt
  at logical units and ask about committing — the fact that other
  commits already exist on this branch does not change the "never
  commit unless asked" rule.
- **Review pass** → mirror Step 9. `/simplify` first (announce before
  running, it edits files), `/code-review` next, `/security-review`
  when the touched surface warrants it (see the trigger list in
  `/start-ticket`). Surface findings in one place and let the user
  triage.
- **Open the PR** → mirror `/start-ticket` Step 10 exactly, including
  its checkpoint and the explicit go before pushing.
- **Address PR feedback** → invoke `/pr-assist` with the ticket. It
  finds this same workspace, since the branch is already checked out
  in it.

If mid-phase they change their mind and want to jump elsewhere, do it
— the re-entry menu isn't a one-shot commitment.

When the flow ends in a worktree, say the worktree and its container
(if served) are still up, and give the commands to remove them
(section 6 of `workspace.md`). Don't remove them yourself.

When the re-entered flow ends, print `▸ tk start-ticket · done`.

---

## When to stop the whole flow

Same rule as `/start-ticket`: any step that fails in a way you can't
resolve after one honest retry — the tracker won't come up, no branch
matches and none is offered, the target repo isn't where expected, no
profile applies — stop and surface it. On a resume, being wrong about
the branch or about what's already been done can silently duplicate
work or throw away real progress. When in doubt, ask.

When you stop the flow, print `▸ tk resume-ticket · done` (after Step 6 has handed over, `▸ tk start-ticket · done`).
