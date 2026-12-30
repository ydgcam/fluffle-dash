"""worksite: which checkout, live branch and ticket key a session is on, from its transcripts and the disk."""

import json
import os
import subprocess
import threading
from pathlib import Path

import pytest

from fluffle import worksite
from fluffle.worksite import Checkout, Event, Resolver, Worksite

SID = "11111111-1111-4111-8111-111111111111"
HOME = "/home/u"


# --- helpers ------------------------------------------------------------------------------------------------------


def _git(*args, cwd):
    subprocess.run(["git", "-c", "user.email=t@example.com", "-c", "user.name=T", *args], cwd=cwd, check=True,
                   capture_output=True)


def _repo(root: Path, name="shop", branch="ABC-1-cart") -> Path:
    main = root / name
    main.mkdir(parents=True)
    _git("init", "-q", "-b", branch, cwd=main)
    (main / "cart.py").write_text("x = 1\n")
    _git("add", ".", cwd=main)
    _git("commit", "-q", "-m", "init", cwd=main)
    return Path(os.path.realpath(main))


def _worktree(main: Path, path: Path, branch: str) -> Path:
    _git("worktree", "add", "-q", "-b", branch, str(path), cwd=main)
    return Path(os.path.realpath(path))


def _ts(i: int) -> str:
    return f"2026-12-15T20:{i // 60:02d}:{i % 60:02d}.000Z"


def _tool(name, **args):
    return {"type": "tool_use", "id": f"t-{name}", "name": name, "input": args}


def _bash(command):
    return _tool("Bash", command=command, description="run")


def _assistant(i, cwd, *tools, sidechain=False):
    return {"type": "assistant", "isSidechain": sidechain, "sessionId": SID, "timestamp": _ts(i), "cwd": str(cwd),
            "message": {"role": "assistant", "content": [{"type": "text", "text": "ok"}, *tools]}}


def _user(i, cwd, content, **extra):
    return {"type": "user", "isSidechain": False, "sessionId": SID, "timestamp": _ts(i), "cwd": str(cwd),
            "message": {"role": "user", "content": content}, **extra}


def _command(i, cwd, command, args):
    return _user(i, cwd, f"<command-message>{command}</command-message>\n<command-name>/{command}</command-name>\n"
                         f"<command-args>{args}</command-args>")


def _write(path: Path, entries) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(e) + "\n" for e in entries))
    return path


def _config(tmp_path):
    cfg = tmp_path / "cfg"
    return cfg, {"CLAUDE_CONFIG_DIR": str(cfg)}


def _transcript(cfg: Path, entries, sid=SID) -> Path:
    return _write(cfg / "projects" / "-repo" / f"{sid}.jsonl", entries)


def _subagent(cfg: Path, name, entries, sid=SID) -> Path:
    return _write(cfg / "projects" / "-repo" / sid / "subagents" / f"agent-{name}.jsonl", entries)


def _bash_events(command, here="/r/main", home=HOME):
    return worksite.bash_events(command, here, home)


# --- Bash parsing ------------------------------------------------------------------------------------------------


def test_cd_moves_here_absolute_relative_and_home():
    assert _bash_events("cd /r/b && git status") == [("visit", "/r/b"), ("visit", "/r/b")]
    assert _bash_events("cd ../wt && git commit -m x") == [("visit", "/r/wt"), ("work", "/r/wt")]
    assert _bash_events("cd ~/repos/x") == [("visit", "/home/u/repos/x")]
    assert _bash_events("cd ~") == [("visit", "/home/u")]


def test_cd_to_a_variable_is_skipped_and_forgets_here():
    assert _bash_events('cd "$REPO" && git commit -m x') == []
    assert _bash_events("cd $(git rev-parse --show-toplevel) && pytest") == []
    assert _bash_events("cd - && pytest") == []


def test_relative_cd_without_a_cwd_is_skipped():
    assert worksite.bash_events("cd sub && pytest", None, HOME) == []
    assert worksite.bash_events("cd /abs && pytest", None, HOME) == [("visit", "/abs"), ("weak", "/abs")]


def test_git_global_options_before_the_verb():
    assert _bash_events("git -c core.pager=cat -C /r/wt commit -m 'msg with -C /x'") == [("work", "/r/wt")]
    assert _bash_events("git --no-pager -C ../wt log") == [("visit", "/r/wt")]
    assert _bash_events("git -C /r -C wt add .") == [("work", "/r/wt")]
    assert _bash_events("/usr/bin/git -C /r/wt pull") == [("work", "/r/wt")]
    assert _bash_events("git -C $X commit") == []


def test_git_verbs_split_into_work_and_visit():
    for verb in ("add", "commit", "checkout", "switch", "merge", "rebase", "reset", "restore", "rm", "mv",
                 "cherry-pick", "revert", "am", "apply", "pull"):
        assert _bash_events(f"git -C /r/wt {verb} x") == [("work", "/r/wt")], verb
    for verb in ("status", "log", "diff", "fetch", "branch", "show", "rev-parse", "push"):
        assert _bash_events(f"git -C /r/wt {verb}") == [("visit", "/r/wt")], verb
    assert _bash_events("git status") == [("visit", "/r/main")]


