import asyncio
import json
from datetime import datetime, timedelta, timezone

import pytest

from fluffle import client
from fluffle.state import ACTIVE, HELD, IDLE, WAITING, SessionState
from glance import needs
from glance.config import NeedsConfig
from glance.sources.reviews import COMMENT, TASK, UPDATE, PrEvent, ReviewItem
from glance.sources.sessions import Session, SessionRow

T0 = datetime(2026, 12, 14, 10, 0, tzinfo=timezone.utc)


def item(pr_id=1, *, authored=True, updated=T0, changes=False, title="Fix it", events=()) -> ReviewItem:
    return ReviewItem("mine" if authored else "review", "shop", pr_id, title,
                      f"https://bb.test/shop/pull-requests/{pr_id}", updated, changes_requested=changes,
                      authored=authored, events=events)


def row(name, state, *, sid=None, pid=None) -> SessionRow:
    return SessionRow(Session(sid or f"sess-{name}", name, "interactive", "idle", "/tmp", None, pid, state=state), "—")


def after(minutes, kind=COMMENT) -> PrEvent:
    return PrEvent(kind, T0 + timedelta(minutes=minutes))


def run(coro):
    return asyncio.run(coro)


# ---- fetch: the held count


def test_fetch_reads_held_and_runs_nothing():
    assert run(needs.fetch(lambda: {"held": 2})) == needs.Raw(2)
    assert run(needs.fetch(lambda: {"held": 0})) == needs.Raw(0)


@pytest.mark.parametrize("roster", [
    lambda: {},  # an older fluffled: no held key
    lambda: {"held": "3"},
    lambda: {"held": -1},
    lambda: {"held": True},
])
def test_fetch_held_unknown_when_roster_lacks_a_count(roster):
    assert run(needs.fetch(roster)).held is None


@pytest.mark.parametrize("exc", [client.NotRunning("off"), client.DaemonError("operator only: x")])
def test_fetch_held_unknown_when_fluffled_refuses(exc):
    def roster():
        raise exc

    assert run(needs.fetch(roster)).held is None


# ---- seen state


def test_seed_marks_new_prs_seen_unless_changes_requested():
    seen = needs.seed({}, [item(1), item(2, changes=True)])
    assert seen == {"shop#1": needs.stamp(T0), "shop#2": ""}
    assert needs.seed(seen, [item(1, updated=T0 + timedelta(hours=1))]) is seen  # known: unchanged


def test_seed_marks_review_items_too():
    seen = needs.seed({"shop#1": needs.stamp(T0)}, [item(1), item(3, authored=False, updated=T0 + timedelta(hours=1))])
    assert seen == {"shop#1": needs.stamp(T0), "shop#3": needs.stamp(T0 + timedelta(hours=1))}
    later = item(3, authored=False, updated=T0 + timedelta(hours=2), events=(after(90, UPDATE),))
    assert needs.pr_news(item(3, authored=False, updated=T0 + timedelta(hours=1)), seen) is None  # no flood
    assert needs.is_new(later, seen) and not needs.is_new(later, needs.mark(seen, later))


def test_seed_and_mark_cover_events_newer_than_the_update():
    # Bitbucket need not move a PR's updated time for every event: a later task must not flood or stick.
    late = item(1, events=(after(5, TASK),))
    seen = needs.seed({}, [late])
    assert seen == {"shop#1": needs.stamp(T0 + timedelta(minutes=5))} and needs.pr_news(late, seen) is None
    seen = needs.mark({"shop#1": needs.stamp(T0 - timedelta(minutes=1))}, late)
    assert needs.pr_news(late, seen) is None


def test_seed_drops_prs_no_longer_listed_only_when_asked():
    seen = {"shop#1": needs.stamp(T0), "shop#9": needs.stamp(T0)}
    assert needs.seed(seen, [item(1)], prune=False) == seen
    assert needs.seed(seen, [item(1)], prune=True) == {"shop#1": needs.stamp(T0)}
    assert needs.seed(seen, [item(9, authored=False)], prune=True) == {"shop#9": needs.stamp(T0)}


