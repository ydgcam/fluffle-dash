---
name: pr-assist
description: Turn a PR's review feedback into an ordered, code-grounded plan for addressing every comment and open task/thread. Resolves the right profile (Bitbucket or GitHub), finds the PR for a given ticket, inventories every comment + unresolved task or review thread, analyzes each item's location and intent in the code via parallel subagents, then synthesizes a written plan grouped and prioritized for execution. Use when the user types /pr-assist <TICKET> (e.g. /pr-assist ABC-917 or /pr-assist #12), asks to "plan how to address PR feedback", "walk through my PR comments", "make a plan for the review comments on my PR", "figure out how to handle the tasks on my PR", or otherwise wants a structured pass over reviewer feedback instead of eyeballing it. Every step of the pipeline runs in a subagent; the main session only orchestrates.
---

# pr-assist — plan a pass over PR review feedback

Turn scattered PR feedback into an ordered, code-grounded plan you can
then work through. Every phase dispatches a subagent via the `Agent`
tool — the main session only orchestrates, hands off, and prints the
summary at the end. That keeps orchestrator context clean and lets the
analysis phase run in parallel.

Invoked as `/pr-assist <TICKET>` (e.g. `/pr-assist ABC-917`,
`/pr-assist #12`). The ticket is the input. If missing, ask for it
before doing anything else — preserve the exact casing and prefix.
End the message that asks with `▸ tk pr-assist · held · give me the ticket ID` (its last line, after the question).

Platform calls are named as **operations**; their contract is
`${CLAUDE_PLUGIN_ROOT}/ticket-kit/operations.md` and the adapters say how to
perform them.

## Guard rails

- **Plan only. Do not start editing code.** This skill stops after the
  plan doc is written. Executing it is a separate flow (superpowers'
  `writing-plans` → `executing-plans`, or the user's own hands).
- **Never commit anything.** Standard house rule.
- **Reviewer feedback isn't always right.** If an analysis subagent
  thinks a reviewer's ask is wrong, the plan should say so and suggest
  a push-back, not smooth it over. Better to disagree openly than to
  quietly ship a bad fix.
- **All three phases run in subagents.** No inline shortcuts. The
  orchestrator's job is to dispatch, collect, and hand off.
- **Read the PR's branch, in its own workspace.** The analysis has to
  read the code the reviewers commented on. Phase 1b picks that
  workspace (`${CLAUDE_PLUGIN_ROOT}/ticket-kit/workspace.md`) and never disturbs a
  busy main checkout to get it.
- **Every brief names the instruction files.** The CLAUDE.md and
  AGENTS.md files that apply to `repo_path` (section 4 of
  `workspace.md`) go into every subagent brief, to read and follow
  first. The Phase 2 forks are `Explore`, which starts with none.
- **Breadcrumbs.** glance reads these to show where this session is. Print each on a line of its own, outside code
  blocks, exactly as written. Start every reply with the current step's breadcrumb (`▸ tk pr-assist · <id> <label>`)
  until the flow ends, even a one-line reply. When you enter a step, print its breadcrumb. Right before you stop at
  a checkpoint or for any answer from the user, print `▸ tk pr-assist · held · <what you need>` as the last line of the
  reply. When the flow ends, finishes or is abandoned, print `▸ tk pr-assist · done` and stop printing breadcrumbs.

## Phase 0 — resolve the profile (orchestrator)

Print: `▸ tk pr-assist · 0 profile`

```sh
"${CLAUDE_PLUGIN_ROOT}/bin/ticket-profile" resolve --ticket "<TICKET>"
```

`PROFILE` → announce it; `AMBIGUOUS`/`NONE` → list profiles and ask.
End the message that asks with `▸ tk pr-assist · held · say which profile applies` (its last line, after the question).
Collect, to pass into the subagents:

- `pr_host`, `tracker`, `me`, `status_review`, `base_branch` (via
  `"${CLAUDE_PLUGIN_ROOT}/bin/ticket-profile" get`)
- the profile notes (`"${CLAUDE_PLUGIN_ROOT}/bin/ticket-profile" notes <name>`) — on some profiles
  they carry the workspace, the list of repos to search, slug-vs-folder
  naming, and how to recognize the user's own comments
- the adapter paths: `${CLAUDE_PLUGIN_ROOT}/ticket-kit/adapters/<pr_host>.md` and
  `${CLAUDE_PLUGIN_ROOT}/ticket-kit/adapters/<tracker>.md`

Then, following the tracker adapter, run `fetch_ticket` (an `is_done`
ticket is fine here — it may be a follow-up — but mention it). From it
and the profile, settle before Phase 1:

- `{repo}` — the repo the ticket belongs to (a GitHub issue names it;
  a bare `#12` means the current repo; otherwise per the profile notes,
  which may list several repos to fan out across).
- `repo_path` — the **main checkout** of the local clone (the current
  repo, or under `repo_roots`). If you're inside a linked worktree, it's
  the parent of `git rev-parse --path-format=absolute --git-common-dir`.
  Docs (inventory, plan) always go under `repo_path`. If there's no
  local clone, ask.
  End the message that asks with `▸ tk pr-assist · held · say where the local clone is` (its last line, after
  the question).
- the ticket's current status, for the review-status move after
  Phase 1.
- the instruction files: list the CLAUDE.md and AGENTS.md files that
  apply to `repo_path` (section 4 of `workspace.md`), and read them
  yourself.

Pass `{repo}` (or the notes' repo list), `repo_path`, `me` and the
instruction files into the Phase 1 brief.

## The pipeline

Three phases, three subagent kinds:

1. **Fetch + inventory** — one `general-purpose` subagent. Finds the PR
   for the ticket, pulls every comment and open task/thread, writes an
   inventory JSON.
2. **Analyze** — many `Explore` subagents in parallel, one per item.
   Each locates the item in the current code and characterizes the
   ask.
3. **Synthesize plan** — one `general-purpose` subagent. Groups,
   orders, and writes the plan doc.

Between phases 1 and 2 the orchestrator picks the workspace the
analysis reads (Phase 1b). Details for each below.

---

## Phase 1 — dispatch the fetch-and-inventory subagent

Print: `▸ tk pr-assist · 1 inventory`

Spawn one `general-purpose` subagent. Its brief (paste roughly this,
substituting the ticket, adapter path and notes):

> **Task:** Find the PR for ticket `<TICKET>` and produce a full
> inventory of every reviewer comment and open task.
>
> **How to talk to the PR host:** read `<pr_host adapter path>` and
> perform its operations exactly as written: `find_pr`, `pr_detail`,
> `pr_comments`, `pr_open_tasks`, `pr_diff`. Do not call the host any
> other way.
>
> **Profile notes** (follow them — they may list the repos to search,
> the workspace, and naming quirks):
>
> <paste the profile notes>
>
> **Instruction files** (read and follow them first, along with any
> file they import or point to): <list>
>
> **Steps:**
>
> 1. `find_pr` for the ticket. Exactly one open PR → take it. Zero
>    open → look for merged ones and report that back before
>    proceeding (the user may be planning follow-up on a merged PR);
>    still zero → say so and stop. More than one → list them (repo,
>    title, branch, url) and stop so the orchestrator can ask.
> 2. `pr_detail` — title, description, source/target branches, link,
>    author.
> 3. `pr_comments` — every comment, paginated to the end.
> 4. `pr_open_tasks` — every unresolved task or review thread.
> 5. `pr_diff` — save to a scratch file; the analysis phase needs it.
> 6. **Filter out**:
>    - deleted comments,
>    - comments whose whole thread is already resolved (unless an
>      unresolved task still points at that thread),
>    - top-level comments authored by the user themself (`<me>`, or the
>      display name the profile notes give) with no reply from anyone
>      else (self-notes, not review feedback).
> 7. Write the inventory to
>    `<repo_path>/.claude/docs/pr-assist-<TICKET>-inventory.json`
>    (replace `#` and `/` in the ticket with `-`). Create `.claude/docs/`
>    if missing. Schema below.
> 8. Print back: PR title, PR link, repo, branch, item counts
>    (comments / tasks / kept-after-filter), and the inventory path.
>
> **Inventory schema:**
>
> ```json
> {
>   "pr": {
>     "id": 1234,
>     "title": "...",
>     "url": "<PR link>",
>     "source_branch": "<branch>",
>     "target_branch": "<base>",
>     "author": "<author>",
>     "repo": "<repo slug or owner/name>",
>     "repo_path": "<absolute local path>"
>   },
>   "diff_path": "<absolute path to saved diff>",
>   "items": [
>     {
>       "id": "c-88231",
>       "kind": "comment" | "task",
>       "author": "reviewer name",
>       "text": "the raw markdown of what they wrote",
>       "inline": { "path": "app/Foo.php", "line_from": 42, "line_to": 42 } | null,
>       "parent_id": null | "c-…",
>       "resolved": false,
>       "linked_thread_id": null | "c-…",
>       "created_on": "2026-08-25T14:12:00Z"
>     }
>   ]
> }
> ```
>
> If the PR can't be located after reasonable effort, say so plainly
> and stop. Don't fabricate.

Wait for this subagent to return. If it found several PRs, ask the user
which one and re-dispatch with that choice. Then read the printed counts
and the inventory path — you'll pass the path into phase 2.

End the message that asks which PR with `▸ tk pr-assist · held · pick which PR to plan for` (its last line,
after the question). If
it found only merged PRs, ask whether to plan for one, and end that message with
`▸ tk pr-assist · held · say whether to plan for the merged PR`. If no PR can be found, print `▸ tk pr-assist · done`.

## Phase 1b — pick the workspace (orchestrator)

Print: `▸ tk pr-assist · 1b workspace`

Phase 1 reported the PR's repo and source branch. If the profile
notes fanned the search across several repos, `repo_path` is now the
main checkout of the repo the PR is in. The code the analysis reads
(`code_path`) has to be that branch. Follow sections 1–3 of
`workspace.md` with it, in order:

1. A worktree already has the source branch checked out → `code_path`
   is that worktree. This is the usual case when `/start-ticket` or
   `/resume-ticket` set it up.
2. The main checkout has it checked out → `code_path` is `repo_path`.
3. The main checkout is free (`git status --porcelain` empty, on
   `base_branch`) → `git -C <repo_path> fetch origin <source branch>`,
   check the branch out there (`git -C <repo_path> checkout <branch>`,
   or `git -C <repo_path> checkout --track -b <branch> origin/<branch>`
   if it's remote only), and
   `code_path` is `repo_path`.
4. Otherwise the main checkout is busy → leave it as it is. Fetch the
   branch and add a ticket worktree for it at `<repo_path>-<TICKET>`
   (section 3 of `workspace.md`). `code_path` is the worktree.

Announce the choice in one line with the reason and the path.

Then make sure `code_path` matches what the reviewers saw. If it's
clean and behind its upstream, `git -C <code_path> pull --ff-only`
(announce it first). If it has uncommitted changes or has diverged,
don't pull: tell the user the analysis reads the local tree as it is,
and how far it is from the PR head.

**Review status.** Once a PR is confirmed open, if `status_review` is
set and the ticket isn't there yet, move it with the tracker adapter's
`set_status` (never backward without asking) and say so in one line.
End the message that asks with `▸ tk pr-assist · held · say whether to move the ticket` (its last line, after
the question).

---

## Phase 2 — dispatch analysis subagents in parallel

Print: `▸ tk pr-assist · 2 analysis`

Read the inventory JSON. **Fan-out is mandatory: one fork per item.**
It pays off most from 3 items up. With 1 or 2 items, still dispatch one
fork each, because every phase runs in subagents (guard rails).

- Launch in a single message with multiple `Agent({...})` tool_use blocks.
  Do not spawn them sequentially. More than 10 items → batches of 10, each
  batch in a single message.
- Each fork gets >=1500 words of output budget. Never cap below 400. The
  budget is room to work, not a length target.
- If a finding is N/A (praise, already fixed, a question with nothing to
  change) the fork still reports it as `praise_or_noop` with the why in
  `notes` — that's independent evidence, not a skip.
- Forks do NOT edit files or commit. This skill only plans: Phase 3 orders
  the forks' fix plans, and they are applied serially afterwards by the
  main session or the user, never by a fork.

Each fork is an `Explore` subagent with `code_path` as the repo root to
read. `Explore` is the right agent kind here: read-only, and it keeps
token budgets sane across a fan-out.

Each subagent's brief:

> **Task:** Analyze one PR feedback item — locate it in the current
> code and characterize what the reviewer is actually asking for.
>
> **Inputs:**
> - The instruction files to read and follow first, along with any
>   file they import or point to: <list>
> - The item JSON (id, kind, author, text, inline location, parent_id
>   if it's a reply, resolved flag).
> - PR context: `code_path` (the checkout of the PR's source branch;
>   read code only there, never in another checkout of the repo),
>   source branch, target branch.
> - The saved diff at `<diff_path>`.
> - The full inventory at `<inventory_path>` — for looking up parent
>   threads when this item is a reply, or the linked comment when this
>   is a task.
>
> **What to do:**
>
> 1. If this is a reply (`parent_id != null`) or a task
>    (`linked_thread_id != null`), pull the whole thread from the
>    inventory — the reviewer's actual ask is often several messages
>    up. Read the thread top-to-bottom.
>
> 2. If inline, open the current file at `inline.path`. Check the line
>    the comment anchored to. If the file has moved on since the
>    comment was left, locate the closest current match by content
>    search and note the drift (`line drifted from 42 → 51`, or `code
>    was removed in a subsequent commit`).
>
> 3. Read 5–20 lines of surrounding context — enough to understand the
>    function, the caller intent, and any obvious knock-on effects.
>    For interface-shaped feedback, skim one or two callers too.
>
> 4. Characterize the ask along these axes:
>    - `category`: one of `bug`, `correctness`, `style`, `naming`,
>      `refactor`, `question`, `out_of_scope_suggestion`,
>      `praise_or_noop`, `push_back`.
>    - `ask_summary`: one sentence, plain English, what the reviewer
>      actually wants changed. Paraphrase honestly — don't sanitize.
>    - `location_current`: `path:line` in the current tree (post-drift
>      if any).
>    - `context_snippet`: 3–10 lines of the code being discussed.
>    - `effort`: `trivial` | `small` | `medium` | `large`.
>    - `depends_on`: list of other inventory item ids that must be
>      addressed first, or that touch the same edit surface.
>    - `disagreement`: if the reviewer's ask is technically wrong or
>      the proposed fix would break something, say so here — the
>      one-sentence why, plus what to push back with. Empty otherwise.
>    - `fix_proposal`: the concrete change. Which file(s) and lines,
>      what to change, and how to check it worked (a test to add or
>      run, or a manual step). If `disagreement` is set, give the
>      push-back reply to post instead. Empty for `praise_or_noop`.
>    - `notes`: anything else the author should know before touching
>      this — schema drift, follow-up ticket implied, etc.
>
> 5. Return a JSON blob for this one item, keyed by its inventory id.
>    That's all — no writing to files, no side effects.
>
> Read-only work. Do not modify anything.

Collect all the returned analyses back in the orchestrator. If any
subagent failed or returned junk, redispatch that one specific item.
Merge into a single analyses map keyed by item id.

---

## Phase 3 — dispatch the plan-synthesis subagent

Print: `▸ tk pr-assist · 3 plan`

Spawn one `general-purpose` subagent with the merged analyses + the
original inventory.

> **Task:** Write the plan doc for addressing the PR feedback.
>
> **Inputs:**
> - The instruction files to read and follow first, along with any
>   file they import or point to: <list>
> - The inventory JSON at `<inventory_path>`.
> - The map of per-item analyses assembled from phase 2.
> - `code_path` (the checkout of the PR's source branch) for any code
>   it needs to re-read, and `repo_path` for where the plan goes.
>
> **Steps:**
>
> 1. Start each item's steps from its `fix_proposal`. Re-read the code
>    only where two proposals collide or one looks wrong.
>
> 2. Group items that touch the same file, function, or theme so the
>    author can address a cluster in one editing pass. A group can be
>    "single-file" (all items in `app/Foo.php`) or "cross-cutting"
>    (naming rename across 3 files).
>
> 3. Order groups by:
>    - dependency (things blocking others go first),
>    - then category priority:
>      `bug` > `correctness` > `refactor` > `style` > `naming` >
>      `question` > `out_of_scope_suggestion` > `praise_or_noop`.
>    - `push_back` items live in their own section at the end.
>
> 4. Write the plan to
>    `<repo_path>/.claude/docs/pr-assist-<TICKET>.md` (replace `#` and
>    `/` in the ticket with `-`). Create `.claude/docs/` if missing.
>    Format below.
>
> **Plan format:**
>
> ```markdown
> # PR feedback plan — <TICKET>: <PR title>
>
> **PR:** <link>
> **Branch:** <source> → <target>
> **Workspace:** <code_path>
> **Items handled:** N comments, M tasks
>
> ## Summary
>
> One paragraph. What's the shape of the feedback? Is it mostly nits,
> mostly correctness, mostly one file? What's the biggest thing?
>
> ---
>
> ## Group 1 — <short theme naming the cluster>
>
> ### 1a. <ask summary>  ·  `path:line`  ·  effort: small
>
> - **Reviewer:** <name> — "<paraphrased or short quote of what they asked>"
> - **Current code:**
>   ```<lang>
>   <context_snippet>
>   ```
> - **Proposed change:** 2–6 lines describing the edit. Not code
>   unless a tiny snippet clarifies.
> - **Open decisions:** anything the author still has to pick.
> - **Depends on:** 1b, 2a (if any).
>
> ### 1b. …
>
> ---
>
> ## Group 2 — …
>
> ---
>
> ## Push back / decline
>
> Items where the analysis flagged `disagreement`. For each:
>
> - the ask, in one line
> - why the analysis disagrees
> - a suggested reply to leave on the PR (draft, not final)
>
> ---
>
> ## Questions still open
>
> Items categorized as `question` — these need the author to answer the
> reviewer, not to edit code. List them with the file/line so they can
> be addressed in the review UI.
> ```
>
> Print the plan file's path back to the orchestrator when done.

---

## Phase 4 — the orchestrator's summary

Print: `▸ tk pr-assist · 4 summary`

Once phase 3 returns, print (in the main session — not another
subagent):

- PR link
- item counts (comments handled, tasks handled)
- the plan doc path
- the workspace (`code_path`), and whether it's a worktree. Working
  through the plan happens there. For tests and browser checks, use
  `wt-serve` as section 5 of `workspace.md` says
- one line naming the top group / top item the user should look at
  first

End the message that carries the summary with `▸ tk pr-assist · held · review the plan` (its last line). When
the user replies,
the flow is over: start that reply with `▸ tk pr-assist · done`.

Then stop. That's the whole skill. Do **not** start executing the
plan, do **not** offer to; the user drives from here.

---

## Notes

- Plan docs live at `<repo_path>/.claude/docs/pr-assist-<TICKET>.md`,
  in the main checkout even when `code_path` is a worktree. That
  directory is expected to be gitignored — the plan is the user's
  personal working doc, not a team artifact.
- If phase 1 returns zero items after filtering, print that fact and
  stop — no phases 2 or 3 to run.
  Print `▸ tk pr-assist · done`.
- If the PR host is unreachable, follow the adapter's prerequisites
  (e.g. ask the user to reconnect an MCP-backed host with `/mcp`, or
  check `gh auth status`) and retry once. If it still fails and you stop, print
  `▸ tk pr-assist · done`.
