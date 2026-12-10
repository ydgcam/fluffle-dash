import os
import sys
from pathlib import Path

import pytest

_default = Path(__file__).resolve().parents[2] / "bin" / "scripts"
sys.path.insert(0, os.environ.get("GLANCE_SRC", str(_default)))


@pytest.fixture(autouse=True)
def glance_state(tmp_path, monkeypatch) -> Path:
    """Every glance test gets its own state dir, so none can touch the real ~/.local/state/glance."""
    path = tmp_path / "state"
    monkeypatch.setenv("GLANCE_STATE_DIR", str(path))
    return path


class NetworkBlocked(RuntimeError):
    """A glance test tried to reach the network."""


@pytest.fixture(autouse=True)
def no_real_modes(tmp_path, monkeypatch) -> None:
    """No test may read the real ~/.config/fluffle/modes.toml (fluffle.modes); tests that want modes set their own."""
    monkeypatch.setenv("FLUFFLE_MODES", str(tmp_path / "no-modes.toml"))


@pytest.fixture(autouse=True)
def no_network(monkeypatch) -> None:
    """Block DNS and IP connects for every glance test; Jira is only reachable through httpx.MockTransport.

    Unix-domain sockets (asyncio's self-pipe, fluffled test sockets) are left alone.
    """
    import socket

    def refuse(*args, **kwargs):
        raise NetworkBlocked("network is blocked in glance tests")

    real_connect = socket.socket.connect
    real_connect_ex = socket.socket.connect_ex

    def connect(self, address):
        if self.family in (socket.AF_INET, socket.AF_INET6):
            refuse()
        return real_connect(self, address)

    def connect_ex(self, address):
        if self.family in (socket.AF_INET, socket.AF_INET6):
            refuse()
        return real_connect_ex(self, address)

    monkeypatch.setattr(socket, "getaddrinfo", refuse)
    monkeypatch.setattr(socket, "gethostbyname", refuse)
    monkeypatch.setattr(socket, "create_connection", refuse)
    monkeypatch.setattr(socket.socket, "connect", connect)
    monkeypatch.setattr(socket.socket, "connect_ex", connect_ex)


class _BrowserGuard:
    """Records (and refuses) every subprocess the app or the browser opener tries to start without a test fake."""

    def __init__(self):
        self.calls: list[list[str]] = []

    async def __call__(self, argv, timeout):
        self.calls.append(list(argv))
        raise AssertionError("unstubbed subprocess in a glance test")


@pytest.fixture(autouse=True)
def no_browser(monkeypatch):
    """A real `open`/firefox launch would reach the network outside this process, where no_network can't see it.

    glance.app.run and open_url's default runner are replaced by a refusing fake. A test that needs a runner
    monkeypatches its own (which wins). A refused call also fails the test at teardown, since open_url and the
    app's workers swallow the error.
    """
    from glance import app as app_module
    from glance import browser

    guard = _BrowserGuard()
    monkeypatch.setattr(app_module, "run", guard)
    monkeypatch.setattr(browser, "run", guard)
    monkeypatch.setattr(browser.open_url, "__defaults__", (guard,))
    yield guard
    assert not guard.calls, f"unstubbed subprocess attempted: {[a[0] for a in guard.calls]}"


ENGINES = frozenset({"docker", "podman", "podman-compose"})


class _EngineGuard:
    """Records every attempt to exec a real `docker`/`podman`/`podman-compose`; tests use fake runners instead."""

    def __init__(self):
        self.calls: list[list[str]] = []


@pytest.fixture(autouse=True)
def no_engine_exec(monkeypatch):
    """Fail any test that would exec a real container engine binary.

    Every subprocess path (subprocess.run, asyncio.create_subprocess_exec, glance.run.run) goes through
    subprocess.Popen, so a Popen subclass that refuses argv[0] in ENGINES covers them all. Other
    binaries (test_run.py's `sleep`, etc.) pass through. A refused call raises and also fails the test at
    teardown, in case the caller swallowed the error. Fake runners never reach Popen, so they are unaffected.
    """
    import subprocess

    guard = _EngineGuard()
    real_popen = subprocess.Popen

    class GuardedPopen(real_popen):
        def __init__(self, args, *a, **kw):
            if isinstance(args, (str, bytes, os.PathLike)):
                argv = [os.fsdecode(args)] if not kw.get("shell") else os.fsdecode(args).split()
            else:
                argv = [os.fsdecode(x) for x in args]
            exe = kw.get("executable")
            names = {os.path.basename(argv[0])} if argv else set()
            if exe is not None:
                names.add(os.path.basename(os.fsdecode(exe)))
            if names & ENGINES:
                guard.calls.append(argv)
                raise AssertionError(f"real container engine exec refused in a glance test: {argv[0]}")
            super().__init__(args, *a, **kw)

    monkeypatch.setattr(subprocess, "Popen", GuardedPopen)
    yield guard
    assert not guard.calls, f"real container engine exec attempted: {[os.path.basename(a[0]) for a in guard.calls]}"
