import os
import shutil
import sys
import tempfile
from pathlib import Path

_default = Path(__file__).resolve().parents[2] / "bin" / "scripts"
sys.path.insert(0, os.environ.get("FLUFFLE_SRC", str(_default)))

import pytest

from fluffle.store import Store

from fluffle_harness import Harness


@pytest.fixture(autouse=True)
def _private_state_dir(tmp_path, monkeypatch):
    # No test may read or write the real ~/.local/state/fluffle (e.g. the Big
    # Bun's session id). Tests that need their own state dir set it again.
    monkeypatch.setenv("FLUFFLE_STATE_DIR", str(tmp_path / "default-state"))


@pytest.fixture
def store(tmp_path):
    return Store(tmp_path / "fluffle.db")


@pytest.fixture
def shortdir(monkeypatch):
    # Unix socket paths are limited to ~108 bytes; tmp_path can be longer.
    d = Path(tempfile.mkdtemp(prefix="flufflet-", dir="/tmp"))
    monkeypatch.setenv("FLUFFLE_RUNTIME_DIR", str(d / "rt"))
    (d / "fluffle.enabled").touch()
    monkeypatch.setenv("FLUFFLE_ENABLED_FILE", str(d / "fluffle.enabled"))
    yield d
    shutil.rmtree(d, ignore_errors=True)


@pytest.fixture
async def h(shortdir):
    store = Store(shortdir / "fluffle.db")
    harness = Harness(shortdir / "fluffled.sock", store)
    await harness.start()
    yield harness
    await harness.stop()
    store.close()


@pytest.fixture(autouse=True)
def _no_real_modes(tmp_path, monkeypatch):
    # No test may read the real ~/.config/fluffle/modes.toml; tests that want modes write their own file
    # and point FLUFFLE_MODES at it, or inject a ModeSet.
    monkeypatch.setenv("FLUFFLE_MODES", str(tmp_path / "no-modes.toml"))
