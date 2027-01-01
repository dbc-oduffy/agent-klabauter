"""``plan_tree_eviction`` never parks a path a peer also holds: the run's own delta (HEAD plus its hunks, the
withheld-own-delta blob) stands for it, and the peer's bytes in the tree are not the run's to record."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import co_tenant_owner, halt_tree_evict, kept_work, review_edits
from coordinator_core.testing import git_setup
from coordinator_core.ops.dispatch_emit.halted_record_eviction import EVICTED_PARKED, plan_tree_eviction

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

REC = "state/warp/run-x"
RUN = "run-x"
SHARED = "shared.txt"
HEAD_BYTES = b"".join(f"line {i:02d}\n".encode() for i in range(1, 21))
OWN_BYTES = HEAD_BYTES.replace(b"line 02\n", b"line 02 run edit\n")
BOTH_BYTES = OWN_BYTES.replace(b"line 18\n", b"line 18 peer edit\n")


def _root(tmp_path: Path, tree: bytes) -> Path:
    root = tmp_path / "root"
    (root / REC).mkdir(parents=True)
    git_setup.run(["git", "init", "-q"], cwd=root, check=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    git_setup.run(["git", "config", "core.autocrlf", "false"], cwd=root, check=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    (root / SHARED).write_bytes(HEAD_BYTES)
    git_setup.run(["git", "add", SHARED], cwd=root, check=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    git_setup.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "seed"], cwd=root, check=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    (root / SHARED).write_bytes(tree)
    return root


def _record_own_delta(root: Path, data: bytes) -> str:
    blob = subprocess.run(
        ["git", "hash-object", "-w", "--stdin"], cwd=root, input=data, capture_output=True, check=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    ).stdout.decode().strip()
    (root / REC / "withheld-own-delta.json").write_text(json.dumps({"paths": {SHARED: {"blob": blob}}}), encoding="utf-8")
    return blob


def _plan(root: Path):
    withheld: dict = {SHARED: "run-dirt-uncommitted"}
    paths: list = []
    ev = plan_tree_eviction(root, REC, [SHARED], {SHARED}, [SHARED], withheld, paths)
    return ev, paths, withheld


def test_a_peer_held_path_with_an_own_delta_blob_is_not_parked_as_evicted(tmp_path, monkeypatch):
    root = _root(tmp_path, BOTH_BYTES)
    _record_own_delta(root, OWN_BYTES)
    monkeypatch.setattr(co_tenant_owner, "peer_hunk_runs_many", lambda _r, paths, **_k: {p: ("peer-run",) for p in paths})

    ev, _paths, withheld = _plan(root)

    assert ev is None or SHARED not in ev.evicted
    assert withheld.get(SHARED) != EVICTED_PARKED
    assert not (root / REC / halt_tree_evict.EVICTED_FILE).exists()


def test_a_live_sibling_s_declaration_alone_keeps_the_path_from_being_parked(tmp_path, monkeypatch):
    root = _root(tmp_path, BOTH_BYTES)
    _record_own_delta(root, OWN_BYTES)
    monkeypatch.setattr(co_tenant_owner, "peer_hunk_runs_many", lambda _r, paths, **_k: {p: () for p in paths})
    monkeypatch.setattr(review_edits, "live_sibling_declared", lambda *_a, **_k: {SHARED: "peer-run"})

    ev, _paths, withheld = _plan(root)

    assert ev is None or SHARED not in ev.evicted
    assert withheld.get(SHARED) != EVICTED_PARKED


def test_the_peer_s_tree_bytes_are_never_recorded_as_the_run_s_evicted_blob(tmp_path, monkeypatch):
    root = _root(tmp_path, BOTH_BYTES)
    _record_own_delta(root, OWN_BYTES)
    monkeypatch.setattr(co_tenant_owner, "peer_hunk_runs_many", lambda _r, paths, **_k: {p: ("peer-run",) for p in paths})

    ev, _paths, _withheld = _plan(root)
    if ev is not None:
        ev.apply()

    recorded = halt_tree_evict._load(root / REC).get(SHARED)
    assert recorded is None or recorded["blob"] != kept_work.blob_sha(BOTH_BYTES)


def test_a_path_no_peer_holds_is_still_parked_when_its_bytes_are_not_the_recorded_delta(tmp_path, monkeypatch):
    root = _root(tmp_path, BOTH_BYTES)
    _record_own_delta(root, OWN_BYTES)
    monkeypatch.setattr(co_tenant_owner, "peer_hunk_runs_many", lambda _r, paths, **_k: {p: () for p in paths})

    ev, _paths, withheld = _plan(root)

    assert ev is not None and ev.evicted == [SHARED] and withheld[SHARED] == EVICTED_PARKED


def test_unreadable_peers_fall_back_to_parking_the_path(tmp_path, monkeypatch):
    root = _root(tmp_path, BOTH_BYTES)
    _record_own_delta(root, OWN_BYTES)

    def _boom(*_a, **_k):
        raise OSError("peer records unreadable")

    monkeypatch.setattr(co_tenant_owner, "peer_hunk_runs_many", _boom)

    ev, _paths, withheld = _plan(root)

    assert ev is not None and ev.evicted == [SHARED] and withheld[SHARED] == EVICTED_PARKED
