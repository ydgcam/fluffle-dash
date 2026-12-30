load helpers

setup() {
    setup_env
    export FLUFFLE_RUNTIME_DIR="$TEST_ROOT/rt"
    export FLUFFLE_ENABLED_FILE="$TEST_ROOT/fluffle.enabled"
    mkdir -p "$FLUFFLE_RUNTIME_DIR"
    : > "$FLUFFLE_ENABLED_FILE"
    : > "$FLUFFLE_RUNTIME_DIR/fluffled.sock"
    printf 's-member\n' > "$FLUFFLE_RUNTIME_DIR/members"
    stub_cmd python3
    stub_cmd venvpython 'cat > "$TEST_ROOT/stdin.log"'
    export FLUFFLE_PYTHON="$STUB_BIN/venvpython"
    export FLUFFLE_PYTHONPATH="$TEST_ROOT/pp"
    HOOK="$PROJECT_ROOT/bin/fluffle-hook"
    # The suite may run inside the operator's tmux: never let the hook reach a real one.
    unset TMUX TMUX_PANE
    fake_tmux
}

# A tmux that logs its argv to $TMUX_LOG, one call per line.
fake_tmux() {
    export TMUX_LOG="$TEST_ROOT/tmux.log"
    printf '#!/usr/bin/env bash\necho "$*" >> "$TMUX_LOG"\n%s\n' "${1:-}" > "$STUB_BIN/tmux"
    chmod +x "$STUB_BIN/tmux"
}

teardown() {
    teardown_env
    [ -z "${SHORT_ROOT:-}" ] || rm -rf "$SHORT_ROOT"
}

# A HOME short enough that the default socket path under it fits AF_UNIX's
# 104 bytes (macOS's $TMPDIR, where mktemp puts TEST_ROOT, is too long).
short_home() {
    SHORT_ROOT="$(mktemp -d /tmp/flh.XXXXXX)"
    export HOME="$SHORT_ROOT/h"
    mkdir -p "$HOME"
}

@test "disabled: exits 0 without python" {
    rm "$FLUFFLE_ENABLED_FILE"
    run bash -c "echo '{\"session_id\":\"s-member\"}' | '$HOOK' stop"
    [ "$status" -eq 0 ]
    [ ! -s "$STUB_LOG" ]
}

@test "no socket: exits 0 without python" {
    rm "$FLUFFLE_RUNTIME_DIR/fluffled.sock"
    run bash -c "echo '{\"session_id\":\"s-member\"}' | '$HOOK' stop"
    [ "$status" -eq 0 ]
    [ ! -s "$STUB_LOG" ]
}

@test "non-member: exits 0 without python" {
    run bash -c "echo '{\"session_id\":\"s-member-2\"}' | '$HOOK' drain"
    [ "$status" -eq 0 ]
    [ ! -s "$STUB_LOG" ]
}

@test "empty session id: exits 0 without python" {
    run bash -c "echo '{}' | '$HOOK' drain"
    [ "$status" -eq 0 ]
    [ ! -s "$STUB_LOG" ]
}

@test "unknown event: exits 0 without python" {
    run bash -c "echo '{\"session_id\":\"s-member\"}' | '$HOOK' session-start"
    [ "$status" -eq 0 ]
    [ ! -s "$STUB_LOG" ]
}

@test "member: hands payload to python" {
    run bash -c "echo '{\"session_id\":\"s-member\"}' | '$HOOK' stop"
    [ "$status" -eq 0 ]
    grep -q -- '-m fluffle.hook stop' "$STUB_LOG"
    grep -q s-member "$TEST_ROOT/stdin.log"
}

@test "member: python exit code propagates" {
    stub_cmd venvpython 'cat >/dev/null; exit 2'
    run bash -c "echo '{\"session_id\":\"s-member\"}' | '$HOOK' stop"
    [ "$status" -eq 2 ]
}

@test "default runtime dir is under HOME, whatever XDG_RUNTIME_DIR says" {
    unset FLUFFLE_RUNTIME_DIR
    export XDG_RUNTIME_DIR="$TEST_ROOT/xdg"
    rt="$HOME/.local/state/fluffle/run"
    mkdir -p "$rt" "$XDG_RUNTIME_DIR"
    : > "$rt/fluffled.sock"
    printf 's-member\n' > "$rt/members"
    run bash -c "echo '{\"session_id\":\"s-member\"}' | '$HOOK' drain"
    [ "$status" -eq 0 ]
    grep -q -- '-m fluffle.hook drain' "$STUB_LOG"
}

# ---- fluffle launcher

