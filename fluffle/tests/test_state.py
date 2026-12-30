import pytest

from fluffle import compat
from fluffle.state import (
    ACTIVE,
    HELD,
    IDLE,
    SHELL,
    WAITING,
    SessionState,
    derive_state,
    looks_like_question,
    step_label,
)

B = compat.Breadcrumb
PLAN = B("start-ticket", "7", "plan", False, False)


def tail(**kw):
    return compat.EMPTY_TAIL._replace(**kw)


def pending(name, head="", at=50.0):
    return compat.PendingTool(name, head, at)


@pytest.mark.parametrize("name,label", [("AskUserQuestion", "(held) question"), ("ExitPlanMode", "(held) plan approval")])
@pytest.mark.parametrize("activity", ["busy", "idle"])
def test_tools_that_ask_the_operator_are_held(activity, name, label):
    s = derive_state(activity, tail(pending=pending(name)), None)
    assert s == SessionState(HELD, label, 50.0)


def test_question_tool_outranks_a_permission_record():
    s = derive_state("busy", tail(pending=pending("AskUserQuestion")), 51.0)
    assert (s.label, s.since) == ("(held) question", 50.0)


def test_permission_record_newer_than_pending_tool_is_held():
    s = derive_state("busy", tail(pending=pending("Bash", "rm -rf build"), turn_start=10.0), 51.0)
    assert (s.kind, s.label, s.since) == (HELD, "(held) permission Bash", 51.0)


@pytest.mark.parametrize("held_at,kind", [(49.0, HELD), (48.9, SHELL)])
def test_permission_record_may_predate_the_tool_by_a_second(held_at, kind):
    assert derive_state("busy", tail(pending=pending("Bash", "pytest")), held_at).kind == kind


@pytest.mark.parametrize("started_at,kind", [(None, HELD), (49.9, HELD), (50.0, SHELL), (52.0, SHELL)])
def test_permission_record_counts_only_until_the_call_starts(started_at, kind):
    # held at 51: a call that started at or after the record (less a second) was approved
    t = tail(pending=compat.PendingTool("Bash", "pytest", 45.0, started_at), turn_start=10.0)
    assert derive_state("busy", t, 51.0).kind == kind


def test_stale_permission_record_is_ignored():
    s = derive_state("busy", tail(pending=pending("Bash", "pytest"), turn_start=10.0), 20.0)
    assert (s.kind, s.label, s.since) == (SHELL, "shell pytest", 10.0)


@pytest.mark.parametrize("activity", ["busy", "idle"])
def test_record_without_a_pending_tool_newer_than_the_transcript_is_held(activity):
    t = tail(turn_start=10.0, oldest=10.0, final_at=40.0, final_text="Done.", turn_has_text=True)
    assert derive_state(activity, t, 51.0) == SessionState(HELD, "(held) input", 51.0)
    assert derive_state(activity, t, 39.0).kind == HELD  # the second absorbs clock rounding


@pytest.mark.parametrize("activity,kind", [("busy", ACTIVE), ("idle", IDLE)])
def test_record_without_a_pending_tool_older_than_the_transcript_is_ignored(activity, kind):
    t = tail(turn_start=10.0, oldest=10.0, final_at=40.0, final_text="Done.", turn_has_text=True)
    assert derive_state(activity, t, 38.9).kind == kind
    assert derive_state(activity, tail(turn_start=60.0, oldest=60.0), 51.0).kind == kind


def test_record_without_a_pending_tool_and_no_times_is_held():
    assert derive_state("idle", tail(), 51.0) == SessionState(HELD, "(held) input", 51.0)


def test_record_without_a_pending_tool_outranks_a_tk_checkpoint():
    t = tail(held=B("review-pr", "", "post the review", True, False), final_at=40.0, turn_has_text=True)
    assert derive_state("idle", t, 51.0).label == "(held) input"
    assert derive_state("idle", t, 30.0).label == "(held) review-pr post the review"


def test_stale_record_with_a_pending_tool_is_not_input():
    t = tail(pending=pending("Bash", "pytest"), turn_start=10.0, oldest=10.0)
    assert derive_state("busy", t, 20.0).kind == SHELL


def test_tk_checkpoint_is_held_with_step():
    t = tail(step=PLAN, held=B("start-ticket", "", "approve the plan", True, False), final_at=90.0)
    assert derive_state("idle", t, None) == SessionState(HELD, "(held) start·7 plan", 90.0)


