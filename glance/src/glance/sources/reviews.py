"""Reviews: open Bitbucket PRs waiting on the operator (review requested, ready for re-review), and every open PR of
the operator's own: those that need a response, and those only waiting on reviewers or still drafts."""

import asyncio
import time
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import datetime, timezone

from glance import debuglog
from glance.bitbucket_api import UNEXPECTED, BitbucketClient, BitbucketError, TasksTruncated
from glance.config import ReviewsConfig

REVIEW = "review"
REREVIEW = "rereview"
# The operator has started a review (their own pending, unsubmitted tasks are on the PR) and not sent it.
DRAFT_REVIEW = "draft_review"
MINE = "mine"
UNKNOWN = "unknown"
# The operator's own open PRs with nothing for them to respond to: shown quieter than the rows that need them.
WAITING = "waiting"
DRAFT = "draft"
# PRs the operator reviews with nothing for them to do now: they approved it, or it waits on its author.
YOU_APPROVED = "you_approved"
ON_AUTHOR = "on_author"
QUIET = frozenset({WAITING, DRAFT, YOU_APPROVED, ON_AUTHOR})
RESOLVED = "RESOLVED"
UNRESOLVED = "UNRESOLVED"
CHANGES_REQUESTED = "changes_requested"
# repo_errors key for a failed listing of the operator's own PRs (repo slugs never contain a space).
MY_PRS_ERROR = "my PRs"
_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)
ACTIVITY_CONCURRENCY = 4  # activity calls in flight at once on a poll
_ORDER = {DRAFT_REVIEW: 0, REREVIEW: 1, REVIEW: 2, MINE: 3, UNKNOWN: 4, WAITING: 5, ON_AUTHOR: 6, YOU_APPROVED: 7,
          DRAFT: 8}

# A reviewer's activity on one of the operator's PRs.
APPROVED = "approved"
ACTIVE = "active"  # requested changes, commented, or created a task
IDLE = "idle"  # nothing recorded, and the tasks list is known complete
UNSURE = "unsure"  # nothing in the listing, but the tasks list failed or was cut short: never shown as idle

# What someone else did on a listed PR (PrEvent.kind).
COMMENT = "comment"
TASK = "task"
APPROVAL = "approval"
CHANGES = "changes"
UPDATE = "update"
# Per activity entry key: the event kind, and where its author and time are.
_ACTIVITY = {
    "comment": (COMMENT, "user", "created_on"),
    "approval": (APPROVAL, "user", "date"),
    "changes_requested": (CHANGES, "user", "date"),
    "update": (UPDATE, "author", "date"),
}


@dataclass(frozen=True)
class PrEvent:
    kind: str
    at: datetime


@dataclass(frozen=True)
class Reviewer:
    name: str
    activity: str


@dataclass(frozen=True)
class ReviewItem:
    kind: str
    repo: str
    pr_id: int
    title: str
    url: str
    updated: datetime
    # MINE (and an unknown authored PR) only: unresolved tasks created by someone else, and whether a reviewer has
    # requested changes. others_open is a lower bound when the tasks list was cut short.
    others_open: int = 0
    changes_requested: bool = False
    # True for every item from the operator's own PRs, so an unknown authored PR reads apart from a reviewer one.
    authored: bool = False
    # Authored items only: the PR's source branch name ("" when the listing has none), for the session launcher.
    branch: str = ""
    # A draft PR, and its reviewers (the PR's reviewers list, in its order, without the operator) with their activity.
    draft: bool = False
    reviewers: tuple[Reviewer, ...] = ()
    # Every row: the PR's unresolved, submitted tasks by anyone. None when unknown: the tasks call failed or was cut
    # short, or a task's state or pending flag could not be read.
    open_tasks: int | None = 0
    # DRAFT_REVIEW rows: how many of the operator's own pending (unsubmitted) tasks are on the PR.
    my_pending: int = 0
    # Other people's recent activity and tasks on the PR; None when unknown: the activity call failed or was
    # unreadable, or the tasks list failed or was cut short.
    events: tuple[PrEvent, ...] | None = ()


@dataclass(frozen=True)
class ReviewsView:
    items: list[ReviewItem]
    repo_errors: dict[str, str]


