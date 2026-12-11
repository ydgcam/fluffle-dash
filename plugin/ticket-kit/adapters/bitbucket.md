# Bitbucket adapter (PR host)

Bitbucket Cloud through the `bitbucket` MCP server (`mcp__bitbucket__bb_get` and `mcp__bitbucket__bb_post`, which take `path`, `queryParams` and optional `jq`).

`{workspace}` and the list of repos to search come from the profile notes. Always use the Bitbucket repo **slug**, not the local folder name; the notes say where they differ.

## Prerequisites

If no `mcp__bitbucket__*` tools are listed, the Bitbucket MCP server isn't connected. If a skill for starting MCP servers is available, use it for `bitbucket`; otherwise ask the user to add or reconnect the server (`/mcp`). Then retry.

## find_pr

Don't map a ticket prefix to a single repo. The ticket can live in an unexpected repo (a hotfix or a shared change), so fan out across every repo slug in the profile notes **in parallel**, one `bb_get` per repo in a single response:

- `path`: `/repositories/{workspace}/{repo}/pullrequests`
- `queryParams`: `{"q": "state=\"OPEN\" AND (title ~ \"<TICKET>\" OR source.branch.name ~ \"<TICKET>\")", "pagelen": "10"}`

Merge the results. If there are zero, retry the fan-out with `state="MERGED"`.

## pr_detail

`bb_get` on `/repositories/{workspace}/{repo}/pullrequests/{id}`. Read the title, description, source and destination branch names, `links.html.href`, author, `state`, and `source.commit.hash` (the head commit, often abbreviated). The source is a fork when `source.repository.full_name` differs from `destination.repository.full_name`. Bitbucket doesn't link tickets to PRs; the ticket comes from the title or branch name, matched against the profile's `ticket_pattern`.

## pr_comments

`bb_get` on `/repositories/{workspace}/{repo}/pullrequests/{id}/comments` with `queryParams: {"pagelen": "100"}`, paginating until `next` is absent. For each comment record:

- `id`, and `parent.id` for replies
- `user.display_name`
- `content.raw`
- `deleted`
- `resolution` (present when the thread is resolved)
- `inline.path`, `inline.from`, `inline.to`
- `created_on`, `updated_on`

## pr_open_tasks

`bb_get` on `/repositories/{workspace}/{repo}/pullrequests/{id}/tasks` with `queryParams: {"q": "state=\"UNRESOLVED\"", "pagelen": "100"}`. Record:

- `id`
- `content.raw`
- `comment.id`, the thread the task is anchored to
- `creator.display_name`
- `created_on`

## pr_diff

`bb_get` on `/repositories/{workspace}/{repo}/pullrequests/{id}/diff`. Save it to a scratch file and return the path.

## pr_post_review

One `bb_post` per comment to `/repositories/{workspace}/{repo}/pullrequests/{id}/comments`:

- the summary: `{"content": {"raw": "<summary>"}}`
- each inline comment: `{"content": {"raw": "<comment>"}, "inline": {"path": "app/Foo.php", "to": 42}}`

Post the summary last, so it sits under the inline comments it sums up. Never call the `approve`, `request-changes` or `decline` endpoints. Return each comment's `links.html.href`. If one fails, stop and report what was and wasn't posted.

## open_pr

`bb_post` to `/repositories/{workspace}/{repo}/pullrequests` with body:

```json
{
  "title": "<title>",
  "description": "<body>",
  "source": {"branch": {"name": "<branch>"}},
  "destination": {"branch": {"name": "<base_branch>"}},
  "close_source_branch": true
}
```

Return `links.html.href`.
