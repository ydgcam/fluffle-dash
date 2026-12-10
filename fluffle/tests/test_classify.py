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
