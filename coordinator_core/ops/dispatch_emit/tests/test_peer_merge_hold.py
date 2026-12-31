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


def _write_run_json(root, rid, payload):
    d = root / RECORD_DIR_ROOT / rid
    d.mkdir(parents=True, exist_ok=True)
    (d / "run.json").write_text(json.dumps(payload), encoding="utf-8")


SIZING_ORIGIN = "warp-2026-12-18-merge-other-boxes-into-machine-a-06e962-20261219T040000-2f15ec"
SIZING_OWNER = "warp-2026-12-18-merge-other-boxes-into-machine-a-06e962-20261219T045000-bc522c"
SIZING_SUCCESSOR = "warp-2026-12-18-merge-other-boxes-into-machine-a-06e962-20261219T050139-29100d"


def test_sizing_refire_successor_takes_over_merge_via_predecessor_behind_a_dead_resumed_from(root):
    _write_run_json(root, SIZING_OWNER, {"predecessor": SIZING_ORIGIN, "resumed_from": SIZING_ORIGIN})
    _write_run_json(root, SIZING_SUCCESSOR, {"resumed_from": SIZING_ORIGIN + "-gone", "predecessor": SIZING_OWNER})
    _open_merge(root, SIZING_OWNER)
    assert pmh.peer_merge_open(root, SIZING_SUCCESSOR) is None
    assert merge_owner.owner(root) == SIZING_SUCCESSOR


def test_predecessor_pointer_alone_is_lineage(root):
    _write_run_json(root, PEER, {"predecessor": RUN})
    _open_merge(root, RUN)
    assert pmh.peer_merge_open(root, PEER) is None
    assert merge_owner.owner(root) == PEER


def test_every_back_pointer_of_a_run_is_followed(root):
    stray = "ask-20261201T000000-dddddd"
    _write_run_json(root, PEER, {"resumed_from": stray, "predecessor": RUN})
    _open_merge(root, RUN)
    assert pmh.peer_merge_open(root, PEER) is None


def test_sizing_refire_unrelated_owner_still_halts(root):
    other = "warp-2026-12-18-other-work-aaaaaa-20261219T045000-cccccc"
    _write_run_json(root, SIZING_SUCCESSOR, {"resumed_from": SIZING_OWNER})
    _open_merge(root, other)
    assert pmh.peer_merge_open(root, SIZING_SUCCESSOR) == other
    assert merge_owner.owner(root) == other


def test_pointer_cycle_terminates(root):
    _write_run_json(root, RUN, {"resumed_from": PEER})
    _write_run_json(root, PEER, {"predecessor": RUN})
    other = "ask-20261201T000000-cccccc"
    _open_merge(root, other)
    assert pmh.peer_merge_open(root, RUN) == other


def test_lineage_walk_lists_no_directory(root, monkeypatch):
    _open_merge(root, RUN)
    _link_back(root, PEER, RUN)

    def _no_list(*a, **k):
        raise AssertionError("directory listed")

    with monkeypatch.context() as scoped:
        scoped.setattr(os, "listdir", _no_list)
        scoped.setattr(os, "scandir", _no_list)
        assert pmh.peer_merge_open(root, PEER) is None


@pytest.fixture
def other_checkout(tmp_path_factory):
    return tmp_path_factory.mktemp("worktree")


def test_run_record_only_in_another_checkout_holds_without_record_roots_and_takes_over_with_them(root, other_checkout):
    _write_run_json(other_checkout, PEER, {"resumed_from": RUN})
    _open_merge(root, RUN)
    assert pmh.peer_merge_open(root, PEER) == RUN
    assert merge_owner.owner(root) == RUN
    assert pmh.peer_merge_open(root, PEER, [other_checkout]) is None
    assert merge_owner.owner(root) == PEER