def test_git_worktree_add_is_work_at_the_new_path():
    assert _bash_events("git worktree add -b ABC-2-fix ../shop-ABC-2 origin/main") == [("work", "/r/shop-ABC-2")]
    assert _bash_events("git -C /r/main worktree add --detach -f /r/x") == [("work", "/r/x")]
    assert _bash_events("git -C /r/main worktree add --reason why -B b -- y") == [("work", "/r/main/y")]
    for sub in ("list", "remove /r/old", "prune"):
        assert _bash_events(f"git -C /r/main worktree {sub}") == [("visit", "/r/main")], sub


def test_test_and_build_runners_are_weak_work_here():
    for cmd in ("pytest -q", "uv run --package fluffle pytest", "npm test", "npx vitest", "pnpm build", "yarn lint",
                "composer test", "php artisan test", "./vendor/bin/phpunit", "make check", "cargo test", "bats t",
                "go test ./...", "FOO=1 pytest"):
        assert _bash_events(cmd) == [("weak", "/r/main")], cmd
    assert _bash_events("grep -rn x . && ls") == []


def test_bash_segments_split_on_newlines_and_ignore_heredoc_bodies_and_comments():
    assert _bash_events("cd /r/a\ngit commit -m x") == [("visit", "/r/a"), ("work", "/r/a")]
    heredoc = "cat > /tmp/n <<'EOF'\ndon't cd /r/z\ngit push\nEOF\ngit -C /r/b status"
    assert _bash_events(heredoc) == [("visit", "/r/b")]
    assert _bash_events("# don't run make\ngit -C /r/b log") == [("visit", "/r/b")]
    assert _bash_events("git commit -m \"$(cat <<'EOF'\nIt's fine\nEOF\n)\"") == [("work", "/r/main")]


def test_unparsable_bash_gives_nothing():
    assert _bash_events("echo 'unterminated && cd /r/x") == []


# --- events from a transcript ------------------------------------------------------------------------------------


def test_events_classify_file_tools_and_order_newest_first(tmp_path):
    t = _write(tmp_path / "t.jsonl", [
        _assistant(1, "/r/main", _tool("Read", file_path="/r/a/x.py"), _tool("Grep", pattern="p", path="/r/a")),
        _assistant(2, "/r/main", _tool("Edit", file_path="/r/a/x.py", old_string="a", new_string="b"),
                   _tool("Glob", pattern="*.py", path="/r/b")),
        _assistant(3, "/r/main", _tool("Write", file_path="/r/a/y.py", content=""),
                   _tool("MultiEdit", file_path="/r/a/z.py", edits=[]),
                   _tool("NotebookEdit", notebook_path="/r/a/n.ipynb", new_source="")),
        _assistant(4, "/r/main", _tool("Grep", pattern="p"), _tool("mcp__x__y", path="/r/c")),
    ])
    assert worksite.events(t, home=HOME) == [
        Event(_ts(3), "/r/a/n.ipynb", "work"), Event(_ts(3), "/r/a/z.py", "work"), Event(_ts(3), "/r/a/y.py", "work"),
        Event(_ts(2), "/r/b", "visit"), Event(_ts(2), "/r/a/x.py", "work"),
        Event(_ts(1), "/r/a", "visit"), Event(_ts(1), "/r/a/x.py", "visit"),
    ]


def test_events_shell_moves_are_visits_and_bash_tracks_the_line_cwd(tmp_path):
    t = _write(tmp_path / "t.jsonl", [
        _assistant(1, "/r/main", _bash("cd wt && pytest")),
        _user(2, "/r/other", [{"type": "tool_result", "tool_use_id": "t", "content": "ok"}]),
        _assistant(3, "/r/other", _bash("git status")),
    ])
    assert worksite.events(t, home=HOME) == [
        Event(_ts(3), "/r/other", "visit"),
        Event(_ts(2), "/r/other", "visit"),  # the shell moved
        Event(_ts(1), "/r/main/wt", "weak"), Event(_ts(1), "/r/main/wt", "visit"),
    ]


def test_events_ignore_sidechain_lines_node_modules_and_the_config_dir(tmp_path):
    t = _write(tmp_path / "t.jsonl", [
        _assistant(1, "/r/main", _tool("Edit", file_path="/r/a/x.py")),
        _assistant(2, "/r/main", _tool("Edit", file_path="/r/b/x.py"), sidechain=True),
        _assistant(3, "/r/main", _tool("Read", file_path="/r/a/node_modules/p/i.js"),
                   _tool("Read", file_path="/cfg/plugins/cache/x/y.py"), _bash("cd /cfg/plugins && git log")),
    ])
    assert worksite.events(t, home=HOME, config="/cfg") == [Event(_ts(1), "/r/a/x.py", "work")]


def test_events_budget_is_not_starved_by_bulky_non_message_lines(tmp_path):
    big = "x" * (400 * 1024)
    t = _write(tmp_path / "t.jsonl", [
        _assistant(1, "/r/main", _tool("Edit", file_path="/r/a/x.py")),
        *({"type": "attachment", "attachment": {"type": "file", "content": big}} for _ in range(3)),
        *({"type": "api-request-blob", "message": {"content": [{"type": "text", "text": big}]}} for _ in range(3)),
    ])
    assert worksite.events(t, home=HOME) == [Event(_ts(1), "/r/a/x.py", "work")]
    # message lines do count: a long enough conversation pushes old evidence out
    t2 = _write(tmp_path / "t2.jsonl", [
        _assistant(1, "/r/main", _tool("Edit", file_path="/r/a/x.py")),
        *(_user(2, "/r/main", big) for _ in range(3)),
    ])
    assert worksite.events(t2, home=HOME, budget=1024 * 1024) == []


