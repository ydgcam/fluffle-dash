"""Pure rules for the reviews pane's write actions: who may do what, the pending-comment guard, reviewer edits.

Every decision is made from a PR read fresh just before the action, never from the pane's cached rows.
"""

from dataclasses import dataclass

APPROVE = "approve"
REQUEST_CHANGES = "request_changes"
CHANGES_REQUESTED = "changes_requested"


@dataclass(frozen=True)
class Person:
    uuid: str
    name: str


def _uuid(obj) -> str | None:
    value = obj.get("uuid") if isinstance(obj, dict) else None
    return value if isinstance(value, str) and value else None


def person(obj) -> Person | None:
    """A Person from a Bitbucket user object; None without a uuid. The name falls back to the uuid."""
    uuid = _uuid(obj)
    if uuid is None:
        return None
    name = obj.get("display_name")
    return Person(uuid, name if isinstance(name, str) and name.strip() else uuid)


def author(pr: dict) -> str | None:
    return _uuid(pr.get("author"))


def reviewers(pr: dict) -> list[Person]:
    """The PR's reviewers, in Bitbucket's order, each once."""
    out: list[Person] = []
    for obj in pr.get("reviewers") or []:
        p = person(obj)
        if p is not None and all(q.uuid != p.uuid for q in out):
            out.append(p)
    return out


def my_review(pr: dict, me: str) -> tuple[bool, bool]:
    """(approved, changes requested) by `me`, from the PR's participants."""
    for part in pr.get("participants") or []:
        if isinstance(part, dict) and _uuid(part.get("user")) == me:
            return part.get("approved") is True, part.get("state") == CHANGES_REQUESTED
    return False, False


def review_refusal(pr: dict, me: str) -> str | None:
    """Why `me` can't approve or request changes on this PR; None when it's allowed."""
    if author(pr) == me:
        return "that's your own PR: only reviewers approve or request changes"
    if pr.get("state") not in (None, "OPEN"):
        return f"the PR is {str(pr.get('state')).lower()}"
    return None


def reviewers_refusal(pr: dict) -> str | None:
    """Why this PR's reviewers can't be edited; None when it's allowed. Any open PR qualifies, whoever wrote it:
    Bitbucket itself refuses a user without write access to the repository."""
    if pr.get("state") not in (None, "OPEN"):
        return f"the PR is {str(pr.get('state')).lower()}"
    return None


def pending_refusal(comments: list[dict], tasks: list[dict], me: str) -> str | None:
    """Why approving or requesting changes must wait: any comment or task `me` created whose `pending` is not exactly
    false. A missing or odd value counts as pending: unknown never allows the action."""
    def pending(rows: list[dict], who: str) -> int:
        return sum(1 for r in rows if isinstance(r, dict) and _uuid(r.get(who)) == me and r.get("pending") is not False)

    n_comments, n_tasks = pending(comments, "user"), pending(tasks, "creator")
    if not n_comments and not n_tasks:
        return None
    parts = []
    if n_comments:
        parts.append(f"{n_comments} pending comment{'' if n_comments == 1 else 's'}")
    if n_tasks:
        parts.append(f"{n_tasks} pending task{'' if n_tasks == 1 else 's'}")
    return f"you have {' and '.join(parts)} on this PR: submit or discard them in Bitbucket first"


def review_action(kind: str, pr: dict, me: str) -> tuple[str, bool]:
    """(confirm verb, undo) for `A` (approve) or `C` (request changes), from my current state on the PR."""
    approved, requested = my_review(pr, me)
    if kind == APPROVE:
        return ("remove your approval", True) if approved else ("approve", False)
    return ("withdraw your change request", True) if requested else ("request changes", False)


def candidates(defaults: list[Person], members: list[Person], current: list[Person], pr_author: str | None,
               ) -> list[Person]:
    """Who the picker offers: current reviewers, then default reviewers, then members by name; each once, never the
    PR's author."""
    out: list[Person] = []
    seen: set[str] = set()
    for p in [*current, *defaults, *sorted(members, key=lambda m: (m.name.casefold(), m.uuid))]:
        if p.uuid in seen or p.uuid == pr_author:
            continue
        seen.add(p.uuid)
        out.append(p)
    return out


def new_reviewers(current: list[Person], chosen: set[str], offered: list[Person]) -> list[Person]:
    """The reviewer list after the picker: kept ones in their order, then the added ones in picker order. A current
    reviewer the picker didn't offer (unknown to it) is kept: only an explicit untick removes someone."""
    offered_ids = {p.uuid for p in offered}
    kept = [p for p in current if p.uuid in chosen or p.uuid not in offered_ids]
    have = {p.uuid for p in kept}
    added = [p for p in offered if p.uuid in chosen and p.uuid not in have]
    return kept + added


def reviewer_diff(before: list[Person], after: list[Person]) -> tuple[list[Person], list[Person]]:
    """(added, removed): who is in `after` but not `before`, in `after`'s order, and who left, in `before`'s order."""
    was = {p.uuid for p in before}
    now = {p.uuid for p in after}
    return [p for p in after if p.uuid not in was], [p for p in before if p.uuid not in now]


def edit_snapshot(pr: dict) -> tuple:
    """What a reviewers write depends on: the title and description it sends back, the reviewers it replaces and the
    state. A later read that differs means the PR changed since the picker opened."""
    return pr.get("title"), pr.get("description"), tuple(p.uuid for p in reviewers(pr)), pr.get("state")


def names(people: list[Person]) -> str:
    return ", ".join(p.name for p in people) if people else "(none)"