def _uuid(obj) -> str | None:
    value = obj.get("uuid") if isinstance(obj, dict) else None
    return value if isinstance(value, str) and value else None


def _approved(pr: dict, me: str) -> bool:
    for part in pr.get("participants") or []:
        if isinstance(part, dict) and _uuid(part.get("user")) == me and part.get("approved") is True:
            return True
    return False


def _requested(pr: dict, me: str) -> bool:
    return any(_uuid(r) == me for r in pr.get("reviewers") or [])


def _backs_off(exc: BitbucketError) -> bool:
    """A pause, a 429 or a Retry-After hint stops the whole fetch, so the Poller backs off and keeps last data."""
    return exc.pause or exc.status == 429 or exc.retry_after is not None


def _outage(exc: BitbucketError) -> bool:
    """A 5xx or a network failure (no status): Bitbucket is down, not this repo."""
    return exc.status is None or exc.status >= 500


def _submitted_mine(tasks: list[dict], me: str) -> list[dict]:
    """The operator's own tasks, less the pending ones: a task in an unsubmitted review is not the author's to resolve
    (they can't see it yet). A pending flag that is not True keeps the task, as before the flag was read."""
    return [t for t in tasks if isinstance(t, dict) and _uuid(t.get("creator")) == me and t.get("pending") is not True]


def my_pending(tasks: list[dict] | None, me: str) -> int | None:
    """The operator's own pending (unsubmitted) tasks; None when tasks is None (failed or cut short) or one of the
    operator's tasks has a pending flag that is not a bool."""
    if tasks is None:
        return None
    count = 0
    for t in tasks:
        if not isinstance(t, dict) or _uuid(t.get("creator")) != me:
            continue
        pending = t.get("pending")
        if not isinstance(pending, bool):
            return None
        count += pending
    return count


def _hidden_by_mine(tasks: list[dict], me: str) -> bool:
    """The operator has submitted tasks on the PR and at least one is unresolved: hidden until the author resolves
    it."""
    mine = _submitted_mine(tasks, me)
    return bool(mine) and not all(t.get("state") == RESOLVED for t in mine)


def classify(pr: dict, tasks: list[dict] | None, me: str) -> str | None:
    """REVIEW, REREVIEW, "unknown" (tasks is None: the tasks call failed) or None (hidden).

    Only submitted tasks whose creator uuid is the operator's count; a task with no creator uuid is never theirs, and
    a pending one is not yet the author's to resolve.
    """
    if _uuid(pr.get("author")) == me:
        return None
    if _approved(pr, me):
        return None
    if tasks is not None:
        mine = _submitted_mine(tasks, me)
        if mine and all(t.get("state") == RESOLVED for t in mine):
            return REREVIEW
        # Any task of the operator's that is not resolved means the ball is in the author's court.
        if mine:
            return None
    if _requested(pr, me):
        return REVIEW if tasks is not None else UNKNOWN
    return None


def _others_open(tasks: list[dict], me: str) -> int:
    """Unresolved tasks whose creator uuid exists and is not the operator's (a task with no creator is nobody's)."""
    count = 0
    for t in tasks:
        if not isinstance(t, dict) or t.get("state") != UNRESOLVED:
            continue
        creator = _uuid(t.get("creator"))
        if creator is not None and creator != me:
            count += 1
    return count


def open_tasks(tasks: list[dict] | None) -> int | None:
    """Unresolved tasks by any author, or None when that can't be told exactly.

    A pending task (part of a review its creator hasn't submitted, so the PR's author can't see it yet) is not
    counted. Only `pending is False` counts as submitted; a task whose state or pending flag is missing or odd makes
    the whole count unknown rather than a wrong number. tasks None (failed or cut short) is unknown too.
    """
    if tasks is None:
        return None
    count = 0
    for t in tasks:
        if not isinstance(t, dict):
            return None
        state, pending = t.get("state"), t.get("pending")
        if state == RESOLVED:
            continue
        if state != UNRESOLVED or not isinstance(pending, bool):
            return None
        count += 0 if pending else 1
    return count


def _changes_requested(pr: dict, me: str) -> bool:
    """A participant with a uuid other than the operator's has requested changes."""
    parts = pr.get("participants")
    if not isinstance(parts, list):
        return False
    for part in parts:
        if not isinstance(part, dict) or part.get("state") != CHANGES_REQUESTED:
            continue
        who = _uuid(part.get("user"))
        if who is not None and who != me:
            return True
    return False