def test_events_of_a_missing_file_are_empty(tmp_path):
    assert worksite.events(tmp_path / "gone.jsonl") == []


def test_subagent_events_are_work_only_newest_files_first(tmp_path):
    cfg, _ = _config(tmp_path)
    t = _transcript(cfg, [])
    a = _subagent(cfg, "a", [
        _assistant(5, "/r/main", _tool("Read", file_path="/r/other/x.py"), _bash("cd /r/other && git log"),
                   sidechain=True),
        _assistant(6, "/r/main", _tool("Edit", file_path="/r/wt/x.py"), sidechain=True),
    ])
    b = _subagent(cfg, "b", [_assistant(7, "/r/main", _bash("git -C /r/wt commit -m x"), sidechain=True)])
    os.utime(a, (1, 1))
    assert worksite.subagent_events(t, home=HOME) == [Event(_ts(7), "/r/wt", "work"), Event(_ts(6), "/r/wt/x.py", "work")]
    assert worksite.subagent_events(t, home=HOME, limit=1) == [Event(_ts(7), "/r/wt", "work")]
    os.utime(b, (0, 0))
    assert worksite.subagent_files(t, limit=1) == [a]


# --- checkouts and live branch -------------------------------------------------------------------------------------


def test_checkout_of_main_clone_linked_worktree_and_non_repo(tmp_path):
    main = _repo(tmp_path / "repos")
    wt = _worktree(main, tmp_path / "repos" / "shop-ABC-2", "ABC-2-fix")
    (main / "src").mkdir()
    assert worksite.checkout_of(str(main / "src" / "deep" / "new.py")) == Checkout(str(main), str(main), False)
    assert worksite.checkout_of(str(wt / "cart.py")) == Checkout(str(wt), str(main), True)
    assert worksite.checkout_of(str(tmp_path / "elsewhere")) is None
    assert worksite.checkout_of("relative/path") is None


def test_checkout_of_a_worktree_inside_the_main_clone(tmp_path):
    main = _repo(tmp_path / "repos")
    wt = _worktree(main, main / ".claude" / "worktrees" / "w", "ABC-5")
    assert worksite.checkout_of(str(wt / "cart.py")) == Checkout(str(wt), str(main), True)


def test_branch_of_reads_head_live(tmp_path):
    main = _repo(tmp_path / "repos")
    wt = _worktree(main, tmp_path / "repos" / "wt", "feature/abc-2-fix")
    assert worksite.branch_of(str(main)) == "ABC-1-cart"
    assert worksite.branch_of(str(wt)) == "feature/abc-2-fix"
    _git("switch", "-q", "-c", "ABC-3", cwd=wt)
    assert worksite.branch_of(str(wt)) == "ABC-3"
    _git("checkout", "-q", "--detach", cwd=main)
    assert worksite.branch_of(str(main)) is None
    assert worksite.branch_of(str(tmp_path)) is None


# --- keys ----------------------------------------------------------------------------------------------------------


def test_key_in_branch_is_lowercase_tolerant():
    assert worksite.key_in_branch("feature/abc-12-cart") == "ABC-12"
    assert worksite.key_in_branch("ABC-3") == "ABC-3"
    assert worksite.key_in_branch("main") is None
    assert worksite.key_in_branch(None) is None


def test_ticket_keys_skip_standards():
    assert worksite.ticket_keys("UTF-8 and PSR-12, then ABC-2 and RFC-2119, PR-5") == ["ABC-2"]
    assert {"UTF", "PSR", "PR"} <= worksite.NOT_TICKET_PREFIXES
    assert worksite.TICKET_KEY_RE.findall("x ABC-1 y") == ["ABC-1"]


def test_declared_key_from_command_args(tmp_path):
    t = _write(tmp_path / "t.jsonl", [
        {"type": "permission-mode", "permissionMode": "auto"},
        _command(1, "/r/main", "x:y", "ABC-2"),
        _user(2, "/r/main", "see ABC-9 too"),
    ])
    assert worksite.declared_key(t, "ABC-7 name") == "ABC-2"


def test_declared_key_from_the_first_prompt_then_the_name(tmp_path):
    t = _write(tmp_path / "t.jsonl", [
        _command(1, "/r/main", "clear", ""),
        _user(2, "/r/main", "fix ABC-4 please, it breaks UTF-8"),
        _user(3, "/r/main", "and ABC-5"),
    ])
    assert worksite.declared_key(t, "ABC-7") == "ABC-4"
    t2 = _write(tmp_path / "t2.jsonl", [_user(1, "/r/main", "make it UTF-8 per PSR-12")])
    assert worksite.declared_key(t2, "ABC-7 work") == "ABC-7"
    assert worksite.declared_key(t2, "PSR-12 cleanup") is None
    assert worksite.declared_key(None, "ABC-8") == "ABC-8"
    assert worksite.declared_key(tmp_path / "gone.jsonl", "") is None


