import json

import httpx
import pytest
from textual.app import App

from glance.bitbucket_api import NO_WRITE_SCOPE, TOO_MANY_ITEMS, BitbucketClient, BitbucketError
from glance.config import ReviewsConfig
from glance.prwrites import (
    APPROVE,
    REQUEST_CHANGES,
    Person,
    candidates,
    edit_snapshot,
    my_review,
    names,
    new_reviewers,
    pending_refusal,
    person,
    review_action,
    review_refusal,
    reviewer_diff,
    reviewers,
    reviewers_refusal,
)
from glance.reviewmodals import ReviewerPicker

ME = "{me}"
ALEX = "{alex}"
SAM = "{sam}"
KIM = "{kim}"
CFG = ReviewsConfig(workspace="example-workspace", repos=("repo-a",), email="you@example.com")
PR_PATH = "/2.0/repositories/example-workspace/repo-a/pullrequests/7"
SCOPES = "read:pullrequest:bitbucket, write:pullrequest:bitbucket"


def user(uuid, name=None):
    return {"uuid": uuid, "display_name": name or uuid}


def pr(author=ALEX, revs=(), parts=(), state="OPEN"):
    return {"id": 7, "title": "Fix login", "description": "Why it changes", "state": state, "author": user(author),
            "reviewers": [user(u, n) for u, n in revs], "participants": list(parts)}


# --- pure rules

def test_person_and_reviewers():
    assert person({"uuid": ALEX, "display_name": " "}) == Person(ALEX, ALEX)
    assert person({"display_name": "x"}) is None
    p = pr(revs=[(SAM, "Sam"), (SAM, "Sam"), (KIM, "Kim")])
    assert reviewers(p) == [Person(SAM, "Sam"), Person(KIM, "Kim")]


def test_my_review_and_toggles():
    parts = [{"user": user(ME), "approved": True, "state": "approved"}]
    assert my_review(pr(parts=parts), ME) == (True, False)
    assert review_action(APPROVE, pr(parts=parts), ME) == ("remove your approval", True)
    assert review_action(APPROVE, pr(), ME) == ("approve", False)
    requested = [{"user": user(ME), "approved": False, "state": "changes_requested"}]
    assert review_action(REQUEST_CHANGES, pr(parts=requested), ME) == ("withdraw your change request", True)
    assert review_action(REQUEST_CHANGES, pr(), ME) == ("request changes", False)


def test_who_may_do_what():
    assert review_refusal(pr(author=ME), ME).startswith("that's your own PR")
    assert review_refusal(pr(), ME) is None
    assert review_refusal(pr(state="MERGED"), ME) == "the PR is merged"
    # Reviewers: any open PR, whoever wrote it; a closed one for no one.
    assert reviewers_refusal(pr()) is None
    assert reviewers_refusal(pr(author=ME)) is None
    assert reviewers_refusal(pr(author=ME, state="DECLINED")) == "the PR is declined"
    assert reviewers_refusal(pr(state="MERGED")) == "the PR is merged"


@pytest.mark.parametrize("comments, tasks, want", [
    ([], [], None),
    ([{"user": user(ME), "pending": False}], [{"creator": user(ME), "pending": False}], None),
    ([{"user": user(ALEX), "pending": True}], [], None),  # only the operator's own count
    ([{"user": user(ME), "pending": True}], [], "you have 1 pending comment on this PR"),
    ([{"user": user(ME)}], [], "you have 1 pending comment on this PR"),  # missing counts as pending
    ([{"user": user(ME), "pending": "false"}], [], "you have 1 pending comment on this PR"),
    ([], [{"creator": user(ME), "pending": True}] * 2, "you have 2 pending tasks on this PR"),
    ([{"user": user(ME), "pending": True}] * 2, [{"creator": user(ME), "pending": None}],
     "you have 2 pending comments and 1 pending task on this PR"),
])
def test_pending_guard(comments, tasks, want):
    got = pending_refusal(comments, tasks, ME)
    if want is None:
        assert got is None
    else:
        assert got == want + ": submit or discard them in Bitbucket first"


def test_candidates_order_and_never_the_author():
    current = [Person(SAM, "Sam")]
    defaults = [Person(KIM, "Kim"), Person(SAM, "Sam")]
    members = [Person(ME, "Me"), Person(ALEX, "Alex"), Person(KIM, "Kim")]
    assert candidates(defaults, members, current, ME) == [Person(SAM, "Sam"), Person(KIM, "Kim"),
                                                          Person(ALEX, "Alex")]


