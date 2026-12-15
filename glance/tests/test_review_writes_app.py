"""The reviews pane's write actions end to end: keys, the fresh read, the guards, the confirm and the write."""

import json
from collections import Counter

import httpx

from glance.app import GlanceApp
from glance.bitbucket_api import NO_WRITE_SCOPE, BitbucketClient
from glance.gitmodals import ConfirmScreen, ErrorScreen
from glance.reviewmodals import ReviewerPicker
from glance.sources.reviews import MINE, REVIEW, YOU_APPROVED, ReviewItem
from test_app import REVIEWS, UPDATED, FakeReviews, config6, keybar, settle, sources6

ME = "{me}"
ALEX = "{alex}"
SAM = "{sam}"
KIM = "{kim}"
BASE = "/2.0/repositories/example-workspace/repo-a/pullrequests/"
URL = "https://bitbucket.org/example-workspace/repo-a/pull-requests/"
SCOPES = "read:pullrequest:bitbucket, write:pullrequest:bitbucket"
THEIRS = ReviewItem(REVIEW, "repo-a", 7, "Fix login", URL + "7", UPDATED)
MINE_ROW = ReviewItem(MINE, "repo-a", 8, "Add export", URL + "8", UPDATED, authored=True)


def user(uuid, name):
    return {"uuid": uuid, "display_name": name}


class FakeBitbucket:
    """Routes by (method, path); records every request. A route is a JSON body, an int status, or a callable."""

    def __init__(self, scopes=SCOPES):
        self.scopes = scopes
        self.seen: list[httpx.Request] = []
        self.routes = {
            ("GET", "/2.0/user"): user(ME, "Me"),
            ("GET", BASE + "7"): {"id": 7, "title": "Fix login", "description": "d7", "state": "OPEN",
                                  "author": user(ALEX, "Alex"), "reviewers": [user(ME, "Me")],
                                  "participants": [{"user": user(ME, "Me"), "approved": False, "state": None}]},
            ("GET", BASE + "8"): {"id": 8, "title": "Add export", "description": "Why it changes", "state": "OPEN",
                                  "author": user(ME, "Me"), "reviewers": [user(SAM, "Sam")], "participants": []},
            ("GET", BASE + "7/comments"): {"values": [{"id": 1, "pending": False, "user": user(ME, "Me")}]},
            ("GET", BASE + "7/tasks"): {"values": []},
            ("GET", "/2.0/repositories/example-workspace/repo-a/effective-default-reviewers"):
                {"values": [{"user": user(KIM, "Kim")}]},
            ("GET", "/2.0/workspaces/example-workspace/members"):
                {"values": [{"user": user(ME, "Me")}, {"user": user(ALEX, "Alex")}, {"user": user(SAM, "Sam")}]},
            ("POST", BASE + "7/approve"): {"approved": True},
            ("DELETE", BASE + "7/approve"): 204,
            ("POST", BASE + "7/request-changes"): {"state": "changes_requested"},
            ("PUT", BASE + "8"): {"id": 8},
        }

    def handler(self, req: httpx.Request) -> httpx.Response:
        self.seen.append(req)
        got = self.routes.get((req.method, req.url.path))
        headers = {"x-oauth-scopes": self.scopes}
        if got is None:
            return httpx.Response(404, json={"error": {"message": "no route"}}, headers=headers)
        if isinstance(got, int):
            if got >= 400:
                return httpx.Response(got, json={"error": {"message": "nope"}}, headers=headers)
            return httpx.Response(got, headers=headers)
        return httpx.Response(200, json=got, headers=headers)

    def writes(self) -> list[tuple[str, str]]:
        return [(r.method, r.url.path) for r in self.seen if r.method != "GET"]


def writes_app(fake: FakeBitbucket, items=(THEIRS, MINE_ROW)):
    calls = Counter()
    srcs = sources6(calls, reviews=FakeReviews(calls, list(items)))
    srcs.bitbucket_client = BitbucketClient(REVIEWS, token=lambda: "t0k",
                                            transport=httpx.MockTransport(fake.handler))
    app = GlanceApp(config6(), sources=srcs)
    notes: list[str] = []
    app.notify = lambda message, **kw: notes.append(str(message))
    return app, notes, calls


