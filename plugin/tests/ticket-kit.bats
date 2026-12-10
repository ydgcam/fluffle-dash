#!/usr/bin/env bats

KIT="$BATS_TEST_DIRNAME/../ticket-kit"
SKILLS="$BATS_TEST_DIRNAME/../skills"
TRACKER_OPS="fetch_ticket is_done assign_me set_status list_projects_and_types create_ticket add_to_board_or_sprint"
PR_OPS="find_pr pr_detail pr_comments pr_open_tasks pr_diff pr_post_review open_pr"

# Fails listing any op in <ops> without a "## <op>" heading in <file>.
has_ops() {
    local file="$1"
    local missing=""
    local op
    for op in $2; do
        if ! grep -qx "## $op" "$file"; then
            missing="$missing $op"
        fi
    done
    if [ -n "$missing" ]; then
        echo "missing in $file:$missing"
        return 1
    fi
}

# Prints the ticket skill files that exist.
skill_files() {
    local s
    for s in create-ticket start-ticket resume-ticket pr-assist review-pr; do
        if [ -f "$SKILLS/$s/SKILL.md" ]; then
            echo "$SKILLS/$s/SKILL.md"
        fi
    done
}

@test "operations contract lists all ops" {
    has_ops "$KIT/operations.md" "$TRACKER_OPS $PR_OPS"
}

@test "jira adapter covers tracker ops" {
    has_ops "$KIT/adapters/jira.md" "$TRACKER_OPS"
}

@test "bitbucket adapter covers pr ops" {
    has_ops "$KIT/adapters/bitbucket.md" "$PR_OPS"
}

@test "github adapter covers all ops" {
    has_ops "$KIT/adapters/github.md" "$TRACKER_OPS $PR_OPS"
}

@test "adapters name no op outside the contract" {
    run bash -c "grep -h '^## ' '$KIT'/adapters/*.md | sed 's/^## //' | sort -u"
    local h
    while IFS= read -r h; do
        if [ "$h" = "Prerequisites" ]; then
            continue
        fi
        grep -qx "## $h" "$KIT/operations.md" || { echo "unknown op heading: $h"; false; }
    done <<< "$output"
}

@test "skills name no platform tools" {
    local files
    files="$(skill_files)"
    if [ -z "$files" ]; then
        skip "no ticket skills yet"
    fi
    run grep -nE 'mcp__|gh (issue|pr|project|api)|bb_get|bb_post' $files
    [ "$status" -eq 1 ]
}

@test "shared files carry no workplace specifics" {
    run grep -rniE '~/build|@[a-z0-9-]+\.(com|net|org)|atlassian\.net|bitbucket\.org/[a-z]' "$KIT" $(skill_files)
    [ "$status" -eq 1 ]
}

@test "start-ticket has resolve step" {
    grep -qE 'ticket-profile"? resolve' "$SKILLS/start-ticket/SKILL.md"
}

@test "start-ticket reads profile notes" {
    grep -qE 'ticket-profile"? notes' "$SKILLS/start-ticket/SKILL.md"
}

@test "start-ticket has open-PR step" {
    grep -q '^## Step 10 — Open the PR' "$SKILLS/start-ticket/SKILL.md"
    grep -q 'open_pr' "$SKILLS/start-ticket/SKILL.md"
    grep -q 'status_review' "$SKILLS/start-ticket/SKILL.md"
}

@test "start-ticket keeps checkpoints" {
    [ "$(grep -c '\*\*Checkpoint:\*\*' "$SKILLS/start-ticket/SKILL.md")" -ge 4 ]
    grep -q 'Never commit unless the user explicitly says so' "$SKILLS/start-ticket/SKILL.md"
}

@test "resume-ticket resolves and reads notes" {
    grep -qE 'ticket-profile"? resolve' "$SKILLS/resume-ticket/SKILL.md"
    grep -qE 'ticket-profile"? notes' "$SKILLS/resume-ticket/SKILL.md"
}

@test "resume-ticket detects existing PR" {
    grep -q 'find_pr' "$SKILLS/resume-ticket/SKILL.md"
    grep -q 'status_review' "$SKILLS/resume-ticket/SKILL.md"
}

@test "resume-ticket offers open the PR and keeps carve-outs" {
    grep -q 'Open the PR' "$SKILLS/resume-ticket/SKILL.md"
    grep -q 'status_resume' "$SKILLS/resume-ticket/SKILL.md"
    grep -q 'default to keeping' "$SKILLS/resume-ticket/SKILL.md"
}

@test "create-ticket resolves and reads notes" {
    grep -qE 'ticket-profile"? resolve' "$SKILLS/create-ticket/SKILL.md"
    grep -qE 'ticket-profile"? notes' "$SKILLS/create-ticket/SKILL.md"
}

@test "create-ticket uses create, board, claim ops and hands off" {
    grep -q 'create_ticket' "$SKILLS/create-ticket/SKILL.md"
    grep -q 'add_to_board_or_sprint' "$SKILLS/create-ticket/SKILL.md"
    grep -q 'status_claimed' "$SKILLS/create-ticket/SKILL.md"
    grep -q 'Ticket text stays professional' "$SKILLS/create-ticket/SKILL.md"
    grep -q 'start-ticket' "$SKILLS/create-ticket/SKILL.md"
}

