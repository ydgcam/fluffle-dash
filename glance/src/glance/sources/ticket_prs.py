"""PRs for the sprint's tickets and worktree branches' tickets, in every state, for the swimlane check and cleanup.

Keys go in chunks; per chunk, one query for the operator's own PRs across the workspace, then one per configured
reviews repo for anyone's. Any failed call fails the whole fetch: a PR left out would read as "no PR" and give a
false flag.
"""

from glance import debuglog
from glance.bitbucket_api import UNEXPECTED, BitbucketClient, BitbucketError
from glance.config import ReviewsConfig
from glance.sprint_flags import PullRequest, TicketPrs


KEY_CHUNK = 20  # keys per query, so the BBQL `q` stays short enough however many tickets there are


def _text(obj, *path: str) -> str:
    for part in path:
        obj = obj.get(part) if isinstance(obj, dict) else None
    return obj if isinstance(obj, str) else ""


def parse_prs(rows: list[dict]) -> list[PullRequest]:
    """Rows with an int id, a destination repo and a state; anything else is left out."""
    out = []
    for row in rows:
        pr_id = row.get("id")
        repo = _text(row, "destination", "repository", "full_name")
        state = _text(row, "state")
        if not isinstance(pr_id, int) or isinstance(pr_id, bool) or not repo or not state:
            continue
        out.append(PullRequest(
            repo=repo,
            id=pr_id,
            branch=_text(row, "source", "branch", "name"),
            title=_text(row, "title"),
            state=state,
            draft=row.get("draft") is True,
        ))
    return out


class TicketPrsSource:
    def __init__(self, client: BitbucketClient, cfg: ReviewsConfig):
        self._client = client
        self._cfg = cfg
        self._me: str | None = cfg.me_uuid or None

    async def _whoami(self) -> str:
        if self._me is None:
            me = (await self._client.me()).get("uuid")
            if not isinstance(me, str) or not me:
                raise BitbucketError(UNEXPECTED)
            self._me = me
            debuglog.add_literal(me)
        return self._me

    async def fetch(self, keys: list[str]) -> TicketPrs:
        """The PRs for `keys` (deduplicated by repo and id). With no keys, nothing is called."""
        keys = sorted(set(keys))
        if not keys:
            return TicketPrs(frozenset(), ())
        me = await self._whoami()
        rows: list[dict] = []
        for start in range(0, len(keys), KEY_CHUNK):
            chunk = keys[start:start + KEY_CHUNK]
            rows += await self._client.ticket_prs(chunk, author=me)
            for repo in self._cfg.repos:
                rows += await self._client.ticket_prs(chunk, repo=repo)
        found: dict[tuple[str, int], PullRequest] = {}
        for pr in parse_prs(rows):
            found.setdefault((pr.repo.casefold(), pr.id), pr)
        ordered = sorted(found.values(), key=lambda p: (p.repo.casefold(), p.id))
        return TicketPrs(frozenset(keys), tuple(ordered))
