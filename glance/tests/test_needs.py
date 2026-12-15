import asyncio
import json
from datetime import datetime, timedelta, timezone

import pytest

from fluffle import client
from glance import needs
from glance.config import NeedsConfig
from glance.run import Completed
from glance.snapshot import SourceError
from glance.sources.reviews import ReviewItem

T0 = datetime(2026, 12, 14, 10, 0, tzinfo=timezone.utc)
PANES = "\n".join([
    "@0\tmain\t1\tglance\t100\t",
    "@2\tmain\t2\thoppy\t200\twaiting",
    "@2\tmain\t2\thoppy\t201\twaiting",
    "@3\tmain\t3\tbuild\t300\tworking",
    "@4\tmain\t4\tstray\t400\twaiting",
])
PS = "\n".join([
    "  100     1 -zsh",
    "  200     1 -zsh",
    "  210   200 claude --resume",
    "  211   210 node mcp",
    "  201     1 -zsh",
    "  220   201 claude",
    "  300     1 -zsh",
    "  310   300 claude",
    "  400     1 -zsh",
])


def item(pr_id=1, *, authored=True, updated=T0, changes=False, title="Fix it") -> ReviewItem:
    return ReviewItem("mine", "shop", pr_id, title, f"https://bb.test/shop/pull-requests/{pr_id}", updated,
                      changes_requested=changes, authored=authored)


def raw(waiting=(), procs=None, held=None) -> needs.Raw:
    return needs.Raw(tuple(waiting), procs or {}, held)


# ---- tmux and ps


def test_parse_waiting_keeps_only_waiting_windows_with_all_their_panes():
    got = needs.parse_waiting(PANES)
    assert got == (needs.Window("@2", "main", "2", "hoppy", (200, 201)), needs.Window("@4", "main", "4", "stray", (400,)))


def test_parse_waiting_skips_malformed_lines():
    assert needs.parse_waiting("junk\n@1\tm\t1\tx\tnotapid\twaiting\n") == ()


def test_window_sessions_maps_by_process_ancestry():
    procs = needs.parse_ps(PS)
    windows = needs.parse_waiting(PANES)
    sessions = [("hoppy", 210), ("carrot", 220), ("busy", 310), ("gone", 999)]
    assert needs.window_sessions(windows, procs, sessions) == {"@2": ["carrot", "hoppy"]}


def test_window_sessions_survives_a_ppid_loop():
    procs = {5: (6, "a"), 6: (5, "b")}
    assert needs.window_sessions((needs.Window("@1", "m", "1", "x", (7,)),), procs, [("s", 5)]) == {}


class Runner:
    def __init__(self, answers):
        self.answers = answers
        self.calls = []

    async def __call__(self, argv, timeout, **kw):
        self.calls.append(argv[0])
        a = self.answers[argv[0]]
        if isinstance(a, Exception):
            raise a
        return a


def run(coro):
    return asyncio.run(coro)


def test_fetch_in_tmux_reads_panes_ps_and_held():
    r = Runner({"tmux": Completed(0, PANES, ""), "ps": Completed(0, PS, "")})
    got = run(needs.fetch(r, lambda: {"held": 2}, env={"TMUX": "x"}))
    assert [w.window_id for w in got.waiting] == ["@2", "@4"] and got.procs[220] == (201, "claude")
    assert got.held == 2 and r.calls == ["tmux", "ps"]


def test_fetch_skips_ps_when_nothing_waits_and_tmux_when_outside():
    r = Runner({"tmux": Completed(0, "@0\tm\t1\tg\t1\t\n", "")})
    assert run(needs.fetch(r, lambda: {}, env={"TMUX": "x"})) == raw(held=None)
    assert r.calls == ["tmux"]
    r = Runner({})
    assert run(needs.fetch(r, lambda: {"held": 0}, env={})) == raw(held=0) and r.calls == []


@pytest.mark.parametrize("answer", [Completed(1, "", "no server"), SourceError("tmux not found", stop=True)])
def test_fetch_tmux_failing_means_nothing_waiting(answer):
    got = run(needs.fetch(Runner({"tmux": answer}), lambda: {"held": 1}, env={"TMUX": "x"}))
    assert got == raw(held=1)


@pytest.mark.parametrize("roster", [
    lambda: {},  # an older fluffled: no held key
    lambda: {"held": "3"},
    lambda: {"held": -1},
])
def test_fetch_held_unknown_when_roster_lacks_a_count(roster):
    assert run(needs.fetch(Runner({}), roster, env={})).held is None


@pytest.mark.parametrize("exc", [client.NotRunning("off"), client.DaemonError("operator only: x")])
def test_fetch_held_unknown_when_fluffled_refuses(exc):
    def roster():
        raise exc

    assert run(needs.fetch(Runner({}), roster, env={})).held is None


# ---- seen state


def test_seed_marks_new_prs_seen_unless_changes_requested_and_ignores_others():
    seen = needs.seed({}, [item(1), item(2, changes=True), item(3, authored=False)])
    assert seen == {"shop#1": needs.stamp(T0), "shop#2": ""}
    assert needs.seed(seen, [item(1, updated=T0 + timedelta(hours=1))]) is seen  # known: unchanged


def test_seed_drops_prs_no_longer_listed_only_when_asked():
    seen = {"shop#1": needs.stamp(T0), "shop#9": needs.stamp(T0)}
    assert needs.seed(seen, [item(1)], prune=False) == seen
    assert needs.seed(seen, [item(1)], prune=True) == {"shop#1": needs.stamp(T0)}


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


# ---- collect and badge


def test_collect_all_three_kinds_in_order():
    procs = needs.parse_ps(PS)
    windows = needs.parse_waiting(PANES)
    seen = needs.seed({}, [item(1), item(2, changes=True)])
    items = [item(1, updated=T0 + timedelta(minutes=1)), item(2, changes=True), item(3, authored=False)]
    got = needs.collect(raw(windows, procs, 2), [("hoppy", 210), ("carrot", 220)], items, seen, NeedsConfig())
    assert got == [
        needs.Need("session", "hoppy: carrot, hoppy", "@2"),
        needs.Need("session", "window 4 stray", "@4"),
        needs.Need("fluffle", "2 fluffle requests held for you", None),
        needs.Need("pr", "shop#1 new activity: Fix it", "https://bb.test/shop/pull-requests/1"),
        needs.Need("pr", "shop#2 changes requested: Fix it", "https://bb.test/shop/pull-requests/2"),
    ]


def test_collect_respects_config_and_singular():
    windows = needs.parse_waiting(PANES)
    cfg = NeedsConfig(sessions=False, prs=False)
    got = needs.collect(raw(windows, {}, 1), [], [item(2, changes=True)], {"shop#2": ""}, cfg)
    assert got == [needs.Need("fluffle", "1 fluffle request held for you", None)]
    assert needs.collect(raw(windows, {}, 1), [], [], {}, NeedsConfig(fluffle=False, sessions=False)) == []


def test_badge_text():
    assert needs.badge_text([]) is None
    assert needs.badge_text([needs.Need("fluffle", "x", None)]) == "● 1 needs you · !"
    assert needs.badge_text([needs.Need("pr", "x", None)] * 3) == "● 3 need you · !"