setup_fluffle() {
    setup_env
    export FLUFFLE_RUNTIME_DIR="$TEST_ROOT/rt"
    export FLUFFLE_ENABLED_FILE="$TEST_ROOT/fluffle.enabled"
    export FLUFFLE_STATE_DIR="$TEST_ROOT/state"
    export FLUFFLE_PYTHONPATH="$TEST_ROOT/pp"
    mkdir -p "$FLUFFLE_RUNTIME_DIR"
    : > "$FLUFFLE_ENABLED_FILE"
    # Stub python: the daemon invocation records whether the socket path was
    # left in place for it, then binds a real listening socket (needs a real python3; the
    # file-level setup() stubs python3 on PATH).
    REAL_PY3="$(PATH=/usr/bin:/usr/local/bin:/bin command -v python3)"
    export REAL_PY3
    stub_cmd venvpython 'case "$*" in *fluffle.daemon*)
  [ -e "$FLUFFLE_RUNTIME_DIR/fluffled.sock" ] && echo "SOCKPATH-PRESENT" >> "$STUB_LOG"
  rm -f "$FLUFFLE_RUNTIME_DIR/fluffled.sock"
  "$REAL_PY3" -c "import socket,sys,time
s=socket.socket(socket.AF_UNIX); s.bind(sys.argv[1]); s.listen(1); time.sleep(5)" "$FLUFFLE_RUNTIME_DIR/fluffled.sock" >/dev/null 2>&1 </dev/null &
  sleep 0.3 ;; esac'
    export FLUFFLE_PYTHON="$STUB_BIN/venvpython"
    FLUFFLE="$PROJECT_ROOT/bin/fluffle"
}

@test "fluffle refuses when disabled" {
    setup_fluffle
    rm "$FLUFFLE_ENABLED_FILE"
    run "$FLUFFLE"
    [ "$status" -eq 1 ]
    [ "$output" = "fluffle is off on this machine: touch ~/.config/fluffle/enabled to turn it on" ]
    [ ! -s "$STUB_LOG" ]
    teardown_env
}

@test "fluffle starts daemon when socket missing" {
    setup_fluffle
    run "$FLUFFLE"
    [ "$status" -eq 0 ]
    [ "$(grep -- '-m fluffle' "$STUB_LOG" | sed -n 1p)" = "venvpython -m fluffle.daemon" ]
    [ "$(grep -- '-m fluffle' "$STUB_LOG" | sed -n 2p)" = "venvpython -m fluffle.workspace" ]
    teardown_env
}

@test "fluffle replaces stale socket" {
    setup_fluffle
    echo stale > "$FLUFFLE_RUNTIME_DIR/fluffled.sock"
    run "$FLUFFLE"
    [ "$status" -eq 0 ]
    # the launcher removes nothing itself: the file is left for the daemon
    grep -q SOCKPATH-PRESENT "$STUB_LOG"
    grep -q -- '-m fluffle.daemon' "$STUB_LOG"
    teardown_env
}

@test "fluffle creates the state and runtime dirs private (0700)" {
    setup_fluffle
    short_home
    unset FLUFFLE_RUNTIME_DIR FLUFFLE_STATE_DIR
    # the stub daemon binds at $FLUFFLE_RUNTIME_DIR; point it at the default
    export FLUFFLE_RUNTIME_DIR_STUB="$HOME/.local/state/fluffle/run"
    stub_cmd venvpython 'case "$*" in *fluffle.daemon*)
  "$REAL_PY3" -c "import socket,sys,time
s=socket.socket(socket.AF_UNIX); s.bind(sys.argv[1]); s.listen(1); time.sleep(5)" "$FLUFFLE_RUNTIME_DIR_STUB/fluffled.sock" >/dev/null 2>&1 </dev/null &
  sleep 0.3 ;; esac'
    run "$FLUFFLE"
    [ "$status" -eq 0 ]
    [ "$(stat -c %a "$HOME/.local/state/fluffle" 2>/dev/null || stat -f %Lp "$HOME/.local/state/fluffle")" = 700 ]
    [ "$(stat -c %a "$HOME/.local/state/fluffle/run" 2>/dev/null || stat -f %Lp "$HOME/.local/state/fluffle/run")" = 700 ]
    teardown_env
}

@test "fluffle exits 1 when its python is missing" {
    setup_fluffle
    export FLUFFLE_PYTHON="$TEST_ROOT/nope/python"
    run "$FLUFFLE"
    [ "$status" -eq 1 ]
    [ "$output" = "fluffle: no python at $TEST_ROOT/nope/python; install fluffle (see the README) or set FLUFFLE_PYTHON" ]
    teardown_env
}

