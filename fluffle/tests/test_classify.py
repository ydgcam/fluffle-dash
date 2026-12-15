import pytest

from fluffle.classify import looks_like_request


@pytest.mark.parametrize("body", [
    "peek is done; usage: /peek <desc>",
    "editing store.py now",
    "tests pass (170)",
])
def test_status_lines_are_not_requests(body):
    assert looks_like_request(body) is False


@pytest.mark.parametrize("body", [
    "please run your tests",
    "can you peek at worker-e8?",
    "go update the README",
    "Run bats tests/ and tell me",
    "don't touch peek.py",
])
def test_requests_detected(body):
    assert looks_like_request(body) is True


@pytest.mark.parametrize("body", [
    "stop now",
    "run now",
    "go have a look at the logs",
    "check done",
    "ok, run the tests",
    "thanks, then delete foo",
    "restart the server",
    "send me the diff",
    "tell me the result",
    "kill the job",
    "revert the commit",
    "make sure tests pass",
    "I need you to rerun tests",
    "open store.py and edit",
    "ensure the build is green",
])
def test_more_requests_detected(body):
    assert looks_like_request(body) is True


@pytest.mark.parametrize("body", [
    "tests pass, push is next on my list",
    "ruff is clean; send-off after review",
    "ran /simplify, /code-review and /security-review",
    "worked read-only, nothing edited",
    "the branch is maint/per-worktree-test-db",
    "Fix: the stale read in store.py",
    "Not done yet: commit is staged",
    "the layer is in. `docker start -- <id>` is what up does",
    'wt-serve down runs "stop then rm" under the hood',
    "the hook runs ```\nrun tests\nstop\n``` on each event",
    "cinnybun wrote “please run it” in #12",
])
def test_mid_clause_and_quoted_verbs_are_not_requests(body):
    assert looks_like_request(body) is False


@pytest.mark.parametrize("body", [
    "done. run the tests when you can",
    "tests pass!  Merge it",
    "status:\n- run the suite\n- check ruff",
    "- send me the diff",
    "notes:\n1. rebase onto main",
    "> restart the daemon",
    "`ruff` is clean. Push the branch",
    "the `please` flag aside, please rerun",
    'it says "x" but don\'t trust it',
    "unclosed `quote then. run it",
])
def test_sentence_start_and_unquoted_requests_still_detected(body):
    assert looks_like_request(body) is True
