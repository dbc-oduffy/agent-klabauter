"""A peer-shared path whose blocks `_peer_trimmed` cannot judge verifies as the run's recorded own delta."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from coordinator_core.git import git_dir, git_objects
from coordinator_core.ops.dispatch_emit import ask_contract
from coordinator_core.ops.dispatch_emit import clean_overlay_verify as cov
from coordinator_core.ops.dispatch_emit import landing_integrity

PATH = "src/shared.py"
RUN = "run-own"
PRED = "run-pred"
OWN_BLOB = "a" * 40
PRED_BLOB = "b" * 40
HEAD = b"A = 1\nB = 4\nC = 5\n"
OWN_BYTES = b"A = 1\nOWN = 2\nB = 4\nC = 5\n"
PRED_BYTES = b"PRED = 3\nA = 1\nB = 4\nC = 5\n"


@pytest.fixture
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    blobs = {OWN_BLOB: OWN_BYTES, PRED_BLOB: PRED_BYTES}
    (tmp_path / "src").mkdir()
    (tmp_path / PATH).write_bytes(b"PRED = 3\nA = 1\nOWN = 2\nB = 4\nC = 5\nPEER = 9\n")
    monkeypatch.setattr(git_dir, "resolve_git_common_dir", lambda root: tmp_path / ".git")
    monkeypatch.setattr(git_objects, "read_object", lambda cd, sha: ("blob", blobs[sha]) if sha in blobs else None)
    monkeypatch.setattr(ask_contract, "record_dir", lambda root, run: tmp_path / "records" / run)
    monkeypatch.setattr(landing_integrity, "_resumed_chain", lambda root, run: [PRED] if run == RUN else [])
    monkeypatch.setattr(cov, "_peer_trimmed", lambda *a, **k: None)

    def record(run: str, blob: str | None) -> None:
        rec = tmp_path / "records" / run
        rec.mkdir(parents=True, exist_ok=True)
        if blob is not None:
            (rec / "withheld-own-delta.json").write_text(json.dumps({"paths": {PATH: {"blob": blob}}}), encoding="utf-8")

    return tmp_path, record


def _overrides(root: Path) -> dict:
    return cov._peer_trimmed_overrides(root, RUN, {PATH: HEAD}, [PATH])


def test_unjudgeable_path_takes_the_recorded_own_delta(world) -> None:
    root, record = world
    record(RUN, OWN_BLOB)
    assert _overrides(root) == {PATH: OWN_BYTES}


def test_resumed_predecessor_record_is_used_and_the_run_own_wins(world) -> None:
    root, record = world
    record(PRED, PRED_BLOB)
    assert _overrides(root) == {PATH: PRED_BYTES}
    record(RUN, OWN_BLOB)
    assert _overrides(root) == {PATH: OWN_BYTES}


def test_no_recorded_delta_keeps_the_worktree_bytes(world) -> None:
    root, _record = world
    assert _overrides(root) == {}


def test_unreadable_blob_keeps_the_worktree_bytes(world) -> None:
    root, record = world
    record(RUN, "c" * 40)
    assert _overrides(root) == {}


def test_a_trimmed_result_is_not_replaced_by_the_delta(world, monkeypatch) -> None:
    root, record = world
    record(RUN, OWN_BLOB)
    monkeypatch.setattr(cov, "_peer_trimmed", lambda *a, **k: b"TRIMMED\n")
    assert _overrides(root) == {PATH: b"TRIMMED\n"}


def test_a_delta_stale_against_head_keeps_the_worktree_bytes(world, monkeypatch) -> None:
    root, record = world
    stale = "d" * 40
    monkeypatch.setattr(git_objects, "read_object", lambda cd, sha: ("blob", b"A = 1\nOTHER = 7\nB = 4\nC = 5\n") if sha == stale else None)
    record(RUN, stale)
    assert _overrides(root) == {}


def test_an_empty_delta_identical_to_head_keeps_the_worktree_bytes(world, monkeypatch) -> None:
    root, record = world
    empty = "e" * 40
    monkeypatch.setattr(git_objects, "read_object", lambda cd, sha: ("blob", HEAD) if sha == empty else None)
    record(RUN, empty)
    assert _overrides(root) == {}


def _derive_returns(monkeypatch, image):
    from coordinator_core.ops.dispatch_emit import own_delta_live

    monkeypatch.setattr(
        own_delta_live, "derive_own_delta",
        lambda root, run, paths: {PATH: own_delta_live.OwnDelta(PATH, image, own_delta_live.SOURCE_JOURNAL)},
    )


def test_a_derived_own_image_newer_than_the_recorded_blob_is_the_overlay(world, monkeypatch) -> None:
    root, record = world
    record(RUN, OWN_BLOB)
    newer = b"A = 1\nOWN = 22\nB = 4\nC = 5\n"
    _derive_returns(monkeypatch, newer)
    assert _overrides(root) == {PATH: newer}


def test_no_derived_image_falls_back_to_the_recorded_blob(world, monkeypatch) -> None:
    root, record = world
    record(RUN, OWN_BLOB)
    _derive_returns(monkeypatch, None)
    assert _overrides(root) == {PATH: OWN_BYTES}


def test_a_derived_image_equal_to_head_does_not_override_the_worktree(world, monkeypatch) -> None:
    root, _record = world
    _derive_returns(monkeypatch, HEAD)
    assert _overrides(root) == {}
