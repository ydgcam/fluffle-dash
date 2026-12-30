---
name: start-ticket
description: Kick off work on a ticket end-to-end — resolve the right profile (tracker, PR host, workplace conventions), fetch the ticket, land in the right repo on a fresh branch, investigate the code, then either draft a spec + plan + execute for design-shaped work, or a streamlined mini-brief + fix for bug-shaped work, then review and optionally open the PR — with user checkpoints at each stage. Use when the user types /start-ticket, asks to start / kick off / begin a ticket or issue, or names a ticket (a Jira-style key like ABC-123, or a GitHub issue like #12 or owner/repo#12) as the thing they want to start working on.
---

# Start a ticket end-to-end

Compress the "I'm about to start on `$TICKET`" ceremony — pulling the
ticket, orienting in the code, drafting a spec, planning it, doing the
work, opening the PR — into one guided flow with clear checkpoints. The
user drives; this skill just sequences the moves.

Invoked as `/start-ticket <TICKET>` (e.g. `/start-ticket ABC-493`,
`/start-ticket #12`, `/start-ticket owner/repo#12`). If the ticket is
missing, ask for it before doing anything else. Preserve the exact
casing and prefix the user typed — it becomes part of the branch name.

End the message that asks with `▸ tk start-ticket · held · give me the ticket ID` (its last line, after the question).

Platform calls are named as **operations** (`fetch_ticket`,
`assign_me`, `set_status`, `open_pr`, …). Their contract is
`${CLAUDE_PLUGIN_ROOT}/ticket-kit/operations.md`; how to perform each one is in the
adapter for the resolved profile (Step 0). Never call a platform any
other way.

## Guard rails (apply throughout)

- **Never commit unless the user explicitly says so.** Not at the end
  of a phase, not between checkpoints, not because a chunk "feels done".
  Surface what's done, wait for the word.
- **Never push or open a PR without an explicit go** at the Step 10
  checkpoint. Both are outward-facing.
- **Halt at every checkpoint marked below.** Show the artifact, ask
  the specific decision, stop. Don't chain phases on your own read.
- **Follow the profile notes.** Workplace-specific rules live there, not
  here. Where a step below says "per the profile notes", read them and
  do what they say.
- **Work in the workspace Step 3 picks.** It's either the main
  checkout or a ticket worktree (`${CLAUDE_PLUGIN_ROOT}/ticket-kit/workspace.md`).
  Every command, file path, subagent brief, test run and browser check
  targets that workspace. Tests and served pages go through
  `"${CLAUDE_PLUGIN_ROOT}/bin/wt-serve"`.
- **Read the instruction files, and pass them on.** Once Step 3 picks
  the workspace, read the CLAUDE.md and AGENTS.md files that apply to it
  (section 4 of `workspace.md`). Start every subagent brief, including
  hand-offs through superpowers skills, by listing them for the
  subagent to read and follow first.
- **Breadcrumbs.** glance reads these to show where this session is. Print each on a line of its own, outside code
  blocks, exactly as written. Start every reply with the current step's breadcrumb (`▸ tk start-ticket · <id> <label>`)
  until the flow ends, even a one-line reply. When you enter a step, print its breadcrumb. Right before you stop at
  a checkpoint or for any answer from the user, print `▸ tk start-ticket · held · <what you need>` as the last line of the
  reply. When the flow ends, finishes or is abandoned, print `▸ tk start-ticket · done` and stop printing breadcrumbs.
- **Reach for superpowers freely.** `brainstorming`,
  `systematic-debugging`, `writing-plans`, `subagent-driven-development`,
  `executing-plans`, `test-driven-development`,
  `dispatching-parallel-agents` — invoke whichever fits the moment.
  This skill sequences the flow; those skills carry each phase.

---

## Step 0 — Resolve the profile

Print: `▸ tk start-ticket · 0 profile`

Run:

```sh
"${CLAUDE_PLUGIN_ROOT}/bin/ticket-profile" resolve --ticket "<TICKET>"
```

- `PROFILE <name> <file>` — use it. Announce it in one line ("using
  the `<name>` profile").
- `AMBIGUOUS …` or `NONE` — show the candidates (`"${CLAUDE_PLUGIN_ROOT}/bin/ticket-profile" list`)
  and ask which profile applies. Don't guess.
  End the message that asks with `▸ tk start-ticket · held · say which profile applies` (its last line, after
  the question).

Then load, and keep for the rest of the flow:

- the profile's fields, via `"${CLAUDE_PLUGIN_ROOT}/bin/ticket-profile" get <name> <key>`:
  `tracker`, `pr_host`, `me`, `base_branch`, `branch_pattern`,
  `spec_location`, `status_claimed`, `status_review`, `repo_roots`
- the profile notes: `"${CLAUDE_PLUGIN_ROOT}/bin/ticket-profile" notes <name>`
- the adapters: `${CLAUDE_PLUGIN_ROOT}/ticket-kit/adapters/<tracker>.md` and
  `${CLAUDE_PLUGIN_ROOT}/ticket-kit/adapters/<pr_host>.md`

If `ticket-profile` isn't found or the profile directory is empty, stop
and say so — the profiles live at `~/.config/tk/profiles/`
and the template is `${CLAUDE_PLUGIN_ROOT}/ticket-kit/profile-template.md`.
Then print `▸ tk start-ticket · done`.

---

## Step 1 — Fetch the ticket

Print: `▸ tk start-ticket · 1 fetch`

Run `fetch_ticket` with the ticket exactly as the user typed it. Pull
enough to actually understand the work, not just the title: summary,
status, description, type or labels, priority, assignee, comments,
links, attachments.

If the adapter's prerequisites fail (server down, not authenticated),
follow its recovery steps, then retry. Do not fall back to WebFetch or
scraping — the ticket data has to come from the tracker to be
trustworthy.

### If the ticket can't be located, or is already done

Two cases warrant asking the user to double-check the ID before
proceeding:

1. `fetch_ticket` reports not found — probably a typo.
2. `is_done` is true — usually a wrong ID, occasionally a legitimate
   reopen.

Show what you found (or didn't) and ask. Don't guess a nearby ID by
fuzzy-matching — the user knows their tickets better than the search
does.

End the message that asks with `▸ tk start-ticket · held · confirm the ticket ID` (its last line, after the question).

### Claim the ticket — assign to me, move to the claimed status

Once the ticket is confirmed real and not done, claim it before any
repo work. Doing this after the lookup (not before) keeps a typo'd ID
from assigning the user to someone else's ticket.

1. **Assign.** `assign_me` with the profile's `me`. Skip if already
   assigned to `me`. If it's assigned to someone else, show who and
   ask before reassigning — don't silently take a colleague's ticket.
2. **Move.** If `status_claimed` is set, `set_status` to it. Skip if
   it's already there. If the adapter can't reach it directly, list the
   options and ask — don't chain transitions to get there.

Confirm both in one line (e.g. "assigned to you, moved To Do → In
Progress"). If either call fails, surface the error and ask whether to
continue without it; don't retry blindly.

End the message that asks each of these questions with its held line (its last line, after the question):

- reassigning: `▸ tk start-ticket · held · say whether to reassign the ticket`
- choosing a status: `▸ tk start-ticket · held · pick the status to move to`
- a failed claim: `▸ tk start-ticket · held · say whether to continue without the claim`

---

## Step 2 — Navigate to the right codebase

Print: `▸ tk start-ticket · 2 codebase`

Order of resolution:

1. If the current working directory is already inside the repo the
   ticket belongs to, stay put.
2. If the tracker names the repo (a GitHub issue belongs to exactly one
   repo), find its local clone under `repo_roots`. If there's no clone,
   offer to clone it into `repo_roots` with `gh repo clone` and wait for
   a yes.
   End the message that asks with `▸ tk start-ticket · held · say whether to clone the repo` (its last line,
   after the question).
3. Otherwise, per the profile notes: they say how tickets map to repos
   (e.g. prefix hints). Use the ticket's project, components and
   description too. Verify the directory actually exists — don't trust
   a mapping blindly.
4. If two directories are plausible, or none obviously matches, ask
   the user which repo to work in.
   End the message that asks with `▸ tk start-ticket · held · say which repo to work in` (its last line, after
   the question).

`cd` into the repo. If you landed in one of its worktrees, that's
fine: Step 3 works from the main checkout either way.

---

## Step 3 — Pick the workspace: the main checkout or a worktree

Print: `▸ tk start-ticket · 3 workspace`

Read `${CLAUDE_PLUGIN_ROOT}/ticket-kit/workspace.md` and follow its sections 1–2.
The outcome is one of:

- **The main checkout is free** (clean, on `base_branch`): claim it.
  Step 4 runs there as written.
- **The ticket already has a workspace** (a worktree on its branch, or
  the main checkout on its branch): you're probably already partway
  into this ticket. Say so, show the branch's state
  (`git -C <workspace> log --oneline <base_branch>..HEAD`,
  `git -C <workspace> status --short`), and ask whether to continue
  there (the `/resume-ticket` flow, from its Step 5) or start over on a
  new branch with a different slug.
  End the message that asks with `▸ tk start-ticket · held · continue this branch or start over` (its last
  line, after the question).
  If they continue there, follow resume-ticket's breadcrumb rules from there.
- **The main checkout is busy** (uncommitted or untracked changes, or
  another branch checked out): leave it exactly as it is. Step 4
  creates a ticket worktree instead.

Announce the choice in one line with the reason and the path. Then
read the workspace's instruction files (section 4 of `workspace.md`):
the `cd` in Step 2 didn't load them.

Never stash, commit, reset or switch branches in a busy main checkout
to make room. Another session or the user may be partway through that
work. If the user asks for one of those moves anyway, show the real
diff first (`git diff`, plus `git diff --staged` if anything is
staged), and confirm a reset once more as a big, hard-to-undo step.
End the message that asks with `▸ tk start-ticket · held · confirm the reset` (its last line, after the question).

| Excuse | Reality |
|---|---|
| "The changes are tiny, a quick stash clears the way" | They aren't yours to move. A worktree costs one command and moves nothing. |
| "The tree is clean, so switching branches is safe" | Clean on another branch can still be someone's live work. Only clean *and* on `base_branch` is free. |
| "A worktree is overkill for a small ticket" | Size doesn't matter. The only question is whether the main checkout is free. |

---

## Step 4 — Cut the ticket branch

Print: `▸ tk start-ticket · 4 branch`

Compose the branch name first (below), then cut it in the workspace
Step 3 picked:

- **Main checkout:** the checkout, verify and pull steps below, as
  written.
- **Ticket worktree:** section 3 of `workspace.md`. Fetch
  `base_branch` and run `git worktree add -b <branch> <main>-<TICKET>
  origin/<base_branch>`. Don't check out or pull the base branch: it
  belongs to the main checkout. Then confirm with
  `git -C <worktree> rev-parse --abbrev-ref HEAD`. Every later step
  runs in the worktree.

### In the main checkout

**Always branch from the profile's `base_branch`, never from a feature
or fix branch.** The branch you were on after Step 3 may be leftover
work from a prior ticket; starting a new branch on top of it silently
drags those commits into the new ticket's history and its eventual PR.
Switch to the base branch first — even if `git rev-parse --abbrev-ref
HEAD` already reports it, run the checkout explicitly as cheap
insurance:

```sh
git checkout <base_branch>
git rev-parse --abbrev-ref HEAD   # must print exactly: <base_branch>
```

Do not proceed to the `checkout -b` below until that verification
prints the base branch. If the checkout fails or the verification
prints anything else — leftover uncommitted changes, detached HEAD, a
repo whose default branch isn't the profile's `base_branch` — stop and
surface it. Step 3's cleanup should have caught the uncommitted case;
a failure here means something's off and the user needs to weigh in
before you create the branch.
End the message that asks with `▸ tk start-ticket · held · check the base branch checkout` (its last line,
after the question).

Then bring the base branch up to date so the new branch starts from
current code, not a stale local snapshot:

```sh
git pull --ff-only
```

Announce this before running — a `pull` on a stale working copy can
still surprise, even fast-forward-only. If it fails (diverged local
base, no upstream configured), stop and ask; don't force it.
End the message that asks with `▸ tk start-ticket · held · resolve the failed pull` (its last line, after the question).

### The branch name

Compose the branch name from the profile's `branch_pattern`
(e.g. `<KEY>/<slug>` or `<number>/<slug>`):

- `<KEY>` is the ticket exactly as the user typed it — preserve case
  and prefix. `<number>` is the issue number alone.
- `<slug>` is 3–5 words, kebab-case, drawn from the ticket summary (or
  a natural rephrasing if the summary reads as jargon). Prefer verbs.
  Examples: `fix-username-validation-conditional`,
  `add-export-csv-endpoint`, `refactor-shift-scheduler-service`. Drop
  filler words (the, a, of, to).

Then, and only then (main checkout only; a worktree was cut above):

```sh
git checkout -b "<branch>"
```

Confirm the checkout succeeded. If a branch with that exact name
already exists locally and is checked out in another worktree, that
worktree is this ticket's workspace: go back to Step 3's "already has a
workspace" case. If it exists but isn't checked out anywhere, tell
the user and ask whether to switch to it (they were probably already
partway into this ticket) or pick a different slug. If they switch
to the existing branch, you're done with this step — do NOT re-run the
base checkout afterward; that would undo their intent.
End the message that asks with `▸ tk start-ticket · held · switch to the branch or pick another slug` (its
last line, after the question).

### Rationalizations to reject

| Excuse | Reality |
|---|---|
| "I'm already on a branch that's basically the base branch" | "Basically" isn't the base. Run the checkout. |
| "The current branch is close to the base, save a step" | The whole point of this step is not trusting that read. Run it. |
| "The user is on a feature branch on purpose, respect it" | Respect it by leaving it alone: a main checkout on another branch is busy, and Step 3 already sent you to a worktree. The new ticket still starts fresh from the base. |
| "Skip the pull, it'll just slow things down" | Starting a ticket from a stale base creates merge pain later. Pull. |

---

## Step 5 — Investigate the code

Print: `▸ tk start-ticket · 5 investigate`

Use the ticket description, comments, and any linked issues to shape
the investigation. **Fan-out is mandatory: one fork per data source.**

1. **Code** (`Explore`) — the files the change lands in, their callers,
   and the tests around them: controllers, models, services, views and
   components, config. A large surface → one fork per area.
2. **Schema and data** (`Explore`) — migrations, table definitions,
   seeders, and where the schema is actually migrated from (it may be
   another repo; check the profile notes).
3. **Logs and runtime** (`general-purpose`) — error output, app logs,
   or a reproduction in the served workspace (section 5 of
   `workspace.md`) when the ticket describes broken behavior. Read-only:
   no writes to shared databases or services.
4. **History** (`general-purpose`) — `git log` and `git blame` on the
   touched files, and earlier commits or PRs that changed the same
   behavior: why it is the way it is.
5. **Docs and prior work** (`Explore`) — CLAUDE.md/AGENTS.md from the
   repo root down to the touched directories, README, and earlier
   specs or plans for related tickets under `spec_location`.
6. **Tracker** (`general-purpose`) — linked issues and their comments
   beyond what Step 1 read, plus duplicates and earlier attempts.

- Launch in a single message with multiple `Agent({...})` tool_use blocks.
  Do not spawn them sequentially.
- Each fork gets >=1500 words of output budget. Never cap below 400. The
  budget is room to work, not a length target.
- If a source is N/A the fork still reports N/A — that's independent
  evidence, not a skip.
- Single-thread only when the investigation genuinely touches one
  source — state explicitly and why.

Every fork gets the workspace path and the instruction files to read
first (section 4 of `workspace.md`), reads only there, and changes
nothing.

Aim for enough understanding to write a spec — not to solve the whole
thing yet. A good stopping point: "I know what files matter, what the
current behavior is, and roughly where the change lands."

---

## Step 5a — Choose the path: full spec-and-plan, or streamlined bug fix

Print: `▸ tk start-ticket · 5a path`

By the end of investigation you know enough to pick the shape of the
rest of the flow. Two paths:

- **Full path (Steps 6–8)** — spec, plan, then execute. The default
  for anything with real design surface: new features, refactors,
  behavior changes with UX or API implications, tickets that touch
  many components, tickets where reasonable people could disagree on
  the approach.
- **Streamlined bug path (Step 6b)** — skip the spec + plan documents
  and go straight to a short inline brief, a checkpoint, then the fix.
  For localized bugs where the shape of the work is obvious once the
  root cause is known.

Pick the streamlined path when **both** are true:

1. **Issue is bug-shaped.** Either the ticket's type is `Bug` (or it
   carries a `bug` label, on trackers without types), OR investigation
   revealed a single well-defined defect: one root cause, small file
   surface (roughly 1–3 files), no schema/UX/API change, no design
   decisions where reasonable people would disagree.
2. **Root cause is understood, not guessed.** You can name the exact
   line or code path that's wrong, and you can name why the fix is
   the fix. If either is a hunch, stay on the full path.

Pick the full path when the ticket is labeled a bug but investigation
reveals design surface — ambiguous root cause, multiple plausible
fixes with different trade-offs, or a fix that ripples through more
of the codebase than it looks. Ticket labels aren't binding; the
work's actual shape is.

Announce the choice to the user in one line before continuing — e.g.
"this looks bug-shaped (single root cause in `Foo::validate()`),
going streamlined". They can override.

### Rationalizations to reject

The streamlined path is a shape decision, not a rigor discount. If
any of these are your reason for picking it, pick the full path
instead:

| Excuse | Reality |
|---|---|
| "The ticket says Bug so streamlined" | Label ≠ shape. Verify the code actually is bug-shaped after investigation. |
| "Skipping the spec/plan will be faster" | Speed isn't the criterion. Shape is. A fast wrong fix costs more. |
| "The root cause is probably X" | "Probably" is a full-path signal. Confirm before streamlining. |
| "The user is in a hurry" | Then say so and confirm — don't silently downgrade rigor. |
| "I don't want to write the spec doc" | Not a reason. Write it. |

---

## Step 6 — Draft the spec

Print: `▸ tk start-ticket · 6 spec`

Decide where the spec goes. Precedence:

1. If the repo's CLAUDE.md (or a parent up the tree) names a spec
   location, follow it exactly.
2. Otherwise, per the profile notes, if they name a spec convention.
3. Otherwise, the profile's `spec_location` at the repo root (create
   the folder if missing), with the file named `<TICKET>-spec.md`
   (replace `#` and `/` in GitHub IDs with `-`).

In a ticket worktree, "the repo root" means the **main checkout's**
root. Ignored files don't follow worktrees, so a spec written inside
the worktree is lost when the worktree is removed.

For the spec content, invoke `superpowers:brainstorming` first if the
design has real open questions — don't skip straight to writing when
the shape isn't settled. Fan out research agents if writing the spec
surfaces gaps the investigation missed.

The spec should cover: the problem in plain terms, the change being
made, files touched, behavior before/after, edge cases, and any test
strategy. Working-doc scale, not committee-doc scale.

**Checkpoint:** show the user the spec path and ask them to read it.
Wait for approval or edits before moving on. Do not proceed to
planning on your own read-through — the spec is where scope is agreed
on, and the user has veto power.

End the message that asks with `▸ tk start-ticket · held · approve the spec` (its last line, after the question).

---

## Step 7 — Write the plan

Print: `▸ tk start-ticket · 7 plan`

Once the spec is signed off, invoke `superpowers:writing-plans`. Fan
out agents for anything the plan needs to verify against the code
(function signatures, schema columns, existing test patterns) — the
plan should be concrete enough to execute without further design work.

Save the plan next to the spec, following the same convention
(e.g. `spec-1.md` → `plan-1.md`, or `<TICKET>-plan.md`).

**Checkpoint:** show the plan and ask the user to review it. Wait for
approval or edits before executing. If they push back on scope or
approach, revise — but if their pushback would break something you
have real reason to believe matters, say so and defend the plan.
Agreeing to a wrong plan just to be agreeable helps nobody.

End the message that asks with `▸ tk start-ticket · held · approve the plan` (its last line, after the question).

---

## Step 8 — Execute the plan

Print: `▸ tk start-ticket · 8 execute`

Invoke `superpowers:subagent-driven-development` for in-session
execution, or `superpowers:executing-plans` if the plan is meant to
hand off to a separate session. Fan out parallel agents for
independent tasks; keep sequential work sequential.

Lean on `superpowers:test-driven-development` when writing new
functionality — tests first, then implementation. Run tests and serve
the app as section 5 of `workspace.md` says. In a worktree, that means
`wt-serve up` once, then `wt-serve test <service> <worktree>`, never
plain `wt-serve test <service>`: that one tests the main checkout's
code. Tell implementer subagents the same, along with the workspace
path and the instruction files to read first. If verification
catches something broken, invoke `superpowers:systematic-debugging`
rather than patching by feel.

**Halt at logical units of work** — a passing test suite, a
self-contained refactor, a completed feature slice — and ask the user
whether to commit. Show `git status` and offer diffs on request.
Suggest a short commit message. Wait for explicit "commit" (or "yes",
"go ahead", etc.) before running `git commit`. Repeat this cycle
until the plan is done.

End each message that asks about committing with `▸ tk start-ticket · held · say whether to commit` (its last
line, after the question).

---

## Step 6b — Streamlined bug fix (bug path only)

Print: `▸ tk start-ticket · 6b bugfix`

Skip this section entirely if Step 5a routed you down the full path
(Steps 6–8). Otherwise, this replaces them.

The streamlined path drops the spec/plan document ceremony because
the shape of the work is obvious, not because analysis is optional.
If any of the sub-steps below start to feel handwaved, that's the
signal to abort and switch to the full path.

### 6b.1 — Confirm root cause

Invoke `superpowers:systematic-debugging`. State plainly:

- What the observed defect is (verbatim from the ticket, or
  reproduced locally).
- The exact code path that produces it — file, function, line if
  possible.
- Why that code is wrong (the invariant it violates, the assumption
  it makes that isn't true, etc.).
- What the fix does and why it doesn't regress adjacent behavior.

If any of these read as a guess when you write them out, stop and
either investigate further or fall back to the full path.

### 6b.2 — Write the mini-brief inline

No spec file, no plan file. In chat, post a short brief (a handful of
lines, not paragraphs) covering:

- **Root cause** — one sentence.
- **Fix** — one sentence, plus the file(s) touched.
- **Test strategy** — what proves the fix; a new test, an updated
  test, or a manual repro. If the repo has no test suite, say so
  explicitly.
- **Blast radius** — what else this could affect. Naming it flushes
  out hidden coupling.

The brief lives in the transcript; that's enough context for the
user to sanity-check before code moves.

### 6b.3 — Checkpoint

Show the brief and ask the user to approve the approach. Wait for a
clear go. If they push back on root cause, fix, or blast radius,
revise — and if they're heading somewhere you have real reason to
believe is wrong, defend the current read rather than nod along. The
streamlined path shortens ceremony, not conviction.

End the message that asks with `▸ tk start-ticket · held · approve the brief` (its last line, after the question).

### 6b.4 — Implement

Prefer `superpowers:test-driven-development` — write the failing test
first (the one that reproduces the bug), then the fix, then watch it
go green. Skip TDD only when the repo has no test suite; in that
case, document the manual repro steps in chat instead. Run tests and
manual repros in the workspace, through `wt-serve` (section 5 of
`workspace.md`). Fan out
subagents via `superpowers:dispatching-parallel-agents` for
independent lookups or edits — parallelism is still useful when
there's no plan doc.

Halt when the fix + test are done and green. Show `git status` and
offer diffs. Wait for explicit "commit" before running `git commit`.
The "never commit unless asked" rule still applies.
End the message that asks with `▸ tk start-ticket · held · say whether to commit` (its last line, after the question).

Then continue to Step 9 for the review pass.

---

## Step 9 — Review pass before wrapping up

Print: `▸ tk start-ticket · 9 review`

Once the work is at a natural stopping point (plan executed, or bug
fix landed), run a review pass over the branch before treating the
ticket as done. Order matters:

1. **`/simplify`** first. It applies reuse, simplification, altitude,
   and efficiency cleanups to the working tree — so running it first
   trims the fat before `/code-review` has to look at it. Note that
   `/simplify` edits files; announce it before running so the user
   isn't surprised by an unstaged diff. It does NOT commit — normal
   "never commit unless asked" rules still apply to any changes it
   makes.
2. **`/code-review`** next. This one hunts for correctness bugs plus
   the same reuse/simplification/efficiency cleanups. Run it as a
   report (no `--fix`) so findings surface for the user to triage
   rather than getting auto-applied on top of whatever `/simplify`
   just did.
3. **`/security-review`** — judgement call. Run it when the change
   touches security-sensitive surface area. Concrete triggers:
   - authentication, authorization, or session handling
   - password/credential storage, hashing, or transport
   - raw SQL, string-built queries, or new query builders taking
     user input
   - file upload, download, path traversal, or filename handling
   - HTML/template rendering with unescaped or user-controlled data
   - permissions, roles, or access-control checks
   - crypto, signing, token generation, or nonce handling
   - new public API endpoints, CSRF-sensitive routes, or CORS changes
   - external service integrations passing user data outward

   If none of those apply, say so out loud — "considered
   `/security-review`, nothing sensitive touched, skipping" — so the
   user can tell judged-and-skipped apart from forgotten. When in
   doubt, run it; a spurious clean report is cheaper than a missed
   finding.

**Checkpoint:** surface the findings from each review in one place and
ask the user which to act on. Fixes flow through the normal
implement-then-ask-to-commit rhythm from Step 8. Don't mark the ticket
done on your own read of the reviews — the user decides what's a
must-fix vs. a defer.

End the message that asks with `▸ tk start-ticket · held · decide on the review findings` (its last line,
after the question).

---

## Step 10 — Open the PR

Print: `▸ tk start-ticket · 10 pr`

Once the review findings are triaged and the work the user wants in
the PR is committed, offer to open the PR. This step is outward-facing:
nothing is pushed or opened without an explicit go.

1. If there are uncommitted changes, stop and ask about them first
   (same rule as everywhere: no commit without the word).
   End the message that asks with `▸ tk start-ticket · held · say what to do with uncommitted changes` (its
   last line, after the question).
2. Check for an existing PR with `find_pr` in **existence check** mode (zero is normal — carry on). If one is already open for
   this ticket, show it and skip to step 5 below — don't open a second.
3. Draft the PR:
   - **Title:** the ticket reference plus a short imperative summary,
     per the profile notes' format if they give one.
   - **Body:** a sentence or two on the why. No headers, no bullet list
     of files, no restating the diff, no "Test Plan" section, no
     attribution lines. Reference the ticket the way the profile notes
     say (on GitHub, end with `Closes #<number>`).
   - Professional tone — it's team- or public-visible.

**Checkpoint:** show the branch, the commits that will go up
(`git log --oneline <base_branch>..HEAD`), the target branch, and the
drafted title and body. Ask for an explicit go. Revise on edits.
Declining is fine — the flow ends here.
If they decline, print `▸ tk start-ticket · done`.

End the message that asks with `▸ tk start-ticket · held · go-ahead to push and open the PR` (its last line,
after the question).

4. On the go: `git push -u origin <branch>`, then `open_pr` with the
   repo, branch, `base_branch`, title and body. Report the PR URL.
5. If `status_review` is set, `set_status` to it (on Jira this is
   whatever the profile says, e.g. `Ready`; on the board, `In Review`).
   Confirm in one line.
6. If the work ran in a worktree, say it and its container (if served)
   are still up, and give the commands to remove them (section 6 of
   `workspace.md`). Don't remove them yourself.

The flow is then finished: print `▸ tk start-ticket · done`.

---

## When to stop the whole flow

If any step fails in a way you can't resolve after one honest retry —
the tracker won't come up, ticket data is unusable, the target repo
isn't where expected, the branch checkout fails, no profile applies —
stop and surface it. Don't paper over. The user would rather hear
"stuck at step 3, here's why" than discover a half-run workflow later.

When you stop the flow, print `▸ tk start-ticket · done`.
