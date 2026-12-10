import socket
import time

import httpx
import pytest


def test_real_connect_fails_fast():
    start = time.monotonic()
    with pytest.raises(RuntimeError, match="network is blocked"):
        socket.create_connection(("example.atlassian.net", 443), timeout=5)
    with pytest.raises(RuntimeError, match="network is blocked"):
        socket.getaddrinfo("example.atlassian.net", 443)
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        with pytest.raises(RuntimeError, match="network is blocked"):
            s.connect(("192.0.2.1", 443))
    finally:
        s.close()
    assert time.monotonic() - start < 1.0


async def test_real_httpx_transport_is_blocked():
    async with httpx.AsyncClient() as client:
        with pytest.raises(RuntimeError, match="network is blocked"):
            await client.get("https://example.atlassian.net/")


def test_unix_sockets_still_work(tmp_path):
    a, b = socket.socketpair()
    try:
        a.sendall(b"x")
        assert b.recv(1) == b"x"
    finally:
        a.close()
        b.close()


async def test_unstubbed_browser_launch_is_refused(no_browser):
    """An app or browser call that would really spawn `open`/firefox fails instead (archritect B7)."""
    import pytest

    from glance import app as app_module
    from glance import browser

    with pytest.raises(AssertionError, match="unstubbed subprocess"):
        await app_module.run(["open", "https://example.atlassian.net/browse/DEMO-1"], 5)
    problem = await browser.open_url(["open", "https://bitbucket.org/example-workspace/repo-a/pull-requests/1"])
    assert problem is not None  # open_url's default runner is the refusing fake, so nothing was launched
    assert len(no_browser.calls) == 2
    no_browser.calls.clear()  # acknowledged, so the fixture's teardown check passes


async def test_injected_runner_still_works(no_browser):
    from glance import browser
    from glance.run import Completed

    seen = []

    async def fake(argv, timeout):
        seen.append(argv)
        return Completed(0, "", "")

    assert await browser.open_url(["open", "x"], runner=fake) is None
    assert seen == [["open", "x"]] and no_browser.calls == []
