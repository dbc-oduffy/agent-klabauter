"""measured_rev stages an unowned path whole: with no other-writer evidence the undetermined branch never
splits a path to an unknown-owner blob, so the record carries no peer_hunks, own_blobs or
unattributable_hunks for it; a proven other writer still splits it."""

from __future__ import annotations

import json
import subprocess

import pytest

from coordinator_core.ops import warp_run_deliverable
from coordinator_core.testing import git_setup
from coordinator_core.ops.dispatch_emit import halted_hunk_attribution as hha
from coordinator_core.ops.dispatch_emit import hunk_provenance as hp
from coordinator_core.ops.dispatch_emit import measured_rev as mr
from coordinator_core.ops.dispatch_emit import own_delta_live, own_edit_journal, sibling_claims

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

RUN = "ask-20261213T100000-aaaaaa"
PATH = "pkg/target.py"
HEAD_LINES = [f"line{i}" for i in range(1, 41)]
EDITED = {3: "mine3", 20: "mine20", 38: "mine38"}
FAKE_OWN_BLOB = "e" * 40


def _text(edits: dict) -> bytes:
    return "".join(f"{edits.get(i, line)}\n" for i, line in enumerate(HEAD_LINES, 1)).encode()


def _git(root, *args, data=None):
    return git_setup.run(
        ["git", *args], cwd=root, check=True, capture_output=True, input=data,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    ).stdout.decode().strip()


@pytest.fixture
def state() -> dict:
    return {"baseline": None, "baseline_raises": False, "unlanded": []}


@pytest.fixture
def world(tmp_path, monkeypatch, state):
    for args in (("init", "-q", "-b", "main"), ("config", "user.email", "t@e.com"), ("config", "user.name", "t"),
                 ("config", "core.autocrlf", "false")):
        _git(tmp_path, *args)
    (tmp_path / "pkg").mkdir()
    (tmp_path / PATH).write_bytes(_text({}))
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-q", "-m", "base")
    state["head_blob"] = _git(tmp_path, "rev-parse", f"HEAD:{PATH}")

    def baseline(root, run):
        if state["baseline_raises"]:
            raise OSError("baseline unreadable")
        return state["baseline"]

    monkeypatch.setattr(hha, "_baseline", baseline)
    monkeypatch.setattr(hha, "_manifest", lambda root, run: {"rows": [{"writes": [PATH]}]})
    monkeypatch.setattr(hp, "_halted_holder", lambda *a, **k: None)
    monkeypatch.setattr(hp, "_owners", lambda *a, **k: [])
    monkeypatch.setattr(hp, "_own_chain", lambda *a, **k: False)
    monkeypatch.setattr(hp, "_baseline_names", lambda *a: True)
    monkeypatch.setattr(hp, "_predecessor_measured", lambda *a: False)
    monkeypatch.setattr(hp, "_is_run_own_artifact", lambda *a: False)
    monkeypatch.setattr(hp.RunInvariants, "manifest", lambda self: {})
    monkeypatch.setattr(sibling_claims, "_unlanded_run_ids", lambda *a, **k: list(state["unlanded"]))
    monkeypatch.setattr(warp_run_deliverable, "_halted", lambda *a, **k: False)
    (tmp_path / PATH).write_bytes(_text(EDITED))
    return tmp_path


def _corrupt_journal(root) -> None:
    rdir = root / "state" / "warp" / RUN
    rdir.mkdir(parents=True, exist_ok=True)
    (rdir / own_edit_journal.JOURNAL_FILE).write_text("{not json\n", encoding="utf-8")


def _worktree_blob(root) -> str:
    return _git(root, "hash-object", PATH)


def test_witness_shape_lands_whole_with_no_hunk_records(world, state):
    """The run's baseline names the path, its own-edit journal is empty, three separated edits, no peer."""
    state["baseline"] = {PATH: state["head_blob"]}
    out = mr.measured_rev(RUN, [PATH], repo_root=world)
    assert out["blobs"][PATH] == _worktree_blob(world)
    for key in ("peer_hunks", "own_blobs", "unattributable_hunks", "overlay_sha"):
        assert key not in out


def test_witness_shape_does_not_reach_the_journal_less_refusal(world, state):
    """The witness shape yields attributed-but-unattributable hunks, not an undetermined path, so the
    MeasuredRevRefused for a journal-less path is not reached."""
    state["baseline"] = {PATH: state["head_blob"]}
    undetermined: list = []
    hp.peer_split(world, RUN, [PATH], undetermined=undetermined, unattributable={})
    assert undetermined == []
    mr.measured_rev(RUN, [PATH], repo_root=world)


