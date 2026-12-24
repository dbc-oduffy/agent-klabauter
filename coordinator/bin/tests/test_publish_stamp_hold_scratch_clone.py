"""publish's engine-root hold hands the copy's fresh stamp to the commit on a scratch clone and to the successor on a live root.

Drives the real `_quiesced_engine_roots` as `land_diff`'s `hold`, with the real `hold_stamp_through_copy`
and the real `land_diff`; only the pair stop and the successor start are stubbed.

Run: python -m pytest coordinator/bin/tests/test_publish_stamp_hold_scratch_clone.py -q
"""
from __future__ import annotations

import functools
import hashlib
import json
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))

import test_publish_lock_denies_fast as _h  # noqa: E402
from coordinator_core.testing import git_setup

pytestmark = [pytest.mark.cadence, pytest.mark.spawns_process]

_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
_STAMP = "coordinator_core/_engine_stamp"
_OLD = b"sha:old\n"
_NEW = b"sha:new\n"


def _git(root: Path, *args: str) -> str:
    return git_setup.run(
        ["git", "-C", str(root), "-c", "user.name=t", "-c", "user.email=t@t", "-c", "core.autocrlf=false", *args],
        check=True, capture_output=True, text=True, creationflags=_NO_WINDOW,
    ).stdout


def _blob(data: bytes) -> str:
    return hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()


def _engine_root(tmp_path: Path) -> Path:
    root = tmp_path / "engine"
    (root / "coordinator_core").mkdir(parents=True)
    (root / _STAMP).write_bytes(_OLD)
    (root / "a.txt").write_bytes(b"v0\n")
    _git(root, "init", "-q", "-b", "main")
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "seed")
    return root


class _Env:
    def __init__(self, pm, root: Path):
        self.pm = pm
        self.root = root
        self.started: list = []
        self.start_result = True

    def writes(self):
        from percolate.diff_commit import DestWrite

        return [DestWrite(_STAMP, _NEW, 0o100644), DestWrite("a.txt", b"v1\n", 0o100644)]

    def expected(self) -> dict:
        return {_STAMP: _blob(_NEW), "a.txt": _blob(b"v1\n")}

    def land(self, expected_tree):
        from percolate.diff_commit import land_diff

        return land_diff(
            self.root, self.writes(), [], "m", commit=True,
            hold=functools.partial(self.pm._quiesced_engine_roots, [self.root]),
            expected_tree=expected_tree,
        )

    def head(self) -> str:
        return _git(self.root, "rev-parse", "HEAD").strip()

    def committed_stamp(self) -> bytes:
        return subprocess.run(
            ["git", "-C", str(self.root), "show", f"HEAD:{_STAMP}"],
            check=True, capture_output=True, creationflags=_NO_WINDOW,
        ).stdout


@pytest.fixture
def env(tmp_path, monkeypatch) -> _Env:
    from coordinator_core.percolate import round as _round
    from coordinator_core.warm import live_runs, pair_stop

    monkeypatch.setenv("COORDINATOR_WARM_RUNTIME_BASE", str(tmp_path / "rt"))
    pm = _h._load_publish_module()
    pm._bootstrap_engine()
    root = _engine_root(tmp_path)
    e = _Env(pm, root)
    monkeypatch.setattr(live_runs, "drain_for_handover", lambda *a, **k: ([], 0.0))
    monkeypatch.setattr(pair_stop, "probe_pair_terminable", lambda *a, **k: [])
    monkeypatch.setattr(pair_stop, "stop_warm_pair", lambda *a, **k: pair_stop.PairStopResult(stopped=(), survivors=()))

    def start(engine_root, **kw):
        e.started.append(kw)
        return e.start_result

    monkeypatch.setattr(_round, "start_successor_pair_in_hold", start)
    pm._SUCCESSOR_TIMED_OUT.clear()
    return e