def test_tk_checkpoint_without_step_uses_need():
    t = tail(held=B("review-pr", "", "post the review", True, False), final_at=90.0)
    assert derive_state("idle", t, None).label == "(held) review-pr post the review"


def test_tk_checkpoint_without_step_shortens_the_skill():
    t = tail(held=B("resume-ticket", "", "pick a step", True, False))
    assert derive_state("idle", t, None).label == "(held) resume pick a step"


def test_held_breadcrumb_ignored_while_busy():
    t = tail(held=B("review-pr", "", "post the review", True, False), turn_start=10.0, turn_has_text=True)
    assert derive_state("busy", t, None) == SessionState(ACTIVE, "active", 10.0)


def test_active_shows_step():
    t = tail(step=B("start-ticket", "8", "execute", False, False), turn_start=10.0, turn_has_text=True)
    assert derive_state("busy", t, None) == SessionState(ACTIVE, "start·8 execute", 10.0)


def test_active_falls_back_to_prev_step_before_first_text():
    assert derive_state("busy", tail(prev_step=PLAN, turn_start=10.0), None).label == "start·7 plan"


def test_active_ignores_prev_step_once_the_turn_has_text():
    assert derive_state("busy", tail(prev_step=PLAN, turn_has_text=True), None).label == "active"


def test_done_step_shows_active():
    t = tail(step=B("start-ticket", "", "", False, True), turn_start=10.0, turn_has_text=True)
    assert derive_state("busy", t, None).label == "active"


@pytest.mark.parametrize("pend,kind", [(None, ACTIVE), (pending("Bash", "pytest"), SHELL)])
def test_busy_without_turn_start_is_floor(pend, kind):
    s = derive_state("busy", tail(oldest=5.0, pending=pend), None)
    assert (s.kind, s.since, s.floor) == (kind, 5.0, True)


def test_waiting_when_final_text_asks():
    t = tail(final_text="Want me to go ahead?", final_at=90.0, turn_has_text=True)
    assert derive_state("idle", t, None) == SessionState(WAITING, "(waiting)", 90.0)


def test_idle_when_no_question():
    t = tail(final_text="Done, tests pass.", final_at=90.0, turn_has_text=True)
    assert derive_state("idle", t, None) == SessionState(IDLE, "idle", None)


def test_no_tail():
    assert derive_state("busy", None, 51.0) == SessionState(ACTIVE, "active", None)
    assert derive_state("idle", None, 51.0) == SessionState(IDLE, "idle", None)


@pytest.mark.parametrize("crumb,want", [
    (None, ""),
    (PLAN, "start·7 plan"),
    (B("create-ticket", "2", "draft", False, False), "create·2 draft"),
    (B("review-pr", "3.1", "read", False, False), "review-pr·3.1 read"),
    (B("start-ticket", "", "", False, True), ""),
    (B("start-ticket", "", "approve", True, False), ""),
])
def test_step_label(crumb, want):
    assert step_label(crumb) == want


@pytest.mark.parametrize("text,want", [
    ("Should I push?", True), ("ready when you are", True), ("All done.", False),
    ("see `a?b` and https://x.test/?q=1", False), ("```\nwhy?\n```\nDone.", False),
    ("Let me know if that works", True),
    ("Which one? The first is smaller.\nBoth pass.", True),
    ("I can push it, your call.", True), ("Say the word and I push.", True), ("Shall I continue.", True),
    ("Sounds good to you.", True),
    ("Let me know.\n\nAll done.", False),
    ("Want me to push.\n\n▸ tk start-ticket · held · approve?\n", True),
    ("Done.\n▸ tk start-ticket · held · which branch?", False),
    ("Done.\n**▸ tk start-ticket · held · which branch?**", False),
    ("````\n```\nwhy?\n```\n````\nDone.", False),
    ("Done.\n```\nshould i", False),
    ("The should-issue count is zero.", False),
    ("", False),
    ("Can you check https://x.test/pr/1?", True), ("Is this the one: <https://x.test/a>?", True),
    ('Did you open "https://x.test/a"? It failed.', True), ("Merged https://x.test/?q=1.", False),
])
def test_looks_like_question(text, want):
    assert looks_like_question(text) is want
