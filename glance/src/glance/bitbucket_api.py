"""Async Bitbucket Cloud client. The token is fetched per request and never kept or shown.

Reads serve the panels; the few writes (reviewers, approve, request changes) run only from a confirmed action."""

import asyncio
import math
from collections.abc import Callable
from urllib.parse import quote, unquote, urlsplit

import httpx

from .config import ReviewsConfig
from .secret import SecretMissing
from .snapshot import SourceError

API_BASE = "https://api.bitbucket.org/2.0"
API_HOST = "api.bitbucket.org"
API_PATH = "/2.0"
AUTH_FAILED = "bitbucket: auth failed (run glance doctor)"
UNEXPECTED = "bitbucket: unexpected response"
BAD_NEXT = "bitbucket: unexpected pagination link"
TOO_MANY_TASKS = "bitbucket: too many tasks"
TOO_MANY_ITEMS = "bitbucket: too many items to check"
NO_WRITE_SCOPE = "bitbucket: the API token lacks the pull request write scope; add it to the token"
# Scope names that allow pull request writes: Atlassian API tokens, then OAuth / app passwords.
WRITE_SCOPES = frozenset({"write:pullrequest:bitbucket", "pullrequest:write"})
MAX_PAGES = 4
RETRY_AFTER_CAP = 3600.0
PR_FIELDS = ",".join([
    "values.id",
    "values.title",
    "values.updated_on",
    "values.task_count",
    "values.links.html.href",
    "values.author.uuid",
    "values.reviewers.uuid",
    "values.participants.user.uuid",
    "values.participants.approved",
    "values.participants.role",
    # Reviewer colours in the reviews pane: each participant's review state, names, drafts, and when a non-approver
    # last commented (participated_on).
    "values.participants.state",
    "values.participants.participated_on",
    "values.participants.user.display_name",
    "values.reviewers.display_name",
    "values.draft",
    "next",
])
# PRs authored by the operator also need the destination repo's full_name ("<workspace>/<slug>"; the display name can
# differ from the slug), since the workspace-wide listing spans repos. The source branch carries the ticket key the
# session launcher passes to /pr-assist. open_prs keeps PR_FIELDS.
MY_PR_FIELDS = ",".join([
    *(f for f in PR_FIELDS.split(",") if f != "next"),
    "values.destination.repository.full_name",
    "values.source.branch.name",
    "next",
])


# The reviews tasks read: state and creator for the re-review rules, pending for the open-task count, and creator with
# created_on for other people's new tasks.
TASK_FIELDS = "values.state,values.pending,values.creator.uuid,values.created_on,next"

# The kinds of activity entry that are read.
ACTIVITY_KEYS = ("comment", "approval", "changes_requested", "update")

# The comment popup (pr_thread): every comment and task of one PR, with enough to thread and label them.
THREAD_COMMENT_FIELDS = (
    "values.id,values.parent.id,values.content.raw,values.user.display_name,values.created_on,values.deleted,"
    "values.pending,values.inline.path,values.inline.to,values.inline.from,next"
)
THREAD_TASK_FIELDS = (
    "values.id,values.state,values.pending,values.content.raw,values.creator.display_name,values.comment.id,next"
)


def _str(value) -> str:
    return value if isinstance(value, str) else ""


def _int(value) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _sub(obj, key: str):
    return obj.get(key) if isinstance(obj, dict) else None


def _thread_comment(c: dict) -> dict | None:
    """One normalised comment, or None without an integer id."""
    cid = _int(c.get("id"))
    if cid is None:
        return None
    inline = c.get("inline")
    where = None
    if isinstance(inline, dict) and _str(inline.get("path")):
        where = {"path": inline["path"], "line": _int(inline.get("to")) or _int(inline.get("from"))}
    pending = c.get("pending")
    return {
        "id": cid,
        "parent": _int(_sub(c.get("parent"), "id")),
        "author": _str(_sub(c.get("user"), "display_name")),
        "created": _str(c.get("created_on")),
        "raw": _str(_sub(c.get("content"), "raw")),
        "deleted": c.get("deleted") is True,
        "pending": pending if isinstance(pending, bool) else None,
        "inline": where,
    }


