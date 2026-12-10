#!/usr/bin/env bats

load helpers

setup() {
    setup_env
    export TICKET_PROFILES_DIR="$HOME/.config/claude-env/ticket-profiles"
    mkdir -p "$TICKET_PROFILES_DIR"
    cat > "$TICKET_PROFILES_DIR/work.md" <<'P'
---
tracker: jira
pr_host: bitbucket
match_paths: ~/work/*
match_remotes:
ticket_pattern: ^[A-Z][A-Z0-9]+-[0-9]+$
base_branch: master
status_resume:
---
# Notes
Use the prefix hints.
P
    cat > "$TICKET_PROFILES_DIR/personal.md" <<'P'
---
tracker: github
pr_host: github
match_paths:
match_remotes: github\.com[:/]me/
ticket_pattern: ^(#[0-9]+|[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+#[0-9]+)$
base_branch: main
---
P
    TP="$PROJECT_ROOT/bin/ticket-profile"
}

teardown() {
    teardown_env
}

# Creates a git repo at <dir> with origin <url>.
repo_with_remote() {
    mkdir -p "$1"
    git -C "$1" init -q
    git -C "$1" remote add origin "$2"
}

@test "resolves by path" {
    mkdir -p "$HOME/work/services/app"
    run "$TP" resolve --dir "$HOME/work/services/app"
    [ "$status" -eq 0 ]
    [ "$output" = "PROFILE work $TICKET_PROFILES_DIR/work.md" ]
}

@test "resolves by remote" {
    repo_with_remote "$HOME/code/thing" "git@github.com:me/thing.git"
    run "$TP" resolve --dir "$HOME/code/thing"
    [ "$status" -eq 0 ]
    [ "$output" = "PROFILE personal $TICKET_PROFILES_DIR/personal.md" ]
}

@test "resolves by remote from a subdirectory" {
    repo_with_remote "$HOME/code/thing" "https://github.com/me/thing.git"
    mkdir -p "$HOME/code/thing/src/deep"
    run "$TP" resolve --dir "$HOME/code/thing/src/deep"
    [ "$output" = "PROFILE personal $TICKET_PROFILES_DIR/personal.md" ]
}

@test "ambiguous when both match" {
    repo_with_remote "$HOME/work/mine" "git@github.com:me/mine.git"
    run "$TP" resolve --dir "$HOME/work/mine"
    [ "$status" -eq 2 ]
    [ "$output" = "AMBIGUOUS personal work" ]
}

@test "ticket fallback outside repo" {
    run "$TP" resolve --dir "$HOME" --ticket ABC-12
    [ "$output" = "PROFILE work $TICKET_PROFILES_DIR/work.md" ]
    run "$TP" resolve --dir "$HOME" --ticket me/x#3
    [ "$output" = "PROFILE personal $TICKET_PROFILES_DIR/personal.md" ]
    run "$TP" resolve --dir "$HOME" --ticket '#3'
    [ "$output" = "PROFILE personal $TICKET_PROFILES_DIR/personal.md" ]
}

@test "jira key case-insensitive" {
    run "$TP" resolve --dir "$HOME" --ticket abc-12
    [ "$output" = "PROFILE work $TICKET_PROFILES_DIR/work.md" ]
}

@test "none" {
    run "$TP" resolve --dir "$HOME" --ticket nope
    [ "$status" -eq 1 ]
    [ "$output" = "NONE" ]
}

@test "get and notes" {
    [ "$("$TP" get work base_branch)" = "master" ]
    [ "$("$TP" get work status_resume)" = "" ]
    [ "$("$TP" get personal ticket_pattern)" = '^(#[0-9]+|[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+#[0-9]+)$' ]
    run "$TP" notes work
    [[ "$output" == *"Use the prefix hints."* ]] || false
    [[ "$output" != *"tracker:"* ]] || false
}

@test "list" {
    run "$TP" list
    [ "$output" = $'personal\nwork' ]
}

@test "missing profile" {
    run "$TP" get ghost x
    [ "$status" -eq 1 ]
}

@test "ticket pattern overrides a mismatched repo profile" {
    repo_with_remote "$HOME/code/thing" "git@github.com:me/thing.git"
    run "$TP" resolve --dir "$HOME/code/thing" --ticket ABC-12
    [ "$output" = "PROFILE work $TICKET_PROFILES_DIR/work.md" ]
    run "$TP" resolve --dir "$HOME/code/thing" --ticket '#4'
    [ "$output" = "PROFILE personal $TICKET_PROFILES_DIR/personal.md" ]
}

@test "--remote resolves from a PR url instead of the current repo" {
    repo_with_remote "$HOME/work/mine" "git@github.com:someone-else/mine.git"
    cd "$HOME/work/mine"
    run "$TP" resolve --remote "https://github.com/me/thing/pull/3"
    [ "$status" -eq 0 ]
    [ "$output" = "PROFILE personal $TICKET_PROFILES_DIR/personal.md" ]
}

@test "--remote skips path matching" {
    mkdir -p "$HOME/work/app"
    run "$TP" resolve --remote "https://github.com/nobody/x/pull/1" --dir "$HOME/work/app"
    [ "$status" -eq 1 ]
    [ "$output" = "NONE" ]
}

@test "--remote matches a bitbucket browse url" {
    cat > "$TICKET_PROFILES_DIR/bb.md" <<'P'
---
pr_host: bitbucket
match_remotes: bitbucket\.org[:/]ws/
---
P
    run "$TP" resolve --remote "https://bitbucket.org/ws/app/pull-requests/7"
    [ "$output" = "PROFILE bb $TICKET_PROFILES_DIR/bb.md" ]
}