def test_declared_key_ignores_pasted_text_and_tool_results(tmp_path):
    t = _write(tmp_path / "t.jsonl", [
        _user(1, "/r/main", "look <pasted_content id=1>ABC-6 log</pasted_content> here"),
        _user(2, "/r/main", [{"type": "tool_result", "tool_use_id": "t", "content": "ABC-6"}]),
    ])
    assert worksite.declared_key(t, "") is None


# --- resolve -------------------------------------------------------------------------------------------------------


@pytest.fixture
def repos(tmp_path):
    """A main clone on ABC-1, a linked worktree on ABC-2 and one on an unkeyed branch."""
    main = _repo(tmp_path / "repos")
    wt2 = _worktree(main, tmp_path / "repos" / "shop-ABC-2", "ABC-2-fix")
    other = _worktree(main, tmp_path / "repos" / "shop-tidy", "tidy")
    return main, wt2, other


def _ev(i, path, kind):
    return Event(_ts(i), str(path), kind)


def test_resolve_newest_work_wins(repos):
    main, wt2, other = repos
    evs = [_ev(3, main / "cart.py", "visit"), _ev(2, wt2 / "cart.py", "work"), _ev(1, main / "x", "work")]
    assert worksite.resolve(evs, "ABC-9", None, str(main)) == Worksite(str(wt2), str(main), "ABC-2-fix", "ABC-2",
                                                                       "work")


def test_resolve_work_outside_any_checkout_or_in_dot_claude_is_skipped(repos, tmp_path):
    main, wt2, other = repos
    evs = [_ev(4, tmp_path / "scratch" / "x", "work"), _ev(3, main / ".claude" / "docs" / "ABC-3.md", "work"),
           _ev(2, wt2 / "cart.py", "work")]
    assert worksite.resolve(evs, None, None, str(main)).tree == str(wt2)


def test_resolve_declared_finds_a_checkout_on_its_key(repos):
    main, wt2, other = repos
    evs = [_ev(3, main / "cart.py", "visit"), _ev(2, wt2 / "cart.py", "visit")]
    assert worksite.resolve(evs, "ABC-2", str(main), str(main)) == Worksite(str(wt2), str(main), "ABC-2-fix",
                                                                            "ABC-2", "declared")


def test_resolve_visit_in_a_linked_worktree(repos):
    main, wt2, other = repos
    evs = [_ev(3, main / "cart.py", "visit"), _ev(2, other / "cart.py", "visit"), _ev(1, wt2, "visit")]
    assert worksite.resolve(evs, None, str(main), str(main)) == Worksite(str(other), str(main), "tidy", None, "visit")


def test_resolve_shell_then_launch_then_none(repos, tmp_path):
    main, wt2, other = repos
    assert worksite.resolve([], None, str(wt2), str(main)) == Worksite(str(wt2), str(main), "ABC-2-fix", "ABC-2",
                                                                      "shell")
    assert worksite.resolve([], None, str(tmp_path), str(main / "src")) == Worksite(str(main), str(main),
                                                                                   "ABC-1-cart", "ABC-1", "launch")
    assert worksite.resolve([], None, None, str(tmp_path)) == Worksite(None, None, None, None, "none")
    assert worksite.resolve([], None, None, "") == Worksite(None, None, None, None, "none")


# --- the five scenarios that linked sessions to the wrong ticket -------------------------------------------------


def test_scenario_declared_key_beats_the_main_clone_launch_dir(tmp_path):
    """Launched in a main clone on ABC-1, declared ABC-2, no worktree path yet."""
    main = _repo(tmp_path / "repos")
    evs = [_ev(2, main / "cart.py", "visit"), _ev(1, main, "visit")]
    ws = worksite.resolve(evs, "ABC-2", str(main), str(main))
    assert (ws.key, ws.source, ws.tree, ws.main) == ("ABC-2", "declared", None, str(main))


def test_scenario_grep_in_the_main_clone_after_editing_in_the_worktree(repos, tmp_path):
    main, wt2, other = repos
    t = _write(tmp_path / "t.jsonl", [
        _assistant(1, main, _tool("Edit", file_path=str(wt2 / "cart.py"))),
        _assistant(2, main, _bash(f"cd {main} && grep -rn total .")),
    ])
    ws = worksite.resolve(worksite.events(t), None, str(main), str(main))
    assert (ws.key, ws.tree) == ("ABC-2", str(wt2))


def test_scenario_worktree_remove_in_the_main_clone_after_working_in_the_worktree(repos, tmp_path):
    main, wt2, other = repos
    t = _write(tmp_path / "t.jsonl", [
        _assistant(1, main, _bash(f"cd {wt2} && git commit -am fix")),
        _assistant(2, main, _bash(f"git -C {main} worktree remove {other}")),
    ])
    ws = worksite.resolve(worksite.events(t), None, str(main), str(main))
    assert (ws.key, ws.tree, ws.source) == ("ABC-2", str(wt2), "work")


def test_scenario_only_subagents_edited_in_the_worktree(repos, tmp_path):
    main, wt2, other = repos
    cfg, env = _config(tmp_path)
    _transcript(cfg, [
        _user(1, main, "tidy up please"),
        _assistant(2, main, _tool("Read", file_path=str(main / "cart.py"))),
        _assistant(9, main, _tool("Grep", pattern="x", path=str(main))),
    ])
    _subagent(cfg, "a", [
        _assistant(3, main, _tool("Read", file_path=str(other / "cart.py")), sidechain=True),
        _assistant(4, main, _tool("Edit", file_path=str(wt2 / "cart.py")), sidechain=True),
        _assistant(5, main, _tool("Read", file_path=str(other / "cart.py")), sidechain=True),
    ])
    ws = Resolver(env)(SID, str(main), "")
    assert (ws.key, ws.tree, ws.source) == ("ABC-2", str(wt2), "work")