@test "fluffle subcommands run the cli and never start the daemon" {
    setup_fluffle
    rm "$FLUFFLE_ENABLED_FILE"  # works whether fluffle is on or off
    for cmd in status held approve drop send log; do
        : > "$STUB_LOG"
        run "$FLUFFLE" "$cmd" x
        [ "$status" -eq 0 ]
        [ "$(grep -- '-m fluffle' "$STUB_LOG")" = "venvpython -m fluffle.cli $cmd x" ]
    done
    [ ! -e "$FLUFFLE_RUNTIME_DIR/fluffled.sock" ]
    teardown_env
}

@test "fluffle --help reaches the cli" {
    setup_fluffle
    rm "$FLUFFLE_ENABLED_FILE"
    run "$FLUFFLE" --help
    [ "$status" -eq 0 ]
    [ "$(grep -- '-m fluffle' "$STUB_LOG")" = "venvpython -m fluffle.cli --help" ]
    teardown_env
}

@test "fluffle with any other argument goes to the cli, not the daemon" {
    setup_fluffle
    for args in "stauts" "-- status" "status2 x"; do
        : > "$STUB_LOG"
        run "$FLUFFLE" $args
        [ "$(grep -- '-m fluffle' "$STUB_LOG")" = "venvpython -m fluffle.cli $args" ]
    done
    [ ! -e "$FLUFFLE_RUNTIME_DIR/fluffled.sock" ]
    teardown_env
}

@test "fluffle --stop when not running" {
    setup_fluffle
    run "$FLUFFLE" --stop
    [ "$status" -eq 0 ]
    [ "$output" = "fluffled is not running" ]
    teardown_env
}

@test "fluffle --stop works when fluffle is off" {
    setup_fluffle
    rm "$FLUFFLE_ENABLED_FILE"
    run "$FLUFFLE" --stop
    [ "$status" -eq 0 ]
    [ "$output" = "fluffled is not running" ]
    # a listening daemon that exits (removing its socket) on shutdown; the
    # launcher needs a real python to reach it
    export FLUFFLE_PYTHON="$REAL_PY3"
    "$REAL_PY3" -c "import os,socket,sys
p=sys.argv[1]; s=socket.socket(socket.AF_UNIX); s.bind(p); s.listen(4); s.settimeout(10)
while True:
    c,_=s.accept(); line=c.makefile().readline()
    if 'shutdown' in line:
        c.sendall(b'{\"ok\": true}\\n'); os.unlink(p); break
    c.close()" "$FLUFFLE_RUNTIME_DIR/fluffled.sock" > /dev/null 2>&1 3>&- &
    for _ in $(seq 1 30); do [ -S "$FLUFFLE_RUNTIME_DIR/fluffled.sock" ] && break; sleep 0.1; done
    run "$FLUFFLE" --stop
    wait
    [ "$status" -eq 0 ]
    [ "$output" = "fluffled stopped" ]
    teardown_env
}

@test "fluffle --stop shows fluffled's refusal and fails" {
    setup_fluffle
    export FLUFFLE_PYTHON="$REAL_PY3"
    "$REAL_PY3" -c "import socket,sys
p=sys.argv[1]; s=socket.socket(socket.AF_UNIX); s.bind(p); s.listen(4); s.settimeout(10)
while True:
    c,_=s.accept(); line=c.makefile().readline()
    if 'shutdown' in line:
        c.sendall(b'{\"ok\": false, \"error\": \"operator only: no controlling terminal\"}\\n'); break
    c.close()" "$FLUFFLE_RUNTIME_DIR/fluffled.sock" > /dev/null 2>&1 3>&- &
    for _ in $(seq 1 30); do [ -S "$FLUFFLE_RUNTIME_DIR/fluffled.sock" ] && break; sleep 0.1; done
    run "$FLUFFLE" --stop
    wait
    [ "$status" -ne 0 ]
    printf '%s\n' "$output" | grep -qF "fluffle: fluffled refused to stop: operator only: no controlling terminal"
    ! printf '%s\n' "$output" | grep -q "did not stop"
    teardown_env
}