def _thread_task(t: dict) -> dict | None:
    """One normalised task, or None without an integer id."""
    tid = _int(t.get("id"))
    if tid is None:
        return None
    pending = t.get("pending")
    return {
        "id": tid,
        "comment": _int(_sub(t.get("comment"), "id")),
        "state": _str(t.get("state")),
        "pending": pending if isinstance(pending, bool) else None,
        "raw": _str(_sub(t.get("content"), "raw")),
        "author": _str(_sub(t.get("creator"), "display_name")),
    }


# The swimlane check reads every state of a ticket's PRs, drafts included.
TICKET_PR_FIELDS = ",".join([
    "values.id",
    "values.title",
    "values.state",
    "values.draft",
    "values.source.branch.name",
    "values.destination.repository.full_name",
    "next",
])
TOO_MANY_PRS = "bitbucket: too many PRs"
# A PR as the write actions need it, read fresh before each one.
PR_DETAIL_FIELDS = ",".join([
    "id",
    "title",
    "description",
    "state",
    "author.uuid",
    "author.display_name",
    "reviewers.uuid",
    "reviewers.display_name",
    "participants.user.uuid",
    "participants.user.display_name",
    "participants.approved",
    "participants.state",
])
TICKET_PR_STATES = ("OPEN", "MERGED", "DECLINED", "SUPERSEDED")


class BitbucketError(SourceError):
    """A Bitbucket call failed. The message is built only from the status code and Bitbucket's own error text."""

    def __init__(self, message: str, *, status: int | None = None, stop: bool = False,
                 pause: bool = False, retry_after: float | None = None):
        super().__init__(message, stop=stop, pause=pause, retry_after=retry_after)
        self.status = status


class TasksTruncated(BitbucketError):
    """A tasks list still had a `next` after MAX_PAGES. `partial` holds the tasks seen so far; it is kept out of the
    message and repr."""

    def __init__(self, partial: list[dict]):
        super().__init__(TOO_MANY_TASKS)
        self.partial = partial


def error_text(resp: httpx.Response) -> str:
    """'<status>: ' plus Bitbucket's error.message, truncated to 200 chars. No headers, no URL."""
    text = str(resp.status_code)
    try:
        body = resp.json()
    except ValueError:
        body = None
    err = body.get("error") if isinstance(body, dict) else None
    msg = err.get("message") if isinstance(err, dict) else None
    if isinstance(msg, str) and msg:
        text += ": " + msg
    return text[:200]


def _seg(value: object) -> str:
    """One URL path segment, fully percent-encoded."""
    return quote(str(value), safe="")


def _retry_after(resp: httpx.Response) -> float | None:
    """Retry-After in seconds: finite, non-negative and capped; anything else is ignored."""
    try:
        value = float(resp.headers["Retry-After"])
    except (KeyError, ValueError):
        return None
    if not math.isfinite(value) or value < 0:
        return None
    return min(value, RETRY_AFTER_CAP)


def _safe_next(url: object) -> bool:
    """A pagination link may only point back at the API host over https, with no userinfo or port."""
    if not isinstance(url, str):
        return False
    # urlsplit strips leading blanks and deletes tabs and newlines anywhere; httpx does not. Refuse them (and any
    # non-ASCII or unprintable character) here, so both parsers always see the same URL. Same rule as safe_pr_url.
    if not url.isascii() or any(c.isspace() or not c.isprintable() for c in url):
        return False
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        return False
    # The path stays under /2.0/, with no "." or ".." segment (raw or %-encoded) to climb out of it.
    if not parts.path.startswith(API_PATH + "/"):
        return False
    if any(unquote(seg) in (".", "..") for seg in parts.path.split("/")):
        return False
    return (
        parts.scheme == "https"
        and parts.hostname == API_HOST
        and parts.netloc == API_HOST
        and parts.username is None
        and parts.password is None
        and port is None
    )


def _bbql_string(value: str) -> str:
    """A BBQL double-quoted string literal."""
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


