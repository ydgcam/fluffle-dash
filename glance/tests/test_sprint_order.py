from datetime import datetime, timedelta, timezone

from glance.sources.jira_sprint import Issue, Sprint, SprintGroup, SprintView
from glance.sorting import Sort
from glance.sources.ticket_repos import resolve
from glance.sprint_order import arrange, ordered_keys

NOW = datetime(2026, 12, 7, 12, tzinfo=timezone.utc)


def issue(key, status="To Do", category="new", days=None, priority=None):
    since = NOW - timedelta(days=days) if days is not None else None
    return Issue(key, "s", status, category, "Story", priority, None, (), since=since)


def group(issues):
    return SprintGroup(Sprint(1, "S", "active", None), issues, {}, None, None)


def keys(sections):
    return [[i.key for i in s.issues] for s in sections]


ISSUES = [
    issue("D-1", "Done", "done", 9),
    issue("D-2", "In Review", "indeterminate", 1),
    issue("D-3", "To Do", "new", 2),
    issue("D-4", "In Progress", "indeterminate", 5),
    issue("D-5", "To Do", "new", 6),
    issue("D-6", "In Progress", "indeterminate", None),
    issue("D-7", "In Progress", "indeterminate", 3),
]
BRANCHES = {"D-2": ("api",), "D-3": ("web", "api"), "D-4": ("web",), "D-7": ("api",)}


def resolved(branches, project_repos=None, keys=()):
    return {k: resolve(k, project_repos or {}, branches.get(k, ())) for k in {*branches, *keys}}


REPOS = resolved(BRANCHES, keys=[i.key for i in ISSUES])


def test_default_status_then_longest_first_unknown_last():
    out = arrange(group(ISSUES), REPOS, Sort("status"), False, NOW)
    assert [s.title for s in out] == [None]
    # category: new, indeterminate, done; then status name; then longest in status; unknown since last.
    assert keys(out) == [["D-5", "D-3", "D-4", "D-7", "D-6", "D-2", "D-1"]]


def test_repo_sort_uses_first_branch_repo_and_puts_unmapped_last():
    out = arrange(group(ISSUES), REPOS, Sort("repo"), False, NOW)
    assert keys(out) == [["D-3", "D-7", "D-2", "D-4", "D-5", "D-6", "D-1"]]


def test_group_by_repo_sections_unmapped_last():
    out = arrange(group(ISSUES), REPOS, Sort("status"), True, NOW)
    assert [s.title for s in out] == ["api", "web", "unmapped: D"]
    assert keys(out) == [["D-3", "D-7", "D-2"], ["D-4"], ["D-5", "D-6", "D-1"]]


def test_ordered_keys_follow_display_and_dedupe_across_sprints():
    g1 = group([ISSUES[0], ISSUES[4]])
    g2 = SprintGroup(None, [ISSUES[4], ISSUES[2]], {}, None, None)
    view = SprintView([g1, g2])
    assert ordered_keys(view, {}, Sort("status"), False, NOW) == ["D-5", "D-1", "D-3"]
    assert ordered_keys(None, {}, Sort("status"), False, NOW) == []


def test_column_sorts_keep_status_order_on_ties_and_missing_last():
    order = lambda sort: keys(arrange(group(ISSUES), REPOS, sort, False, NOW))[0]  # noqa: E731
    assert order(Sort("status", True)) == ["D-1", "D-2", "D-6", "D-7", "D-4", "D-3", "D-5"]  # the default, reversed
    assert order(Sort("age", True)) == ["D-1", "D-5", "D-4", "D-7", "D-3", "D-2", "D-6"]  # longest first, unknown last
    assert order(Sort("age")) == ["D-2", "D-3", "D-7", "D-4", "D-5", "D-1", "D-6"]  # unknown last either way
    # Repo descending: web before api, ties in status order, unmapped still last.
    assert order(Sort("repo", True)) == ["D-4", "D-3", "D-7", "D-2", "D-5", "D-6", "D-1"]


def test_key_sort_is_numeric_and_summary_sort_ignores_case():
    issues = [issue("D-10"), issue("D-9"), issue("C-2")]
    out = keys(arrange(group(issues), {}, Sort("key"), False, NOW))[0]
    assert out == ["C-2", "D-9", "D-10"]
    named = [Issue("D-1", "beta", "To Do", "new", "Story", None, None, ()),
             Issue("D-2", "Alpha", "To Do", "new", "Story", None, None, ())]
    assert keys(arrange(group(named), {}, Sort("summary"), False, NOW))[0] == ["D-2", "D-1"]


def test_priority_sort_highest_first_ties_in_status_order_missing_last():
    issues = [issue("D-1", "Done", "done", priority="High"), issue("D-2"), issue("D-3", priority="Low"),
              issue("D-4", "In Progress", "indeterminate", priority="Highest"), issue("D-5", priority="High"),
              issue("D-6", priority="Custom")]
    order = lambda sort: keys(arrange(group(issues), {}, sort, False, NOW))[0]  # noqa: E731
    # An unlisted name (Custom) ranks as medium; no priority sorts last either way.
    assert order(Sort("priority", True)) == ["D-4", "D-5", "D-1", "D-6", "D-3", "D-2"]
    assert order(Sort("priority")) == ["D-3", "D-6", "D-5", "D-1", "D-4", "D-2"]


def test_grouping_keeps_any_column_sort_inside_each_repo():
    out = arrange(group(ISSUES), REPOS, Sort("age", True), True, NOW)
    assert [s.title for s in out] == ["api", "web", "unmapped: D"]
    assert keys(out) == [["D-7", "D-3", "D-2"], ["D-4"], ["D-1", "D-5", "D-6"]]


def test_project_map_wins_over_branches_for_grouping_and_sort():
    issues = [issue("P-1"), issue("P-2", days=3), issue("S-1"), issue("O-1"), issue("O-2")]
    # P-2's branch is in svc (say, a migration) but P maps to web: it stays in web's group.
    repos = resolved({"P-2": ("svc",), "O-1": ("tools",)}, {"P": "web", "S": "svc"},
                     keys=[i.key for i in issues])
    out = arrange(group(issues), repos, Sort("status"), True, NOW)
    assert [s.title for s in out] == ["svc", "tools", "web", "unmapped: O"]
    assert keys(out) == [["S-1"], ["O-1"], ["P-2", "P-1"], ["O-2"]]
    sorted_by_repo = keys(arrange(group(issues), repos, Sort("repo"), False, NOW))[0]
    assert sorted_by_repo == ["S-1", "O-1", "P-2", "P-1", "O-2"]


def test_unmapped_groups_sort_by_project_after_every_repo():
    issues = [issue("Z-1"), issue("A-1"), issue("M-1")]
    repos = resolved({}, {"M": "zz-last-repo"}, keys=[i.key for i in issues])
    out = arrange(group(issues), repos, Sort("status"), True, NOW)
    assert [s.title for s in out] == ["zz-last-repo", "unmapped: A", "unmapped: Z"]


def test_a_key_missing_from_the_map_counts_as_unmapped():
    out = arrange(group([issue("Q-1")]), {}, Sort("status"), True, NOW)
    assert [s.title for s in out] == ["unmapped: Q"]
