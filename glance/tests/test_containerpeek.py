import dataclasses

import pytest

from glance import containerpeek as cp
from glance.sources.containers import Container

ID = "c3" * 32


def ctr(**kw) -> Container:
    base = Container("loose", "img", "running", "Up 1h", (), None, 1.0, 1.0, "docker", ID)
    return dataclasses.replace(base, **kw)


@pytest.mark.parametrize("engine", ["docker", "podman"])
def test_logs_argv(engine):
    assert cp.logs_argv(ctr(engine=engine)) == [engine, "logs", "--tail", "300", "--timestamps", "--", ID]
    assert cp.logs_argv(ctr(engine=engine), tail=20)[3] == "20"


@pytest.mark.parametrize("engine", ["docker", "podman"])
def test_exec_argv_prefers_bash_then_sh(engine):
    assert cp.exec_argv(ctr(engine=engine)) == [
        engine, "exec", "-it", "--", ID, "sh", "-c", "command -v bash >/dev/null 2>&1 && exec bash || exec sh",
    ]


def test_url_of_wt_serve_host_wins():
    c = ctr(ports=("8080→80",), wt_service="shop", wt_worktree="/src/shop-x", wt_host="x.shop.test")
    assert cp.url_of(c) == "http://x.shop.test/"


@pytest.mark.parametrize("ports, url", [
    (("8080→80",), "http://localhost:8080/"),
    (("443", "8443→443", "9000→9000"), "http://localhost:8443/"),  # the first published one
    (("80",), None),  # exposed, not published
    ((), None),
    (("abc→80",), None),
])
def test_url_of_first_published_port(ports, url):
    assert cp.url_of(ctr(ports=ports)) == url


def test_merge_logs_orders_both_streams_by_timestamp():
    out = "2026-12-14T10:00:00.000000001Z start\n2026-12-14T10:00:02.000000000Z ready\n"
    err = "2026-12-14T10:00:01.000000000Z warn: slow\n"
    assert cp.merge_logs(out, err) == [
        "2026-12-14T10:00:00.000000001Z start",
        "2026-12-14T10:00:01.000000000Z warn: slow",
        "2026-12-14T10:00:02.000000000Z ready",
    ]


def test_merge_logs_keeps_untimestamped_lines_in_place_and_strips_ansi():
    out = "2026-12-14T10:00:00Z \x1b[31mred\x1b[0m\n    at frame\x07\n"
    assert cp.merge_logs(out, "") == ["2026-12-14T10:00:00Z red", "    at frame"]


def test_merge_logs_tabs_expand_and_empty_is_empty():
    assert cp.merge_logs("a\tb\n", "") == ["a       b"]
    assert cp.merge_logs("", "") == []


def test_url_of_ignores_a_host_label_that_is_not_a_plain_host():
    for host in ("evil.test/x?y", "a b", "-x", "x.test:99999999", "x.test#frag", "x.test?q"):
        c = ctr(ports=("8080→80",), wt_service="s", wt_worktree="/w", wt_host=host)
        assert cp.url_of(c) == "http://localhost:8080/", host
    c = ctr(wt_service="s", wt_worktree="/w", wt_host="x.test:8080")
    assert cp.url_of(c) == "http://x.test:8080/"


def test_own_window_argv():
    assert cp.own_window_argv("%7") == ["tmux", "display-message", "-p", "-t", "%7", "#{window_id}"]


def test_shell_window_argv_targets_a_window_not_a_pane():
    # tmux 3.8 refuses a pane id as new-window's target ("can't specify pane here").
    assert cp.shell_window_argv(ctr(name="web#1"), "@3", "/home/u") == [
        "tmux", "new-window", "-a", "-t", "@3", "-n", "sh:web##1", "-c", "/home/u",
        "docker", "exec", "-it", "--", ID, "sh", "-c", cp.SHELL,
    ]
