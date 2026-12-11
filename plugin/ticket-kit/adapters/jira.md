# Jira adapter (tracker)

Jira through the `jira` MCP server (`mcp__jira__*` tools). The site, the assignee identity and status names come from the profile, never from this file.

## Prerequisites

- If no `mcp__jira__*` tools are listed, the Jira MCP server isn't connected. If a skill for starting MCP servers is available, use it for `jira`; otherwise ask the user to add or reconnect the server (`/mcp`). Then retry. Don't fall back to WebFetch or scraping: ticket data has to come from Jira to be trustworthy.
- `me` in the profile is the Jira account identifier used for assignment (usually an email).
- **Uppercase the key for every Jira call** (`abc-12` → `ABC-12`); the tools reject lowercase keys. The user's typed casing is kept only for the branch name.

## fetch_ticket

`mcp__jira__jira_get_issue` with the uppercased key, `comment_limit: 100` (the default of 10 can hide the latest comments, which resume depends on), and these fields:

```
project,summary,status,description,issuetype,priority,labels,components,
fixVersions,assignee,reporter,comment,issuelinks,attachment
```

The project is the `project` field (name and key). "Issue does not exist" or a 404 means not found.

## is_done

Done when `status` is a done-terminal state: Done, Closed, Resolved, Won't Do, or any status in the `Done` status category.

## assign_me

`mcp__jira__jira_assign_issue` with the ticket ID and `assignee: <me>`. Skip if the fetched `assignee` is already `me`.

## set_status

1. `mcp__jira__jira_get_transitions` on the ticket.
2. Find the transition whose **target status** equals the requested status name.
3. `mcp__jira__jira_transition_issue` with that transition's ID.

If no transition reaches the target from the current status, list the available ones and ask. Never chain transitions to get there.

## list_projects_and_types

- Projects: `mcp__jira__jira_search_projects` (or `mcp__jira__jira_get_all_projects`). Verify the key exists; never trust a mapping blindly.
- Types: `mcp__jira__jira_get_project_issue_types` for the chosen key. Choose `Bug` for broken existing behavior, otherwise `Story`, or `Task` for chores with no user-facing change. If the expected name isn't offered, pick the closest one and say so in the draft.

## create_ticket

`mcp__jira__jira_create_issue` with `project_key`, `issue_type`, `summary`, `description` (Markdown) and `assignee: <me>`. Returns the new key.

## add_to_board_or_sprint

Only when the profile notes say tickets go into the active sprint. Recipe:

1. Sprints often live on a shared cross-project board, so a board lookup by project key can come back empty. Find the sprint from an issue already in it instead:
   1. Run `mcp__jira__jira_search` with JQL `project = <KEY> AND sprint in openSprints()`, limit 1.
   2. Run `mcp__jira__jira_get_issue` on that key with `fields: "*all"` and `use_display_names: true`. The `Sprint` field holds the id, name and state.
2. If no issue in the project is in an open sprint, fall back to `mcp__jira__jira_get_agile_boards` plus `mcp__jira__jira_get_sprints_from_board` with `state: "active"`.
   - If that finds nothing, say so and ask whether to use the next `future` sprint or leave it in the backlog.
   - If several active sprints turn up, ask which one.
3. Run `mcp__jira__jira_add_issues_to_sprint` with the sprint id and the ticket key.