def classify_mine(pr: dict, tasks: list[dict] | None, me: str, *, truncated: bool = False) -> str | None:
    """For a PR the operator authored: MINE, "unknown" or None (nothing to respond to).

    MINE when someone else has an unresolved task on it or has requested changes. tasks None (the tasks call failed),
    or truncated (tasks holds only the part that was read), gives "unknown" unless one of those is already seen: a
    list that could hide a reviewer's task is never read as cleared.
    """
    if _changes_requested(pr, me) or (tasks is not None and _others_open(tasks, me) > 0):
        return MINE
    if tasks is None or truncated:
        return UNKNOWN
    return None


def _dest_repo(pr: dict, workspace: str) -> str | None:
    """The destination repo's slug from its full_name "<workspace>/<slug>", when the workspace part is `workspace`
    (case-insensitive); None when missing, malformed or another workspace. Never guessed from the PR's links."""
    dest = pr.get("destination")
    repo = dest.get("repository") if isinstance(dest, dict) else None
    full = repo.get("full_name") if isinstance(repo, dict) else None
    if not isinstance(full, str):
        return None
    parts = full.split("/")
    if len(parts) != 2 or not all(parts):
        return None
    ws, slug = parts
    return slug if ws.casefold() == workspace.casefold() else None


def _pr_id(pr: dict) -> int | None:
    pr_id = pr.get("id")
    return pr_id if isinstance(pr_id, int) and not isinstance(pr_id, bool) else None


def _name(obj) -> str:
    """A user's display name, or "?" when missing."""
    name = obj.get("display_name") if isinstance(obj, dict) else None
    return name.strip() if isinstance(name, str) and name.strip() else "?"


def reviewers_of(pr: dict, tasks: list[dict], complete: bool, me: str | None = None) -> tuple[Reviewer, ...]:
    """The PR's reviewers with their activity, from the PR listing's participants and the PR's tasks.

    approved: the participant approved. active: the participant requested changes, or has participated_on (Bitbucket
    sets it once a non-approver comments), or the reviewer created a task. Otherwise idle when `complete` (the tasks
    list was read in full), else unsure. A reviewer with no uuid can't be matched, so it is unsure.
    """
    parts: dict[str, dict] = {}
    for part in pr.get("participants") or []:
        if isinstance(part, dict) and (who := _uuid(part.get("user"))):
            parts[who] = part
    creators = {_uuid(t.get("creator")) for t in tasks if isinstance(t, dict)} - {None}
    out: list[Reviewer] = []
    seen: set[str] = set()
    for r in pr.get("reviewers") or []:
        if not isinstance(r, dict):
            continue
        who = _uuid(r)
        if who is not None and who == me:
            continue  # the operator's own state is the row's kind
        if who is not None:
            if who in seen:
                continue
            seen.add(who)
        part = parts.get(who) if who else None
        if part is not None and part.get("approved") is True:
            activity = APPROVED
        elif part is not None and (part.get("state") == CHANGES_REQUESTED or part.get("participated_on")):
            activity = ACTIVE
        elif who is not None and who in creators:
            activity = ACTIVE
        elif who is not None and complete:
            activity = IDLE
        else:
            activity = UNSURE
        out.append(Reviewer(_name(r), activity))
    return tuple(out)


def _source_branch(pr: dict) -> str:
    """The PR's source branch name, or "" when missing or malformed."""
    source = pr.get("source")
    branch = source.get("branch") if isinstance(source, dict) else None
    name = branch.get("name") if isinstance(branch, dict) else None
    return name if isinstance(name, str) else ""


def _time(value) -> datetime | None:
    """tz-aware datetime from a Bitbucket timestamp; None when it is missing or unparseable."""
    if not isinstance(value, str):
        return None
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _parse_time(value) -> datetime:
    """_time, with the epoch for a missing or unparseable updated_on."""
    return _time(value) or _EPOCH