# A pip/uv install: the script sits in the tool venv's bin next to its python, and is reached
# through a symlink (uv puts one on PATH). FLUFFLE_PYTHON unset, so that python is used, with no PYTHONPATH.
installed_layout() {
    INSTALL="$TEST_ROOT/tool/bin"
    mkdir -p "$INSTALL" "$TEST_ROOT/onpath"
    cp "$PROJECT_ROOT/bin/$1" "$INSTALL/$1"
    printf '#!/usr/bin/env bash\necho "toolpython PYTHONPATH=${PYTHONPATH:-unset} $*" >> "$STUB_LOG"\ncat > /dev/null\n' > "$INSTALL/python"
    chmod +x "$INSTALL/python"
    ln -s "$INSTALL/$1" "$TEST_ROOT/onpath/$1"
    unset FLUFFLE_PYTHON FLUFFLE_PYTHONPATH
}

@test "hook: an installed copy runs the python next to it, without PYTHONPATH" {
    installed_layout fluffle-hook
    run bash -c "echo '{\"session_id\":\"s-member\"}' | '$TEST_ROOT/onpath/fluffle-hook' stop"
    [ "$status" -eq 0 ]
    grep -qx 'toolpython PYTHONPATH=unset -m fluffle.hook stop' "$STUB_LOG"
}

@test "fluffle: an installed copy runs the python next to it, without PYTHONPATH" {
    installed_layout fluffle
    run "$TEST_ROOT/onpath/fluffle" status < /dev/null
    [ "$status" -eq 0 ]
    grep -qx 'toolpython PYTHONPATH=unset -m fluffle.cli status' "$STUB_LOG"
}

@test "hook: without FLUFFLE_PYTHON or an installed python, it exits quietly" {
    unset FLUFFLE_PYTHON FLUFFLE_PYTHONPATH
    run bash -c "echo '{\"session_id\":\"s-member\"}' | '$HOOK' stop"
    [ "$status" -eq 0 ]
    [ -z "$output" ]
    [ ! -s "$STUB_LOG" ]
}

# The hook and the launcher run while their files may be rewritten (an editor saving, a sync).
# bash reads a script command by command from its file offset, so an unprotected script can
# execute fragments of the new text (once: "needs: command not found" from a comment).
# A stub jq rewrites the copied script in place, shifted by one line, while the script waits on it.
rewrite_while_running() {
    COPY="$TEST_ROOT/copy/$1"
    mkdir -p "$TEST_ROOT/copy"
    cp "$PROJECT_ROOT/bin/$1" "$COPY"
    stub_cmd jq 'PATH=/usr/bin:/bin python3 - "'"$COPY"'" <<'"'"'PY'"'"'
import sys
p = sys.argv[1]
s = open(p).read()
open(p, "w").write("# a comment that needs; an editor wrote it\n" + s)
PY
echo s-member'
}

@test "hook: rewriting the hook file while it runs does not run stray text" {
    rewrite_while_running fluffle-hook
    run bash -c "echo '{\"session_id\":\"s-member\"}' | bash '$COPY' stop 2>&1"
    [ "$status" -eq 0 ]
    [[ "$output" != *"command not found"* ]] || false
    [[ "$output" != *"syntax error"* ]] || false
    grep -q 'venvpython -m fluffle.hook stop' "$STUB_LOG"
}

@test "hook: a hostile payload reaches python byte for byte and is never run" {
    body='x`touch '"$TEST_ROOT"'/pwned1` $(touch '"$TEST_ROOT"'/pwned2) ; touch '"$TEST_ROOT"'/pwned3 #"'"'"
    payload="$(PATH=/usr/bin:/bin python3 -c 'import json,sys; print(json.dumps({"session_id": "s-member", "last_assistant_message": sys.argv[1]}))' "$body")"
    stub_cmd jq "printf 's-member\n'"
    run bash -c 'printf "%s" "$1" | "$2" stop' _ "$payload" "$HOOK"
    [ "$status" -eq 0 ]
    [ "$(cat "$TEST_ROOT/stdin.log")" = "$payload" ]
    [ ! -e "$TEST_ROOT/pwned1" ]
    [ ! -e "$TEST_ROOT/pwned2" ]
    [ ! -e "$TEST_ROOT/pwned3" ]
}

@test "hook: a hostile session id is matched literally and never run" {
    printf '%s\n' 's-member' > "$FLUFFLE_RUNTIME_DIR/members"
    stub_cmd jq "printf '%s\n' '\$(touch $TEST_ROOT/pwned4)'"
    run bash -c "echo '{}' | '$HOOK' stop"
    [ "$status" -eq 0 ]
    [ ! -e "$TEST_ROOT/pwned4" ]
    ! grep -q venvpython "$STUB_LOG" || false
}

