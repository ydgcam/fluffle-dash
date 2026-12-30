# Changelog

## 0.3.0 (2026-12-30)

- The tmux window option `@claude_state` now takes `held`, `waiting`, `shell`, `working`, or is unset when the
  session is idle. `waiting` used to mean any stopped turn; it now means the turn's closing text reads like a
  question, and `held` means the session is certainly stopped on you. Every session inside tmux is marked, not only
  fluffle members, so a non-member's Stop there now starts Python once per turn.
- Fixed: the Notification and SessionEnd hooks did nothing. `bin/fluffle-hook` exited before reaching them, so
  neither the tmux mark on a notification nor the clear at session end ever ran.
- Every input-needing notification (permission prompt, MCP elicitation, an agent asking for input) records the
  session as held in `~/.local/state/fluffle/held`, without starting Python.
- `fluffle setup` adds a `PreToolUse` hook matched to `Bash` (`fluffle-hook shell`). Rerun it on each machine after
  upgrading; it adds only what's missing.
- New `fluffle.state` (`derive_state`, `looks_like_question`) and `compat.read_tail()`, `breadcrumbs()` and
  `read_held()`, which glance's session states are built on. `read_tail()` reads Claude Code's `call-started` lines,
  so a permission record stops counting once the approved call starts; a record with no pending tool call that is
  newer than the transcript reads as held on input. A breadcrumb line may be wrapped whole in backticks or bold, and
  a local slash command such as `/mcp` doesn't start a turn.
- New `fluffle.worksite`: one resolver for the checkout a session works in now, from its own and its subagents'
  edits, commits and test runs, else the ticket it was started for. The orphan digests take repo, branch, directory
  and ticket from it instead of the launch directory, and no longer read ticket keys out of touched paths. The
  switchboard refreshes each session's branch from it every 5 seconds.
- The courier's wake line no longer makes a session end its turn with the mail already shown: it says to act on the
  mail if it is there, and the mail delivered in a wake turn says it is the mail the wake referred to.
- The courier's guard now runs inline from fluffled, so a moved or reinstalled fluffle can't leave every courier
  send blocked, and it fails closed. A failed courier run says why.
- Restart fluffled and your Claude Code sessions after upgrading. glance 0.2.x needs a fluffle below 0.3, so upgrade
  glance to 0.3.0 too.

## 0.2.0 (2026-12-29)

- The switchboard lists running sessions that are in no fluffle in an "unassigned (N)" pane. `u` focuses it, and
  enter adds a session to a fluffle you pick, with a briefing.
- `U` opens the auto-assign review: a proposed existing or new fluffle for each unassigned session, from weighted
  shared tags. `enter` accepts, `c` changes, `x` skips, `Y` accepts the rest and `esc` closes. It acts only on
  proposals that were on screen at the keypress or click. A removed member is never proposed for that fluffle,
  unless the away timeout removed it. A new-fluffle row shows its top shared tags, as an existing-fluffle row does.
  `U` refuses while fluffled is down, and `Y` stops at its first "not running" error.
- The switchboard footer is now three rows.
- `fluffle orphans [--json] [--no-model] [--score FILE]` does the same from a terminal. Claude sessions are
  refused; the Big Bun, which has no shell, uses its `bigbun_orphans` tool. With no unassigned sessions it digests
  nothing and makes no topic call (`"model": "off"`).
- Topic tags come from one sandboxed `claude -p` call (no tools, no MCP servers, no settings, no saved transcript).
  `FLUFFLE_ORPHANS_MODEL=off` turns it off.
- The Big Bun has two new tools, `bigbun_orphans` and `bigbun_orphans_score`, and an "Unassigned sessions" section
  in its role.
- While `claude agents` has been failing for 30 seconds, the unassigned pane says `session list unavailable`, and
  `U`, `fluffle orphans` and the Big Bun's tools refuse rather than act on sessions that may have exited.
- fluffled's `state` reply carries `removed` and `sessions_age` (seconds since the last good session listing, or
  null). `bigbun_overview` carries `removed`, `sessions`, `sessions_age`, `bigbun` and each member's `session_id` and
  `cwd`.
- `compat.first_prompts()`, `recent_actions()` and `print_result_text()` (the `claude -p --output-format json`
  envelope). The tagger's CLI flags are listed as a touchpoint.
- Restart fluffled after upgrading (until then `U`, `fluffle orphans` and the new Big Bun tools refuse, since an
  older fluffled can't say who was removed from which fluffle), and restart the Big Bun so it gets the new tools.
  To restart both, and the switchboard: quit the workspace (`q`), run `fluffle --stop`, then `fluffle`.

## 0.1.9 (2026-12-25)

- Spawn takes an optional starter prompt: `fluffle spawn ... -p/--prompt TEXT`, or a new step after the member
  name in the switchboard's `S`. fluffled holds it and delivers it as an operator message once the session joins,
  after the welcome and briefing. It is not passed on `claude`'s command line. The spawn notice says when a prompt
  could not be delivered because the session never joined or the invite was refused.
- fluffled's `invite` op accepts an optional `prompt` string. Restart fluffled after upgrading.

## 0.1.8 (2026-12-18)

- nail down ticket reporting issue

## 0.1.7 (2026-12-16)

- `compat.transcript_cwd()` (with `transcript_path()` and `last_cwd()`): where a session works now, from the latest
  main-thread `cwd` in its transcript. `claude agents --json` only reports the directory a session launched in.

## 0.1.6 (2026-12-15)

- The courier now wakes an idle session with a short fixed line ("N new fluffle messages waiting for you") and
  leaves the mail for the hook to deliver in the woken turn. It used to copy every pending message verbatim,
  and a long one (a Big Bun digest) failed that copy every time and blocked the whole queue, so an idle Big Bun
  in delegate mode never heard about held requests. Peer text no longer passes through the courier's model.
- The courier wakes once per batch of new mail and backs off after a failure (30 s, doubling to 5 min) rather than
  retrying every tick.
- `fluffle-hook` marks the session's tmux window: waiting on Stop and Notification, working on PostToolUse and
  UserPromptSubmit, cleared on SessionEnd (window option `@claude_state`). Outside tmux nothing changes.
- `fluffle setup` adds the Notification and SessionEnd hooks. Rerun it on each machine; it adds only what's missing.
- fluffled's `roster` reply carries `held`, the number of messages held for the operator (a count, no bodies).
- Fewer status messages are held as requests. A leading verb counts as an imperative only at a sentence start (start
  of text, after `. ! ?`, or at the start of a line past a list marker), not after `, ; : -` or inside a word
  (`/code-review`, `read-only`), and not as a `Fix:` style label. Text in backticks, fenced blocks or double quotes
  is ignored.
- Restart fluffled (`fluffle --stop`, then `fluffle`) after upgrading.

## 0.1.5 (2026-12-11)

- small fixes after testing spinning up from readme

## 0.1.4 (2026-12-11)

- cleanup

## 0.1.3 (2026-12-11)

- fix a test

## 0.1.2 (2026-12-10)

- setup utility

## 0.1.1 (2026-12-10)

- compat layer, py3.14 test fix

## 0.1.0 (2026-12-10)

- maintenance