def test_scenario_branch_switched_in_place_shows_on_the_next_call(repos, tmp_path):
    main, wt2, other = repos
    cfg, env = _config(tmp_path)
    _transcript(cfg, [_assistant(1, main, _tool("Edit", file_path=str(wt2 / "cart.py")))])
    resolver = Resolver(env)
    assert resolver(SID, str(main), "").key == "ABC-2"
    _git("switch", "-q", "-c", "ABC-3", cwd=wt2)
    ws = resolver(SID, str(main), "")
    assert (ws.key, ws.branch, ws.tree) == ("ABC-3", "ABC-3", str(wt2))


# --- Resolver ------------------------------------------------------------------------------------------------------


def test_resolver_rereads_a_changed_transcript_and_keeps_an_unchanged_one(repos, tmp_path, monkeypatch):
    main, wt2, other = repos
    cfg, env = _config(tmp_path)
    t = _transcript(cfg, [_command(1, main, "tk:start-ticket", "ABC-2")])
    resolver = Resolver(env)
    assert resolver(SID, str(main), "").source == "declared"
    calls = []
    real = worksite._scan
    monkeypatch.setattr(worksite, "_scan", lambda *a, **k: calls.append(a[0]) or real(*a, **k))
    resolver(SID, str(main), "")
    assert calls == []
    with open(t, "a") as f:
        f.write(json.dumps(_assistant(2, main, _tool("Edit", file_path=str(wt2 / "cart.py")))) + "\n")
    ws = resolver(SID, str(main), "")
    assert (ws.source, ws.tree) == ("work", str(wt2))
    assert calls == [t]


def test_resolver_uses_the_name_and_launch_dir_without_a_transcript(repos, tmp_path):
    main, wt2, other = repos
    cfg, env = _config(tmp_path)
    resolver = Resolver(env)
    assert resolver("no-such-sid", str(main), "ABC-9 work") == Worksite(None, str(main), None, "ABC-9", "declared")
    assert resolver("no-such-sid", str(main), "ABC-2 work") == Worksite(str(wt2), str(main), "ABC-2-fix", "ABC-2",
                                                                       "declared")
    assert resolver("no-such-sid", str(wt2), "ABC-2 work") == Worksite(str(wt2), str(main), "ABC-2-fix", "ABC-2",
                                                                      "declared")
    assert resolver("no-such-sid", str(main), "") == Worksite(str(main), str(main), "ABC-1-cart", "ABC-1", "launch")


def test_resolver_follows_the_shell_cwd(repos, tmp_path):
    main, wt2, other = repos
    cfg, env = _config(tmp_path)
    _transcript(cfg, [_user(1, main, "hello"), _user(2, other, "next")])
    ws = Resolver(env)(SID, str(main), "")
    assert (ws.tree, ws.source) == (str(other), "visit")  # the shell's move is a visit to a linked worktree


def test_resolver_keep_forgets_gone_sessions(repos, tmp_path):
    main, wt2, other = repos
    cfg, env = _config(tmp_path)
    _transcript(cfg, [_user(1, main, "hi")])
    _transcript(cfg, [_user(1, main, "hi")], sid="22222222-2222-4222-8222-222222222222")
    resolver = Resolver(env)
    resolver(SID, str(main), "")
    resolver("22222222-2222-4222-8222-222222222222", str(main), "")
    resolver.keep({SID})
    assert set(resolver._sessions) == {SID}
    assert all(SID in str(p) for p in resolver._files)


def test_resolver_is_safe_to_share_between_threads(repos, tmp_path, monkeypatch):
    # orphans digests sessions on a thread pool through one Resolver: keep must wait for a call in flight.
    main, wt2, other = repos
    cfg, env = _config(tmp_path)
    _transcript(cfg, [_user(1, main, "hi")])
    resolver = Resolver(env)
    entered, release = threading.Event(), threading.Event()
    real = worksite._scan

    def slow(*a, **k):
        entered.set()
        release.wait(5)
        return real(*a, **k)

    monkeypatch.setattr(worksite, "_scan", slow)
    call = threading.Thread(target=resolver, args=(SID, str(main), ""))
    call.start()
    assert entered.wait(5)
    keep = threading.Thread(target=resolver.keep, args=(set(),))
    keep.start()
    keep.join(0.2)
    assert keep.is_alive()
    release.set()
    call.join(5)
    keep.join(5)
    assert resolver._sessions == {} and resolver._files == {}


# --- a declared key against main-clone and unkeyed work, and sibling worktrees -------------------------------------


def test_key_in_branch_skips_standards():
    assert worksite.key_in_branch("fix/utf-8") is None
    assert worksite.key_in_branch("fix/UTF-8-then-abc-3") == "ABC-3"
    assert worksite.key_in_branch("psr-12-cleanup") is None
    assert worksite.key_in_branch("ABC-12/slug") == "ABC-12"
    assert worksite.key_in_branch("feature/abc-12-x") == "ABC-12"


