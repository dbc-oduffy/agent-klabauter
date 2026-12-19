"""peer_merge_hold: peer-merge probe and halt-commit deferral round trip, pure file reads."""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest

from coordinator_core.git import merge_owner
from coordinator_core.ops.dispatch_emit import peer_merge_hold as pmh
from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT

RUN = "ask-20261201T000000-aaaaaa"
PEER = "ask-20261201T000000-bbbbbb"
HEAD_SHA = "a" * 40
MERGE_SHA = "b" * 40


@pytest.fixture
def root(tmp_path, monkeypatch):
    def _no_spawn(*a, **k):
        raise AssertionError("subprocess spawned")

    monkeypatch.setattr(subprocess, "run", _no_spawn)
    monkeypatch.setattr(subprocess, "Popen", _no_spawn)
    git = tmp_path / ".git"
    (git / "refs" / "heads").mkdir(parents=True)
    (git / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
    (git / "refs" / "heads" / "main").write_text(HEAD_SHA + "\n", encoding="utf-8")
    return tmp_path


def _open_merge(root, owner):
    (root / ".git" / "MERGE_HEAD").write_text(MERGE_SHA + "\n", encoding="utf-8")
    if owner:
        merge_owner.record(root, owner, MERGE_SHA, HEAD_SHA)


def test_constants():
    assert pmh.PEER_MERGE_HELD == "peer-merge-open"
    assert pmh.HALT_DEFERRED_ON_PEER_MERGE == "halt-deferred-on-peer-merge"
    assert pmh.DEFERRAL_NAME == "halt-commit-deferred.json"
    assert pmh.PEER_MERGE_RETRY_AFTER_S == 30


def test_no_merge_is_none(root):
    assert pmh.peer_merge_open(root, RUN) is None


def test_run_owned_merge_is_none(root):
    _open_merge(root, RUN)
    assert pmh.peer_merge_open(root, RUN) is None


def test_peer_owned_merge_names_owner(root):
    _open_merge(root, PEER)
    assert pmh.peer_merge_open(root, RUN) == PEER


def test_unrecorded_merge_is_unknown(root):
    _open_merge(root, None)
    assert pmh.peer_merge_open(root, RUN) == "unknown"


def test_deferral_round_trip(root):
    assert pmh.pending_deferrals(root) == []
    params = {"halted": "refusal", "paths": ["a.py"]}
    path = pmh.write_deferral(root, RUN, params)
    assert path == root / RECORD_DIR_ROOT / RUN / pmh.DEFERRAL_NAME
    other = {"halted": "other"}
    pmh.write_deferral(root, PEER, other)
    assert pmh.pending_deferrals(root) == sorted([(RUN, params), (PEER, other)])
    pmh.clear_deferral(root, RUN)
    assert pmh.pending_deferrals(root) == [(PEER, other)]
    pmh.clear_deferral(root, RUN)


def test_malformed_deferral_is_skipped(root):
    pmh.write_deferral(root, RUN, {"k": 1})
    bad = root / RECORD_DIR_ROOT / PEER
    bad.mkdir(parents=True)
    (bad / pmh.DEFERRAL_NAME).write_text("[1, 2]", encoding="utf-8")
    assert pmh.pending_deferrals(root) == [(RUN, {"k": 1})]


def test_unsafe_run_id_refused(root):
    with pytest.raises(ValueError):
        pmh.write_deferral(root, "../x", {})


def test_clear_deferral_reports_whether_the_record_is_gone(root, monkeypatch):
    pmh.write_deferral(root, RUN, {"k": 1})
    assert pmh.clear_deferral(root, RUN) is True
    assert pmh.clear_deferral(root, RUN) is True

    pmh.write_deferral(root, RUN, {"k": 1})

    def refuse(self, *a, **k):
        raise PermissionError("locked")

    monkeypatch.setattr(Path, "unlink", refuse)
    assert pmh.clear_deferral(root, RUN) is False
    assert pmh.pending_deferrals(root) == [(RUN, {"k": 1})]


def _link_back(root, child, parent):
    d = root / RECORD_DIR_ROOT / child
    d.mkdir(parents=True, exist_ok=True)
    (d / "run.json").write_text(json.dumps({"resumed_from": parent}), encoding="utf-8")


def _link_forward(root, old, new):
    from coordinator_core.ops.dispatch_emit import ask_fanout_contract as afc

    marker = root / afc.superseded_rel(old)
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text(json.dumps({afc.SUPERSEDED_BY_KEY: new}), encoding="utf-8")


def test_refire_inherits_merge_via_resumed_from_and_restamps(root):
    _open_merge(root, RUN)
    _link_back(root, PEER, RUN)
    assert pmh.peer_merge_open(root, PEER) is None
    assert merge_owner.owner(root) == PEER


def test_refire_inherits_merge_via_superseded_marker_and_restamps(root):
    _open_merge(root, RUN)
    _link_forward(root, RUN, PEER)
    assert pmh.peer_merge_open(root, PEER) is None
    assert merge_owner.owner(root) == PEER


def test_refire_inherits_merge_via_chain_parent(root):
    _open_merge(root, RUN)
    d = root / RECORD_DIR_ROOT / PEER
    d.mkdir(parents=True, exist_ok=True)
    (d / "run.json").write_text(json.dumps({"chain_parent": RUN}), encoding="utf-8")
    assert pmh.peer_merge_open(root, PEER) is None
    assert merge_owner.owner(root) == PEER


def test_owner_forward_of_run_is_inherited(root):
    _open_merge(root, PEER)
    _link_forward(root, RUN, PEER)
    assert pmh.peer_merge_open(root, RUN) is None
    assert merge_owner.owner(root) == RUN


def test_unrelated_owner_still_halts_and_is_not_restamped(root):
    other = "ask-20261201T000000-cccccc"
    _open_merge(root, other)
    _link_back(root, PEER, RUN)
    assert pmh.peer_merge_open(root, PEER) == other
    assert merge_owner.owner(root) == other


def test_lineage_walk_is_bounded(root):
    ids = [f"ask-20261201T000000-{i:06d}" for i in range(pmh.LINEAGE_MAX_HOPS + 3)]
    for child, parent in zip(ids[1:], ids):
        _link_back(root, child, parent)
    _open_merge(root, ids[0])
    assert pmh.peer_merge_open(root, ids[-1]) == ids[0]
    assert pmh.peer_merge_open(root, ids[pmh.LINEAGE_MAX_HOPS]) is None


def test_lineage_walk_lists_no_directory(root, monkeypatch):
    _open_merge(root, RUN)
    _link_back(root, PEER, RUN)

    def _no_list(*a, **k):
        raise AssertionError("directory listed")

    with monkeypatch.context() as scoped:
        scoped.setattr(os, "listdir", _no_list)
        scoped.setattr(os, "scandir", _no_list)
        assert pmh.peer_merge_open(root, PEER) is None
