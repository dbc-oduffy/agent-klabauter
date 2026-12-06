"""peer_merge_hold: peer-merge probe and halt-commit deferral round trip, pure file reads."""

from __future__ import annotations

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