def test_scratch_clone_commits_the_fresh_stamp(env, monkeypatch):
    monkeypatch.setattr(env.pm, "_is_scratch_clone_root", lambda root: True)
    before = env.head()

    out = env.land(env.expected())

    assert out.commit_sha is not None and env.head() != before
    assert env.committed_stamp() == _NEW
    assert (env.root / _STAMP).read_bytes() == _NEW
    assert env.started == []


def test_scratch_clone_without_the_gate_still_commits_the_fresh_stamp(env, monkeypatch):
    monkeypatch.setattr(env.pm, "_is_scratch_clone_root", lambda root: True)

    env.land(None)

    assert env.committed_stamp() == _NEW


def test_live_root_hands_the_new_stamp_to_the_successor(env, monkeypatch):
    monkeypatch.setattr(env.pm, "_is_scratch_clone_root", lambda root: False)
    seen: list = []

    def start(engine_root, **kw):
        seen.append(kw)
        (Path(engine_root) / _STAMP).write_bytes(kw["new_stamp"])
        return True

    from coordinator_core.percolate import round as _round

    monkeypatch.setattr(_round, "start_successor_pair_in_hold", start)

    env.land(env.expected())

    assert seen[0]["new_stamp"] == _NEW and seen[0]["old_stamp"] == _OLD
    assert env.committed_stamp() == _NEW


def test_live_root_whose_successor_does_not_answer_refuses_with_no_commit(env, monkeypatch):
    from percolate.diff_commit import ManifestTreeMismatchError

    monkeypatch.setattr(env.pm, "_is_scratch_clone_root", lambda root: False)
    env.start_result = False
    before = env.head()

    with pytest.raises(ManifestTreeMismatchError):
        env.land(env.expected())

    assert env.head() == before
    assert (env.root / _STAMP).read_bytes() == _OLD
    assert (env.root / "a.txt").read_bytes() == b"v0\n"
    assert env.root in env.pm._SUCCESSOR_TIMED_OUT


def test_post_swap_rewrite_that_disagrees_with_the_manifest_refuses(env, monkeypatch):
    from percolate.diff_commit import ManifestTreeMismatchError

    monkeypatch.setattr(env.pm, "_is_scratch_clone_root", lambda root: True)
    expected = env.expected()
    expected["a.txt"] = _blob(b"something else\n")
    before = env.head()

    with pytest.raises(ManifestTreeMismatchError):
        env.land(expected)

    assert env.head() == before
    assert (env.root / "a.txt").read_bytes() == b"v0\n"


def test_expected_tree_comes_from_the_survivor_manifest_else_head(env):
    from percolate.diff_commit import DestWrite

    manifest = json.dumps({"schema": 1, "source_head": "x", "paths": {"a.txt": "abc"}}).encode()
    rel = env.pm._EXPECTED_MANIFEST_REL

    assert env.pm._expected_tree_for_land(env.root, {rel: DestWrite(rel, manifest, 0o100644)}) == {"a.txt": "abc"}
    assert env.pm._expected_tree_for_land(env.root, {}) is None

    (env.root / ".coordinator").mkdir()
    (env.root / rel).write_bytes(manifest)
    _git(env.root, "add", "-A")
    _git(env.root, "commit", "-q", "-m", "manifest")

    assert env.pm._expected_tree_for_land(env.root, {}) == {"a.txt": "abc"}


def test_a_registered_publish_mirror_path_is_a_scratch_clone_root(env, monkeypatch):
    monkeypatch.undo()
    pm = env.pm
    monkeypatch.setattr(pm, "_round_mirror_key", lambda root: None)
    monkeypatch.setattr(pm, "_publish_mirror_key_for_repo_root", lambda root: "agent_klabauter")
    assert pm._is_scratch_clone_root(env.root) is True
    monkeypatch.setattr(pm, "_publish_mirror_key_for_repo_root", lambda root: None)
    assert pm._is_scratch_clone_root(env.root) is False
