"""`publish._git_materialize_ref` single-flights a store miss through `ShadowStore.claim`: a live
peer's claim is waited out and its entry served; a dead or overrun claim is taken over; a claim
error and an exception both leave no claim behind and never fail the round."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
_BIN_DIR = str(REPO_ROOT / "coordinator" / "bin")
if _BIN_DIR not in sys.path:
    sys.path.insert(0, _BIN_DIR)

import publish  # noqa: E402
from coordinator_core.percolate import shadow_store as ss  # noqa: E402
from coordinator_core.testing import git_setup
from coordinator_core.percolate.shadow_store import ShadowStore  # noqa: E402

# Spawns real git and a child interpreter; runs at cadence gates, not per-commit.
pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

_SCOPE = ("a.txt",)


def _git(cwd: Path, *args: str) -> str:
    return git_setup.run(
        ["git", "-C", str(cwd), *args], check=True, capture_output=True, text=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    ).stdout.strip()


@pytest.fixture
def env(tmp_path, monkeypatch):
    root = tmp_path / "repo"
    root.mkdir()
    _git(root, "init", "-q")
    _git(root, "config", "user.email", "t@example.com")
    _git(root, "config", "user.name", "T")
    (root / "a.txt").write_text("one\n", encoding="utf-8")
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "seed")
    sha = _git(root, "rev-parse", "HEAD")
    assert ss.ROOT_OVERRIDE is not None  # the per-test store isolation in this directory's conftest
    monkeypatch.setattr(publish, "_required_pathspec_for_toplevel", lambda toplevel, sha=None: _SCOPE)
    monkeypatch.setattr(publish, "_hold_tree", lambda path: None)
    publish._MATERIALIZED_REF_CACHE.clear()
    publish._STORE_SHADOWS.clear()
    calls: list[int] = []
    real = publish._extract_git_archive

    def _counting(*a, **k):
        calls.append(1)
        return real(*a, **k)

    monkeypatch.setattr(publish, "_extract_git_archive", _counting)
    toplevel = Path(_git(root, "rev-parse", "--show-toplevel"))
    store = ShadowStore(toplevel)
    key = ShadowStore.key(toplevel, sha, _SCOPE, "")
    yield root, store, key, calls, real, toplevel, sha
    publish._MATERIALIZED_REF_CACHE.clear()
    publish._STORE_SHADOWS.clear()


def _write_claim(store: ShadowStore, key: str, pid: int, age_s: float = 0.0) -> Path:
    path = store.claim_path(key)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"pid": pid, "start": time.time() - age_s, "token": "peer"}), encoding="utf-8")
    return path


def _dead_pid() -> int:
    proc = subprocess.Popen([sys.executable, "-c", "pass"])
    proc.wait()
    return proc.pid


def test_wait_then_hit_without_extracting(env, capsys):
    root, store, key, calls, real, toplevel, sha = env
    claim = _write_claim(store, key, os.getpid())
    extracted = real(toplevel, sha)

    def _peer_adopts() -> None:
        time.sleep(0.4)
        store.adopt(key, extracted)
        claim.unlink()

    peer = threading.Thread(target=_peer_adopts)
    peer.start()
    out = publish._git_materialize_ref(root)
    peer.join()
    stdout = capsys.readouterr().out
    assert calls == []
    assert "store WAIT" in stdout and "store HIT for" in stdout
    assert stdout.index("store WAIT") < stdout.index("store HIT for")
    assert (out / "a.txt").read_text(encoding="utf-8") == "one\n"
    assert claim.exists() is False


def test_dead_pid_claim_is_taken_over_and_extracts(env, capsys):
    root, store, key, calls, real, toplevel, sha = env
    claim = _write_claim(store, key, _dead_pid())
    out = publish._git_materialize_ref(root)
    assert len(calls) == 1
    assert (out / "a.txt").is_file()
    assert not claim.exists()
    assert "cache MISS" in capsys.readouterr().out


def test_over_bound_claim_is_taken_over_and_extracts(env):
    root, store, key, calls, real, toplevel, sha = env
    claim = _write_claim(store, key, os.getpid(), age_s=ss.CLAIM_BOUND_S + 10)
    publish._git_materialize_ref(root)
    assert len(calls) == 1
    assert not claim.exists()


def test_entry_adopted_between_lookup_and_claim_is_not_re_extracted(env, monkeypatch, capsys):
    root, store, key, calls, real, toplevel, sha = env
    real_claim = ShadowStore.claim

    def _claim_after_peer_adopts(self, k, bound_s=ss.CLAIM_BOUND_S):
        self.adopt(k, real(toplevel, sha))
        return real_claim(self, k, bound_s)

    monkeypatch.setattr(ShadowStore, "claim", _claim_after_peer_adopts)
    out = publish._git_materialize_ref(root)
    assert calls == []
    assert "store HIT for" in capsys.readouterr().out
    assert (out / "a.txt").is_file()
    assert not store.claim_path(key).exists()


def test_claim_oserror_falls_back_to_extracting(env, monkeypatch):
    root, store, key, calls, real, toplevel, sha = env

    def _refuse(*a, **k):
        raise PermissionError(13, "denied")

    monkeypatch.setattr(ShadowStore, "_create_claim", staticmethod(_refuse))
    out = publish._git_materialize_ref(root)
    assert len(calls) == 1
    assert (out / "a.txt").is_file()


def test_claim_is_released_when_extraction_raises(env, monkeypatch):
    root, store, key, calls, real, toplevel, sha = env

    def _boom(*a, **k):
        raise RuntimeError("extract failed")

    monkeypatch.setattr(publish, "_extract_git_archive", _boom)
    with pytest.raises(RuntimeError):
        publish._git_materialize_ref(root)
    assert not store.claim_path(key).exists()