@test "hook and launcher run only from main, called on their last line" {
    # The guarantee behind the rewrite test above, for both scripts: before `main() {` only the
    # shebang and comments; the function closes; the last line calls it and exits.
    for f in fluffle-hook fluffle; do
        script="$PROJECT_ROOT/bin/$f"
        [ "$(tail -n 1 "$script")" = 'main "$@"; exit' ]
        [ "$(tail -n 2 "$script" | head -n 1)" = '}' ]
        top="$(sed -n '1,/^main() {$/p' "$script" | grep -v '^#' | grep -v '^main() {$' | grep -cv '^$' || true)"
        [ "$top" = 0 ]
    done
}

@test "hook: an installed copy is found through a chain of relative symlinks" {
    installed_layout fluffle-hook
    mkdir -p "$TEST_ROOT/a/b"
    ln -s ../../tool/bin/fluffle-hook "$TEST_ROOT/a/b/hop1"
    ln -s b/hop1 "$TEST_ROOT/a/hop2"
    run bash -c "echo '{\"session_id\":\"s-member\"}' | '$TEST_ROOT/a/hop2' stop"
    [ "$status" -eq 0 ]
    grep -qx 'toolpython PYTHONPATH=unset -m fluffle.hook stop' "$STUB_LOG"
}

# The on switch: FLUFFLE_ENABLED_FILE when set; otherwise ~/.config/fluffle/enabled
# (mirrors fluffle.paths.enabled).
@test "hook: the enabled file turns fluffle on" {
    unset FLUFFLE_ENABLED_FILE
    mkdir -p "$HOME/.config/fluffle" && : > "$HOME/.config/fluffle/enabled"
    run bash -c "echo '{\"session_id\":\"s-member\"}' | '$HOOK' stop"
    [ "$status" -eq 0 ]
    grep -q 'venvpython -m fluffle.hook stop' "$STUB_LOG"
}

@test "hook: no enabled file means off" {
    unset FLUFFLE_ENABLED_FILE
    run bash -c "echo '{\"session_id\":\"s-member\"}' | '$HOOK' stop"
    [ "$status" -eq 0 ]
    [ ! -s "$STUB_LOG" ]
}

@test "hook: FLUFFLE_ENABLED_FILE wins over the default files" {
    export FLUFFLE_ENABLED_FILE="$TEST_ROOT/missing"
    mkdir -p "$HOME/.config/fluffle" && : > "$HOME/.config/fluffle/enabled"
    run bash -c "echo '{\"session_id\":\"s-member\"}' | '$HOOK' stop"
    [ "$status" -eq 0 ]
    [ ! -s "$STUB_LOG" ]
}

@test "fluffle: the default enabled file lets it start; without it, it refuses" {
    setup_fluffle
    unset FLUFFLE_ENABLED_FILE
    run "$FLUFFLE" < /dev/null
    [ "$status" -eq 1 ]
    [[ "$output" == *"touch ~/.config/fluffle/enabled"* ]] || false
    mkdir -p "$HOME/.config/fluffle" && : > "$HOME/.config/fluffle/enabled"
    run "$FLUFFLE" < /dev/null
    [[ "$output" != *"fluffle is off"* ]] || false
    teardown_env
}

# ---- held record: permission prompts, written and cleared in the fast path for every session

setup_held() {
    export FLUFFLE_HELD_DIR="$TEST_ROOT/held"
    rm "$FLUFFLE_ENABLED_FILE"  # the held record doesn't depend on fluffle being on
}

# hook EVENT JSON
hook() { run bash -c 'printf "%s" "$1" | "$2" "$3" 2>&1' _ "$2" "$HOOK" "$1"; }

seed_held() {
    mkdir -p "$FLUFFLE_HELD_DIR"
    for sid in "$@"; do printf '1\nmsg\n' > "$FLUFFLE_HELD_DIR/$sid"; done
}

assert_record() {  # SID MESSAGE
    [ "$(wc -l < "$FLUFFLE_HELD_DIR/$1" | tr -d ' ')" = 2 ]
    sed -n 1p "$FLUFFLE_HELD_DIR/$1" | grep -qE '^[0-9]+$'
    [ "$(sed -n 2p "$FLUFFLE_HELD_DIR/$1")" = "$2" ]
}

@test "held: notify permission_prompt writes the record without python" {
    setup_held
    hook notify '{"session_id":"s-1","notification_type":"permission_prompt","message":"Claude needs to use Bash"}'
    [ "$status" -eq 0 ]
    [ -z "$output" ]
    assert_record s-1 "Claude needs to use Bash"
    [ "$(stat -c %a "$FLUFFLE_HELD_DIR" 2>/dev/null || stat -f %Lp "$FLUFFLE_HELD_DIR")" = 700 ]
    [ "$(ls -A "$FLUFFLE_HELD_DIR")" = s-1 ]
    [ "$(grep -c venvpython "$STUB_LOG")" = 0 ]
}

