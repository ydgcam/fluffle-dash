#!/usr/bin/env bats
# Where ticket-profile and wt-serve look for their machine-local config: the env var, else ~/.config/tk/...,
# else the older ~/.config/claude-env/... when only that one exists.

load helpers

setup() {
    setup_env
    unset TICKET_PROFILES_DIR WT_SERVE_CONF_DIR
    TP="$PROJECT_ROOT/bin/ticket-profile"
    WS="$PROJECT_ROOT/bin/wt-serve"
}

teardown() {
    teardown_env
}

profile() {
    mkdir -p "$1"
    printf -- '---\ntracker: github\n---\n' > "$1/$2.md"
}

@test "ticket-profile: new dir by default" {
    profile "$HOME/.config/tk/profiles" newp
    run "$TP" list
    [ "$status" -eq 0 ]
    [ "$output" = "newp" ]
}

@test "ticket-profile: the older dir when only it exists" {
    profile "$HOME/.config/claude-env/ticket-profiles" oldp
    run "$TP" list
    [ "$status" -eq 0 ]
    [ "$output" = "oldp" ]
}

@test "ticket-profile: the new dir wins when both exist" {
    profile "$HOME/.config/claude-env/ticket-profiles" oldp
    profile "$HOME/.config/tk/profiles" newp
    run "$TP" list
    [ "$output" = "newp" ]
}

@test "ticket-profile: TICKET_PROFILES_DIR wins" {
    profile "$HOME/.config/tk/profiles" newp
    profile "$TEST_ROOT/elsewhere" envp
    TICKET_PROFILES_DIR="$TEST_ROOT/elsewhere" run "$TP" list
    [ "$output" = "envp" ]
}

@test "wt-serve: conf dir order is env, new, then older" {
    run "$WS" conf app
    [ "$status" -eq 3 ] && [[ "$output" == *"$HOME/.config/tk/wt-serve/app.conf"* ]] || false
    mkdir -p "$HOME/.config/claude-env/wt-serve"
    run "$WS" conf app
    [[ "$output" == *"$HOME/.config/claude-env/wt-serve/app.conf"* ]] || false
    mkdir -p "$HOME/.config/tk/wt-serve"
    run "$WS" conf app
    [[ "$output" == *"$HOME/.config/tk/wt-serve/app.conf"* ]] || false
    WT_SERVE_CONF_DIR="$TEST_ROOT/c" run "$WS" conf app
    [[ "$output" == *"$TEST_ROOT/c/app.conf"* ]] || false
}

@test "wt-serve: usage still prints the whole header" {
    run "$WS"
    [[ "$output" == *"Runs of one service are serialized by a lock."* ]] || false
    [[ "$output" != *"set -euo"* ]] || false
}
