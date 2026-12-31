"""measured_rev never presents a foreign run's hunk as own: a parked run's hunk, an ownerless hunk and an
unreadable provenance each land in peer_hunks or a typed refusal; an own-only no-baseline path stays own."""

from __future__ import annotations

import json
import subprocess

import pytest

from coordinator_core.ops import warp_run_deliverable
from coordinator_core.testing import git_setup
from coordinator_core.ops.dispatch_emit import halted_hunk_attribution as hha
from coordinator_core.ops.dispatch_emit import hunk_provenance as hp
from coordinator_core.ops.dispatch_emit import measured_rev as mr
from coordinator_core.ops.dispatch_emit import own_edit_journal
from coordinator_core.ops.dispatch_emit import sibling_claims

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

RUN = "ask-20261209T100000-aaaaaa"
PARKED = "ask-20261209T090000-bbbbbb"
PATH = "pkg/shared.py"
HEAD_TEXT = b"a\nb\nc\nd\ne\nf\n"
OWN_EDIT = b"A\nb\nc\nd\ne\nf\n"
BOTH = b"A\nb\nc\nd\ne\nF\n"
PARKED_BLOB_TEXT = b"a\nb\nc\nd\ne\nF\n"


def _git(root, *args, data=None):
    return git_setup.run(
        ["git", *args], cwd=root, check=True, capture_output=True, input=data,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    ).stdout.decode().strip()


@pytest.fixture
def state() -> dict:
    return {"baseline": None, "unlanded": [], "baseline_raises": False}


@pytest.fixture
def world(tmp_path, monkeypatch, state):
    for args in (("init", "-q", "-b", "main"), ("config", "user.email", "t@e.com"), ("config", "user.name", "t"),
                 ("config", "core.autocrlf", "false")):
        _git(tmp_path, *args)
    (tmp_path / "pkg").mkdir()
    (tmp_path / PATH).write_bytes(HEAD_TEXT)
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-q", "-m", "base")

    def baseline(root, run):
        if state["baseline_raises"]:
            raise OSError("baseline unreadable")
        return state["baseline"]

    monkeypatch.setattr(hha, "_baseline", baseline)
    monkeypatch.setattr(
        hha, "_manifest", lambda root, run: {
            "rows": [{"writes": [PATH]}], "foreign_at_baseline": state.get("foreign_at_baseline", {}),
        },
    )
    monkeypatch.setattr(hp, "_halted_holder", lambda *a, **k: None)
    monkeypatch.setattr(hp, "_owners", lambda *a, **k: [])
    monkeypatch.setattr(hp, "_own_chain", lambda *a, **k: False)
    monkeypatch.setattr(sibling_claims, "_unlanded_run_ids", lambda *a, **k: list(state["unlanded"]))
    monkeypatch.setattr(warp_run_deliverable, "_halted", lambda *a, **k: False)
    monkeypatch.setattr("coordinator_core.ops.dispatch_emit.co_declared_settle.settled_blob", lambda *a, **k: "d" * 40)
    return tmp_path


def _park(root, text: bytes) -> None:
    blob = _git(root, "hash-object", "-w", "--stdin", data=text)
    d = root / "state" / "warp" / PARKED
    d.mkdir(parents=True, exist_ok=True)
    (d / "kept.json").write_text(json.dumps({"post_checkpoint": {PATH: blob}}), encoding="utf-8")


def test_a_parked_runs_hunk_in_an_unbaselined_measured_path_is_a_peer_hunk(world, state):
    (world / PATH).write_bytes(BOTH)
    _park(world, PARKED_BLOB_TEXT)
    state["unlanded"] = [PARKED]
    out = mr.measured_rev(RUN, [PATH], repo_root=world)
    assert out["peer_hunks"][PATH]["owner"] == PARKED
    assert out["peer_hunks"][PATH]["split"] is False
    assert "undetermined" not in out["peer_hunks"][PATH]


def test_an_own_only_unbaselined_path_stays_out_of_peer_hunks(world, state):
    (world / PATH).write_bytes(OWN_EDIT)
    out = mr.measured_rev(RUN, [PATH], repo_root=world)
    assert "peer_hunks" not in out and "overlay_sha" not in out


