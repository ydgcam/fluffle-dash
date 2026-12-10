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

@test "fluffle exits 1 when the python venv is missing" {
    setup_fluffle
    export FLUFFLE_PYTHON="$TEST_ROOT/nope/python"
    run "$FLUFFLE"
    [ "$status" -eq 1 ]
    [ "$output" = "fluffle: python venv not found at $TEST_ROOT/nope/python; run setup" ]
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

@test "hook: without FLUFFLE_PYTHON or an installed python, claude-env's venv is used" {
    unset FLUFFLE_PYTHON FLUFFLE_PYTHONPATH
    mkdir -p "$HOME/bin/scripts/env/bin"
    printf '#!/usr/bin/env bash\necho "envpython PYTHONPATH=${PYTHONPATH:-unset} $*" >> "$STUB_LOG"\ncat > /dev/null\n' > "$HOME/bin/scripts/env/bin/python"
    chmod +x "$HOME/bin/scripts/env/bin/python"
    run bash -c "echo '{\"session_id\":\"s-member\"}' | '$HOOK' stop"
    [ "$status" -eq 0 ]
    grep -qx "envpython PYTHONPATH=$HOME/bin/scripts -m fluffle.hook stop" "$STUB_LOG"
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

# The on switch: FLUFFLE_ENABLED_FILE when set; otherwise ~/.config/fluffle/enabled, or the older
# ~/.config/claude-env/fluffle.enabled (mirrors fluffle.paths.enabled).
@test "hook: the new enabled file turns fluffle on" {
    unset FLUFFLE_ENABLED_FILE
    mkdir -p "$HOME/.config/fluffle" && : > "$HOME/.config/fluffle/enabled"
    run bash -c "echo '{\"session_id\":\"s-member\"}' | '$HOOK' stop"
    [ "$status" -eq 0 ]
    grep -q 'venvpython -m fluffle.hook stop' "$STUB_LOG"
}

@test "hook: the older claude-env enabled file still turns fluffle on" {
    unset FLUFFLE_ENABLED_FILE
    mkdir -p "$HOME/.config/claude-env" && : > "$HOME/.config/claude-env/fluffle.enabled"
    run bash -c "echo '{\"session_id\":\"s-member\"}' | '$HOOK' stop"
    [ "$status" -eq 0 ]
    grep -q 'venvpython -m fluffle.hook stop' "$STUB_LOG"
}

@test "hook: neither enabled file means off" {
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

@test "fluffle: either default enabled file lets it start; neither refuses" {
    setup_fluffle
    unset FLUFFLE_ENABLED_FILE
    run "$FLUFFLE" < /dev/null
    [ "$status" -eq 1 ]
    [[ "$output" == *"touch ~/.config/fluffle/enabled"* ]] || false
    mkdir -p "$HOME/.config/claude-env" && : > "$HOME/.config/claude-env/fluffle.enabled"
    run "$FLUFFLE" < /dev/null
    [[ "$output" != *"fluffle is off"* ]] || false
    rm "$HOME/.config/claude-env/fluffle.enabled"
    mkdir -p "$HOME/.config/fluffle" && : > "$HOME/.config/fluffle/enabled"
    run "$FLUFFLE" < /dev/null
    [[ "$output" != *"fluffle is off"* ]] || false
    teardown_env
}
