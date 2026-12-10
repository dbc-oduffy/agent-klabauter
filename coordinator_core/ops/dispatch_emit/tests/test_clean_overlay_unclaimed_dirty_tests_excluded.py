"""The real-tree fallback never runs a peer's uncommitted test bytes: an unclaimed dirty test seed stays at its candidate blob and rides on the verdict as a note."""

from __future__ import annotations

import subprocess

import pytest

from coordinator_core.ops.dispatch_emit import clean_overlay_verify as cov
from coordinator_core.ops.dispatch_emit.tests.test_ask_run_product_commit import _git, _write  # noqa: F401
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.spawns_process, pytest.mark.complete, pytest.mark.cadence]

LIB = "pkgx/lib.py"
NEEDS_PEER = "t/test_needs_peer.py"
DIRTY = "t/test_foreign_dirty.py"
OWN = "own/own.py"
_COMMITTED_DIRTY = "def test_green():\n    assert True\n"
_DIRTY_EDIT = _COMMITTED_DIRTY + "\n\ndef test_peer_red():\n    assert False, 'peer wip'\n"
_NEEDS_PEER = "from pkgx.lib import peer_sym\n\n\ndef test_uses_peer_sym():\n    assert peer_sym() == 2\n"


@pytest.fixture(autouse=True)
def _isolated_system_temp(tmp_path, monkeypatch):
    import tempfile

    (tmp_path / "systemp").mkdir()
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(tmp_path / "systemp"))


def _repo(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    subprocess.run(["git", "init", "-q", str(root)], check=True, **no_console_creationflags())
    (root / "coordinator_core").mkdir()
    _write(root, LIB, "def committed():\n    return 1\n")
    _write(root, NEEDS_PEER, _NEEDS_PEER)
    _write(root, DIRTY, _COMMITTED_DIRTY)
    _write(root, OWN, "OWN = 1\n")
    _git(root, "add", "-A")
    _git(root, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "init")
    head = _git(root, "rev-parse", "HEAD").strip()
    _write(root, LIB, "def committed():\n    return 1\n\n\ndef peer_sym():\n    return 2\n")
    _write(root, DIRTY, _DIRTY_EDIT)
    return root, head


def test_an_unclaimed_dirty_test_seed_is_not_run_in_the_real_tree_and_is_named(tmp_path, monkeypatch):
    root, head = _repo(tmp_path)
    monkeypatch.setattr(cov, "_own_write_set", lambda _root, _run: frozenset({OWN}))

    out = cov.verify(root, "run1", head, [NEEDS_PEER, DIRTY])

    assert out.verdict == "green", out
    assert "real-tree run" in out.detail and f"{DIRTY};" in out.detail
    assert "unclaimed dirty test file(s)" in out.detail
    real_tree_argv = out.argv[-1]
    assert NEEDS_PEER in real_tree_argv
    assert DIRTY not in real_tree_argv


def test_the_runs_own_dirty_test_seed_still_runs_in_the_real_tree(tmp_path, monkeypatch):
    root, head = _repo(tmp_path)
    monkeypatch.setattr(cov, "_own_write_set", lambda _root, _run: frozenset({OWN, DIRTY}))

    out = cov.verify(root, "run1", head, [NEEDS_PEER, DIRTY])

    assert out.verdict == "red", out
    assert out.failing == (f"{DIRTY}::test_peer_red",)
    assert "unclaimed dirty test file(s)" not in out.detail