async def ready(pilot, app, key):
    await settle(pilot, lambda: app._snaps["reviews"].data is not None)
    app._review_sel = key
    app.panel("reviews").focus()
    await pilot.pause()


def idle(app):
    return lambda: app._review_write_running is None


async def test_keybar_offers_only_the_keys_that_apply():
    app, notes, _ = writes_app(FakeBitbucket())
    async with app.run_test(size=(200, 50)) as pilot:
        await ready(pilot, app, ("repo-a", 7))
        app._refresh_keybar()
        bar = keybar(app)
        assert "A approve" in bar and "C request changes" in bar and "e reviewers" in bar
        app._review_sel = ("repo-a", 8)
        app._refresh_keybar()
        bar = keybar(app)
        assert "e reviewers" in bar and "A approve" not in bar


async def test_approve_reads_fresh_checks_pending_confirms_then_posts():
    fake = FakeBitbucket()
    app, notes, calls = writes_app(fake)
    async with app.run_test(size=(200, 50)) as pilot:
        await ready(pilot, app, ("repo-a", 7))
        before = calls["reviews"]
        await pilot.press("A")
        await settle(pilot, lambda: isinstance(app.screen, ConfirmScreen))
        assert app.screen._title == "approve"
        assert "repo-a#7  Fix login" in app.screen._body
        assert fake.writes() == []
        await pilot.press("enter")  # y only: enter cancels
        await settle(pilot, idle(app))
        assert fake.writes() == [] and notes[-1] == "cancelled"
        await pilot.press("A")
        await settle(pilot, lambda: isinstance(app.screen, ConfirmScreen))
        await pilot.press("y")
        await settle(pilot, idle(app))
        assert fake.writes() == [("POST", BASE + "7/approve")]
        assert notes[-1] == "approve: repo-a#7"
        await settle(pilot, lambda: calls["reviews"] > before)


async def test_approve_again_offers_unapprove():
    fake = FakeBitbucket()
    fake.routes[("GET", BASE + "7")]["participants"] = [{"user": user(ME, "Me"), "approved": True,
                                                         "state": "approved"}]
    app, notes, _ = writes_app(fake)
    async with app.run_test(size=(200, 50)) as pilot:
        await ready(pilot, app, ("repo-a", 7))
        await pilot.press("A")
        await settle(pilot, lambda: isinstance(app.screen, ConfirmScreen))
        assert app.screen._title == "remove your approval"
        await pilot.press("y")
        await settle(pilot, idle(app))
        assert fake.writes() == [("DELETE", BASE + "7/approve")]


async def test_pending_comment_refuses():
    fake = FakeBitbucket()
    fake.routes[("GET", BASE + "7/tasks")] = {"values": [{"id": 3, "pending": True, "creator": user(ME, "Me")}]}
    app, notes, _ = writes_app(fake)
    async with app.run_test(size=(200, 50)) as pilot:
        await ready(pilot, app, ("repo-a", 7))
        await pilot.press("C")
        await settle(pilot, lambda: isinstance(app.screen, ErrorScreen))
        assert app.screen._title == "not sent: request changes"
        assert "1 pending task" in app.screen._text and "submit or discard" in app.screen._text
        await settle(pilot, idle(app))
        assert fake.writes() == []


async def test_pending_check_failing_refuses():
    fake = FakeBitbucket()
    fake.routes[("GET", BASE + "7/comments")] = 500
    app, notes, _ = writes_app(fake)
    async with app.run_test(size=(200, 50)) as pilot:
        await ready(pilot, app, ("repo-a", 7))
        await pilot.press("A")
        await settle(pilot, lambda: isinstance(app.screen, ErrorScreen))
        assert "couldn't check for pending comments or tasks" in app.screen._text
        await settle(pilot, idle(app))
        assert fake.writes() == []


async def test_missing_write_scope_refuses_before_anything_is_sent():
    fake = FakeBitbucket(scopes="read:pullrequest:bitbucket")
    app, notes, _ = writes_app(fake)
    async with app.run_test(size=(200, 50)) as pilot:
        await ready(pilot, app, ("repo-a", 7))
        await pilot.press("A")
        await settle(pilot, lambda: isinstance(app.screen, ErrorScreen))
        assert app.screen._text == NO_WRITE_SCOPE
        await settle(pilot, idle(app))
        assert fake.writes() == []