def test_undetermined_peerless_path_with_a_differing_own_blob_keeps_the_worktree_blob(world, state, monkeypatch):
    state["baseline_raises"] = True
    _corrupt_journal(world)
    monkeypatch.setattr(own_delta_live, "own_blob", lambda *a, **k: FAKE_OWN_BLOB)
    out = mr.measured_rev(RUN, [PATH], repo_root=world)
    assert out["blobs"][PATH] == _worktree_blob(world)
    for key in ("peer_hunks", "own_blobs", "unattributable_hunks", "overlay_sha"):
        assert key not in out


def test_undetermined_path_with_a_proven_other_writer_still_splits_unknown(world, state, monkeypatch):
    state["baseline_raises"] = True
    _corrupt_journal(world)
    monkeypatch.setattr(own_delta_live, "own_blob", lambda *a, **k: FAKE_OWN_BLOB)
    monkeypatch.setattr(hp, "_other_writer", lambda *a, **k: True)
    out = mr.measured_rev(RUN, [PATH], repo_root=world)
    assert out["own_blobs"][PATH] == FAKE_OWN_BLOB
    assert out["peer_hunks"][PATH]["split"] is True
    assert out["unattributable_hunks"][PATH] == "unreadable"


def test_peerless_undetermined_path_without_an_own_blob_or_journal_lands_whole(world, state, monkeypatch):
    state["baseline_raises"] = True
    _corrupt_journal(world)
    monkeypatch.setattr(own_delta_live, "own_blob", lambda *a, **k: None)
    out = mr.measured_rev(RUN, [PATH], repo_root=world)
    assert out["blobs"][PATH] == _worktree_blob(world)
    for key in ("peer_hunks", "own_blobs", "unattributable_hunks", "overlay_sha"):
        assert key not in out


def test_successful_peerless_lookup_clears_unreadable_attribution_and_uses_the_run_plan(world, monkeypatch):
    plan = "docs/plans/owned.md"
    record = mr.measured_rev_record_path(world, RUN)
    record.parent.mkdir(parents=True, exist_ok=True)
    (record.parent / "resume.json").write_text(json.dumps({"resume_plan_rel": plan}), encoding="utf-8")

    def undetermined(root, run_id, paths, **kwargs):
        kwargs["undetermined"].append(PATH)
        kwargs["unattributable"][PATH] = "unreadable"
        return {}, {}

    seen_plans = []

    def other_writer(root, run_id, path, own_plan=None):
        assert hp._OWNER_BATCH.get()["paths"] == {PATH}
        seen_plans.append(own_plan)
        return False

    monkeypatch.setattr(hp, "peer_split", undetermined)
    monkeypatch.setattr(hp, "_other_writer", other_writer)
    out = mr.measured_rev(RUN, [PATH], repo_root=world)
    assert seen_plans == [plan]
    assert out["blobs"][PATH] == _worktree_blob(world)
    assert json.loads(record.read_text(encoding="utf-8")) == out
    for key in ("peer_hunks", "own_blobs", "unattributable_hunks", "overlay_sha"):
        assert key not in out


def test_failed_other_writer_lookup_returns_a_measurement_error_without_a_record(world, state, monkeypatch):
    state["baseline_raises"] = True
    _corrupt_journal(world)

    def unreadable(*args, **kwargs):
        raise OSError("writer records unreadable")

    monkeypatch.setattr(hp, "_other_writer", unreadable)
    out = mr._handler({"run_id": RUN, "paths": [PATH]}, world)
    assert out["refused"] == "measured-rev"
    assert PATH in out["error"]
    assert "writer records unreadable" in out["error"]
    assert not mr.measured_rev_record_path(world, RUN).exists()


def test_proven_other_writer_undetermined_path_without_an_own_blob_or_journal_still_refuses(world, state, monkeypatch):
    state["baseline_raises"] = True
    _corrupt_journal(world)
    monkeypatch.setattr(own_delta_live, "own_blob", lambda *a, **k: None)
    monkeypatch.setattr(hp, "_other_writer", lambda *a, **k: True)
    with pytest.raises(mr.MeasuredRevRefused, match=PATH):
        mr.measured_rev(RUN, [PATH], repo_root=world)
