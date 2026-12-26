# Changelog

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
