"""Jira priority names: their sort rank and the blank header label the ticket panes give the marker column."""

from fluffle.common import clean

LABEL = " "  # the priority marker's column has a blank header; sorted by it, the header is the arrow alone

# Priority -> rank for sorting, highest first by default; a name not listed ranks as medium.
_RANK = {"blocker": 6, "highest": 5, "critical": 5, "high": 4, "medium": 3, "low": 2, "minor": 2,
         "lowest": 1, "trivial": 1}


def rank(name: str | None) -> int | None:
    """The sort key for a priority name; None (sorted last either way) when the issue has no priority."""
    return _RANK.get(clean(name).lower(), 3) if name else None
