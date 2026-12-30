#!/usr/bin/env bats

# glance reads the `▸ tk …` lines the flow skills print, so the skill text has to spell them exactly.

load helpers

FLOW_SKILLS="start-ticket resume-ticket create-ticket pr-assist review-pr"

# The characters outside ASCII are matched as fixed bytes, which behaves the same with BSD and GNU grep.
setup() {
    export LC_ALL=C
}

skill_file() {
    echo "$PROJECT_ROOT/skills/$1/SKILL.md"
}

crumbs() {
    grep -o '▸ tk [^`]*' "$(skill_file "$1")"
}

# The skills whose breadcrumbs <skill> may name: its own, plus the flow it hands over to.
allowed_names() {
    case "$1" in
        resume-ticket | create-ticket) echo "($1|start-ticket)" ;;
        *) echo "$1" ;;
    esac
}

steps_of() {
    case "$1" in
        start-ticket) printf '%s\n' "0 profile" "1 fetch" "2 codebase" "3 workspace" "4 branch" "5 investigate" \
            "5a path" "6 spec" "7 plan" "8 execute" "6b bugfix" "9 review" "10 pr" ;;
        resume-ticket) printf '%s\n' "0 profile" "1 fetch" "2 codebase" "3 branch" "4 workspace" "5 status" ;;
        create-ticket) printf '%s\n' "1 profile" "2 project" "3 draft" "4 create" "5 handoff" ;;
        pr-assist) printf '%s\n' "0 profile" "1 inventory" "1b workspace" "2 analysis" "3 plan" "4 summary" ;;
        review-pr) printf '%s\n' "0 resolve" "1 fetch" "2 review" "3 verify" "4 summary" "5 posting" ;;
    esac
}

@test "every breadcrumb is well formed and names an allowed skill" {
    local skill line names
    for skill in $FLOW_SKILLS; do
        names="$(allowed_names "$skill")"
        [ -n "$(crumbs "$skill")" ] || { echo "$skill: no breadcrumbs"; false; }
        while IFS= read -r line; do
            # The guard rail spells the step form with placeholders.
            [ "$line" = "▸ tk $skill · <id> <label>" ] && continue
            echo "$line" | grep -qE "^▸ tk $names · ((held · .+)|done|[0-9][0-9a-z.]* .+)\$" ||
                { echo "$skill: bad breadcrumb: $line"; false; }
        done <<< "$(crumbs "$skill")"
    done
}

@test "every step has its breadcrumb directly under its heading" {
    local skill step under
    for skill in $FLOW_SKILLS; do
        under="$(awk '/^## (Step|Phase) / { heading = 1; next } heading && NF { print; heading = 0 }' \
            "$(skill_file "$skill")")"
        while IFS= read -r step; do
            echo "$under" | grep -qxF "Print: \`▸ tk $skill · $step\`" ||
                { echo "$skill: no breadcrumb under the heading for: $step"; false; }
        done <<< "$(steps_of "$skill")"
    done
}

@test "every flow skill has the guard rail, a held line and a done line" {
    local skill
    for skill in $FLOW_SKILLS; do
        grep -qF -- '- **Breadcrumbs.** glance reads these' "$(skill_file "$skill")" ||
            { echo "$skill: no guard rail"; false; }
        crumbs "$skill" | grep -F "▸ tk $skill · held · " | grep -qvF '<what you need>' ||
            { echo "$skill: no held line"; false; }
        # The guard rail's own mention of the done line doesn't count.
        [ "$(crumbs "$skill" | grep -cxF "▸ tk $skill · done")" -ge 2 ] || { echo "$skill: no done line"; false; }
    done
}

@test "wt-serve prints no breadcrumbs" {
    run grep -F '▸ tk' "$(skill_file wt-serve)"
    [ "$status" -eq 1 ]
}

# The holds the flows are known by, spelled as glance will show them.
named_holds_of() {
    case "$1" in
        start-ticket) printf '%s\n' "approve the spec" "approve the plan" "approve the brief" \
            "decide on the review findings" "go-ahead to push and open the PR" ;;
        resume-ticket) echo "pick where to jump in" ;;
        create-ticket) echo "approve the draft" ;;
        pr-assist) echo "review the plan" ;;
        review-pr) echo "say whether to post the review" ;;
    esac
}

@test "every flow skill spells its named holds" {
    local skill need
    for skill in $FLOW_SKILLS; do
        while IFS= read -r need; do
            crumbs "$skill" | grep -qxF "▸ tk $skill · held · $need" || { echo "$skill: no hold: $need"; false; }
        done <<< "$(named_holds_of "$skill")"
    done
}

@test "every stop section prints done" {
    local skill section
    for skill in $FLOW_SKILLS; do
        section="$(awk '/^## / { inside = /^## When to stop the whole flow/ } inside' "$(skill_file "$skill")")"
        if [ -z "$section" ]; then
            case "$skill" in
                start-ticket | resume-ticket) echo "$skill: no stop section"; false ;;
                *) continue ;;
            esac
        fi
        echo "$section" | grep -qF "▸ tk $skill · done" || { echo "$skill: stop section has no done line"; false; }
    done
}

# A held line printed before the question isn't the reply's last line, so glance would not see the hold.
@test "no instruction puts the held line ahead of the question" {
    local skill
    for skill in $FLOW_SKILLS; do
        run grep -nE 'Before (asking|stopping|waiting|prompting|each)|End (this phase.s reply|the summary) with' \
            "$(skill_file "$skill")"
        [ "$status" -eq 1 ] || { echo "$skill: $output"; false; }
    done
}