def test_a_parked_run_whose_hunk_is_not_in_the_file_is_not_named(world, state):
    (world / PATH).write_bytes(OWN_EDIT)
    _park(world, PARKED_BLOB_TEXT)
    state["unlanded"] = [PARKED]
    out = mr.measured_rev(RUN, [PATH], repo_root=world)
    assert "peer_hunks" not in out


def test_a_foreign_hunk_with_no_recorded_owner_is_unknown_never_absent(world, state):
    state["baseline"] = {PATH: _git(world, "hash-object", "-w", "--stdin", data=OWN_EDIT)}
    state["foreign_at_baseline"] = state["baseline"]
    (world / PATH).write_bytes(BOTH)
    out = mr.measured_rev(RUN, [PATH], repo_root=world)
    assert out["peer_hunks"][PATH]["owner"] == hp.UNKNOWN_OWNER
    assert out["peer_hunks"][PATH]["split"] is True
    assert out["overlay_sha"] and out["own_blobs"][PATH]


def test_an_unsettleable_ownerless_hunk_is_unsettled_unknown(world, state, monkeypatch):
    def boom(*a, **k):
        raise ValueError("cannot settle")

    monkeypatch.setattr("coordinator_core.ops.dispatch_emit.co_declared_settle.settled_blob", boom)
    state["baseline"] = {PATH: _git(world, "hash-object", "-w", "--stdin", data=OWN_EDIT)}
    state["foreign_at_baseline"] = state["baseline"]
    (world / PATH).write_bytes(BOTH)
    out = mr.measured_rev(RUN, [PATH], repo_root=world)
    assert out["peer_hunks"][PATH]["owner"] == hp.UNKNOWN_OWNER
    assert out["peer_hunks"][PATH]["split"] is False
    assert "overlay_sha" not in out


def _corrupt_journal(root) -> None:
    rdir = root / "state" / "warp" / RUN
    rdir.mkdir(parents=True, exist_ok=True)
    (rdir / own_edit_journal.JOURNAL_FILE).write_text("{not json\n", encoding="utf-8")


def test_unreadable_provenance_with_no_owner_and_no_journal_write_refuses_naming_the_path(world, state, monkeypatch):
    state["baseline_raises"] = True
    monkeypatch.setattr(hp, "_other_writer", lambda *a, **k: True)
    _corrupt_journal(world)
    (world / PATH).write_bytes(BOTH)
    with pytest.raises(mr.MeasuredRevRefused, match=PATH):
        mr.measured_rev(RUN, [PATH], repo_root=world)


def test_unheld_undetermined_path_with_a_journal_write_lands_whole(world, state, monkeypatch):
    state["baseline_raises"] = True
    monkeypatch.setattr(hp, "_other_writer", lambda *a, **k: True)
    rdir = world / "state" / "warp" / RUN
    own_edit_journal.append(rdir, PATH, "edit", "x\n", "y\n")
    (world / PATH).write_bytes(BOTH)
    out = mr.measured_rev(RUN, [PATH], repo_root=world)
    assert out["blobs"][PATH] == _git(world, "hash-object", PATH)
    assert out.get("own_blobs", {}).get(PATH, out["blobs"][PATH]) != _git(world, "rev-parse", f"HEAD:{PATH}")
    assert out["unattributable_hunks"] == {PATH: "unreadable"}


def test_no_records_at_all_and_no_other_writer_lands_the_whole_file_with_no_refusal(world, state):
    state["baseline_raises"] = True
    (world / PATH).write_bytes(BOTH)
    out = mr.measured_rev(RUN, [PATH], repo_root=world)
    assert {"unattributable_hunks", "peer_hunks", "own_blobs", "overlay_sha"}.isdisjoint(out)
    assert out["blobs"][PATH] == _git(world, "hash-object", PATH)


def test_peer_split_lists_the_undetermined_path_and_never_raises(world, state):
    state["baseline_raises"] = True
    _corrupt_journal(world)
    (world / PATH).write_bytes(BOTH)
    undetermined: list = []
    assert hp.peer_split(world, RUN, [PATH], undetermined=undetermined) == ({}, {})
    assert undetermined == [PATH]
    assert hp.peer_split(world, RUN, [PATH]) == ({}, {})