def test_lineage_hops_may_span_checkouts(root, other_checkout):
    mid = "ask-20261201T000000-eeeeee"
    _write_run_json(other_checkout, PEER, {"resumed_from": mid})
    _write_run_json(root, mid, {"predecessor": RUN})
    _open_merge(root, RUN)
    assert pmh.peer_merge_open(root, PEER, [other_checkout]) is None


def test_unrelated_owner_still_holds_with_record_roots(root, other_checkout):
    other = "ask-20261201T000000-cccccc"
    _write_run_json(other_checkout, PEER, {"resumed_from": RUN})
    _open_merge(root, other)
    assert pmh.peer_merge_open(root, PEER, [other_checkout]) == other
    assert merge_owner.owner(root) == other


def test_empty_run_id_never_takes_lineage_branch_even_with_record_roots(root, other_checkout):
    _write_run_json(other_checkout, PEER, {"resumed_from": RUN})
    _open_merge(root, RUN)
    assert pmh.peer_merge_open(root, "", [other_checkout]) == RUN
    assert merge_owner.owner(root) == RUN


def test_held_reply_names_received_run_id_and_root(root, other_checkout):
    from coordinator_core.ops.dispatch_emit import ask_gate

    other = "ask-20261201T000000-cccccc"
    _open_merge(root, other)
    held = ask_gate._peer_merge_held_reply({"run_id": PEER}, root, [other_checkout])
    assert held["held"] == pmh.PEER_MERGE_HELD
    assert held["received_run_id"] == PEER
    assert held["received_root"] == str(root)
    assert ask_gate._peer_merge_held_reply({}, root)["received_run_id"] == ""


def _stamp_halt_successor(root, rid, successor):
    d = root / RECORD_DIR_ROOT / rid
    d.mkdir(parents=True, exist_ok=True)
    marker = {"status": "superseded", "superseded_evidence": {"kind": "superseded-by-refire", "successor": successor}}
    (d / "halted.json").write_text(json.dumps(marker), encoding="utf-8")


def test_refire_without_resumed_from_at_gate_time_takes_over_via_ancestor_successor_runs(root):
    _write_run_json(root, SIZING_OWNER, {"successor_runs": [SIZING_SUCCESSOR]})
    _write_run_json(root, SIZING_SUCCESSOR, {"sizing_rel": "state/sizings/x.yaml"})
    _open_merge(root, SIZING_OWNER)
    assert pmh.peer_merge_open(root, SIZING_SUCCESSOR) is None
    assert merge_owner.owner(root) == SIZING_SUCCESSOR


def test_refire_without_run_json_takes_over_via_ancestor_halt_marker_successor(root):
    _stamp_halt_successor(root, SIZING_OWNER, SIZING_SUCCESSOR)
    _open_merge(root, SIZING_OWNER)
    assert pmh.peer_merge_open(root, SIZING_SUCCESSOR) is None
    assert merge_owner.owner(root) == SIZING_SUCCESSOR


def test_refire_without_resumed_from_takes_over_via_ancestor_continued_by(root):
    _write_run_json(root, SIZING_OWNER, {"continued_by": SIZING_SUCCESSOR})
    _open_merge(root, SIZING_OWNER)
    assert pmh.peer_merge_open(root, SIZING_SUCCESSOR) is None


def test_refire_with_resumed_from_in_run_json_stays_green(root):
    _write_run_json(root, SIZING_OWNER, {"successor_runs": [SIZING_SUCCESSOR]})
    _write_run_json(root, SIZING_SUCCESSOR, {"resumed_from": SIZING_OWNER})
    _open_merge(root, SIZING_OWNER)
    assert pmh.peer_merge_open(root, SIZING_SUCCESSOR) is None
    assert merge_owner.owner(root) == SIZING_SUCCESSOR