async def test_bitbucket_refusal_shows_its_text():
    fake = FakeBitbucket()
    fake.routes[("POST", BASE + "7/approve")] = 400
    app, notes, _ = writes_app(fake)
    async with app.run_test(size=(200, 50)) as pilot:
        await ready(pilot, app, ("repo-a", 7))
        await pilot.press("A")
        await settle(pilot, lambda: isinstance(app.screen, ConfirmScreen))
        await pilot.press("y")
        await settle(pilot, lambda: isinstance(app.screen, ErrorScreen))
        assert app.screen._text == "400: nope"
        await settle(pilot, idle(app))


async def test_keys_refuse_on_rows_they_do_not_apply_to():
    fake = FakeBitbucket()
    app, notes, _ = writes_app(fake)
    async with app.run_test(size=(200, 50)) as pilot:
        await ready(pilot, app, ("repo-a", 8))
        await pilot.press("A", "C")
        await pilot.pause()
        assert notes[-2:] == ["that's your own PR: only reviewers approve or request changes"] * 2
        assert fake.seen == []


async def test_edit_reviewers_shows_before_after_and_puts_the_full_list():
    fake = FakeBitbucket()
    app, notes, _ = writes_app(fake)
    async with app.run_test(size=(200, 50)) as pilot:
        await ready(pilot, app, ("repo-a", 8))
        await pilot.press("e")
        await settle(pilot, lambda: isinstance(app.screen, ReviewerPicker))
        picker = app.screen
        # Offered: current (Sam), default (Kim), then members by name (Alex); never the author (Me).
        assert [p.name for p in picker.shown] == ["Sam", "Kim", "Alex"]
        await pilot.press("down", "space")  # tick Kim
        await pilot.press("enter")
        await settle(pilot, lambda: isinstance(app.screen, ConfirmScreen))
        assert "before: Sam\nafter:  Sam, Kim" in app.screen._body
        await pilot.press("y")
        await settle(pilot, idle(app))
        assert fake.writes() == [("PUT", BASE + "8")]
        put = next(r for r in fake.seen if r.method == "PUT")
        assert json.loads(put.content) == {"title": "Add export", "description": "Why it changes",
                                           "reviewers": [{"uuid": SAM}, {"uuid": KIM}]}
        assert notes[-1] == "reviewers updated on repo-a#8"


async def test_edit_reviewers_unchanged_or_cancelled_sends_nothing():
    fake = FakeBitbucket()
    app, notes, _ = writes_app(fake)
    async with app.run_test(size=(200, 50)) as pilot:
        await ready(pilot, app, ("repo-a", 8))
        await pilot.press("e")
        await settle(pilot, lambda: isinstance(app.screen, ReviewerPicker))
        await pilot.press("enter")
        await settle(pilot, idle(app))
        assert notes[-1] == "reviewers unchanged"
        await pilot.press("e")
        await settle(pilot, lambda: isinstance(app.screen, ReviewerPicker))
        await pilot.press("escape")
        await settle(pilot, idle(app))
        assert notes[-1] == "cancelled"
        assert fake.writes() == []


async def test_edit_reviewers_refuses_without_the_description():
    fake = FakeBitbucket()
    del fake.routes[("GET", BASE + "8")]["description"]
    app, notes, _ = writes_app(fake)
    async with app.run_test(size=(200, 50)) as pilot:
        await ready(pilot, app, ("repo-a", 8))
        await pilot.press("e")
        await settle(pilot, idle(app))
        await pilot.pause()
        assert notes[-1] == "couldn't read the PR's title and description; reviewers not changed"
        assert fake.writes() == []


