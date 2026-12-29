# Changelog

## 0.2.4 (2026-12-29)

- Allow fluffle 0.2.

## 0.2.3 (2026-12-18)

- naill down ticket reporting issue

## 0.2.2 (2026-12-16)

- The ticket next to a session follows where the session works now, read from its transcript, not the directory it
  launched in. A start-ticket session launches in the main clone and then works in the ticket's worktree, so it
  used to show the main clone's branch's ticket (or none).
- Worktree session counts and `G` cleanup also use where a session works now. Cleanup counts a session as in a
  worktree when it launched there or works there now, so a busy start-ticket session blocks its worktree's removal.
- Needs fluffle 0.1.7.

## 0.2.1 (2026-12-15)

- Fix `e` on the containers panel, which opened no shell on tmux 3.8: tmux no longer takes a pane as the new
  window's target. A tmux failure there now shows tmux's error.

## 0.2.0 (2026-12-15)

- Ticket linking: with a sprint issue selected, its worktree, PR, sessions and wt-serve container are marked in the
  other panels, and a selected session or container marks its ticket in sprint. Links come from the ticket key in
  branch names.
- The sessions panel shows the ticket each session is on (from its working directory's branch).
- `G` on worktrees cleans up merged tickets: one list and one confirm, then for each ticket it removes the wt-serve
  container (`wt-serve down`), kills idle sessions and removes the worktree. Branches are kept, and dirty
  worktrees and busy sessions are skipped.
- Containers: `l` logs (`r` reload, `f` follow), `e` shell in a new tmux window, `o` open the served URL. They work
  on compose and standalone containers.
- Containers outside a compose stack: `D` stop, `U` start, `S` restart, `X` remove (confirmed; wt-serve containers
  are removed through `wt-serve down`).
- "Need you": `● N need you · !` in the key bar, and `!` lists the items and jumps to one. It counts sessions waiting
  at a prompt, fluffle requests held for you, and news on your own PRs. The new `[needs]` config turns each source
  and the bell on or off.
- `e` on reviews edits reviewers on any open PR in the panel, not only your own. The confirm shows the change, and
  a Bitbucket permission refusal says write access is needed.
- `glance doctor` checks for the hook behind waiting sessions.
- Needs fluffle 0.1.6 for the held count and the waiting-session hook. With an older fluffle, those items show as
  unknown.

## 0.1.3 (2026-12-11)

- small fixes after testing spinning up from readme

## 0.1.2 (2026-12-11)

- cleanup

## 0.1.1 (2026-12-11)

- fix a test

## 0.1.0 (2026-12-10)

- first release
