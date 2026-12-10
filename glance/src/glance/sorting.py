"""Column sorting for the sortable panes (sprint, reviews, available).

A pane's rows come in a default order. A column sort is a stable sort on top of it, so rows that tie on the column
keep the default order between them. Rows with no value for the column always go last, in default order, whichever
the direction.
"""

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import TypeVar

T = TypeVar("T")

ASC = "▲"
DESC = "▼"


@dataclass(frozen=True)
class Sort:
    column: str
    desc: bool = False

    @property
    def arrow(self) -> str:
        return DESC if self.desc else ASC


@dataclass(frozen=True)
class Column:
    """A sortable column: its id, the header label it renders under, its first direction, and its sort value (None
    means no value). A key of None means the default order itself."""

    id: str
    label: str
    desc: bool = False
    key: Callable | None = None


def apply(rows: Sequence[T], column: Column, desc: bool) -> list[T]:
    """`rows` (in default order) sorted by `column`, ties and missing values in default order."""
    if column.key is None:
        return list(reversed(rows)) if desc else list(rows)
    keyed = [(row, column.key(row)) for row in rows]
    present = [(row, k) for row, k in keyed if k is not None]
    present.sort(key=lambda pair: pair[1], reverse=desc)  # Python's sort stays stable with reverse=True
    return [row for row, _ in present] + [row for row, k in keyed if k is None]


@dataclass(frozen=True)
class Columns:
    """A pane's sortable columns, left to right as the header shows them, and the one its default order sorts by."""

    columns: tuple[Column, ...]
    default_id: str

    def find(self, column_id: str) -> Column:
        """The column with this id; the default column for an unknown id."""
        by_id = {c.id: c for c in self.columns}
        return by_id.get(column_id) or by_id.get(self.default_id) or self.columns[0]

    @property
    def default(self) -> Sort:
        return Sort(self.default_id, self.find(self.default_id).desc)

    def sort_rows(self, rows: Sequence[T], sort: Sort) -> list[T]:
        return apply(rows, self.find(sort.column), sort.desc)

    def moved(self, sort: Sort, shown: Sequence[str], step: int) -> Sort:
        """The sort after ←/→: the next shown column left or right (no wrap), in its own first direction. When the
        sort column is no longer shown (the pane got narrower), the step starts from the default column."""
        order = [c.id for c in self.columns if c.id in shown]
        if not order:
            return sort
        start = sort.column if sort.column in order else self.default_id
        at = order.index(start) if start in order else 0
        target = order[max(0, min(len(order) - 1, at + step))]
        if target == sort.column:
            return sort
        return Sort(target, self.find(target).desc)

    def tag(self, sort: Sort) -> str | None:
        """The title hint, "sort <column> ▲", or None for the pane's default order."""
        return None if sort == self.default else f"sort {self.find(sort.column).id} {sort.arrow}"

    def label(self, sort: Sort) -> str | None:
        """The header label the arrow goes on, or None when the sort column has no header cell (available's rank)."""
        return self.find(sort.column).label or None


def flipped(sort: Sort) -> Sort:
    return Sort(sort.column, not sort.desc)