@test "held: notify elicitation_dialog writes the record, a multi-line message on one line" {
    setup_held
    hook notify '{"session_id":"s-1","notification_type":"elicitation_dialog","message":"pick one\nof these"}'
    [ "$status" -eq 0 ]
    assert_record s-1 "pick one of these"
}

@test "held: notify idle_prompt writes nothing, whatever its message says" {
    setup_held
    hook notify '{"session_id":"s-1","notification_type":"idle_prompt","message":"waiting for permission"}'
    [ "$status" -eq 0 ]
    [ ! -e "$FLUFFLE_HELD_DIR" ]
}

@test "held: notify without notification_type falls back to the message" {
    setup_held
    hook notify '{"session_id":"s-1","message":"Claude is waiting for your input"}'
    [ "$status" -eq 0 ]
    [ ! -e "$FLUFFLE_HELD_DIR" ]
    hook notify '{"session_id":"s-1","message":"Claude needs your Permission to use Bash"}'
    [ "$status" -eq 0 ]
    assert_record s-1 "Claude needs your Permission to use Bash"
}

@test "held: the default dir is under HOME" {
    setup_held
    unset FLUFFLE_HELD_DIR
    hook notify '{"session_id":"s-1","notification_type":"permission_prompt","message":"m"}'
    [ -f "$HOME/.local/state/fluffle/held/s-1" ]
}

@test "held: drain, stop and end remove the session's record and leave others" {
    setup_held
    for event in drain stop end; do
        seed_held s-1 s-2
        hook "$event" '{"session_id":"s-1"}'
        [ "$status" -eq 0 ]
        [ ! -e "$FLUFFLE_HELD_DIR/s-1" ]
        [ -e "$FLUFFLE_HELD_DIR/s-2" ]
    done
    [ "$(grep -c venvpython "$STUB_LOG")" = 0 ]
}

@test "held: a member's payload still reaches python after the record is cleared" {
    export FLUFFLE_HELD_DIR="$TEST_ROOT/held"
    seed_held s-member
    hook stop '{"session_id":"s-member"}'
    [ "$status" -eq 0 ]
    [ ! -e "$FLUFFLE_HELD_DIR/s-member" ]
    [ "$(cat "$TEST_ROOT/stdin.log")" = '{"session_id":"s-member"}' ]
}

@test "held: drain with an empty held dir does not run jq" {
    setup_held
    mkdir -p "$FLUFFLE_HELD_DIR"
    stub_cmd jq 'exit 1'
    hook drain '{"session_id":"s-1"}'
    [ "$status" -eq 0 ]
    [ -z "$output" ]
    [ ! -s "$STUB_LOG" ]
}

@test "held: a session id with a slash writes and removes nothing" {
    setup_held
    hook notify '{"session_id":"../x","notification_type":"permission_prompt","message":"m"}'
    [ "$status" -eq 0 ]
    [ ! -e "$TEST_ROOT/x" ]
    [ ! -e "$FLUFFLE_HELD_DIR" ]
    seed_held s-1
    : > "$TEST_ROOT/x"
    for event in drain stop end notify; do
        hook "$event" '{"session_id":"../x","notification_type":"permission_prompt","message":"m"}'
        [ "$status" -eq 0 ]
        [ -e "$TEST_ROOT/x" ]
        [ ! -s "$TEST_ROOT/x" ]
        [ "$(ls -A "$FLUFFLE_HELD_DIR")" = s-1 ]
    done
}

@test "held: without jq, every event exits quietly and touches nothing" {
    setup_held
    seed_held s-1
    mkdir -p "$TEST_ROOT/nojq"
    for tool in bash cat date find mkdir mktemp mv rm; do ln -s "$(command -v "$tool")" "$TEST_ROOT/nojq/$tool"; done
    export FLUFFLE_ENABLED_FILE="$TEST_ROOT/fluffle.enabled"
    : > "$FLUFFLE_ENABLED_FILE"
    for event in notify drain stop end; do
        run bash -c 'export PATH="$4"; printf "%s" "$1" | "$2" "$3" 2>&1' _ \
            '{"session_id":"s-1","notification_type":"permission_prompt","message":"m"}' "$HOOK" "$event" "$TEST_ROOT/nojq"
        [ "$status" -eq 0 ]
        [ -z "$output" ]
    done
    [ "$(cat "$FLUFFLE_HELD_DIR/s-1")" = "$(printf '1\nmsg')" ]
}