async def test_unapprove_from_an_approved_row():
    # An open PR the operator already approved stays listed (dim, "✓ APPROVED"); A on it removes the approval.
    fake = FakeBitbucket()
    fake.routes[("GET", BASE + "7")]["participants"] = [{"user": user(ME, "Me"), "approved": True,
                                                         "state": "approved"}]
    approved_row = ReviewItem(YOU_APPROVED, "repo-a", 7, "Fix login", URL + "7", UPDATED)
    app, notes, _ = writes_app(fake, items=(approved_row, MINE_ROW))
    async with app.run_test(size=(200, 50)) as pilot:
        await ready(pilot, app, ("repo-a", 7))
        assert "APPROVED" in app.panel("reviews").body_text.plain
        app._refresh_keybar()
        assert "A approve" in keybar(app) and "C request changes" in keybar(app)
        await pilot.press("A")
        await settle(pilot, lambda: isinstance(app.screen, ConfirmScreen))
        assert app.screen._title == "remove your approval"
        await pilot.press("y")
        await settle(pilot, idle(app))
        assert fake.writes() == [("DELETE", BASE + "7/approve")]
        assert notes[-1] == "remove your approval: repo-a#7"


async def test_a_mouse_click_on_a_row_refreshes_the_key_bar():
    app, notes, _ = writes_app(FakeBitbucket())
    async with app.run_test(size=(200, 50)) as pilot:
        await ready(pilot, app, ("repo-a", 7))
        app._refresh_keybar()
        assert "A approve" in keybar(app)

        async def click(key):
            line = app._review_row0 + app._review_rows.index(key)
            await pilot.click("#reviews", offset=(4, line + 1))
            await settle(pilot, lambda: app._review_sel == key)
            await pilot.pause()

        await click(("repo-a", 8))
        assert "e reviewers" in keybar(app) and "A approve" not in keybar(app)
        await click(("repo-a", 7))
        assert "A approve" in keybar(app) and "e reviewers" in keybar(app)


async def test_a_refresh_that_moves_the_selection_refreshes_the_key_bar():
    calls = Counter()
    reviews = FakeReviews(calls, [THEIRS, MINE_ROW])
    srcs = sources6(calls, reviews=reviews)
    srcs.bitbucket_client = BitbucketClient(REVIEWS, token=lambda: "t0k",
                                            transport=httpx.MockTransport(FakeBitbucket().handler))
    app = GlanceApp(config6(), sources=srcs)
    async with app.run_test(size=(200, 50)) as pilot:
        await ready(pilot, app, ("repo-a", 7))
        app._refresh_keybar()
        assert "A approve" in keybar(app)
        reviews.items = [MINE_ROW]  # the selected PR is gone: the selection falls to the first row
        app._wake("reviews", force=True)
        await settle(pilot, lambda: app._review_sel == ("repo-a", 8))
        await pilot.pause()
        assert "e reviewers" in keybar(app) and "A approve" not in keybar(app)


async def test_edit_reviewers_on_someone_elses_pr_names_the_author_and_the_changes():
    fake = FakeBitbucket()
    fake.routes[("PUT", BASE + "7")] = {"id": 7}
    app, notes, _ = writes_app(fake)
    async with app.run_test(size=(200, 50)) as pilot:
        await ready(pilot, app, ("repo-a", 7))
        await pilot.press("e")
        await settle(pilot, lambda: isinstance(app.screen, ReviewerPicker))
        # Offered: current (Me), default (Kim), then members (Sam); never the author (Alex).
        assert [p.name for p in app.screen.shown] == ["Me", "Kim", "Sam"]
        await pilot.press("space", "down", "space")  # untick Me, tick Kim
        await pilot.press("enter")
        await settle(pilot, lambda: isinstance(app.screen, ConfirmScreen))
        assert app.screen._title == "edit reviewers on Alex's PR"
        body = app.screen._body
        assert body.startswith("repo-a#7  Fix login\nauthor: Alex\n")
        assert "add:    Kim\nremove: Me\n" in body
        assert body.endswith("before: Me\nafter:  Kim")
        await pilot.press("y")
        await settle(pilot, idle(app))
        assert fake.writes() == [("PUT", BASE + "7")]
        put = next(r for r in fake.seen if r.method == "PUT")
        assert json.loads(put.content) == {"title": "Fix login", "description": "d7", "reviewers": [{"uuid": KIM}]}
        assert notes[-1] == "reviewers updated on repo-a#7"


