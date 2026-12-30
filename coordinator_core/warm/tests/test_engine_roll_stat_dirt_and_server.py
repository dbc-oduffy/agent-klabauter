"""A stat-only change is not dirt, and a refused roll leaves a warm server serving."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from coordinator_core.warm import breadcrumb, engine_roll, handover
from coordinator_core.testing import git_setup

pytestmark = pytest.mark.spawns_process

_REPO_LIB = Path(__file__).resolve().parents[3] / "coordinator" / "lib"


def _git(cwd: Path, *args: str) -> str:
    return git_setup.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", *args],
        cwd=cwd, capture_output=True, text=True, check=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    ).stdout.strip()


@pytest.fixture
def clone_behind(tmp_path):
    origin = tmp_path / "origin.git"
    _git(tmp_path, "init", "-q", "--bare", "-b", "candidate", str(origin))
    peer = tmp_path / "peer"
    _git(tmp_path, "clone", "-q", str(origin), str(peer))
    _git(peer, "checkout", "-q", "-b", "candidate")
    (peer / "seed.txt").write_bytes(b"one\ntwo\n")
    _git(peer, "add", "-A")
    _git(peer, "commit", "-q", "-m", "a")
    _git(peer, "push", "-q", "-u", "origin", "candidate")
    clone = tmp_path / "clone"
    _git(tmp_path, "clone", "-q", "-b", "candidate", str(origin), str(clone))
    (peer / "other.txt").write_text("x", encoding="utf-8")
    _git(peer, "add", "-A")
    _git(peer, "commit", "-q", "-m", "b")
    _git(peer, "push", "-q", "origin", "candidate")
    return clone


def _ff(clone: Path):
    if str(_REPO_LIB) not in sys.path:
        sys.path.insert(0, str(_REPO_LIB))
    from percolate.dest_refresh import fast_forward_consumer

    return fast_forward_consumer(clone)


def test_a_same_blob_size_change_is_not_dirt(clone_behind):
    clone = clone_behind
    _git(clone, "config", "core.autocrlf", "true")
    (clone / "seed.txt").unlink()
    _git(clone, "checkout", "--", "seed.txt")
    assert (clone / "seed.txt").read_bytes() == b"one\r\ntwo\r\n"
    (clone / "seed.txt").write_bytes(b"one\ntwo\n")  # same blob under autocrlf, new size
    assert "M seed.txt" in _git(clone, "status", "--porcelain", "--untracked-files=no")

    result = _ff(clone)

    assert result.ok and result.fast_forwarded and not result.dirty, result.reason
    assert _git(clone, "rev-parse", "HEAD") == _git(clone, "rev-parse", "origin/candidate")


def test_a_real_content_change_still_refuses(clone_behind):
    clone = clone_behind
    (clone / "seed.txt").write_bytes(b"edited\n")
    result = _ff(clone)
    assert result.dirty and not result.ok


def test_a_refused_roll_restarts_a_dead_warm_server(tmp_path, monkeypatch):
    clone = tmp_path / "clone"
    clone.mkdir()
    monkeypatch.setenv(breadcrumb.RUNTIME_BASE_ENV, str(tmp_path / "rt"))
    monkeypatch.setattr(engine_roll, "_roll", lambda c, **k: {"outcome": "refused_dirty", "ok": False})
    started = []
    monkeypatch.setattr(engine_roll, "server_alive", lambda c: False)
    monkeypatch.setattr(handover, "start_successor_pair_in_hold", lambda c, **k: started.append(c) or True)

    out = engine_roll.roll(clone)

    assert out["server"] == "restarted" and started == [clone]


def test_a_refused_roll_leaves_a_live_server_alone(tmp_path, monkeypatch):
    clone = tmp_path / "clone"
    clone.mkdir()
    monkeypatch.setattr(engine_roll, "_roll", lambda c, **k: {"outcome": "refused_dirty", "ok": False})
    monkeypatch.setattr(engine_roll, "server_alive", lambda c: True)
    monkeypatch.setattr(handover, "start_successor_pair_in_hold", lambda c, **k: pytest.fail("restarted"))
    assert engine_roll.roll(clone)["server"] == "running"