def test_new_reviewers_keeps_unless_unticked():
    sam, kim, alex, ghost = Person(SAM, "Sam"), Person(KIM, "Kim"), Person(ALEX, "Alex"), Person(ME, "Gone")
    offered = [sam, kim, alex]
    assert new_reviewers([sam, ghost], {SAM, ALEX}, offered) == [sam, ghost, alex]  # ghost wasn't offered: kept
    assert new_reviewers([sam, kim], {KIM}, offered) == [kim]
    assert names([]) == "(none)" and names([sam, kim]) == "Sam, Kim"


@pytest.mark.parametrize("before, after, added, removed", [
    (["Sam"], ["Sam", "Kim"], ["Kim"], []),
    (["Sam", "Kim"], ["Kim"], [], ["Sam"]),
    (["Sam", "Kim"], ["Kim", "Alex"], ["Alex"], ["Sam"]),
    (["Kim", "Sam", "Alex"], ["Alex"], [], ["Kim", "Sam"]),
    ([], [], [], []),
])
def test_reviewer_diff(before, after, added, removed):
    people = {n: Person("{" + n.lower() + "}", n) for n in ("Sam", "Kim", "Alex")}
    got = reviewer_diff([people[n] for n in before], [people[n] for n in after])
    assert ([p.name for p in got[0]], [p.name for p in got[1]]) == (added, removed)


def test_edit_snapshot_sees_what_a_reviewers_write_depends_on():
    base = {"title": "t", "description": "d", "state": "OPEN", "reviewers": [{"uuid": SAM}], "comment_count": 1}
    snap = edit_snapshot(base)
    assert edit_snapshot({**base, "comment_count": 5}) == snap  # unrelated fields don't count
    for change in ({"title": "t2"}, {"description": "d2"}, {"state": "MERGED"},
                   {"reviewers": [{"uuid": SAM}, {"uuid": KIM}]}):
        assert edit_snapshot({**base, **change}) != snap


# --- the client's writes, over fake HTTP

def client(handler):
    seen = []

    def wrapped(req):
        seen.append(req)
        return handler(req)

    return BitbucketClient(CFG, token=lambda: "t0k", transport=httpx.MockTransport(wrapped)), seen


def ok(req, body=None, status=200):
    if body is None:
        return httpx.Response(status, headers={"x-oauth-scopes": SCOPES})
    return httpx.Response(status, json=body, headers={"x-oauth-scopes": SCOPES})


async def test_set_reviewers_puts_title_description_and_uuids():
    c, seen = client(lambda req: ok(req, {"id": 7}))
    await c.set_reviewers("repo-a", 7, title="Fix login", description="Why", reviewers=[SAM, KIM])
    req = seen[0]
    assert (req.method, req.url.path) == ("PUT", PR_PATH)
    assert json.loads(req.content) == {"title": "Fix login", "description": "Why",
                                       "reviewers": [{"uuid": SAM}, {"uuid": KIM}]}


@pytest.mark.parametrize("call, undo, method, tail", [
    ("approve", False, "POST", "/approve"),
    ("approve", True, "DELETE", "/approve"),
    ("request_changes", False, "POST", "/request-changes"),
    ("request_changes", True, "DELETE", "/request-changes"),
])
async def test_review_writes(call, undo, method, tail):
    c, seen = client(lambda req: ok(req, status=204))
    assert await getattr(c, call)("repo-a", 7, undo=undo) is None
    assert (seen[0].method, seen[0].url.path) == (method, PR_PATH + tail)


async def test_a_refused_write_shows_bitbucket_text_and_never_pauses():
    c, _ = client(lambda req: httpx.Response(403, json={"error": {"message": "You can't approve your own PR"}}))
    with pytest.raises(BitbucketError) as ei:
        await c.approve("repo-a", 7)
    assert str(ei.value) == "403: You can't approve your own PR"
    assert not ei.value.pause


async def test_a_read_403_still_pauses():
    c, _ = client(lambda req: httpx.Response(403))
    with pytest.raises(BitbucketError) as ei:
        await c.pull_request("repo-a", 7)
    assert ei.value.pause