async def test_own_pr_confirm_has_no_author_line():
    fake = FakeBitbucket()
    app, notes, _ = writes_app(fake)
    async with app.run_test(size=(200, 50)) as pilot:
        await ready(pilot, app, ("repo-a", 8))
        await pilot.press("e")
        await settle(pilot, lambda: isinstance(app.screen, ReviewerPicker))
        await pilot.press("space", "down", "space")  # untick Sam, tick Kim
        await pilot.press("enter")
        await settle(pilot, lambda: isinstance(app.screen, ConfirmScreen))
        assert app.screen._title == "edit reviewers"
        assert "author:" not in app.screen._body
        assert "add:    Kim\nremove: Sam" in app.screen._body
        await pilot.press("n")
        await settle(pilot, idle(app))
        assert fake.writes() == []


async def test_edit_reviewers_sends_nothing_when_the_pr_changed_meanwhile():
    fake = FakeBitbucket()
    fake.routes[("PUT", BASE + "7")] = {"id": 7}
    app, notes, _ = writes_app(fake)
    async with app.run_test(size=(200, 50)) as pilot:
        await ready(pilot, app, ("repo-a", 7))
        await pilot.press("e")
        await settle(pilot, lambda: isinstance(app.screen, ReviewerPicker))
        await pilot.press("down", "space", "enter")  # tick Kim
        await settle(pilot, lambda: isinstance(app.screen, ConfirmScreen))
        fake.routes[("GET", BASE + "7")] = {**fake.routes[("GET", BASE + "7")], "description": "edited by Alex"}
        await pilot.press("y")
        await settle(pilot, idle(app))
        assert fake.writes() == []
        assert notes[-1] == "the PR changed while you were editing; nothing was sent. press e again"


async def test_edit_reviewers_on_a_closed_pr_is_refused():
    fake = FakeBitbucket()
    fake.routes[("GET", BASE + "7")] = {**fake.routes[("GET", BASE + "7")], "state": "MERGED"}
    app, notes, _ = writes_app(fake)
    async with app.run_test(size=(200, 50)) as pilot:
        await ready(pilot, app, ("repo-a", 7))
        await pilot.press("e")
        await settle(pilot, idle(app))
        await pilot.pause()
        assert notes[-1] == "the PR is merged"
        assert fake.writes() == []


async def test_a_403_on_someone_elses_pr_explains_write_access():
    fake = FakeBitbucket()
    fake.routes[("PUT", BASE + "7")] = 403
    app, notes, calls = writes_app(fake)
    async with app.run_test(size=(200, 50)) as pilot:
        await ready(pilot, app, ("repo-a", 7))
        await pilot.press("e")
        await settle(pilot, lambda: isinstance(app.screen, ReviewerPicker))
        await pilot.press("down", "space", "enter")
        await settle(pilot, lambda: isinstance(app.screen, ConfirmScreen))
        await pilot.press("y")
        await settle(pilot, lambda: isinstance(app.screen, ErrorScreen))
        assert app.screen._title == "bitbucket refused"
        assert app.screen._text.endswith(
            "\n\nediting reviewers on someone else's PR needs write access to the repository")
        await settle(pilot, idle(app))
        assert fake.writes() == [("PUT", BASE + "7")]
        before = calls["reviews"]
        app._wake("reviews", force=True)
        await settle(pilot, lambda: calls["reviews"] > before)  # the pollers keep running


async def test_a_403_on_your_own_pr_shows_bitbuckets_text_only():
    fake = FakeBitbucket()
    fake.routes[("PUT", BASE + "8")] = 403
    app, notes, _ = writes_app(fake)
    async with app.run_test(size=(200, 50)) as pilot:
        await ready(pilot, app, ("repo-a", 8))
        await pilot.press("e")
        await settle(pilot, lambda: isinstance(app.screen, ReviewerPicker))
        await pilot.press("down", "space", "enter")
        await settle(pilot, lambda: isinstance(app.screen, ConfirmScreen))
        await pilot.press("y")
        await settle(pilot, lambda: isinstance(app.screen, ErrorScreen))
        assert "write access" not in app.screen._text
        await settle(pilot, idle(app))
