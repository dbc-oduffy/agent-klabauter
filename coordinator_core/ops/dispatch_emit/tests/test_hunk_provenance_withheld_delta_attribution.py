"""A peer's hunks in a shared file are attributed from the peer's `withheld-own-delta.json`: `peer_split`
and `unproduced_hunks` name the peer's lines and settle HEAD plus the run's own hunks, instead of
`UNATTRIBUTABLE_LINES`, whenever the delta's blocks are found whole in the worktree."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from coordinator_core.git import git_dir, git_objects, git_state
from coordinator_core.ops.dispatch_emit import ask_contract, co_declared_settle
from coordinator_core.ops.dispatch_emit import halted_hunk_attribution as hha
from coordinator_core.ops.dispatch_emit import hunk_provenance as hp
from coordinator_core.ops.dispatch_emit import kept_work, peer_hunk_gate, run_lineage

PATH = "coordinator_core/shared.py"
ME = "warp-2026-12-03-aaaaaa-1"
PEER = "ask-20261203T000000-bbbbbb"
LINES = 40


def _text(edits: dict) -> bytes:
    return "".join(f"{edits.get(i, f'line{i}')}\n" for i in range(1, LINES + 1)).encode()


@pytest.fixture
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    blobs: dict = {}
    state: dict = {"settled": None}

    def put(data: bytes) -> str:
        sha = f"{len(blobs) + 1:040x}"
        blobs[sha] = data
        return sha

    def settled_blob(root, path, head_bytes, hunks):
        state["settled"] = (head_bytes, list(hunks))
        return "5" * 40

    head = put(_text({}))
    peer_blob = put(_text({5: "PEER5"}))
    (tmp_path / "coordinator_core").mkdir()
    monkeypatch.setattr(git_dir, "resolve_git_common_dir", lambda root: tmp_path / ".git")
    monkeypatch.setattr(git_objects, "read_object", lambda cd, sha: ("blob", blobs[sha]) if sha in blobs else None)
    monkeypatch.setattr(git_state, "head_blobs", lambda root, paths: {PATH: (0o100644, head)})
    monkeypatch.setattr(kept_work, "checkin_form", lambda root, rel, data: data.replace(b"\r\n", b"\n"))
    monkeypatch.setattr(co_declared_settle, "settled_blob", settled_blob)
    monkeypatch.setattr(ask_contract, "record_dir", lambda root, run: tmp_path / "records" / run)
    monkeypatch.setattr(peer_hunk_gate, "co_declared_peer_holds", lambda *a, **k: [(PATH, PEER)])
    monkeypatch.setattr(hha, "_baseline", lambda root, run: {PATH: head})
    monkeypatch.setattr(hp, "_unproduced", _boom)
    monkeypatch.setattr(hp, "_never_rewritten", lambda root, run, path: False)
    monkeypatch.setattr(hp, "_halted_holder", lambda root, run, plan, path: PEER)
    monkeypatch.setattr(run_lineage, "chain_kin", lambda root, run, cands: set())
    monkeypatch.setattr(run_lineage, "lineage_kin", lambda root, run: ())

    def write_delta(blob: str | None) -> None:
        rec = tmp_path / "records" / PEER
        rec.mkdir(parents=True, exist_ok=True)
        if blob is not None:
            (rec / "withheld-own-delta.json").write_text(json.dumps({"paths": {PATH: {"blob": blob}}}), encoding="utf-8")

    def write_tree(edits: dict) -> None:
        (tmp_path / PATH).write_bytes(_text(edits))

    return tmp_path, state, peer_blob, write_delta, write_tree


def _boom(root, run_id, path):
    raise ValueError("baseline delta is too coarse to attribute")


def test_peer_split_attributes_peer_lines_from_withheld_delta(world) -> None:
    root, state, peer_blob, write_delta, write_tree = world
    write_delta(peer_blob)
    write_tree({5: "PEER5", 30: "MINE30"})
    split, unsettled = hp.peer_split(root, ME, [PATH], own_plan=None)
    assert unsettled == {}
    assert split[PATH]["owner"] == PEER
    assert split[PATH]["lines"] == "5,1"
    assert split[PATH]["blob"] == "5" * 40
    _head_bytes, hunks = state["settled"]
    assert [(h.new_start, h.new_len) for h in hunks] == [(30, 1)]


def test_peer_split_without_a_recorded_delta_stays_unattributable(world) -> None:
    root, _state, _peer_blob, write_delta, write_tree = world
    write_delta(None)
    write_tree({5: "PEER5", 30: "MINE30"})
    split, unsettled = hp.peer_split(root, ME, [PATH], own_plan=None)
    assert split == {}
    assert unsettled[PATH] == {"owner": PEER, "lines": hp.UNATTRIBUTABLE_LINES}


def test_delta_block_missing_from_worktree_stays_unattributable(world) -> None:
    root, _state, peer_blob, write_delta, write_tree = world
    write_delta(peer_blob)
    write_tree({30: "MINE30"})
    assert hp.delta_attributed(root, PEER, PATH) is None
    split, unsettled = hp.peer_split(root, ME, [PATH], own_plan=None)
    assert split == {} and unsettled[PATH]["lines"] == hp.UNATTRIBUTABLE_LINES


def test_unproduced_hunks_settles_from_the_holders_delta(world) -> None:
    root, _state, peer_blob, write_delta, write_tree = world
    write_delta(peer_blob)
    write_tree({5: "PEER5", 30: "MINE30"})
    settled: dict = {}
    found = hp.unproduced_hunks(root, ME, [PATH], own_plan=None, advisories=[], settled=settled)
    assert found == []
    assert settled[PATH] == {"blob": "5" * 40, "owner": PEER, "lines": "5,1"}


def test_unproduced_hunks_without_a_delta_keeps_head_and_unattributable(world, monkeypatch) -> None:
    root, _state, _peer_blob, write_delta, write_tree = world
    write_delta(None)
    write_tree({5: "PEER5", 30: "MINE30"})
    settled: dict = {}
    assert hp.unproduced_hunks(root, ME, [PATH], own_plan=None, advisories=[], settled=settled) == []
    assert settled[PATH]["lines"] == hp.UNATTRIBUTABLE_LINES
    assert settled[PATH]["blob"] == f"{1:040x}"


def test_recorded_own_delta_reads_posix_paths_and_never_raises(world) -> None:
    root, _state, peer_blob, write_delta, _write_tree = world
    assert hp.recorded_own_delta(root, PEER) == {}
    write_delta(peer_blob)
    assert hp.recorded_own_delta(root, PEER) == {PATH: peer_blob}
    (root / "records" / PEER / "withheld-own-delta.json").write_text("{not json", encoding="utf-8")
    assert hp.recorded_own_delta(root, PEER) == {}