@test "held: notify elicitation_url_dialog and agent_needs_input write the record" {
    setup_held
    for type in elicitation_url_dialog agent_needs_input; do
        sid="${type//_/-}"
        hook notify "{\"session_id\":\"$sid\",\"notification_type\":\"$type\",\"message\":\"m\"}"
        [ "$status" -eq 0 ]
        assert_record "$sid" m
    done
}

@test "held: notify auth_success writes nothing" {
    setup_held
    hook notify '{"session_id":"s-1","notification_type":"auth_success","message":"permission granted"}'
    [ "$status" -eq 0 ]
    [ ! -e "$FLUFFLE_HELD_DIR" ]
}

@test "held: a non-ASCII session id writes nothing, under a UTF-8 locale" {
    setup_held
    export LC_ALL=en_US.UTF-8
    hook notify '{"session_id":"é","notification_type":"permission_prompt","message":"m"}'
    [ "$status" -eq 0 ]
    [ -z "$output" ]
    [ ! -e "$FLUFFLE_HELD_DIR" ]
}

@test "held: a drain also removes records and temp files older than 12 hours" {
    setup_held
    seed_held s-1 s-old s-fresh
    : > "$FLUFFLE_HELD_DIR/.tmp.abc123"
    old="$(date -v-13H +%Y%m%d%H%M 2>/dev/null || date -d '13 hours ago' +%Y%m%d%H%M)"
    touch -t "$old" "$FLUFFLE_HELD_DIR/s-old" "$FLUFFLE_HELD_DIR/.tmp.abc123"
    hook drain '{"session_id":"s-1"}'
    [ "$status" -eq 0 ]
    [ -z "$output" ]
    [ "$(ls -A "$FLUFFLE_HELD_DIR")" = s-fresh ]
}

@test "member: notify and end never reach python" {
    export FLUFFLE_HELD_DIR="$TEST_ROOT/held"
    for event in notify end; do
        hook "$event" '{"session_id":"s-member","notification_type":"permission_prompt","message":"m"}'
        [ "$status" -eq 0 ]
    done
    [ ! -s "$STUB_LOG" ]
}

# ---- tmux marking: @claude_state on the session's window, set in the fast path

in_tmux() { export TMUX="/tmp/tmux-fake/default,1,0" TMUX_PANE="%7"; }

marked() {  # the tmux calls expected for one marking: STATE, or nothing to unset
    if [ -n "${1:-}" ]; then
        printf 'set-option -w -t %%7 @claude_state %s\nrefresh-client -S\n' "$1"
    else
        printf 'set-option -wu -t %%7 @claude_state\nrefresh-client -S\n'
    fi
}

@test "tmux: drain sets working without python" {
    in_tmux
    hook drain '{"session_id":"s-1"}'
    [ "$status" -eq 0 ]
    [ -z "$output" ]
    [ "$(cat "$TMUX_LOG")" = "$(marked working)" ]
    [ ! -s "$STUB_LOG" ]
}

@test "tmux: drain for a member marks once, then still hands the payload to python" {
    in_tmux
    hook drain '{"session_id":"s-member"}'
    [ "$status" -eq 0 ]
    [ "$(cat "$TMUX_LOG")" = "$(marked working)" ]
    grep -q -- '-m fluffle.hook drain' "$STUB_LOG"
    [ "$(cat "$TEST_ROOT/stdin.log")" = '{"session_id":"s-member"}' ]
}

@test "tmux: shell sets shell without python, member or not" {
    in_tmux
    for sid in s-1 s-member; do
        : > "$TMUX_LOG"
        hook shell "{\"session_id\":\"$sid\",\"tool_name\":\"Bash\"}"
        [ "$status" -eq 0 ]
        [ -z "$output" ]
        [ "$(cat "$TMUX_LOG")" = "$(marked shell)" ]
    done
    [ ! -s "$STUB_LOG" ]
}

@test "tmux: a permission notify sets held without python" {
    in_tmux
    export FLUFFLE_HELD_DIR="$TEST_ROOT/held"
    hook notify '{"session_id":"s-member","notification_type":"permission_prompt","message":"m"}'
    [ "$status" -eq 0 ]
    [ "$(cat "$TMUX_LOG")" = "$(marked held)" ]
    assert_record s-member m
    [ ! -s "$STUB_LOG" ]
}

