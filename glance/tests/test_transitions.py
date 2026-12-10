import json

import httpx
import pytest

from glance import transitions
from glance.config import JiraConfig
from glance.jira_api import AUTH_FAILED, JiraClient, JiraError
from glance.transitions import Transition, confirm_body, label, parse, preselect

BASE = "https://api.atlassian.com/ex/jira/00000000-0000-0000-0000-000000000000"
CFG = JiraConfig(api_base=BASE, browse_base="https://example.atlassian.net/browse/", email="you@example.com")
PATH = "/ex/jira/00000000-0000-0000-0000-000000000000/rest/api/3/issue/DEMO-1/transitions"


def jt(tid, name, to, *, fields=None, available=None):
    out = {"id": tid, "name": name, "to": {"name": to, "statusCategory": {"key": "done"}}, "hasScreen": bool(fields)}
    if fields is not None:
        out["fields"] = fields
    if available is not None:
        out["isAvailable"] = available
    return out


RESPONSE = {"transitions": [
    jt("11", "Start progress", "In Progress", fields={}),
    jt("21", "Send to review", "In Review"),
    jt("31", "Close", "Done", fields={
        "resolution": {"required": True, "name": "Resolution", "hasDefaultValue": False},
        "comment": {"required": False, "name": "Comment"},
    }),
    jt("41", "Finish", "Done", fields={"resolution": {"required": True, "name": "Resolution", "hasDefaultValue": True}}),
    jt("51", "Hidden", "Elsewhere", available=False),
]}


# --- parsing --------------------------------------------------------------------------------------------------


def test_parse_keeps_jira_order_and_blocks_required_fields_without_default():
    assert parse(RESPONSE) == [
        Transition("11", "Start progress", "In Progress"),
        Transition("21", "Send to review", "In Review"),
        Transition("31", "Close", "Done", "needs Resolution: do this one in Jira"),
        Transition("41", "Finish", "Done"),  # required, but Jira fills the default
    ]


@pytest.mark.parametrize("bad", [
    None, [], {"transitions": None}, {"transitions": "x"},
    {"transitions": [None, "x", {"id": 7, "name": "n", "to": {"name": "Done"}}]},  # numeric id must be a string
    {"transitions": [{"id": "1; drop", "name": "n", "to": {"name": "Done"}}]},
    {"transitions": [{"id": "1", "name": None, "to": {"name": "Done"}}]},
    {"transitions": [{"id": "1", "name": "n", "to": "Done"}]},
])
def test_parse_drops_malformed_entries(bad):
    assert parse(bad) == []


def test_parse_cleans_names_and_names_unnamed_required_fields_by_id():
    data = {"transitions": [jt("5", "Go\x1b[2J", "Do[b]ne[/b]", fields={"customfield_1": {"required": True}})]}
    assert parse(data) == [Transition("5", "Go[2J", "Do[b]ne[/b]", "needs customfield_1: do this one in Jira")]


def test_preselect_the_suggested_sendable_status():
    options = parse(RESPONSE)
    assert preselect(options, "in review") == 1
    assert preselect(options, "Done") == 3  # the blocked "Close" to Done is skipped
    assert preselect(options, "Nowhere") is None
    assert preselect(options, None) is None


def test_labels_and_confirm():
    t, blocked = Transition("21", "Send to review", "In Review"), parse(RESPONSE)[2]
    assert label(t, True) == "→ In Review  (Send to review)  · suggested"
    assert label(Transition("1", "Done", "Done"), False) == "→ Done"
    assert label(blocked, False) == "→ Done  (Close)  · needs Resolution: do this one in Jira"
    assert confirm_body("DEMO-1", "In Progress", t) == \
        "move DEMO-1?\n\nDEMO-1 · In Progress → In Review\ntransition: Send to review"


# --- the Jira client ------------------------------------------------------------------------------------------


def client(handler) -> JiraClient:
    return JiraClient(CFG, token=lambda: "tok", transport=httpx.MockTransport(handler))


async def test_transitions_get_expands_fields():
    seen = []

    def handler(req):
        seen.append(req)
        return httpx.Response(200, json=RESPONSE)

    data = await client(handler).transitions("DEMO-1")
    assert data == RESPONSE
    assert seen[0].method == "GET" and seen[0].url.path == PATH
    assert seen[0].url.params["expand"] == "transitions.fields"


async def test_transition_posts_only_the_id():
    seen = []

    def handler(req):
        seen.append(req)
        return httpx.Response(204)

    await client(handler).transition("DEMO-1", "21")
    assert seen[0].method == "POST" and seen[0].url.path == PATH
    assert json.loads(seen[0].content) == {"transition": {"id": "21"}}


async def test_transition_key_is_one_path_segment():
    seen = []

    def handler(req):
        seen.append(req)
        return httpx.Response(204)

    await client(handler).transition("DEMO-1/../x", "21")
    assert seen[0].url.raw_path.endswith(b"/issue/DEMO-1%2F..%2Fx/transitions")


async def test_transition_errors_carry_jiras_text_or_the_status():
    def bad(req):
        return httpx.Response(400, json={"errorMessages": [], "errors": {"resolution": "Resolution is required."}})

    with pytest.raises(JiraError) as e:
        await client(bad).transition("DEMO-1", "31")
    assert str(e.value) == "400: resolution: Resolution is required." and e.value.status == 400

    with pytest.raises(JiraError) as e:
        await client(lambda req: httpx.Response(403)).transition("DEMO-1", "21")
    assert e.value.status == 403 and str(e.value) == AUTH_FAILED  # the app shows transitions.DENIED instead
    assert "permission" in transitions.DENIED
