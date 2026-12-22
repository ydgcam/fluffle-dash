# Workspace: the main checkout or a worktree

The ticket skills (`start-ticket`, `resume-ticket`, `create-ticket` through its hand-off, `pr-assist`, `review-pr`) decide here where a ticket's code is read, edited, tested and served. Several sessions often work on one repo at once, so the main checkout is used only when nothing else is in progress there. Otherwise the ticket gets its own git worktree, served and tested with `"${CLAUDE_PLUGIN_ROOT}/bin/wt-serve"` (the `wt-serve` skill has the details).

- **Main checkout:** the clone in its usual place, the parent of the git common dir.
- **Ticket worktree:** a linked worktree next to it, at `<main>-<TICKET>`. Replace `#` and `/` in the ticket with `-`; for a GitHub issue use the number (`<main>-12`). `wt-serve` takes its default slug from this name.

## 1. Look before choosing (read-only)

Run these from anywhere in the repo, including from inside one of its worktrees:

```sh
main="$(dirname "$(git rev-parse --path-format=absolute --git-common-dir)")"
git -C "$main" worktree list --porcelain
git -C "$main" status --porcelain
git -C "$main" rev-parse --abbrev-ref HEAD
"${CLAUDE_PLUGIN_ROOT}/bin/wt-serve" ls
```

## 2. Choose

Go down this table and use the first row that matches:

| What you see | Workspace |
|---|---|
| A worktree already has the ticket's branch checked out | That worktree. Its uncommitted changes are this ticket's own work: keep them. |
| The main checkout has the ticket's branch checked out | The main checkout. Its changes are this ticket's own work: keep them. |
| The main checkout's `status --porcelain` is empty and it is on `base_branch` | The main checkout ("claim" it). |
| Anything else: uncommitted or untracked changes, or another branch checked out | A new ticket worktree (section 3). |

If the path `<main>-<TICKET>` exists but isn't a worktree on the ticket's branch (another branch, or not a registered worktree), show the user what's there and ask. Don't reuse it, and don't delete it.

A branch matches the ticket when its name contains the ticket key as typed, or, for a GitHub issue, starts with `<number>/`. `review-pr` matches the PR's head commit instead, in its own worktree under `~/.cache/review-pr/`.

The last row covers a clean checkout on another ticket's branch too. A clean tree doesn't mean nobody is working there: another session may have just committed and be waiting for its user. Switching that checkout's branch would send their next edit to the wrong branch.

Never stash, commit, reset or switch branches in the main checkout to make room for a ticket. Making a worktree costs less and loses nothing. If the user asks for one of those moves anyway, show the real diff first and confirm a reset once more before running it.

Announce the choice in one line, giving the reason and the path, e.g. "the main checkout has uncommitted work on another branch, so I'm working in `<main>-ABC-12`".

## 3. Create a ticket worktree

Fetch first, so the new branch starts from current code. The base branch is checked out in the main checkout, so branch from the remote ref and don't pull:

```sh
git -C "$main" fetch origin <base_branch>
git -C "$main" worktree add -b <branch> "<main>-<TICKET>" origin/<base_branch>
```

For a branch that already exists:

- local: `git -C "$main" worktree add "<main>-<TICKET>" <branch>`
- remote only: `git -C "$main" worktree add --track -b <branch> "<main>-<TICKET>" origin/<branch>`

`git worktree add` refuses a branch that is checked out somewhere else. That means the branch already has a workspace (section 2, rows 1–2), so use that one. If the path exists but isn't a registered worktree, run `git -C "$main" worktree prune` and look again. If it's still there, ask (section 2). Don't delete the directory.

## 4. Work in it

- **Every command targets the workspace.** The shell's `cd` may not carry over between calls outside the session's working directories. Write `cd <workspace> && …` or `git -C <workspace> …` each time, and give file tools absolute paths under the workspace.
- **Subagent briefs name the workspace path** as the repo root. A subagent that isn't told reads the main checkout's code, which is on some other branch.
- **Read the instruction files, and name them in every subagent brief.** These are the user's `~/.claude/CLAUDE.md` and `~/.claude/rules/*.md`, every `CLAUDE.md`, `.claude/CLAUDE.md` and `AGENTS.md` in the main checkout and its parent directories, and any in the directories the work touches. Changing directory doesn't load a repo's files into the session, so read them yourself once the workspace is picked. Subagents can't be relied on to have them either: `Explore` and `Plan` start with none, and the other types get only the files for the session's own directory. Start each brief by telling the subagent to read the listed files, follow them, and follow any file they import or point to. List them from the main checkout, not the worktree: ignored files don't follow worktrees, and a relative pointer in a repo's `CLAUDE.md` breaks when the worktree sits somewhere else.
- **Specs, plans and other working docs go in the main checkout's `.claude/docs/`.** Ignored files don't follow worktrees, so a doc written inside a worktree is invisible from main and is lost when the worktree is removed. When looking for earlier docs, check the worktree's `.claude/docs/` too.
- **A fresh worktree has no ignored files**: no `vendor/`, `node_modules/`, `.env` or built assets. Don't install dependencies into it unless the user asks. Serve and test through `wt-serve`, whose conf mounts those files from the main checkout.

## 5. Test and browse

Find the service: it's the conf in `~/.config/tk/wt-serve/` whose `main=` is the main checkout, usually named after the main checkout's directory. Check it with `"${CLAUDE_PLUGIN_ROOT}/bin/wt-serve" conf <service>`. Exit 3 means there's no conf yet: say so, and offer to write one by following the `wt-serve` skill. Don't run the app by hand with `docker run`.

| Workspace | Browse | Tests |
|---|---|---|
| Main checkout | The main site, already up | `"${CLAUDE_PLUGIN_ROOT}/bin/wt-serve" test <service> -- <args>` |
| Worktree | `"${CLAUDE_PLUGIN_ROOT}/bin/wt-serve" up <service> <worktree>` (announce it first: it starts a container), then hand the user the URL | `"${CLAUDE_PLUGIN_ROOT}/bin/wt-serve" test <service> <worktree> -- <args>`, after `up` |

`wt-serve test` without a worktree runs in the main container, which holds the main checkout's code. For a worktree that tests the wrong code, so always pass the worktree, and run `up` first if `wt-serve ls` doesn't list it. Once the conf sets `test_cmd`, always run tests through `wt-serve test`. It holds the lock that keeps concurrent test runs from fighting over the test database. If the conf has no `test_cmd`, use the repo's documented test command from inside the workspace.

The served worktree uses the shared database: no migrations or seeders unless the user asks.

## 6. When the ticket is done

Leave the worktree and its container in place. At the end of the flow, tell the user they're there and how to remove them: `"${CLAUDE_PLUGIN_ROOT}/bin/wt-serve" down <service> <worktree>`, then `git -C "$main" worktree remove <worktree>`. Before removing anything, check that the worktree has no uncommitted changes and that its branch is pushed. Remove only when the user asks.
