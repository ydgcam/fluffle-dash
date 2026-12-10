#!/usr/bin/env bats

load helpers

setup() {
    setup_env
    PU="$PROJECT_ROOT/bin/pr-url"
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

@test "parses a github PR url" {
    run "$PU" parse "https://github.com/me/thing/pull/42"
    [ "$status" -eq 0 ]
    [ "$output" = "$(printf 'host=github\nowner=me\nrepo=thing\nnumber=42\nurl=https://github.com/me/thing/pull/42\nremote=github.com/me/thing')" ]
}

@test "parses a bitbucket PR url" {
    run "$PU" parse "https://bitbucket.org/team-x/some.repo/pull-requests/7"
    [ "$status" -eq 0 ]
    [ "$output" = "$(printf 'host=bitbucket\nowner=team-x\nrepo=some.repo\nnumber=7\nurl=https://bitbucket.org/team-x/some.repo/pull-requests/7\nremote=bitbucket.org/team-x/some.repo')" ]
}

@test "canonicalizes tabs, trailing slashes, queries and fragments" {
    local u
    for u in "https://github.com/me/thing/pull/42/files" "https://github.com/me/thing/pull/42/" \
        "https://github.com/me/thing/pull/42?w=1" "https://github.com/me/thing/pull/42#discussion_r1" \
        "https://github.com/me/thing/pull/42/commits/abc123" "https://github.com/me/thing/pull/42/files?w=1"; do
        run "$PU" parse "$u"
        [ "$status" -eq 0 ]
        [[ "$output" == *"url=https://github.com/me/thing/pull/42"$'\n'* ]] || { echo "$u: $output"; false; }
    done
    run "$PU" parse "https://bitbucket.org/ws/app/pull-requests/7/diff"
    [[ "$output" == *"url=https://bitbucket.org/ws/app/pull-requests/7"$'\n'* ]]
}

@test "rejects urls that are not a PR browse url" {
    local u
    for u in "" "github.com/me/thing/pull/42" "http://github.com/me/thing/pull/42" \
        "https://github.com/me/thing/issues/42" "https://github.com/me/thing/pull/abc" \
        "https://evil.example/github.com/me/thing/pull/42" "https://github.com.evil.example/me/thing/pull/42" \
        "https://github.com/me/../pull/42" "https://github.com/me/thing/pull/42;rm -rf ~" \
        'https://github.com/me/thi$(id)ng/pull/42' "https://bitbucket.org/ws/app/pull/7" \
        "https://github.com/me/thing/pull/0" "https://github.com/me/thing/pull/42 extra"; do
        run "$PU" parse "$u"
        [ "$status" -eq 64 ] || { echo "accepted: $u"; false; }
        [[ "$output" == "not a PR url"* ]] || { echo "$u: $output"; false; }
    done
}

@test "find-clone matches origin in any url form, case-insensitive, without .git" {
    repo_with_remote "$HOME/code/thing" "git@github.com:me/thing.git"
    repo_with_remote "$HOME/code/nested/deep/Thing2" "https://github.com/Me/Thing"
    repo_with_remote "$HOME/code/other" "git@github.com:me/thing-other.git"
    run "$PU" find-clone "https://github.com/me/thing/pull/1" "$HOME/code"
    [ "$status" -eq 0 ]
    [ "$output" = "$HOME/code/nested/deep/Thing2"$'\n'"$HOME/code/thing" ]
}

@test "find-clone matches a folder named differently from the slug" {
    repo_with_remote "$HOME/build/services/app-folder" "ssh://git@bitbucket.org/ws/app-slug.git"
    repo_with_remote "$HOME/build/services/user@x" "https://someone@bitbucket.org/ws/app-slug-2.git"
    run "$PU" find-clone "https://bitbucket.org/ws/app-slug/pull-requests/9" "$HOME/build"
    [ "$status" -eq 0 ]
    [ "$output" = "$HOME/build/services/app-folder" ]
    run "$PU" find-clone "https://bitbucket.org/ws/app-slug-2/pull-requests/9" "$HOME/build"
    [ "$output" = "$HOME/build/services/user@x" ]
}

@test "find-clone expands ~ in roots, takes several, and skips missing ones" {
    repo_with_remote "$HOME/personal/thing" "git@github.com:me/thing.git"
    run "$PU" find-clone "https://github.com/me/thing/pull/1" "~/nope" "~/personal"
    [ "$status" -eq 0 ]
    [ "$output" = "$HOME/personal/thing" ]
}

@test "find-clone ignores worktrees and other hosts" {
    repo_with_remote "$HOME/code/thing" "git@github.com:me/thing.git"
    git -C "$HOME/code/thing" commit -q --allow-empty -m init
    git -C "$HOME/code/thing" worktree add -q "$HOME/code/thing-wt"
    repo_with_remote "$HOME/code/mirror" "git@gitlab.com:me/thing.git"
    run "$PU" find-clone "https://github.com/me/thing/pull/1" "$HOME/code"
    [ "$output" = "$HOME/code/thing" ]
}

@test "find-clone exits 1 with nothing when no clone matches" {
    mkdir -p "$HOME/code"
    run "$PU" find-clone "https://github.com/me/thing/pull/1" "$HOME/code"
    [ "$status" -eq 1 ]
    [ -z "$output" ]
}

@test "find-clone rejects a bad url" {
    run "$PU" find-clone "https://github.com/me/thing/issues/1" "$HOME"
    [ "$status" -eq 64 ]
}
