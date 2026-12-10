"""Open sprint(s) from one JQL search: issues grouped by active sprint, with progress."""

import re
from dataclasses import dataclass, replace
from datetime import datetime, timezone

from glance.config import JiraConfig
from glance.jira_api import JiraClient, JiraError

CATEGORIES = ("new", "indeterminate", "done")
_OFFSET_RE = re.compile(r"([+-])(\d{2})(\d{2})$")


@dataclass(frozen=True)
class Sprint:
    id: int
    name: str
    state: str
    end: datetime | None


@dataclass(frozen=True)
class Issue:
    key: str
    summary: str
    status: str
    category: str
    type: str
    priority: str | None
    points: float | None
    sprints: tuple[Sprint, ...]
    id: str = ""
    created: datetime | None = None
    since: datetime | None = None  # entered the current status: last status change, else created


@dataclass(frozen=True)
class SprintGroup:
    sprint: Sprint | None
    issues: list[Issue]
    counts: dict[str, int]
    points_done: float | None
    points_total: float | None


@dataclass(frozen=True)
class SprintView:
    groups: list[SprintGroup]
    note: str | None = None  # a degraded-but-shown condition, e.g. the changelog call failed


def find_sprint_field(fields: list[dict]) -> str | None:
    """Id of the Jira Software sprint field, or None."""
    for f in fields:
        names = [str(n).lower() for n in f.get("clauseNames") or []]
        if "sprint" not in names:
            continue
        custom = (f.get("schema") or {}).get("custom")
        if custom and not str(custom).endswith(":gh-sprint"):
            continue
        return f.get("id")
    return None


def _parse_time(value) -> datetime | None:
    """tz-aware datetime from a Jira timestamp, tolerating 'Z' and '+HHMM'; None if unparseable."""
    if not isinstance(value, str):
        return None
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    text = _OFFSET_RE.sub(r"\1\2:\3", text)
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


_parse_end = _parse_time


def _active_sprints(value) -> tuple[Sprint, ...]:
    if not isinstance(value, list):
        return ()
    out = []
    for s in value:
        if not isinstance(s, dict) or s.get("state") != "active":
            continue
        sid, name = s.get("id"), s.get("name")
        if sid is None or name is None:
            continue
        try:
            sid = int(sid)
        except (TypeError, ValueError):
            continue
        out.append(Sprint(sid, str(name), "active", _parse_end(s.get("endDate"))))
    return tuple(out)


def _points(value) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def parse_issues(raw: list[dict], sprint_field: str, points_field: str | None) -> list[Issue]:
    """Issues with only their active sprints kept."""
    out = []
    for item in raw:
        f = item.get("fields") or {}
        status = f.get("status") or {}
        priority = f.get("priority") or {}
        out.append(Issue(
            key=item.get("key", ""),
            summary=f.get("summary") or "",
            status=status.get("name") or "",
            category=(status.get("statusCategory") or {}).get("key") or "new",
            type=(f.get("issuetype") or {}).get("name") or "",
            priority=priority.get("name"),
            points=_points(f.get(points_field)) if points_field else None,
            sprints=_active_sprints(f.get(sprint_field)),
            id=str(item.get("id") or ""),
            created=_parse_time(f.get("created")),
        ))
    return out


def _group(sprint: Sprint | None, issues: list[Issue]) -> SprintGroup:
    counts = dict.fromkeys(CATEGORIES, 0)
    for i in issues:
        if i.category in counts:
            counts[i.category] += 1
    pointed = [i for i in issues if i.points is not None]
    if not pointed:
        return SprintGroup(sprint, issues, counts, None, None)
    done = sum(i.points for i in pointed if i.category == "done")
    return SprintGroup(sprint, issues, counts, done, sum(i.points for i in pointed))


def last_status_change(logs: list) -> dict[str, datetime]:
    """Issue id -> time of its latest changelog history that changed the status."""
    out: dict[str, datetime] = {}
    for log in logs:
        if not isinstance(log, dict) or not log.get("issueId"):
            continue
        issue_id = str(log["issueId"])
        for history in log.get("changeHistories") or []:
            if not isinstance(history, dict):
                continue
            items = history.get("items") or []
            if not any(isinstance(it, dict) and "status" in (it.get("fieldId"), it.get("field")) for it in items):
                continue
            when = _parse_time(history.get("created"))
            if when is not None and (issue_id not in out or when > out[issue_id]):
                out[issue_id] = when
    return out


def build_view(issues: list[Issue]) -> SprintView:
    """One group per active sprint (by end date, None last, then id); sprintless issues last."""
    by_id: dict[int, tuple[Sprint, list[Issue]]] = {}
    loose = []
    for issue in issues:
        if not issue.sprints:
            loose.append(issue)
        for s in issue.sprints:
            by_id.setdefault(s.id, (s, []))[1].append(issue)
    far = datetime.max.replace(tzinfo=timezone.utc)
    ordered = sorted(by_id.values(), key=lambda t: (t[0].end is None, t[0].end or far, t[0].id))
    groups = [_group(s, iss) for s, iss in ordered]
    if loose:
        groups.append(_group(None, loose))
    return SprintView(groups)


def days_left(sprint: Sprint, now: datetime) -> int | None:
    """Whole days until the sprint ends (floor); 0 once it has passed; None without an end."""
    if sprint.end is None:
        return None
    return max(0, int((sprint.end - now).total_seconds() // 86400))


class SprintSource:
    def __init__(self, client: JiraClient, cfg: JiraConfig):
        self._client = client
        self._cfg = cfg
        self._sprint_field = cfg.sprint_field or None
        self.latest_sprints: list[Sprint] = []

    async def _field(self) -> str:
        if not self._sprint_field:
            found = find_sprint_field(await self._client.fields())
            if not found:
                raise JiraError("no sprint field found; set jira.sprint_field")
            self._sprint_field = found
        return self._sprint_field

    async def fetch(self) -> SprintView:
        sprint_field = await self._field()
        points_field = self._cfg.points_field or None
        fields = ["summary", "status", "issuetype", "priority", "created", sprint_field]
        if points_field:
            fields.append(points_field)
        raw = await self._client.search(self._cfg.jql, fields)
        issues, note = await self._with_since(parse_issues(raw, sprint_field, points_field))
        view = replace(build_view(issues), note=note)
        self.latest_sprints = [g.sprint for g in view.groups if g.sprint]
        return view

    async def _with_since(self, issues: list[Issue]) -> tuple[list[Issue], str | None]:
        """Fill each issue's `since` from the status changelog. Only auth and rate-limit errors propagate: the
        column is enrichment, so any other changelog failure keeps the issues and reports a note instead."""
        try:
            changed = last_status_change(await self._client.status_changes([i.id for i in issues if i.id]))
        except JiraError as e:
            if e.stop or e.pause or e.status == 429:
                raise
            return issues, "time in status unavailable"
        return [replace(i, since=changed.get(i.id) or i.created) for i in issues], None
