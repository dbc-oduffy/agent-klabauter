"""workflow.revise accepts a run whose only engine witness is its own halted.json or its own emit receipt, and refuses the rest."""

from __future__ import annotations

import hashlib
import json

import pytest

from coordinator_core.ops.dispatch_emit import requirements_ledger as rl
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

HALTED = "ask-20261201T000000-aaaaaa"
RECOVERY = "ask-20261201T010000-bbbbbb"
OWNER = "owner-session"
RECEIPT = "plan.workflow.mjs.emitted.json"


@pytest.fixture
def root(tmp_path, monkeypatch):
    (tmp_path / ".git").mkdir()
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", OWNER)
    return tmp_path


def _halted(root, run_id=HALTED, status="halted") -> None:
    d = record_dir(root, run_id)
    d.mkdir(parents=True, exist_ok=True)
    (d / "halted.json").write_text(json.dumps({"status": status, "halted": "run_failed"}), encoding="utf-8")


def _emitted(root, run_id=RECOVERY, session=OWNER) -> None:
    d = record_dir(root, run_id)
    d.mkdir(parents=True)
    (d / RECEIPT).write_text(json.dumps({"session_id": session, "sha256": hashlib.sha256(b"x").hexdigest()}), encoding="utf-8")


def _snapshot(root) -> dict:
    return {str(p): p.read_bytes() for p in sorted(root.rglob("*")) if p.is_file() and ".git" not in p.parts}


def test_halted_record_alone_is_a_minted_witness(root) -> None:
    _halted(root)
    assert rl._run_is_minted(root, HALTED) is True
    ledger, dir_, _ = rl.revise(root, HALTED, note="same-lineage note")
    assert rl.note_ids(dir_) == ["N1"]
    assert not list((root / "scratch").rglob("*")) if (root / "scratch").exists() else True


def test_halted_record_alone_takes_a_verbatim_revision(root) -> None:
    _halted(root)
    _, dir_, qid = rl.revise(root, HALTED, verbatim="split row C3")
    assert qid == "Q1"


@pytest.mark.parametrize("status", ["resumed", "landed", "closed"])
def test_a_settled_halted_marker_is_no_witness(root, status) -> None:
    _halted(root, status=status)
    assert rl._run_is_minted(root, HALTED) is False


def test_run_with_no_witness_is_still_refused_unknown_and_writes_nothing(root) -> None:
    record_dir(root, HALTED).mkdir(parents=True)
    before = _snapshot(root)
    with pytest.raises(rl.LedgerRefused, match="unknown run"):
        rl.revise(root, HALTED, note="n")
    assert _snapshot(root) == before


def test_malformed_halted_marker_is_no_witness(root) -> None:
    d = record_dir(root, HALTED)
    d.mkdir(parents=True)
    (d / "halted.json").write_text("{not json", encoding="utf-8")
    assert rl._run_is_minted(root, HALTED) is False


def test_unsafe_run_id_is_no_witness(root) -> None:
    assert rl._run_is_minted(root, "../escape") is False


def test_only_incomplete_run_is_revisable_by_its_emitting_owner(root) -> None:
    _emitted(root)
    assert rl._run_is_minted(root, RECOVERY) is True
    _, dir_, qid = rl.revise(root, RECOVERY, verbatim="split row C2 into C2a and C2b")
    assert qid == "Q1"
    assert rl.note_ids(dir_) == []
    rl.revise(root, RECOVERY, note="land rows without closure credit")
    assert rl.note_ids(dir_) == ["N1"]


def test_only_incomplete_run_is_refused_for_a_non_owner_with_nothing_written(root, monkeypatch) -> None:
    _emitted(root, session="someone-else")
    before = _snapshot(root)
    with pytest.raises(rl.LedgerRefused, match="unknown run"):
        rl.revise(root, RECOVERY, note="n")
    with pytest.raises(rl.LedgerRefused, match="unknown run"):
        rl.revise(root, RECOVERY, verbatim="v")
    assert _snapshot(root) == before


def test_only_incomplete_run_is_refused_for_an_unidentified_caller(root, monkeypatch) -> None:
    from coordinator_core.group_em import read_pass

    _emitted(root)
    monkeypatch.setattr(read_pass, "caller_session_id", lambda *a, **k: None)
    before = _snapshot(root)
    with pytest.raises(rl.LedgerRefused, match="unknown run"):
        rl.revise(root, RECOVERY, note="n")
    assert _snapshot(root) == before


def test_child_redirecting_to_a_halted_parent_revises_instead_of_refusing(tmp_path, monkeypatch) -> None:
    from coordinator_core.ops.dispatch_emit.tests.test_requirements_ledger_revise_run_scoped import (
        ASK_A, WARP_B, _repo, _stage,
    )

    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    base = _repo(tmp_path, (ASK_A, WARP_B))
    _stage(base, ASK_A, OWNER, WARP_B)
    _stage(base, WARP_B, OWNER)
    _halted(base, WARP_B)
    outcome: dict = {}
    rl.revise(base, ASK_A, note="to the halted run", outcome=outcome)
    assert outcome["executing_run"] == WARP_B
    assert rl.note_ids(record_dir(base, WARP_B)) == ["N1"]


def test_forged_or_absent_receipt_is_no_witness(root) -> None:
    d = record_dir(root, RECOVERY)
    d.mkdir(parents=True)
    (d / RECEIPT).write_text(json.dumps({"session_id": OWNER}), encoding="utf-8")
    assert rl._run_is_minted(root, RECOVERY) is False
    (d / RECEIPT).write_text("not json", encoding="utf-8")
    assert rl._run_is_minted(root, RECOVERY) is False
    (d / RECEIPT).unlink()
    assert rl._run_is_minted(root, RECOVERY) is False
