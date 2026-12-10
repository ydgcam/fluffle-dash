"""Async Jira Cloud client (gateway base). The token is fetched per request and never kept or shown."""

import asyncio
import time
from collections.abc import Callable
from urllib.parse import quote

import httpx

from .config import JiraConfig, is_https_url
from .secret import SecretMissing
from .snapshot import SourceError

AUTH_FAILED = "auth failed (run glance doctor)"
ISSUE_TTL = 60.0  # seconds an issue() result is reused, so reopening a description popup is instant


class JiraError(SourceError):
    """A Jira call failed. The message is built only from status codes and Jira's own error text."""

    def __init__(self, message: str, *, status: int | None = None, stop: bool = False,
                 pause: bool = False, retry_after: float | None = None):
        super().__init__(message, stop=stop, pause=pause, retry_after=retry_after)
        self.status = status


def error_text(resp: httpx.Response) -> str:
    """'<status>: ' plus Jira's errorMessages and errors, truncated to 200 chars. No headers, no URL."""
    parts: list[str] = []
    try:
        body = resp.json()
    except ValueError:
        body = None
    if isinstance(body, dict):
        msgs = body.get("errorMessages")
        if isinstance(msgs, list):
            parts.extend(str(m) for m in msgs)
        errs = body.get("errors")
        if isinstance(errs, dict):
            parts.extend(f"{k}: {v}" for k, v in errs.items())
    text = str(resp.status_code)
    if parts:
        text += ": " + "; ".join(parts)
    return text[:200]


def _seg(value: object) -> str:
    """One URL path segment, fully percent-encoded."""
    return quote(str(value), safe="")


def _retry_after(resp: httpx.Response) -> float | None:
    try:
        return float(resp.headers["Retry-After"])
    except (KeyError, ValueError):
        return None