def others_events(activity: list[dict], tasks: list[dict] | None, me: str) -> tuple[PrEvent, ...]:
    """The activity entries and tasks made by someone else.

    An entry whose author uuid is unknown, or whose time is unreadable, is skipped: it can't be told apart from the
    operator's own, or from old news.
    """
    found: list[tuple[str, object, object]] = []  # (kind, author, time)
    for entry in activity:
        if not isinstance(entry, dict):
            continue
        for key, (kind, author, at) in _ACTIVITY.items():
            body = entry.get(key)
            if isinstance(body, dict):
                found.append((kind, body.get(author), body.get(at)))
    found.extend((TASK, t.get("creator"), t.get("created_on")) for t in tasks or [] if isinstance(t, dict))
    events: list[PrEvent] = []
    for kind, author, raw in found:
        who, at = _uuid(author), _time(raw)
        if who is not None and who != me and at is not None:
            events.append(PrEvent(kind, at))
    return tuple(events)


def _href(pr: dict) -> str:
    links = pr.get("links")
    html = links.get("html") if isinstance(links, dict) else None
    href = html.get("href") if isinstance(html, dict) else None
    return href if isinstance(href, str) else ""


def _with_pending(kind: str, pending: int | None, read: bool) -> str:
    """DRAFT_REVIEW over every other kind when the operator has pending tasks on the PR: the next move is theirs.

    An unreadable pending flag (None while `read`: the tasks list was read whole) never claims DRAFT_REVIEW. It turns
    a quiet kind, one that says there is nothing for the operator to do, into UNKNOWN, and leaves a kind that already
    asks for them. A failed or cut-short tasks list (not `read`) keeps the kind it already has.
    """
    if pending:
        return DRAFT_REVIEW
    if pending is None and read and kind in QUIET:
        return UNKNOWN
    return kind


