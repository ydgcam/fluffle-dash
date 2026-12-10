"""Available tickets: one capped JQL search for Jira issues nobody has claimed."""

from dataclasses import dataclass
from datetime import datetime

from glance.config import JiraConfig, effective_available_jql
from glance.jira_api import JiraClient
from glance.snapshot import SourceError
from glance.sources.jira_sprint import _parse_end

CAP = 50
FIELDS = ["summary", "issuetype", "priority", "created"]


@dataclass(frozen=True)
class AvailableIssue:
    key: str
    summary: str
    type: str
    priority: str | None
    created: datetime | None


@dataclass(frozen=True)
class AvailableView:
    issues: list[AvailableIssue]


def parse_available(raw: list[dict]) -> list[AvailableIssue]:
    out = []
    for item in raw:
        f = item.get("fields") or {}
        out.append(AvailableIssue(
            key=item.get("key", ""),
            summary=f.get("summary") or "",
            type=(f.get("issuetype") or {}).get("name") or "",
            priority=(f.get("priority") or {}).get("name"),
            created=_parse_end(f.get("created")),
        ))
    return out


class AvailableSource:
    def __init__(self, client: JiraClient, cfg: JiraConfig):
        self._client = client
        self._cfg = cfg

    async def fetch(self) -> AvailableView:
        jql = effective_available_jql(self._cfg)
        if not jql:
            raise SourceError("not configured (see glance.example.toml)", stop=True)
        raw = await self._client.search(jql, FIELDS, cap=CAP, page=CAP)
        return AvailableView(parse_available(raw)[:CAP])