def test_pr_is_new_after_an_update_and_mark_clears_it():
    seen = needs.seed({}, [item(1)])
    later = item(1, updated=T0 + timedelta(minutes=5))
    assert not needs.is_new(item(1), seen) and needs.is_new(later, seen)
    seen = needs.mark(seen, later)
    assert not needs.is_new(later, seen)
    assert not needs.is_new(item(7), seen)  # never seeded: not new


def test_seen_file_round_trip_atomic_and_tolerant(tmp_path):
    path = tmp_path / "glance" / "seen.json"
    assert needs.load_seen(path) == {}
    needs.save_seen(path, {"shop#1": "x"})
    assert json.loads(path.read_text()) == {"prs": {"shop#1": "x"}}
    assert list(path.parent.iterdir()) == [path]  # no temp file left behind
    path.write_text("{not json")
    assert needs.load_seen(path) == {}
    path.write_text('{"prs": {"a": 1, "b": "ok"}}')
    assert needs.load_seen(path) == {"b": "ok"}


def test_seen_path_honours_xdg_state_home(tmp_path):
    assert needs.seen_path({"XDG_STATE_HOME": str(tmp_path)}) == tmp_path / "glance" / "seen.json"
    assert needs.seen_path({"HOME": "/h"}).parts[-3:] == ("state", "glance", "seen.json")


# ---- PR news


def test_pr_news_authored_counts_others_responses():
    seen = {"shop#1": needs.stamp(T0)}
    events = (after(-5), after(3), after(4), after(6, TASK))
    assert needs.pr_news(item(1, updated=T0 + timedelta(minutes=6), events=events), seen) == "2 comments, 1 task"


def test_pr_news_authored_ignores_update_only():
    seen = {"shop#1": needs.stamp(T0)}
    assert needs.pr_news(item(1, updated=T0 + timedelta(minutes=2), events=(after(2, UPDATE),)), seen) is None


def test_pr_news_review_item_counts_update():
    seen = {"shop#4": needs.stamp(T0)}
    got = needs.pr_news(item(4, authored=False, updated=T0 + timedelta(minutes=2), events=(after(2, UPDATE),)), seen)
    assert got == "updated"


def test_pr_news_joins_every_kind_in_order_and_singular():
    seen = {"shop#4": needs.stamp(T0)}
    kinds = ("update", "comment", "task", "task", "approval", "changes")
    events = tuple(after(n + 1, k) for n, k in enumerate(kinds))
    got = needs.pr_news(item(4, authored=False, updated=T0 + timedelta(minutes=9), events=events), seen)
    assert got == "changes requested, approved, 1 comment, 2 tasks, updated"
    authored = needs.pr_news(item(4, updated=T0 + timedelta(minutes=9), events=events), seen)
    assert authored == "changes requested, approved, 1 comment, 2 tasks"


def test_pr_news_event_at_the_mark_is_old():
    seen = {"shop#1": needs.stamp(T0)}
    assert needs.pr_news(item(1, events=(PrEvent(COMMENT, T0),)), seen) is None


def test_pr_news_unknown_events_falls_back():
    seen = {"shop#1": needs.stamp(T0), "shop#4": needs.stamp(T0)}
    later = T0 + timedelta(minutes=1)
    assert needs.pr_news(item(1, updated=later, events=None), seen) == "new activity"
    assert needs.pr_news(item(4, authored=False, updated=later, events=None), seen) == "new activity"
    assert needs.pr_news(item(1, events=None), seen) is None  # not updated since the mark


