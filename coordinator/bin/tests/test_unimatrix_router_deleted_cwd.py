"""A transport face Registration built while the process cwd is deleted records an existing directory as cwd."""
import importlib.util
import os
import sys
from pathlib import Path

import pytest

BIN = Path(__file__).resolve().parents[1]

_spec = importlib.util.spec_from_file_location("unimatrix_peer_router_deleted_cwd", BIN / "unimatrix-peer-router.py")
router = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = router
_spec.loader.exec_module(router)

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="a cwd cannot be removed on Windows")


def _registration(tmp_path, cwd=None):
    sessions = tmp_path / "sessions"
    sessions.mkdir(exist_ok=True)
    return router.Registration("t", str(tmp_path / "t.sock"), str(sessions), cwd=cwd, vendor="transport",
                               owner_start=1), sessions


def _delete_cwd(tmp_path):
    gone = tmp_path / "gone"
    gone.mkdir()
    os.chdir(gone)
    gone.rmdir()
    with pytest.raises(OSError):
        os.getcwd()


def test_deleted_cwd_falls_back_to_existing_sessions_dir(tmp_path):
    saved = os.getcwd()
    try:
        _delete_cwd(tmp_path)
        reg, sessions = _registration(tmp_path)
        assert os.path.isdir(reg.data["cwd"])
        assert reg.data["cwd"] == str(sessions)
    finally:
        os.chdir(saved)


def test_deleted_cwd_without_sessions_dir_falls_back_to_home(tmp_path, monkeypatch):
    saved = os.getcwd()
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    try:
        _delete_cwd(tmp_path)
        assert router._registration_cwd(None, str(tmp_path / "missing")) == str(home)
    finally:
        os.chdir(saved)


def test_live_cwd_and_explicit_cwd_are_unchanged(tmp_path):
    reg, _ = _registration(tmp_path)
    assert reg.data["cwd"] == os.getcwd()
    explicit, _ = _registration(tmp_path, cwd="/explicit/dir")
    assert explicit.data["cwd"] == "/explicit/dir"