@test "tmux: an idle notify leaves the option alone" {
    in_tmux
    export FLUFFLE_HELD_DIR="$TEST_ROOT/held"
    hook notify '{"session_id":"s-1","notification_type":"idle_prompt","message":"Claude is waiting for your input"}'
    [ "$status" -eq 0 ]
    [ ! -e "$TMUX_LOG" ]
    [ ! -s "$STUB_LOG" ]
}

@test "tmux: end unsets the option without python" {
    in_tmux
    hook end '{"session_id":"s-member"}'
    [ "$status" -eq 0 ]
    [ "$(cat "$TMUX_LOG")" = "$(marked)" ]
    [ ! -s "$STUB_LOG" ]
}

@test "tmux: outside tmux nothing calls tmux" {
    export FLUFFLE_HELD_DIR="$TEST_ROOT/held"
    for sid in s-1 s-member; do
        for event in drain shell notify end stop; do
            hook "$event" "{\"session_id\":\"$sid\",\"notification_type\":\"permission_prompt\",\"message\":\"m\"}"
            [ "$status" -eq 0 ]
        done
    done
    # TMUX without TMUX_PANE (or the reverse) is not inside tmux either
    export TMUX="/tmp/tmux-fake/default,1,0"
    hook drain '{"session_id":"s-1"}'
    unset TMUX
    export TMUX_PANE="%7"
    hook drain '{"session_id":"s-1"}'
    [ ! -e "$TMUX_LOG" ]
    # only a member's stop reached python: no mark run outside tmux
    [ "$(grep -c -- '-m fluffle.hook mark' "$STUB_LOG")" = 0 ]
}

@test "tmux: stop for a non-member in tmux runs python mark with the payload" {
    in_tmux
    payload='{"session_id":"s-1","transcript_path":"/x/s-1.jsonl"}'
    hook stop "$payload"
    [ "$status" -eq 0 ]
    [ "$(grep -- '-m fluffle.hook' "$STUB_LOG")" = 'venvpython -m fluffle.hook mark' ]
    [ "$(cat "$TEST_ROOT/stdin.log")" = "$payload" ]
    [ ! -e "$TMUX_LOG" ]  # python marks on stop, not bash
}

@test "tmux: stop runs python mark whatever keeps the session out of fluffle" {
    in_tmux
    rm "$FLUFFLE_ENABLED_FILE"
    hook stop '{"session_id":"s-member"}'
    [ "$(grep -- '-m fluffle.hook' "$STUB_LOG")" = 'venvpython -m fluffle.hook mark' ]
    : > "$FLUFFLE_ENABLED_FILE"
    rm "$FLUFFLE_RUNTIME_DIR/fluffled.sock"
    : > "$STUB_LOG"
    hook stop '{"session_id":"s-member"}'
    [ "$(grep -- '-m fluffle.hook' "$STUB_LOG")" = 'venvpython -m fluffle.hook mark' ]
}

@test "tmux: stop for a member runs python stop" {
    in_tmux
    hook stop '{"session_id":"s-member"}'
    [ "$status" -eq 0 ]
    [ "$(grep -- '-m fluffle.hook' "$STUB_LOG")" = 'venvpython -m fluffle.hook stop' ]
    [ "$(cat "$TEST_ROOT/stdin.log")" = '{"session_id":"s-member"}' ]
}

@test "tmux: stop reads the payload once, after the held record took it" {
    in_tmux
    export FLUFFLE_HELD_DIR="$TEST_ROOT/held"
    seed_held s-1
    hook stop '{"session_id":"s-1"}'
    [ "$status" -eq 0 ]
    [ ! -e "$FLUFFLE_HELD_DIR/s-1" ]
    [ "$(cat "$TEST_ROOT/stdin.log")" = '{"session_id":"s-1"}' ]
}

@test "tmux: a failing tmux is ignored" {
    in_tmux
    fake_tmux 'echo "no server running" >&2; exit 1'
    for event in drain shell end; do
        hook "$event" '{"session_id":"s-1"}'
        [ "$status" -eq 0 ]
        [ -z "$output" ]
    done
}

@test "tmux: shell for a session outside fluffle, without jq, still marks and never reads the held dir" {
    in_tmux
    export FLUFFLE_HELD_DIR="$TEST_ROOT/held"
    seed_held s-1
    stub_cmd jq 'exit 1'
    hook shell '{"session_id":"s-1"}'
    [ "$status" -eq 0 ]
    [ "$(cat "$TMUX_LOG")" = "$(marked shell)" ]
    [ -e "$FLUFFLE_HELD_DIR/s-1" ]
    [ ! -s "$STUB_LOG" ]
}
