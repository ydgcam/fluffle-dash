# Shared bats helpers for fluffle's shell tests. Every test gets a temp HOME and a stub bin dir.

PROJECT_ROOT="$(cd "$BATS_TEST_DIRNAME/.." && pwd)"

setup_env() {
    TEST_ROOT="$(mktemp -d)"
    export TEST_ROOT
    export HOME="$TEST_ROOT/home"
    mkdir -p "$HOME"
    export STUB_BIN="$TEST_ROOT/stubbin"
    mkdir -p "$STUB_BIN"
    export PATH="$STUB_BIN:$PATH"
    export STUB_LOG="$TEST_ROOT/stub.log"
    : > "$STUB_LOG"
    export GIT_CONFIG_GLOBAL="$TEST_ROOT/gitconfig"
    git config --global user.name "Test Person"
    git config --global user.email "test@example.invalid"
    git config --global init.defaultBranch main
    unset EDITOR
}

teardown_env() {
    cd /
    rm -rf "$TEST_ROOT"
}

# Writes an executable stub that logs "name args" to $STUB_LOG, then runs the optional body.
stub_cmd() {
    local name="$1"
    local body="${2:-}"
    printf '#!/usr/bin/env bash\necho "%s $*" >> "$STUB_LOG"\n%s\n' "$name" "$body" > "$STUB_BIN/$name"
    chmod +x "$STUB_BIN/$name"
}