async def test_scopes_without_write_refuse_before_any_write():
    read_only = {"x-oauth-scopes": "read:pullrequest:bitbucket"}
    c, seen = client(lambda req: httpx.Response(200, json=pr(), headers=read_only))
    assert c.can_write() is None
    await c.pull_request("repo-a", 7)
    assert c.can_write() is False
    for call in (lambda: c.approve("repo-a", 7), lambda: c.request_changes("repo-a", 7),
                 lambda: c.set_reviewers("repo-a", 7, title="t", description="d", reviewers=[])):
        with pytest.raises(BitbucketError) as ei:
            await call()
        assert str(ei.value) == NO_WRITE_SCOPE
    assert [r.method for r in seen] == ["GET"]


async def test_app_password_scope_also_allows_writes():
    c, _ = client(lambda req: httpx.Response(200, json=pr(), headers={"x-oauth-scopes": "pullrequest:write"}))
    await c.pull_request("repo-a", 7)
    assert c.can_write() is True


async def test_checked_listings_must_be_whole():
    def handler(req):
        nxt = "https://api.bitbucket.org/2.0/repositories/example-workspace/repo-a/pullrequests/7/comments?page=2"
        return ok(req, {"values": [{"user": user(ME), "pending": False}], "next": nxt})

    c, _ = client(handler)
    with pytest.raises(BitbucketError) as ei:
        await c.pr_comments("repo-a", 7)
    assert str(ei.value) == TOO_MANY_ITEMS


async def test_reads_for_the_actions():
    routes = {
        PR_PATH: pr(),
        PR_PATH + "/comments": {"values": [{"id": 1, "pending": False, "user": user(ME)}]},
        PR_PATH + "/tasks": {"values": [{"id": 2, "pending": True, "creator": user(ME)}]},
        "/2.0/repositories/example-workspace/repo-a/effective-default-reviewers":
            {"values": [{"user": user(KIM, "Kim")}, {"reviewer_type": "x"}]},
        "/2.0/workspaces/example-workspace/members": {"values": [{"user": user(SAM, "Sam")}]},
    }
    c, seen = client(lambda req: ok(req, routes[req.url.path]))
    assert (await c.pull_request("repo-a", 7))["title"] == "Fix login"
    assert "participants.state" in seen[0].url.params["fields"]
    assert await c.pr_comments("repo-a", 7) == routes[PR_PATH + "/comments"]["values"]
    assert "values.pending" in seen[1].url.params["fields"]
    assert await c.pr_tasks("repo-a", 7) == routes[PR_PATH + "/tasks"]["values"]
    assert await c.default_reviewers("repo-a") == [user(KIM, "Kim")]
    assert await c.members() == [user(SAM, "Sam")]


# --- the picker

class PickerApp(App):
    def __init__(self, picker):
        super().__init__()
        self.picker = picker
        self.result = "unset"

    def on_mount(self) -> None:
        self.push_screen(self.picker, lambda r: setattr(self, "result", r))


PEOPLE = [Person(SAM, "Sam Smith"), Person(KIM, "Kim Lee"), Person(ALEX, "Alex Sam")]


async def test_picker_toggles_filters_and_returns_ticked():
    picker = ReviewerPicker("reviewers", PEOPLE, {SAM}, {KIM})
    app = PickerApp(picker)
    async with app.run_test() as pilot:
        await pilot.pause()
        await pilot.press("down", "space")  # tick Kim
        await pilot.press("s", "a", "m")  # filter "sam": Sam Smith and Alex Sam
        await pilot.pause()
        assert [p.name for p in picker.shown] == ["Sam Smith", "Alex Sam"]
        await pilot.press("space")  # untick Sam Smith (highlighted first)
        await pilot.press("down", "space")  # tick Alex Sam
        await pilot.press("enter")
        await pilot.pause()
    assert app.result == {KIM, ALEX}


async def test_picker_escape_cancels_and_space_never_types():
    picker = ReviewerPicker("reviewers", PEOPLE, set())
    app = PickerApp(picker)
    async with app.run_test() as pilot:
        await pilot.pause()
        await pilot.press("space")
        from textual.widgets import Input
        assert picker.query_one(Input).value == ""
        assert picker.chosen == {SAM}
        await pilot.press("escape")
        await pilot.pause()
    assert app.result is None