class BitbucketClient:
    def __init__(self, cfg: ReviewsConfig, *, token: Callable[[], str],
                 transport: httpx.AsyncBaseTransport | None = None, timeout: float = 15.0):
        self._cfg = cfg
        self._token = token
        self._http = httpx.AsyncClient(transport=transport, timeout=timeout, follow_redirects=False)
        # The token's scopes from the last response that listed them (x-oauth-scopes); None until one has.
        self.scopes: frozenset[str] | None = None

    async def aclose(self) -> None:
        await self._http.aclose()

    def can_write(self) -> bool | None:
        """Whether the token's known scopes allow pull request writes; None while no response has listed them."""
        if self.scopes is None:
            return None
        return bool(self.scopes & WRITE_SCOPES)

    async def _get(self, url: str, params: dict | None = None):
        """One GET to an api.bitbucket.org URL, returning the parsed JSON body."""
        return await self._request("GET", url, params)

    async def _request(self, method: str, url: str, params: dict | None = None, body: dict | None = None, *,
                       write: bool = False):
        """One request to an api.bitbucket.org URL, returning the parsed JSON body (None for an empty one).

        A write's 401/403 is reported with Bitbucket's own text and never pauses the pollers: it is about this
        action, not a token outage.
        """
        # Second gate: no request (and so no auth header) ever leaves the API host over https.
        if not _safe_next(url):
            raise BitbucketError(BAD_NEXT)
        tok: str | None = None
        try:
            tok = await asyncio.to_thread(self._token)
        except SecretMissing:
            pass
        if tok is None:
            # Raised outside the except block, so the secret-store error is not chained.
            raise BitbucketError("bitbucket: token not found in secret store", pause=True)
        auth = httpx.BasicAuth(self._cfg.email, tok)
        failed: str | None = None
        resp: httpx.Response | None = None
        try:
            resp = await self._http.request(method, url, params=params, json=body, auth=auth)
        except (httpx.HTTPError, httpx.InvalidURL, ValueError) as exc:
            # Keep only the type name: the exception's request carries the Authorization header.
            failed = type(exc).__name__
        finally:
            tok = ""
            auth = None
        if failed is not None or resp is None:
            # Raised outside the except block, so neither __context__ nor __cause__ holds the httpx error.
            raise BitbucketError(f"bitbucket network: {failed}")
        code = resp.status_code
        listed = resp.headers.get("x-oauth-scopes")
        if listed is not None:
            self.scopes = frozenset(s.strip() for s in listed.split(",") if s.strip())
        if code in (401, 403) and write:
            raise BitbucketError(error_text(resp), status=code)
        if code in (401, 403):
            raise BitbucketError(AUTH_FAILED, status=code, pause=True)
        if code == 429 or code >= 500:
            raise BitbucketError(error_text(resp), status=code, retry_after=_retry_after(resp))
        if not 200 <= code < 300:
            raise BitbucketError(error_text(resp), status=code)
        if not resp.content:
            return None
        try:
            return resp.json()
        except ValueError:
            pass
        raise BitbucketError(UNEXPECTED, status=code)

    async def _pages(self, path: str, params: dict, *, strict: bool = False) -> list[dict]:
        """GET path and follow `next` for at most MAX_PAGES pages in total, refusing any off-host link.

        With strict, a list that still has a `next` after MAX_PAGES raises instead of coming back cut short.
        """
        out: list[dict] = []
        url: str = API_BASE + path
        query: dict | None = params
        for _ in range(MAX_PAGES):
            data = await self._get(url, query)
            if not isinstance(data, dict):
                raise BitbucketError(UNEXPECTED)
            values = data.get("values")
            if not isinstance(values, list):
                raise BitbucketError(UNEXPECTED)
            out.extend(v for v in values if isinstance(v, dict))
            nxt = data.get("next")
            if nxt is None:
                return out
            if not _safe_next(nxt):
                raise BitbucketError(BAD_NEXT)
            # The next link already carries every query parameter.
            url, query = nxt, None
        if strict:
            raise TasksTruncated(out)
        return out

    def _repo_path(self, repo: str) -> str:
        return f"/repositories/{_seg(self._cfg.workspace)}/{_seg(repo)}"

    async def me(self) -> dict:
        data = await self._get(API_BASE + "/user")
        if not isinstance(data, dict):
            raise BitbucketError(UNEXPECTED)
        return data

    async def open_prs(self, repo: str, me: str) -> list[dict]:
        """Open PRs in repo where `me` is a requested reviewer (reviewers-only query, per the pre-flight ruling)."""
        params = {
            "state": "OPEN",
            "pagelen": 50,
            "q": f'state="OPEN" AND reviewers.uuid={_bbql_string(me)}',
            "fields": PR_FIELDS,
        }
        return await self._pages(self._repo_path(repo) + "/pullrequests", params)

    async def my_prs(self, me: str) -> list[dict]:
        """Open PRs authored by `me`, across the workspace (the caller filters them to the configured repos)."""
        params = {"state": "OPEN", "pagelen": 50, "fields": MY_PR_FIELDS}
        return await self._pages(f"/workspaces/{_seg(self._cfg.workspace)}/pullrequests/{_seg(me)}", params)

    async def tasks(self, repo: str, pr_id: int) -> list[dict]:
        """Each task as {"state": ..., "pending": ..., "creator": {"uuid": ...}, "created_on": ...}; a creator without
        a uuid gives uuid None, a pending flag that is not a bool gives None, and so does a state or created_on that is
        not a string.

        A list cut short at MAX_PAGES raises TasksTruncated carrying the tasks seen, in the same shape.
        """
        path = self._repo_path(repo) + f"/pullrequests/{_seg(pr_id)}/tasks"
        out: list[dict] = []
        truncated = False
        # Strict: a cut-short list could miss an unresolved task and give a false re-review.
        try:
            raw = await self._pages(path, {"pagelen": 100, "fields": TASK_FIELDS}, strict=True)
        except TasksTruncated as exc:
            raw, truncated = exc.partial, True
        for task in raw:
            creator = task.get("creator")
            uuid = creator.get("uuid") if isinstance(creator, dict) else None
            state, pending, created = task.get("state"), task.get("pending"), task.get("created_on")
            out.append({
                "state": state if isinstance(state, str) else None,
                "pending": pending if isinstance(pending, bool) else None,
                "creator": {"uuid": uuid if isinstance(uuid, str) and uuid else None},
                "created_on": created if isinstance(created, str) else None,
            })
        if truncated:
            # Raised outside the except block, so nothing is chained.
            raise TasksTruncated(out)
        return out

    async def ticket_prs(self, keys: list[str], *, author: str | None = None, repo: str | None = None) -> list[dict]:
        """PRs in any state whose source branch or title contains one of `keys`: the operator's (`author`) across the
        workspace, or anyone's in one `repo`. Bitbucket's `~` is a substring match; the caller decides what matches.

        The states go in `q`: with `q` set, the `state` parameter no longer filters. A list cut short at MAX_PAGES
        raises, since a missing PR would read as none.
        """
        if (author is None) == (repo is None):
            raise ValueError("give exactly one of author and repo")
        if not keys:
            return []
        states = " OR ".join(f"state={_bbql_string(s)}" for s in TICKET_PR_STATES)
        named = " OR ".join(
            f"source.branch.name ~ {_bbql_string(k)} OR title ~ {_bbql_string(k)}" for k in keys
        )
        params = {"pagelen": 50, "q": f"({states}) AND ({named})", "fields": TICKET_PR_FIELDS}
        if author is not None:
            path = f"/workspaces/{_seg(self._cfg.workspace)}/pullrequests/{_seg(author)}"
        else:
            path = self._repo_path(repo) + "/pullrequests"
        try:
            return await self._pages(path, params, strict=True)
        except TasksTruncated:
            raise BitbucketError(TOO_MANY_PRS) from None

    # ---- pull request actions: fresh reads, then the writes

    def _pr_path(self, repo: str, pr_id: int) -> str:
        return self._repo_path(repo) + f"/pullrequests/{int(pr_id)}"

    async def pull_request(self, repo: str, pr_id: int) -> dict:
        """One PR as it is now: title, description, author, reviewers and participants."""
        data = await self._get(API_BASE + self._pr_path(repo, pr_id), {"fields": PR_DETAIL_FIELDS})
        if not isinstance(data, dict):
            raise BitbucketError(UNEXPECTED)
        return data

    async def pr_activity(self, repo: str, pr_id: int) -> list[dict]:
        """The PR's newest activity entries (comments, approvals, change requests, updates), newest first.

        The first page only: older entries are not needed to tell what is new. A non-empty list with no entry of a
        known kind raises, so that a changed response shape never reads as "no activity".
        """
        data = await self._get(API_BASE + self._pr_path(repo, pr_id) + "/activity", {"pagelen": 50})
        values = data.get("values") if isinstance(data, dict) else None
        if not isinstance(values, list):
            raise BitbucketError(UNEXPECTED)
        entries = [v for v in values if isinstance(v, dict)]
        if values and not any(isinstance(e.get(k), dict) for e in entries for k in ACTIVITY_KEYS):
            raise BitbucketError(UNEXPECTED)
        return entries

    async def _all(self, path: str, params: dict) -> list[dict]:
        """Every item of a listing; one still paged after MAX_PAGES raises, since a checked list must be whole."""
        try:
            return await self._pages(path, params, strict=True)
        except TasksTruncated:
            raise BitbucketError(TOO_MANY_ITEMS) from None

    async def pr_comments(self, repo: str, pr_id: int) -> list[dict]:
        fields = "values.id,values.pending,values.deleted,values.user.uuid,next"
        return await self._all(self._pr_path(repo, pr_id) + "/comments", {"pagelen": 100, "fields": fields})

    async def pr_tasks(self, repo: str, pr_id: int) -> list[dict]:
        fields = "values.id,values.pending,values.state,values.creator.uuid,next"
        return await self._all(self._pr_path(repo, pr_id) + "/tasks", {"pagelen": 100, "fields": fields})

    async def pr_thread(self, repo: str, pr_id: int) -> tuple[list[dict], list[dict]]:
        """(comments, tasks) of one PR for the read-only comment popup, fetched when it opens, never polled.

        Each comment: {"id", "parent" (id or None), "author", "created", "raw", "deleted", "pending" (bool or None),
        "inline" ({"path", "line"} or None)}. Each task: {"id", "comment" (id or None), "state", "pending", "raw",
        "author"}. Strings that are missing or not strings become "". A listing past MAX_PAGES raises
        TOO_MANY_ITEMS. Separate from pr_comments / pr_tasks, which the review write guard reads with its own fields.
        """
        path = self._pr_path(repo, pr_id)
        comments = await self._all(path + "/comments", {"pagelen": 100, "fields": THREAD_COMMENT_FIELDS})
        tasks = await self._all(path + "/tasks", {"pagelen": 100, "fields": THREAD_TASK_FIELDS})
        return [c for c in map(_thread_comment, comments) if c], [t for t in map(_thread_task, tasks) if t]

    async def default_reviewers(self, repo: str) -> list[dict]:
        """The repo's effective default reviewers, as user objects (uuid, display_name)."""
        rows = await self._pages(self._repo_path(repo) + "/effective-default-reviewers",
                                 {"pagelen": 100, "fields": "values.user.uuid,values.user.display_name,next"})
        return [r["user"] for r in rows if isinstance(r.get("user"), dict)]

    async def members(self) -> list[dict]:
        """Workspace members, as user objects (uuid, display_name); at most MAX_PAGES pages."""
        rows = await self._pages(f"/workspaces/{_seg(self._cfg.workspace)}/members",
                                 {"pagelen": 100, "fields": "values.user.uuid,values.user.display_name,next"})
        return [r["user"] for r in rows if isinstance(r.get("user"), dict)]

    def _check_write(self) -> None:
        if self.can_write() is False:
            raise BitbucketError(NO_WRITE_SCOPE)

    async def set_reviewers(self, repo: str, pr_id: int, *, title: str, description: str,
                            reviewers: list[str]) -> dict | None:
        """PUT the PR's reviewers (uuids). The title and description go back unchanged, so neither is ever blanked."""
        self._check_write()
        body = {"title": title, "description": description, "reviewers": [{"uuid": u} for u in reviewers]}
        return await self._request("PUT", API_BASE + self._pr_path(repo, pr_id), body=body, write=True)

    async def approve(self, repo: str, pr_id: int, *, undo: bool = False) -> None:
        self._check_write()
        await self._request("DELETE" if undo else "POST", API_BASE + self._pr_path(repo, pr_id) + "/approve",
                            write=True)

    async def request_changes(self, repo: str, pr_id: int, *, undo: bool = False) -> None:
        self._check_write()
        await self._request("DELETE" if undo else "POST",
                            API_BASE + self._pr_path(repo, pr_id) + "/request-changes", write=True)