class JiraClient:
    def __init__(self, cfg: JiraConfig, *, token: Callable[[], str],
                 transport: httpx.AsyncBaseTransport | None = None, timeout: float = 15.0,
                 clock: Callable[[], float] = time.monotonic):
        self._cfg = cfg
        self._clock = clock
        self._issues: dict[str, tuple[float, dict]] = {}  # key -> (fetched_at, issue()'s result)
        self._token = token
        if not is_https_url(cfg.api_base):
            raise ValueError("api_base must be https")
        self._base = cfg.api_base.rstrip("/")
        self._http = httpx.AsyncClient(transport=transport, timeout=timeout)

    async def aclose(self) -> None:
        await self._http.aclose()

    async def _request(self, method: str, path: str, *, json: dict | None = None,
                       params: dict | None = None) -> httpx.Response:
        try:
            tok = await asyncio.to_thread(self._token)
        except SecretMissing:
            raise JiraError("token not found in secret store", pause=True) from None
        auth = httpx.BasicAuth(self._cfg.email, tok)
        failed: str | None = None
        resp: httpx.Response | None = None
        try:
            resp = await self._http.request(method, self._base + path, json=json, params=params, auth=auth)
        except (httpx.HTTPError, httpx.InvalidURL) as exc:
            # Keep only the type name: the exception's request carries the Authorization header.
            failed = type(exc).__name__
        finally:
            tok = ""
            auth = None
        if failed is not None or resp is None:
            # Raised outside the except block, so neither __context__ nor __cause__ holds the httpx error.
            raise JiraError(f"network: {failed}")
        code = resp.status_code
        if code in (401, 403):
            raise JiraError(AUTH_FAILED, status=code, pause=True)
        if code == 429 or code >= 500:
            raise JiraError(error_text(resp), status=code, retry_after=_retry_after(resp))
        if not 200 <= code < 300:
            raise JiraError(error_text(resp), status=code)
        return resp

    async def _json(self, method: str, path: str, **kw):
        resp = await self._request(method, path, **kw)
        try:
            return resp.json()
        except ValueError:
            raise JiraError("unexpected response", status=resp.status_code) from None

    async def myself(self) -> dict:
        return await self._json("GET", "/rest/api/3/myself")

    async def search(self, jql: str, fields: list[str], *, cap: int = 200, page: int = 100) -> list[dict]:
        page = max(1, page)
        out: list[dict] = []
        next_token: str | None = None
        seen: set[str] = set()
        for _ in range(cap // page + 2):
            if len(out) >= cap:
                break
            body: dict = {"jql": jql, "fields": fields, "maxResults": min(page, cap - len(out))}
            if next_token:
                body["nextPageToken"] = next_token
            data = await self._json("POST", "/rest/api/3/search/jql", json=body)
            if not isinstance(data, dict):
                raise JiraError("unexpected response")
            issues = data.get("issues") or []
            out.extend(issues)
            next_token = data.get("nextPageToken")
            if not issues or not isinstance(next_token, str) or not next_token or data.get("isLast") is True \
                    or next_token in seen:
                break
            seen.add(next_token)
        return out[:cap]

    async def status_changes(self, ids: list[str], *, pages: int = 20) -> list[dict]:
        """Status-only changelogs for issue ids (bulkfetch), every page concatenated; [] without ids."""
        if not ids:
            return []
        out: list[dict] = []
        next_token: str | None = None
        seen: set[str] = set()
        for _ in range(pages):
            body: dict = {"issueIdsOrKeys": ids, "fieldIds": ["status"], "maxResults": 1000}
            if next_token:
                body["nextPageToken"] = next_token
            data = await self._json("POST", "/rest/api/3/changelog/bulkfetch", json=body)
            if not isinstance(data, dict):
                raise JiraError("unexpected response")
            out.extend(x for x in data.get("issueChangeLogs") or [] if isinstance(x, dict))
            next_token = data.get("nextPageToken")
            if not isinstance(next_token, str) or not next_token or next_token in seen:
                break
            seen.add(next_token)
        return out

    async def fields(self) -> list[dict]:
        return await self._json("GET", "/rest/api/3/field")

    async def _paged(self, path: str, keys: tuple[str, ...]) -> list[dict]:
        out: list[dict] = []
        start = 0
        while True:
            data = await self._json("GET", path, params={"startAt": start, "maxResults": 50})
            if not isinstance(data, dict):
                raise JiraError("unexpected response")
            items = next((data[k] for k in keys if isinstance(data.get(k), list)), [])
            out.extend(items)
            start += len(items)
            if not items or data.get("isLast") is True:
                break
            if "isLast" not in data and (not isinstance(data.get("total"), int) or start >= data["total"]):
                break
        return out

    async def issue_types(self, project: str) -> list[dict]:
        return await self._paged(f"/rest/api/3/issue/createmeta/{_seg(project)}/issuetypes", ("issueTypes", "values"))

    async def create_fields(self, project: str, type_id: str) -> list[dict]:
        return await self._paged(
            f"/rest/api/3/issue/createmeta/{_seg(project)}/issuetypes/{_seg(type_id)}", ("fields", "values"),
        )

    async def create_issue(self, payload: dict) -> str:
        data = await self._json("POST", "/rest/api/3/issue", json=payload)
        key = data.get("key") if isinstance(data, dict) else None
        if not isinstance(key, str):
            raise JiraError("unexpected response")
        return key

    async def add_to_sprint(self, sprint_id: int, key: str) -> None:
        await self._request("POST", f"/rest/agile/1.0/sprint/{sprint_id}/issue", json={"issues": [key]})

    async def transitions(self, key: str) -> dict:
        """The transitions this account may run on the issue now, with each one's screen fields (required, default)."""
        return await self._json("GET", f"/rest/api/3/issue/{_seg(key)}/transitions",
                                params={"expand": "transitions.fields"})

    async def issue(self, key: str, *, fresh: bool = False) -> dict:
        """{"key", "summary", "description"} for one issue, read on demand (the description popup), never polled.

        description is Jira's ADF document (a dict) or None. A result is reused for ISSUE_TTL seconds unless `fresh`
        (the description editor reads past the cache); an error is never cached.
        """
        now = self._clock()
        hit = self._issues.get(key)
        if not fresh and hit is not None and now - hit[0] < ISSUE_TTL:
            return hit[1]
        data = await self._json("GET", f"/rest/api/3/issue/{_seg(key)}", params={"fields": "summary,description"})
        fields = data.get("fields") if isinstance(data, dict) else None
        if not isinstance(fields, dict):
            raise JiraError("unexpected response")
        summary, description = fields.get("summary"), fields.get("description")
        out = {
            "key": data.get("key") if isinstance(data.get("key"), str) else key,
            "summary": summary if isinstance(summary, str) else "",
            "description": description if isinstance(description, dict) else None,
        }
        # Expired entries go on the next write, so the cache never outgrows what was opened in the last minute.
        self._issues = {k: v for k, v in self._issues.items() if now - v[0] < ISSUE_TTL}
        self._issues[key] = (now, out)
        return out

    async def update_description(self, key: str, description: dict | None) -> None:
        """Set the issue's description (ADF, or None to clear it), and nothing else; drops its cached issue()."""
        self._issues.pop(key, None)
        try:
            await self._request("PUT", f"/rest/api/3/issue/{_seg(key)}", json={"fields": {"description": description}})
        finally:
            self._issues.pop(key, None)

    async def transition(self, key: str, transition_id: str) -> None:
        """Run one transition, with no fields: callers only send transitions without required fields to fill."""
        await self._request("POST", f"/rest/api/3/issue/{_seg(key)}/transitions",
                            json={"transition": {"id": transition_id}})