class ReviewsSource:
    def __init__(self, client: BitbucketClient, cfg: ReviewsConfig, *, clock: Callable[[], float] = time.monotonic):
        self._client = client
        self._cfg = cfg
        self._clock = clock
        self._me: str | None = cfg.me_uuid or None
        # (repo, pr_id) -> (updated_on, fetched_at, tasks) from the last successful, complete tasks fetch.
        self._tasks: dict[tuple[str, int], tuple[str, float, list[dict]]] = {}
        # (repo, pr_id) -> (updated_on, others' events in the activity) from the last successful activity fetch. Task
        # events are added on each poll, since a task refetch (task_ttl) can find one without a new updated_on.
        self._activity: dict[tuple[str, int], tuple[str, tuple[PrEvent, ...]]] = {}
        # Keys of the operator's own PRs from the last successful authored listing; kept while that listing fails.
        self._mine_keys: set[tuple[str, int]] = set()

    async def _whoami(self) -> str:
        if self._me is None:
            me = _uuid(await self._client.me())
            if me is None:
                raise BitbucketError(UNEXPECTED)
            self._me = me
            debuglog.add_literal(me)  # not in config, so the app could not register it at start
        return self._me

    async def _tasks_for(self, repo: str, pr: dict, pr_id: int,
                         recheck: Callable[[list[dict]], bool]) -> tuple[list[dict] | None, list[dict] | None]:
        """(tasks, None) from cache while updated_on is unchanged, else fetched; (None, None) if a non-pause error hit
        the call; (None, partial) if the list was cut short at the page cap.

        One exception (task_ttl): a cached PR for which recheck(cached tasks) is true is refetched once its cached tasks
        are task_ttl old, since a task change may not bump updated_on. recheck is evaluated against the PR as listed
        now. Every other PR keeps the updated_on-only rule. task_count is not used as a gate: it may count only open
        tasks, which would hide every re-review.
        """
        updated = pr.get("updated_on")
        cached = self._tasks.get((repo, pr_id))
        if cached is not None and isinstance(updated, str) and updated and cached[0] == updated:
            _, fetched_at, tasks = cached
            if not (self._clock() - fetched_at >= self._cfg.task_ttl and recheck(tasks)):
                return tasks, None
        try:
            tasks = await self._client.tasks(repo, pr_id)
        except TasksTruncated as exc:
            # Not cached, so the next fetch tries again.
            return None, exc.partial
        except BitbucketError as exc:
            if _backs_off(exc):
                raise
            # Not cached, so the next fetch tries again.
            return None, None
        # Without an updated_on there is nothing to tell a stale entry by, so it is not cached.
        if isinstance(updated, str) and updated:
            self._tasks[(repo, pr_id)] = (updated, self._clock(), tasks)
        return tasks, None

    async def _events_for(self, repo: str, pr: dict, pr_id: int, tasks: list[dict] | None,
                          me: str) -> tuple[PrEvent, ...] | None:
        """Other people's events on the PR, the activity fetched only when updated_on differs from the cached one;
        None if a non-pause error hit the activity call, or if tasks is None (failed or cut short): events built
        without them could hide news."""
        if tasks is None:
            return None
        updated = pr.get("updated_on")
        cached = self._activity.get((repo, pr_id))
        if cached is not None and cached[0] == updated:
            events = cached[1]
        else:
            try:
                events = others_events(await self._client.pr_activity(repo, pr_id), None, me)
            except BitbucketError as exc:
                if _backs_off(exc):
                    raise
                # Not cached, so the next fetch tries again.
                return None
            if isinstance(updated, str) and updated:
                self._activity[(repo, pr_id)] = (updated, events)
        return events + others_events([], tasks, me)

    async def _fill_events(self, items: list[ReviewItem], jobs: list[tuple[int, str, dict, int, list[dict] | None]],
                           me: str) -> None:
        """Set the events of items[index] for each (index, repo, pr, pr_id, tasks) job, from _events_for, with at most
        ACTIVITY_CONCURRENCY activity calls in flight. A back-off error cancels the rest and propagates."""
        if not jobs:
            return
        gate = asyncio.Semaphore(ACTIVITY_CONCURRENCY)

        async def one(repo: str, pr: dict, pr_id: int, tasks: list[dict] | None) -> tuple[PrEvent, ...] | None:
            async with gate:
                return await self._events_for(repo, pr, pr_id, tasks, me)

        runs = [asyncio.ensure_future(one(*job[1:])) for job in jobs]
        try:
            found = await asyncio.gather(*runs)
        except BaseException:
            for run in runs:
                run.cancel()
            await asyncio.gather(*runs, return_exceptions=True)
            raise
        for (index, *_), events in zip(jobs, found):
            items[index] = replace(items[index], events=events)

    async def _mine(self, me: str, errors: dict[str, str]) -> tuple[list[ReviewItem], set[tuple[str, int]]]:
        """The operator's own open PRs in the configured repos that need a response, and every key seen.

        A failed listing (not a pause or rate limit, which propagate) becomes one MY_PRS_ERROR line.
        """
        try:
            prs = await self._client.my_prs(me)
        except BitbucketError as exc:
            if _backs_off(exc):
                raise
            errors[MY_PRS_ERROR] = str(exc)
            return [], set()
        repos = set(self._cfg.repos)
        items: list[ReviewItem] = []
        jobs: list[tuple[int, str, dict, int, list[dict] | None]] = []
        seen: set[tuple[str, int]] = set()
        for pr in prs:
            repo = _dest_repo(pr, self._cfg.workspace)
            pr_id = _pr_id(pr)
            if repo is None or repo not in repos or pr_id is None:
                continue
            if (repo, pr_id) in seen:
                continue  # the list shifted while it was paged
            seen.add((repo, pr_id))
            # task_ttl applies whenever the row depends on the tasks: neither a reviewer adding a task nor the
            # operator resolving one may bump updated_on. A row held only by changes_requested comes from the PR
            # listing itself, so it is not rechecked; one that also counts reviewer tasks is, so its count stays true.
            tasks, partial = await self._tasks_for(
                repo, pr, pr_id,
                lambda cached, pr=pr: (not _changes_requested(pr, me) or _others_open(cached, me) > 0
                                       or open_tasks(cached) != 0 or my_pending(cached, me) != 0),
            )
            if partial is not None:
                kind = classify_mine(pr, partial, me, truncated=True)
            else:
                kind = classify_mine(pr, tasks, me)
            draft = pr.get("draft") is True
            if kind is None:
                kind = DRAFT if draft else WAITING  # every open PR of the operator's shows; these quieter
            pending = my_pending(tasks, me)
            kind = _with_pending(kind, pending, read=tasks is not None)
            seen_tasks = tasks if tasks is not None else partial or []
            title = pr.get("title")
            jobs.append((len(items), repo, pr, pr_id, tasks))
            items.append(ReviewItem(
                kind=kind,
                repo=repo,
                pr_id=pr_id,
                title=title if isinstance(title, str) else "",
                url=_href(pr),
                updated=_parse_time(pr.get("updated_on")),
                others_open=_others_open(seen_tasks, me),
                changes_requested=_changes_requested(pr, me),
                authored=True,
                branch=_source_branch(pr),
                draft=draft,
                reviewers=reviewers_of(pr, seen_tasks, complete=tasks is not None and partial is None, me=me),
                open_tasks=open_tasks(tasks),
                my_pending=pending or 0,
                events=None,  # filled in below
            ))
        await self._fill_events(items, jobs, me)
        self._mine_keys = seen
        return items, seen

    async def fetch(self) -> ReviewsView:
        me = await self._whoami()
        items: list[ReviewItem] = []
        errors: dict[str, str] = {}
        seen: set[tuple[str, int]] = set()
        outages: list[BitbucketError] = []
        for repo in self._cfg.repos:
            try:
                prs = await self._client.open_prs(repo, me)
            except BitbucketError as exc:
                if _backs_off(exc):
                    raise  # the remaining repos are not called
                if _outage(exc):
                    outages.append(exc)
                errors[repo] = str(exc)
                continue
            jobs: list[tuple[int, str, dict, int, list[dict] | None]] = []
            for pr in prs:
                pr_id = _pr_id(pr)
                if pr_id is None:
                    continue
                if (repo, pr_id) in seen:
                    continue  # the list shifted while it was paged: the same PR came back twice
                seen.add((repo, pr_id))
                # The operator's own PRs come from the authored listing.
                if _uuid(pr.get("author")) == me:
                    continue
                # Every PR the operator reviews shows. An approved one's tasks colour its other reviewers and give
                # its open-task count, so they are rechecked after task_ttl only while that count is not 0 (resolving
                # a task may not bump updated_on); the others keep their task_ttl recheck, plus the same rule.
                approved = _approved(pr, me)
                # A review sent without a new updated_on is caught the same way: rechecked while pending tasks show.
                recheck = ((lambda cached: open_tasks(cached) != 0 or my_pending(cached, me) != 0) if approved
                           else (lambda cached: _hidden_by_mine(cached, me) or open_tasks(cached) != 0
                                 or my_pending(cached, me) != 0))
                tasks, partial = await self._tasks_for(repo, pr, pr_id, recheck)
                draft = pr.get("draft") is True
                kind = None if approved else classify(pr, tasks, me)
                if kind is None:
                    kind = YOU_APPROVED if approved else DRAFT if draft else ON_AUTHOR
                pending = my_pending(tasks, me)
                kind = _with_pending(kind, pending, read=tasks is not None)
                title = pr.get("title")
                seen_tasks = tasks if tasks is not None else partial or []
                jobs.append((len(items), repo, pr, pr_id, tasks))
                items.append(ReviewItem(
                    kind=kind,
                    repo=repo,
                    pr_id=pr_id,
                    title=title if isinstance(title, str) else "",
                    url=_href(pr),
                    updated=_parse_time(pr.get("updated_on")),
                    draft=draft,
                    reviewers=reviewers_of(pr, seen_tasks, complete=tasks is not None, me=me),
                    open_tasks=open_tasks(tasks),
                    my_pending=pending or 0,
                    events=None,  # filled in below
                ))
            # Before the next repo is listed, so a back-off here still stops the poll there.
            await self._fill_events(items, jobs, me)
        if outages and len(outages) == len(self._cfg.repos):
            # Every repo hit a 5xx or a network error: one error, so the Poller backs off and keeps the last data.
            first = outages[0]
            raise BitbucketError(str(first), status=first.status)
        mine, mine_seen = await self._mine(me, errors)
        items.extend(mine)
        # A failed authored listing keeps the last one's keys, so their cached tasks survive.
        keep = seen | (self._mine_keys if MY_PRS_ERROR in errors else mine_seen)
        # Drop cache entries for PRs no longer open; a repo whose list call failed keeps its entries.
        self._tasks = {k: v for k, v in self._tasks.items() if k in keep or k[0] in errors}
        self._activity = {k: v for k, v in self._activity.items() if k in keep or k[0] in errors}
        items.sort(key=lambda i: (_ORDER.get(i.kind, len(_ORDER)), i.updated))
        return ReviewsView(items, errors)
