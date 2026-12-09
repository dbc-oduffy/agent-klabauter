"""Unreadable-provenance hunks are never settled to a landed run or one whose records never name the path."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from coordinator_core.git import git_dir
from coordinator_core.ops.dispatch_emit import halted_hunk_attribution as hha
from coordinator_core.ops.dispatch_emit import hunk_provenance as hp
from coordinator_core.ops.dispatch_emit import land_run, peer_hunk_gate

PATH = "coordinator_core/ops/dispatch_emit/ask_compose.py"
OTHER = "coordinator_core/ops/dispatch_emit/other.py"
ME = "warp-2026-12-09-aaaaaa-1"
PEER = "ask-20261209T132959-6c16d3"
HEAD_SHA = "a" * 40


def _record(root: Path, run: str, *, status: str | None, prints: dict | None) -> None:
    d = root / "state" / "warp" / run
    d.mkdir(parents=True, exist_ok=True)
    if status is not None:
        marker = {"status": status, "run_id": run}
        if status == "landed":
            marker["sha"] = "9bc3e82a07"
        (d / "halted.json").write_text(json.dumps(marker), encoding="utf-8")
    if prints is not None:
        (d / "write_prints.json").write_text(json.dumps(prints), encoding="utf-8")


@pytest.fixture
def world(tmp_path, monkeypatch):
    def boom(root, run_id, path):
        raise ValueError("baseline delta is too coarse to attribute")

    monkeypatch.setattr(hp, "_unproduced", boom)
    monkeypatch.setattr(hha, "_baseline", lambda root, run: {PATH: None})
    monkeypatch.setattr(hp, "_is_run_own_artifact", lambda root, run, path: False)
    monkeypatch.setattr(hp, "_never_rewritten", lambda root, run, path: False)
    monkeypatch.setattr(hp, "_head_blob_sha", lambda root, path: HEAD_SHA)
    monkeypatch.setattr(hp, "delta_attributed", lambda root, owner, path: None)
    monkeypatch.setattr(hp, "_own_chain", lambda root, run, owner: False)
    monkeypatch.setattr(git_dir, "resolve_git_common_dir", lambda root: root / ".git")
    monkeypatch.setattr(land_run, "foreign_halted_withheld", lambda root, run, plan, paths: {PATH: PEER})
    monkeypatch.setattr(peer_hunk_gate, "co_declared_peer_holds", lambda *a, **k: [(PATH, PEER)])
    return tmp_path


def _unproduced(root: Path):
    advisories: list = []
    settled: dict = {}
    found = hp.unproduced_hunks(root, ME, [PATH], own_plan=None, advisories=advisories, settled=settled)
    return found, advisories, settled


def test_a_landed_run_that_never_touched_the_path_is_not_named_in_unproduced_hunks(world):
    _record(world, PEER, status="landed", prints={OTHER: HEAD_SHA})
    found, advisories, settled = _unproduced(world)
    assert found == [] and settled == {}
    assert [a["path"] for a in advisories] == [PATH]
    assert PEER not in json.dumps(advisories)


def test_a_landed_run_that_never_touched_the_path_is_not_named_by_peer_split(world):
    _record(world, PEER, status="landed", prints={OTHER: HEAD_SHA})
    assert hp.peer_split(world, ME, [PATH], own_plan=None) == ({}, {})


def test_a_halted_run_whose_records_never_name_the_path_is_not_named(world):
    _record(world, PEER, status="halted", prints={OTHER: HEAD_SHA})
    _found, advisories, settled = _unproduced(world)
    assert settled == {} and [a["path"] for a in advisories] == [PATH]
    assert hp.peer_split(world, ME, [PATH], own_plan=None) == ({}, {})


def test_a_halted_holder_whose_records_claim_the_path_is_still_named(world):
    _record(world, PEER, status="halted", prints={PATH: HEAD_SHA})
    found, advisories, settled = _unproduced(world)
    assert found == [] and advisories == []
    assert settled == {PATH: {"blob": HEAD_SHA, "owner": PEER, "lines": hp.UNATTRIBUTABLE_LINES}}
    _split, unsettled = hp.peer_split(world, ME, [PATH], own_plan=None)
    assert unsettled == {PATH: {"owner": PEER, "lines": hp.UNATTRIBUTABLE_LINES}}


def test_an_owner_with_no_records_at_all_is_still_named(world):
    _found, advisories, settled = _unproduced(world)
    assert advisories == [] and settled[PATH]["owner"] == PEER