def test_unrelated_owner_still_holds_a_refire_without_resumed_from(root):
    other = "warp-2026-12-18-other-work-aaaaaa-20261219T045000-cccccc"
    _write_run_json(root, SIZING_OWNER, {"successor_runs": [SIZING_SUCCESSOR]})
    _stamp_halt_successor(root, SIZING_OWNER, SIZING_SUCCESSOR)
    _write_run_json(root, SIZING_SUCCESSOR, {})
    _open_merge(root, other)
    assert pmh.peer_merge_open(root, SIZING_SUCCESSOR) == other
    assert merge_owner.owner(root) == other


def test_an_unlinked_owner_beside_an_ancestor_successor_pointer_still_holds(root):
    sibling = SIZING_SUCCESSOR + "x"
    _write_run_json(root, SIZING_OWNER, {"successor_runs": [SIZING_SUCCESSOR]})
    _open_merge(root, sibling)
    assert pmh.peer_merge_open(root, SIZING_SUCCESSOR) == sibling


def _checkout(tmp_path, name):
    path = tmp_path / name
    (path / ".git").mkdir(parents=True)
    return path


def _plant_old_record(checkout, run_id):
    """A deferral record written before the pointer directory existed."""
    path = checkout / RECORD_DIR_ROOT / run_id / pmh.DEFERRAL_NAME
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"schema": 1, "run_id": run_id, "params": {"run_id": run_id}}), encoding="utf-8")


def _list_spy(monkeypatch, base):
    seen = []
    real = os.listdir

    def spy(path=".", *a, **k):
        if isinstance(path, (str, os.PathLike)) and Path(path) == base:
            seen.append(str(path))
        return real(path, *a, **k)

    monkeypatch.setattr(os, "listdir", spy)
    return seen


def test_a_pointer_without_its_record_is_skipped(tmp_path):
    repo = _checkout(tmp_path, "repo")
    pmh.write_deferral(repo, RUN, {"run_id": RUN})
    (repo / RECORD_DIR_ROOT / RUN / pmh.DEFERRAL_NAME).unlink()
    assert pmh.has_deferral(repo) is True
    assert pmh.pending_deferrals(repo) == []


def test_removal_drops_the_record_then_the_pointer(tmp_path):
    repo = _checkout(tmp_path, "repo")
    pmh.write_deferral(repo, RUN, {"run_id": RUN})
    pointers = pmh._pointer_dir(repo)
    assert (pointers / RUN).is_file()
    assert pmh.clear_deferral(repo, RUN) is True
    assert not (repo / RECORD_DIR_ROOT / RUN / pmh.DEFERRAL_NAME).exists() and not (pointers / RUN).exists()
    assert pmh.has_deferral(repo) is False


def test_an_old_record_with_no_pointer_is_found_and_the_second_read_lists_nothing(tmp_path, monkeypatch):
    repo = _checkout(tmp_path, "repo")
    _plant_old_record(repo, RUN)
    seen = _list_spy(monkeypatch, repo / RECORD_DIR_ROOT)
    assert pmh.has_deferral(repo) is True
    assert len(seen) == 1
    assert [r for r, _ in pmh.pending_deferrals(repo)] == [RUN]
    assert pmh.has_deferral(repo) is True
    assert len(seen) == 1


def test_asking_about_a_checkout_without_a_run_leaves_no_folder(tmp_path):
    repo = _checkout(tmp_path, "repo")
    assert pmh.has_deferral(repo) is False and pmh.pending_deferrals(repo) == []
    assert not pmh._pointer_dir(repo).parent.parent.exists()
    _plant_old_record(repo, RUN)
    assert pmh.has_deferral(repo) is True


def test_adopting_a_linked_checkout_first_does_not_hide_an_old_record_of_the_main_one(tmp_path):
    main, linked = _checkout(tmp_path, "main"), _checkout(tmp_path, "linked")
    (linked / ".git").rmdir()
    (linked / ".git").write_text(f"gitdir: {main / '.git'}\n", encoding="utf-8")
    _plant_old_record(main, RUN)
    assert pmh.pending_deferrals(linked) == []
    assert [r for r, _ in pmh.pending_deferrals(main)] == [RUN]