@pytest.mark.parametrize("command", ["uv run pytest", "git pull"])
@pytest.mark.parametrize("main_branch", ["ABC-1-cart", "master"])
def test_main_clone_work_on_another_ticket_does_not_beat_the_declared_key(tmp_path, command, main_branch):
    main = _repo(tmp_path / "repos", branch=main_branch)
    t = _write(tmp_path / "t.jsonl", [
        _command(1, main, "tk:start-ticket", "ABC-2"),
        _assistant(2, main, _bash(command)),
    ])
    evs = worksite.events(t)
    ws = worksite.resolve(evs, worksite.declared_key(t, ""), str(main), str(main))
    assert (ws.source, ws.key, ws.tree, ws.main) == ("declared", "ABC-2", None, str(main))
    # without a declared key the main clone's work still counts
    ws = worksite.resolve(evs, None, str(main), str(main))
    assert (ws.source, ws.tree, ws.branch) == ("work", str(main), main_branch)


def test_main_clone_work_on_the_declared_key_counts(tmp_path):
    main = _repo(tmp_path / "repos", branch="ABC-2-inplace")
    ws = worksite.resolve([_ev(2, main, "work")], "ABC-2", str(main), str(main))
    assert (ws.source, ws.tree, ws.key) == ("work", str(main), "ABC-2")


def test_linked_worktree_work_on_a_key_counts_over_the_declared_key(repos, tmp_path):
    main, wt2, other = repos
    wt3 = _worktree(main, tmp_path / "repos" / "shop-ABC-3", "ABC-3-next")
    evs = [_ev(4, main, "work"), _ev(3, other / "cart.py", "work"), _ev(2, wt3 / "cart.py", "work")]
    ws = worksite.resolve(evs, "ABC-2", str(main), str(main))
    assert (ws.source, ws.tree, ws.key) == ("work", str(wt3), "ABC-3")  # main (ABC-1) and `tidy` (no key) skipped


def test_declared_key_finds_an_untouched_sibling_worktree(repos):
    main, wt2, other = repos
    ws = worksite.resolve([_ev(1, main / "cart.py", "visit")], "ABC-2", str(main), str(main))
    assert ws == Worksite(str(wt2), str(main), "ABC-2-fix", "ABC-2", "declared")
    # also from a launch dir inside a linked worktree
    ws = worksite.resolve([], "ABC-2", None, str(other / "src"))
    assert ws.tree == str(wt2)


def test_sibling_worktree_scan_skips_gone_dirs_and_prefers_the_newest_head(repos, tmp_path):
    main, wt2, other = repos
    a = _worktree(main, tmp_path / "repos" / "shop-ABC-7a", "ABC-7-a")
    b = _worktree(main, tmp_path / "repos" / "shop-ABC-7b", "abc-7-b")
    gone = _worktree(main, tmp_path / "repos" / "shop-ABC-8", "ABC-8")
    heads = {Path(os.path.realpath(p.read_text().strip())).parent.name: p.parent / "HEAD"
             for p in (main / ".git" / "worktrees").glob("*/gitdir")}
    os.utime(heads[a.name], (100, 100))
    os.utime(heads[b.name], (200, 200))
    assert worksite.resolve([], "ABC-7", None, str(main)).tree == str(b)
    os.utime(heads[a.name], (300, 300))
    assert worksite.resolve([], "ABC-7", None, str(main)).tree == str(a)
    import shutil
    shutil.rmtree(gone)
    assert worksite.resolve([], "ABC-8", None, str(main)) == Worksite(None, str(main), None, "ABC-8", "declared")


# --- review checkouts and other unkeyed linked worktrees ---------------------------------------------------------


def _review_checkout(main: Path, tmp_path: Path, detached: bool) -> Path:
    """A linked worktree under a cache dir, as a PR review tool makes: branch `pr-17`, or detached."""
    path = tmp_path / "cache" / "reviews" / "shop-pr-17"
    if detached:
        _git("worktree", "add", "-q", "--detach", str(path), cwd=main)
        return Path(os.path.realpath(path))
    return _worktree(main, path, "pr-17")


@pytest.mark.parametrize("detached", [False, True])
def test_declared_key_beats_work_in_an_unkeyed_linked_worktree(repos, tmp_path, detached):
    main, wt2, other = repos
    review = _review_checkout(main, tmp_path, detached)
    evs = [_ev(2, review / "cart.py", "work")]
    ws = worksite.resolve(evs, "ABC-2", str(main), str(main))
    assert (ws.source, ws.key, ws.tree) == ("declared", "ABC-2", str(wt2))
    # with no declared key the unkeyed worktree's work still counts
    ws = worksite.resolve(evs, None, str(main), str(main))
    assert (ws.source, ws.key, ws.tree) == ("work", None, str(review))


def test_work_in_a_linked_worktree_on_another_ticket_beats_the_declared_key(repos, tmp_path):
    main, wt2, other = repos
    wt3 = _worktree(main, tmp_path / "repos" / "shop-ABC-3", "ABC-3-next")
    ws = worksite.resolve([_ev(2, wt3 / "cart.py", "work")], "ABC-2", str(main), str(main))
    assert (ws.source, ws.key, ws.tree) == ("work", "ABC-3", str(wt3))