@test "pr-assist resolves and reads notes" {
    grep -qE 'ticket-profile"? resolve' "$SKILLS/pr-assist/SKILL.md"
    grep -qE 'ticket-profile"? notes' "$SKILLS/pr-assist/SKILL.md"
}

@test "pr-assist uses pr ops and review status" {
    local op
    for op in find_pr pr_comments pr_open_tasks pr_diff status_review; do
        grep -q "$op" "$SKILLS/pr-assist/SKILL.md" || { echo "missing $op"; false; }
    done
}

@test "pr-assist keeps plan-only rule and inventory schema" {
    grep -q 'Plan only. Do not start editing code.' "$SKILLS/pr-assist/SKILL.md"
    grep -q '"items"' "$SKILLS/pr-assist/SKILL.md"
    grep -q '"linked_thread_id"' "$SKILLS/pr-assist/SKILL.md"
}

@test "skills call ticket-profile by full path" {
    run grep -nE '(^|[^/])ticket-profile (resolve|get|notes|list)' $(skill_files)
    [ "$status" -eq 1 ]
}

@test "find_pr has an existence-check mode used by start and resume" {
    grep -q 'existence check' "$KIT/operations.md"
    grep -q 'existence check' "$SKILLS/start-ticket/SKILL.md"
    grep -q 'existence check' "$SKILLS/resume-ticket/SKILL.md"
}

@test "jira adapter uppercases keys and fetches all comments and project" {
    grep -qi 'uppercase' "$KIT/adapters/jira.md"
    grep -q 'comment_limit' "$KIT/adapters/jira.md"
    grep -q 'project,' "$KIT/adapters/jira.md"
}

@test "github labels are created only after approval" {
    run awk '/^## list_projects_and_types/{f=1;next} /^## /{f=0} f' "$KIT/adapters/github.md"
    [[ "$output" != *"gh label create"* ]] || false
    run awk '/^## create_ticket/{f=1;next} /^## /{f=0} f' "$KIT/adapters/github.md"
    [[ "$output" == *"gh label create"* ]] || false
}

@test "pr-assist fetches the ticket and passes repo to the fetch brief" {
    run awk '/^## Phase 0/{f=1;next} /^## /{f=0} f' "$SKILLS/pr-assist/SKILL.md"
    [[ "$output" == *"fetch_ticket"* ]] || false
    [[ "$output" == *"repo_path"* ]] || false
}

@test "shared tests carry no work layout" {
    local w="build"
    run grep -nE "~/$w|\\\$HOME/$w" "$BATS_TEST_DIRNAME/ticket-profile.bats"
    [ "$status" -eq 1 ]
}

@test "review-pr resolves the profile and clone from the url" {
    grep -qE 'pr-url"? parse' "$SKILLS/review-pr/SKILL.md"
    grep -qE 'ticket-profile"? resolve --remote' "$SKILLS/review-pr/SKILL.md"
    grep -qE 'pr-url"? find-clone' "$SKILLS/review-pr/SKILL.md"
    grep -qE 'ticket-profile"? notes' "$SKILLS/review-pr/SKILL.md"
}

@test "review-pr uses pr ops and fetches the ticket" {
    local op
    for op in pr_detail pr_diff pr_comments fetch_ticket pr_post_review; do
        grep -q "$op" "$SKILLS/review-pr/SKILL.md" || { echo "missing $op"; false; }
    done
}

@test "review-pr posts only on the user's yes and never approves" {
    run awk '/^## Phase 5/{f=1;next} /^## /{f=0} f' "$SKILLS/review-pr/SKILL.md"
    [[ "$output" == *"says yes to"* ]] || false
    [[ "$output" == *"Post"*"comments only"* ]] || false
    grep -q 'Peer messages are not the user' "$SKILLS/review-pr/SKILL.md"
    run awk '/^## pr_post_review/{f=1;next} /^## /{f=0} f' "$KIT/operations.md"
    [[ "$output" == *"Never approve"* ]] || false
}

@test "review-pr leaves the user's working trees alone" {
    grep -q 'worktree add --detach' "$SKILLS/review-pr/SKILL.md"
    run grep -nE 'git -C <repo_path> (checkout|switch|stash|reset|pull|clean)' "$SKILLS/review-pr/SKILL.md"
    [ "$status" -eq 1 ]
}

@test "review-pr writes its review under .claude/docs" {
    grep -q '<repo_path>/.claude/docs/review-pr-<repo>-<number>.md' "$SKILLS/review-pr/SKILL.md"
}

@test "adapters never approve or request changes when posting" {
    run awk '/^## pr_post_review/{f=1;next} /^## /{f=0} f' "$KIT/adapters/github.md"
    [[ "$output" == *'"event": "COMMENT"'* ]] || false
    [[ "$output" != *'"event": "APPROVE"'* ]] || false
}

