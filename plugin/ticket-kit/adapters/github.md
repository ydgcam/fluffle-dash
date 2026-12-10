# GitHub adapter (tracker and PR host)

GitHub issues and pull requests through the `gh` CLI. The owner, login and project board come from the profile: `me`, `board_owner`, `board_number`.

A ticket is an issue. Its ID is `#<n>` (in the current repo) or `<owner>/<repo>#<n>`. Below, `{repo}` means `<owner>/<repo>` and `{n}` means the number.

## Prerequisites

- `gh auth status` must pass. If it doesn't, ask the user to run `gh auth login`.
- Board operations need the `project` scope. If a `gh project` call fails with a scope error, ask the user to run `gh auth refresh -s project`, then retry.
- When the current directory is the issue's repo, `--repo {repo}` can be omitted.

## fetch_ticket

```sh
gh issue view {n} --repo {repo} --json number,title,body,state,stateReason,labels,assignees,author,comments,url,closedByPullRequestsReferences,projectItems
```

Comments come back in order. Personal-account repos have no issue types, so labels stand in: `bug` means Bug.

## is_done

Done when `state` is `CLOSED`, whatever the `stateReason`.

## assign_me

```sh
gh issue edit {n} --repo {repo} --add-assignee <me>
```

Skip if `assignees` already contains `me`. If it contains someone else, show who and ask before adding yourself.

## set_status

Status is the issue's **Status** column on the profile's board (`board_owner`, `board_number`).

1. Ensure the issue is on the board. Adding an issue that's already there returns the existing item.
   ```sh
   gh project item-add <board_number> --owner <board_owner> --url <issue url> --format json --jq .id
   ```
2. Look up the project id and the Status field (with its option ids):
   ```sh
   gh project view <board_number> --owner <board_owner> --format json --jq .id
   gh project field-list <board_number> --owner <board_owner> --format json --jq '.fields[] | select(.name == "Status")'
   ```
3. Pick the option whose `name` equals the target status. If none matches, list the options and ask.
4. Set it:
   ```sh
   gh project item-edit --id <item id> --project-id <project id> --field-id <status field id> --single-select-option-id <option id>
   ```

The board's built-in "item closed" workflow moves closed issues to Done. Never set Done from a skill.

## list_projects_and_types

- **Repos:** the current repo, or one the user names, verified with `gh repo view {repo} --json nameWithOwner`.
- **Types:** use labels. Check `gh label list --repo {repo}` for `bug` and `enhancement`. Don't create anything here; if the chosen label is missing, say so in the draft (it's created after approval, in `create_ticket`).

## create_ticket

Only after the draft is approved. If the chosen label doesn't exist yet, create it first and say so:

```sh
gh label create <bug|enhancement> --repo {repo}
```

Then:

```sh
gh issue create --repo {repo} --title "<summary>" --body "<description>" --label <bug|enhancement> --assignee <me>
```

Returns the issue URL; the number is its last path segment.

## add_to_board_or_sprint

Add the issue to the board (step 1 of `set_status`). There are no sprints.

## find_pr

1. Linked PRs: `closedByPullRequestsReferences` from `fetch_ticket`.
2. If there are none, search by branch:
   ```sh
   gh pr list --repo {repo} --state open --json number,title,headRefName,baseRefName,url --jq '.[] | select(.headRefName | startswith("{n}/"))'
   ```
3. If there are still none, repeat with `--state merged` and tell the user before continuing.

## pr_detail

```sh
gh pr view <pr> --repo {repo} --json number,title,body,headRefName,baseRefName,author,url,state,headRefOid,isCrossRepository,headRepository,headRepositoryOwner,closingIssuesReferences
```

The head commit is `headRefOid`. `isCrossRepository` is true for a fork, whose repo is `headRepositoryOwner.login`/`headRepository.name`. Linked tickets are `closingIssuesReferences`. The head is fetchable from the base repo as `pull/<pr>/head`, fork or not.

## pr_comments

Gather three sources:

- Review comments (inline):
  ```sh
  gh api repos/{repo}/pulls/<pr>/comments --paginate
  ```
  Fields: `id`, `in_reply_to_id` (parent), `user.login`, `body`, `path`, `line` (or `original_line` when outdated), `start_line`, `created_at`, `updated_at`.
- Conversation comments:
  ```sh
  gh api repos/{repo}/issues/<pr>/comments --paginate
  ```
  These are not inline and have no parent.
- Review summaries with a non-empty body:
  ```sh
  gh api repos/{repo}/pulls/<pr>/reviews --paginate
  ```

A comment's thread is resolved when its review thread is resolved (see `pr_open_tasks`). GitHub has no deleted flag; deleted comments simply don't appear.

## pr_open_tasks

GitHub has no tasks. Unresolved review threads play that role:

```sh
gh api graphql -F owner=<owner> -F name=<repo> -F number=<pr> -f query='
query($owner: String!, $name: String!, $number: Int!) {
  repository(owner: $owner, name: $name) {
    pullRequest(number: $number) {
      reviewThreads(first: 100) {
        nodes {
          id
          isResolved
          path
          line
          comments(first: 1) { nodes { databaseId author { login } body createdAt } }
        }
      }
    }
  }
}'
```

Keep the nodes with `isResolved == false`. A task's text is the thread's first comment; it links to that comment through `databaseId`.

## pr_diff

```sh
gh pr diff <pr> --repo {repo}
```

Save it to a scratch file and return the path.

## pr_post_review

One review with event `COMMENT`, carrying the summary and every inline comment. Write the payload to a scratch file, then:

```sh
gh api repos/{repo}/pulls/<pr>/reviews --method POST --input <payload.json>
```

```json
{
  "commit_id": "<headRefOid from pr_detail>",
  "event": "COMMENT",
  "body": "<summary>",
  "comments": [{"path": "app/Foo.php", "line": 42, "side": "RIGHT", "body": "<comment>"}]
}
```

Never send `APPROVE` or `REQUEST_CHANGES`. Returns the review's `html_url`. If GitHub rejects a line (it isn't in the diff), stop and show which comment failed; don't move it to another line on your own.

## open_pr

```sh
gh pr create --repo {repo} --base <base_branch> --head <branch> --title "<title>" --body "<body>"
```

The body ends with `Closes #{n}` so the issue links and closes when the PR merges.