def test_git_stash_reads_are_visits_and_the_rest_is_work():
    for cmd in ("stash", "stash push -m wip", "stash pop", "stash apply", "stash drop", "stash -u", "stash -m wip"):
        assert _bash_events(f"git -C /r/wt {cmd}") == [("work", "/r/wt")], cmd
    for cmd in ("stash list", "stash show -p", "stash show stash@{0}"):
        assert _bash_events(f"git -C /r/wt {cmd}") == [("visit", "/r/wt")], cmd


def test_backslash_newline_continues_a_command():
    assert _bash_events("git -C /r/wt \\\n  commit -m x") == [("work", "/r/wt")]
    assert _bash_events("cd /r/a && \\\n  git push") == [("visit", "/r/a"), ("visit", "/r/a")]


# --- weak work (runners) against a declared key --------------------------------------------------------------------


@pytest.fixture
def wt3(repos, tmp_path):
    main, wt2, other = repos
    return _worktree(main, tmp_path / "repos" / "shop-ABC-3", "ABC-3-next")


@pytest.mark.parametrize("command", ["cd {wt3} && git stash list", "git -C {wt3} stash show -p", "git -C {wt3} push",
                                     "cd {wt3} && uv run python -c 'import app'", "cd {wt3} && npm ls"])
def test_inspecting_another_tickets_worktree_keeps_the_declared_key(repos, wt3, tmp_path, command):
    main, wt2, other = repos
    t = _write(tmp_path / "t.jsonl", [
        _command(1, main, "tk:start-ticket", "ABC-2"),
        _assistant(2, main, _tool("Edit", file_path=str(wt2 / "cart.py"))),
        _assistant(3, main, _bash(command.format(wt3=wt3))),
    ])
    ws = worksite.resolve(worksite.events(t), worksite.declared_key(t, ""), str(main), str(main))
    assert (ws.source, ws.key, ws.tree) == ("work", "ABC-2", str(wt2))


def test_strong_work_in_another_tickets_worktree_moves_the_session(repos, wt3, tmp_path):
    main, wt2, other = repos
    evs = [_ev(3, wt3, "work"), _ev(2, wt2 / "cart.py", "work")]
    ws = worksite.resolve(evs, "ABC-2", str(main), str(main))
    assert (ws.source, ws.key, ws.tree) == ("work", "ABC-3", str(wt3))


def test_weak_work_counts_on_the_declared_key_and_everywhere_without_one(repos, wt3):
    main, wt2, other = repos
    ws = worksite.resolve([_ev(2, wt2, "weak")], "ABC-2", str(main), str(main))
    assert (ws.source, ws.key, ws.tree) == ("work", "ABC-2", str(wt2))
    ws = worksite.resolve([_ev(3, wt3, "weak"), _ev(2, other, "weak")], "ABC-2", str(main), str(main))
    assert (ws.source, ws.tree) == ("declared", str(wt2))
    ws = worksite.resolve([_ev(3, wt3, "weak"), _ev(2, wt2, "work")], None, str(main), str(main))
    assert (ws.source, ws.key, ws.tree) == ("work", "ABC-3", str(wt3))
    ws = worksite.resolve([_ev(3, main, "weak")], None, str(main), str(main))
    assert (ws.source, ws.key) == ("work", "ABC-1")


# --- a declared key anywhere in a branch name ----------------------------------------------------------------------


def test_branch_key_prefers_the_declared_key_anywhere_in_the_branch():
    assert worksite.branch_key("node-20-ABC-5", "ABC-5") == "ABC-5"
    assert worksite.branch_key("py3-12-abc-5-fix", "ABC-5") == "ABC-5"
    assert worksite.branch_key("node-20-ABC-5", None) == "NODE-20"
    assert worksite.branch_key("release-2-ABC-55", "ABC-5") == "RELEASE-2"
    assert worksite.branch_key("XABC-5", "ABC-5") == "XABC-5"
    assert worksite.branch_key(None, "ABC-5") is None


def test_work_on_a_branch_that_carries_the_declared_key_later_on(tmp_path):
    main = _repo(tmp_path / "repos", branch="node-20-abc-1")
    wt5 = _worktree(main, tmp_path / "repos" / "shop-ABC-5", "node-20-ABC-5")
    ws = worksite.resolve([_ev(2, wt5 / "cart.py", "work")], "ABC-5", str(main), str(main))
    assert (ws.source, ws.key, ws.tree) == ("work", "ABC-5", str(wt5))
    ws = worksite.resolve([_ev(2, main, "weak")], "ABC-1", str(main), str(main))
    assert (ws.source, ws.key, ws.tree) == ("work", "ABC-1", str(main))
    ws = worksite.resolve([], "ABC-5", None, str(main))
    assert (ws.source, ws.key, ws.tree) == ("declared", "ABC-5", str(wt5))


# --- declared key behind local commands and skills -----------------------------------------------------------------