def test_pr_news_changes_requested_seed_and_unseeded():
    assert needs.pr_news(item(2, changes=True), {"shop#2": ""}) == "changes requested"
    assert needs.pr_news(item(2, changes=True, events=None), {"shop#2": ""}) == "changes requested"
    assert needs.pr_news(item(7, updated=T0 + timedelta(hours=1), events=(after(5),)), {}) is None


# ---- collect and badge


def test_collect_counts_only_held_sessions():
    rows = [
        row("busy", SessionState(ACTIVE, "active", T0.timestamp())),
        row("asking", SessionState(WAITING, "(waiting)", T0.timestamp())),
        row("quiet", SessionState(IDLE, "idle", None)),
        row("hoppy", SessionState(HELD, "(held) start·7 plan", T0.timestamp()), sid="sess-h"),
        SessionRow(Session("sess-bg", "nightly", "background", "blocked", "/tmp", None, None), "—"),
    ]
    got = needs.collect(needs.Raw(None), rows, [], {}, NeedsConfig())
    assert got == [needs.Need("session", "hoppy: (held) start·7 plan", "sess-h")]


def test_collect_labels_a_session_as_the_sessions_pane_does():
    held = SessionState(HELD, "(held) question", None)
    rows = [row("", held, sid="abcdef1234567890"), row("hop\x07py", held, sid="sess-h")]
    got = needs.collect(needs.Raw(None), rows, [], {}, NeedsConfig())
    assert [n.label for n in got] == ["abcdef12: (held) question", "hoppy: (held) question"]


def test_collect_all_three_kinds_in_order():
    seen = needs.seed({}, [item(1), item(2, changes=True), item(3, authored=False)])
    items = [item(1, updated=T0 + timedelta(minutes=1), events=(after(1),)), item(2, changes=True),
             item(3, authored=False, updated=T0 + timedelta(minutes=2), events=(after(2, UPDATE),))]
    rows = [row("hoppy", SessionState(HELD, "(held) question", None), sid="sess-h")]
    got = needs.collect(needs.Raw(2), rows, items, seen, NeedsConfig())
    assert got == [
        needs.Need("session", "hoppy: (held) question", "sess-h"),
        needs.Need("fluffle", "2 fluffle requests held for you", None),
        needs.Need("pr", "shop#1 1 comment: Fix it", "https://bb.test/shop/pull-requests/1"),
        needs.Need("pr", "shop#2 changes requested: Fix it", "https://bb.test/shop/pull-requests/2"),
        needs.Need("pr", "shop#3 updated: Fix it", "https://bb.test/shop/pull-requests/3"),
    ]


def test_collect_respects_reviews_flag():
    seen = {"shop#1": needs.stamp(T0), "shop#3": needs.stamp(T0)}
    items = [item(1, updated=T0 + timedelta(minutes=1), events=(after(1),)),
             item(3, authored=False, updated=T0 + timedelta(minutes=1), events=(after(1),))]
    assert [n.label for n in needs.collect(needs.Raw(None), [], items, seen, NeedsConfig(reviews=False))] == [
        "shop#1 1 comment: Fix it"]
    assert [n.label for n in needs.collect(needs.Raw(None), [], items, seen, NeedsConfig(prs=False))] == [
        "shop#3 1 comment: Fix it"]


def test_collect_respects_config_and_singular():
    rows = [row("hoppy", SessionState(HELD, "(held) question", None))]
    cfg = NeedsConfig(sessions=False, prs=False)
    got = needs.collect(needs.Raw(1), rows, [item(2, changes=True)], {"shop#2": ""}, cfg)
    assert got == [needs.Need("fluffle", "1 fluffle request held for you", None)]
    assert needs.collect(needs.Raw(1), rows, [], {}, NeedsConfig(fluffle=False, sessions=False)) == []


def test_badge_text():
    assert needs.badge_text([]) is None
    assert needs.badge_text([needs.Need("fluffle", "x", None)]) == "● 1 needs you · !"
    assert needs.badge_text([needs.Need("pr", "x", None)] * 3) == "● 3 need you · !"
