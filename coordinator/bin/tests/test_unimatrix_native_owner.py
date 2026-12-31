"""A box whose router is native: no Python path starts a router there, and none asks the native one to stop."""
import importlib.util
import os
import subprocess
import sys
from pathlib import Path

import pytest

BIN = Path(__file__).resolve().parents[1]


def _load(name):
    spec = importlib.util.spec_from_file_location(name.replace("-", "_") + "_native_owner", BIN / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture
def state(tmp_path, monkeypatch):
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path))
    monkeypatch.delenv("UNIMATRIX_ROUTER_SUPERVISION", raising=False)
    state = tmp_path / "unimatrix"
    (state / "router").mkdir(parents=True)
    (state / "router" / "native-owner").write_text("{}", encoding="utf-8")
    return state


def boom(*args, **kwargs):
    raise AssertionError("must not be reached on a native box")


def test_autolink_neither_starts_nor_replaces_a_router(state, monkeypatch):
    autolink = _load("unimatrix-autolink")
    monkeypatch.delenv(autolink.NO_ROUTER_ENV, raising=False)
    roster, said = autolink._roster(), []
    autolink.supervise_router(roster, state, said.append, spawn=boom, lock_held_fn=boom)
    held = dict(request=boom, kill=boom, spawn=boom, launchctl=boom, lock_held_fn=lambda _: True)
    assert autolink.restart_router(roster, state, said.append, **held) == {"stopped": "none", "old_pid": None, "new_pid": None}
    assert said == ["the native engine routes for this box; its router is left alone"]


def test_without_the_marker_autolink_starts_one_again(state, monkeypatch):
    (state / "router" / "native-owner").unlink()
    autolink = _load("unimatrix-autolink")
    monkeypatch.delenv(autolink.NO_ROUTER_ENV, raising=False)
    started = []

    def spawn(argv):
        started.append(argv)
        return type("Started", (), {"pid": os.getpid()})()

    autolink.supervise_router(autolink._roster(), state, lambda _: None, spawn=spawn, lock_held_fn=lambda _: False)
    assert len(started) == 1


def test_the_mirror_supervisor_starts_none(state, monkeypatch):
    mirror = _load("unimatrix-mirror-all")
    for name in ("router_answers", "spawn_router_logged", "kickstart_router_agent"):
        monkeypatch.setattr(mirror, name, boom)
    assert mirror.ensure_router(boom) is False


def test_the_router_itself_does_not_start(state):
    env = {**os.environ, "HOME": str(state.parent), "USERPROFILE": str(state.parent)}
    done = subprocess.run([sys.executable, str(BIN / "unimatrix-peer-router.py")], env=env, capture_output=True, text=True, timeout=30)
    assert (done.returncode, done.stderr.strip()) == (0, "the native engine routes for this box; not started")
    assert [p.name for p in (state / "router").iterdir()] == ["native-owner"]