def test_declared_key_behind_local_commands_and_skill_invocations(tmp_path):
    caveat = _user(1, "/r/main", "<local-command-caveat>Caveat: generated by local commands</local-command-caveat>",
                   isMeta=True)
    t = _write(tmp_path / "t.jsonl", [
        caveat,
        _command(2, "/r/main", "model", "opus"),
        _user(3, "/r/main", "<local-command-stdout>Set model to opus</local-command-stdout>"),
        _command(4, "/r/main", "mcpup", "jira"),
        _user(5, "/r/main", [{"type": "text", "text": "Base directory for this skill: /x\n\nsteps"}], isMeta=True),
        _command(6, "/r/main", "peek", "the other one"),
        _user(7, "/r/main", [{"type": "text", "text": "Base directory for this skill: /y"}], isMeta=True),
        _user(8, "/r/main", "<system-reminder>ABC-9 reminder</system-reminder>"),
        _user(9, "/r/main", "<task-notification>ABC-9 done</task-notification>"),
        _command(10, "/r/main", "tk:start-ticket", "ABC-2"),
    ])
    assert worksite.declared_key(t, "") == "ABC-2"


def test_declared_key_stops_reading_commands_after_three_real_prompts(tmp_path):
    t = _write(tmp_path / "t.jsonl", [
        _user(1, "/r/main", "hi"), _user(2, "/r/main", "look around"), _user(3, "/r/main", "ok"),
        _command(4, "/r/main", "tk:start-ticket", "ABC-2"),
    ])
    assert worksite.declared_key(t, "") is None
    t = _write(tmp_path / "t2.jsonl", [_user(1, "/r/main", "hi"), _command(2, "/r/main", "tk:start-ticket", "ABC-2")])
    assert worksite.declared_key(t, "") == "ABC-2"


# --- Resolver: main thread and subagents together ------------------------------------------------------------------


@pytest.mark.parametrize("main_newer", [True, False])
def test_resolver_merges_main_and_subagent_work_by_timestamp(repos, wt3, tmp_path, main_newer):
    main, wt2, other = repos
    cfg, env = _config(tmp_path)
    m, a = (9, 5) if main_newer else (5, 9)
    _transcript(cfg, [_user(1, main, "go"), _assistant(m, main, _tool("Edit", file_path=str(wt2 / "cart.py")))])
    _subagent(cfg, "a", [_assistant(a, main, _tool("Edit", file_path=str(wt3 / "cart.py")), sidechain=True)])
    ws = Resolver(env)(SID, str(main), "")
    assert ws.key == ("ABC-2" if main_newer else "ABC-3")


def test_resolver_picks_up_a_new_subagent_file_without_a_transcript_change(repos, tmp_path):
    main, wt2, other = repos
    cfg, env = _config(tmp_path)
    _transcript(cfg, [_user(1, main, "go"), _assistant(2, main, _tool("Read", file_path=str(main / "cart.py")))])
    resolver = Resolver(env)
    assert resolver(SID, str(main), "").source == "shell"
    sub = _subagent(cfg, "a", [_assistant(3, main, _tool("Read", file_path=str(wt2 / "cart.py")), sidechain=True)])
    assert resolver(SID, str(main), "").source == "shell"  # subagent visits don't count
    with open(sub, "a") as f:
        f.write(json.dumps(_assistant(4, main, _tool("Edit", file_path=str(wt2 / "cart.py")), sidechain=True)) + "\n")
    ws = resolver(SID, str(main), "")
    assert (ws.source, ws.key, ws.tree) == ("work", "ABC-2", str(wt2))


# --- Resolver.tail --------------------------------------------------------------------------------------------------


def test_resolver_tail_rereads_only_a_changed_transcript(tmp_path, monkeypatch):
    cfg, env = _config(tmp_path)
    t = _transcript(cfg, [_user(1, "/r", "go")])
    resolver = Resolver(env)
    reads = []
    real = worksite.compat.read_tail
    monkeypatch.setattr(worksite.compat, "read_tail", lambda path, *a, **k: reads.append(path) or real(path, *a, **k))
    first = resolver.tail(SID)
    assert first.turn_start is not None and first.final_text == ""
    assert resolver.tail(SID) is first and reads == [t]
    with open(t, "a") as f:
        f.write(json.dumps({**_assistant(2, "/r"), "message": {"role": "assistant",
                                                                "content": [{"type": "text", "text": "Ship it?"}]}})
                + "\n")
    assert resolver.tail(SID).final_text == "Ship it?" and reads == [t, t]
    t.unlink()
    assert resolver.tail(SID) is None
    assert resolver.tail("no-such-sid") is None


def test_resolver_tail_reads_only_the_main_transcript(tmp_path, monkeypatch):
    cfg, env = _config(tmp_path)
    t = _transcript(cfg, [_user(1, "/r", "go")])
    _subagent(cfg, "a", [_assistant(2, "/r", _bash("sleep 60"), sidechain=True)])
    reads = []
    real = worksite.compat.read_tail
    monkeypatch.setattr(worksite.compat, "read_tail", lambda path, *a, **k: reads.append(path) or real(path, *a, **k))
    resolver = Resolver(env)
    resolver(SID, "/r", "")
    assert resolver.tail(SID).pending is None
    assert reads == [t]


def test_resolver_keep_forgets_gone_sessions_tails(tmp_path):
    cfg, env = _config(tmp_path)
    other = "22222222-2222-4222-8222-222222222222"
    _transcript(cfg, [_user(1, "/r", "hi")])
    _transcript(cfg, [_user(1, "/r", "hi")], sid=other)
    resolver = Resolver(env)
    for sid in (SID, other):
        resolver(sid, "/r", "")
        resolver.tail(sid)
    assert len(resolver._tails) == 2
    resolver.keep({SID})
    assert all(SID in str(p) for p in resolver._tails) and len(resolver._tails) == 1
