"""The five dispatch-pool walks that stay each list one folder of one run's own record, and never a second run's."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import (
    ask_compose,
    ask_staged_prompts,
    requirements_ledger,
    research_belt_gate_op,
    research_leg_answer_route,
    stage_ancestry,
)
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

SIZING = "state/sizings/2026-12/x.yaml"


@pytest.fixture
def listed(monkeypatch):
    """The folders `Path.glob` is called on, in call order."""
    seen: list[Path] = []
    real = Path.glob

    def spy(self, pattern, *a, **k):
        seen.append(Path(self))
        return real(self, pattern, *a, **k)

    monkeypatch.setattr(Path, "glob", spy)
    return seen


def _inside(seen: list[Path], folder: Path) -> bool:
    return bool(seen) and all(p == folder or folder in p.parents for p in seen)


def _found(root: Path, rid: str, provider: str, sizing: str = SIZING) -> None:
    path = record_dir(root, rid) / research_belt_gate_op.SLOT_PRE_PLANNING / provider / research_belt_gate_op.FOUND_FILE
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"sizing": sizing}), encoding="utf-8")


def test_answered_commissions_reads_only_that_runs_pre_planning_folder(tmp_path, monkeypatch, listed):
    _found(tmp_path, "run-a", "p1")
    _found(tmp_path, "run-a", "p2")
    _found(tmp_path, "run-b", "p1", sizing="state/sizings/other.yaml")
    monkeypatch.setattr(research_belt_gate_op, "issued_commissions_answered", lambda *a, **k: True)

    assert ask_compose._answered_commissions_halt_reusable(tmp_path, "run-a", SIZING) is True
    assert _inside(listed, record_dir(tmp_path, "run-a") / research_belt_gate_op.SLOT_PRE_PLANNING)


def test_answered_commissions_is_false_for_a_run_with_no_found_material_beside_one_that_has_it(tmp_path, monkeypatch, listed):
    _found(tmp_path, "run-b", "p1")
    record_dir(tmp_path, "run-a").mkdir(parents=True)
    monkeypatch.setattr(research_belt_gate_op, "issued_commissions_answered", lambda *a, **k: True)

    assert ask_compose._answered_commissions_halt_reusable(tmp_path, "run-a", SIZING) is False
    assert all(record_dir(tmp_path, "run-b") not in p.parents and p != record_dir(tmp_path, "run-b") for p in listed)


def test_answered_commissions_is_false_when_a_provider_recorded_another_sizing_or_commissions_are_unanswered(tmp_path, monkeypatch):
    _found(tmp_path, "run-a", "p1")
    _found(tmp_path, "run-a", "p2", sizing="state/sizings/other.yaml")
    monkeypatch.setattr(research_belt_gate_op, "issued_commissions_answered", lambda *a, **k: True)
    assert ask_compose._answered_commissions_halt_reusable(tmp_path, "run-a", SIZING) is False

    _found(tmp_path, "run-c", "p1")
    monkeypatch.setattr(research_belt_gate_op, "issued_commissions_answered", lambda *a, **k: False)
    assert ask_compose._answered_commissions_halt_reusable(tmp_path, "run-c", SIZING) is False


def test_read_manifest_lists_the_prompts_folder_only_when_the_manifest_is_empty(tmp_path, listed):
    prompts = tmp_path / "run-a" / "prompts"
    other = tmp_path / "run-b" / "prompts"
    for folder in (prompts, other):
        folder.mkdir(parents=True)
    (other / "stray.md").write_text("x", encoding="utf-8")
    (prompts / ask_staged_prompts.MANIFEST_FILE).write_text(json.dumps({"a.md": "0" * 64}), encoding="utf-8")

    assert ask_staged_prompts._read_manifest(prompts) == {"a.md": "0" * 64}
    assert listed == []

    (prompts / ask_staged_prompts.MANIFEST_FILE).write_text("{}", encoding="utf-8")
    assert ask_staged_prompts._read_manifest(prompts) == {}
    assert listed == [prompts]


def test_read_manifest_refuses_an_empty_manifest_beside_a_staged_prompt(tmp_path):
    prompts = tmp_path / "prompts"
    prompts.mkdir()
    (prompts / ask_staged_prompts.MANIFEST_FILE).write_text("{}", encoding="utf-8")
    (prompts / "p.md").write_text("x", encoding="utf-8")

    with pytest.raises(ask_staged_prompts.StagedBodyRefused):
        ask_staged_prompts._read_manifest(prompts)


def _receipt(root: Path, rid: str, name: str, session: str) -> None:
    path = record_dir(root, rid) / f"{name}.workflow.mjs.emitted.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"session_id": session, "sha256": "a" * 64}), encoding="utf-8")


def test_emit_receipt_witness_lists_only_that_runs_record_top_level(tmp_path, monkeypatch, listed):
    from coordinator_core.group_em import read_pass

    monkeypatch.setattr(read_pass, "caller_session_id", lambda *a, **k: "sess-1")
    _receipt(tmp_path, "run-a", "any-name", "sess-1")
    _receipt(tmp_path, "run-b", "other", "sess-1")

    assert requirements_ledger._emit_receipt_witness(tmp_path, "run-a") is True
    assert _inside(listed, record_dir(tmp_path, "run-a"))
    assert requirements_ledger._emit_receipt_witness(tmp_path, "run-c") is False


def test_emit_receipt_witness_refuses_a_foreign_session_and_an_unidentified_caller(tmp_path, monkeypatch):
    from coordinator_core.group_em import read_pass

    _receipt(tmp_path, "run-a", "x", "sess-2")
    monkeypatch.setattr(read_pass, "caller_session_id", lambda *a, **k: "sess-1")
    assert requirements_ledger._emit_receipt_witness(tmp_path, "run-a") is False
    monkeypatch.setattr(read_pass, "caller_session_id", lambda *a, **k: None)
    assert requirements_ledger._emit_receipt_witness(tmp_path, "run-a") is False


def test_answers_fingerprint_changes_when_an_answer_lands_and_ignores_a_second_run(tmp_path, listed):
    run_a, run_b = tmp_path / "run-a", tmp_path / "run-b"
    answers_a = run_a / research_leg_answer_route.ANSWERS_DIR
    answers_b = run_b / research_leg_answer_route.ANSWERS_DIR
    for folder in (answers_a, answers_b):
        (folder / research_leg_answer_route.BY_QUESTION_DIR).mkdir(parents=True)
    before = research_leg_answer_route.answers_fingerprint(run_a)
    (answers_b / "q1.json").write_text("{}", encoding="utf-8")
    assert research_leg_answer_route.answers_fingerprint(run_a) == before

    (answers_a / "q1.json").write_text("{}", encoding="utf-8")
    assert research_leg_answer_route.answers_fingerprint(run_a) != before
    assert _inside(listed, answers_a)


def test_find_lists_only_that_runs_snapshots_for_a_short_prefix(tmp_path, listed):
    snaps = {}
    for rid, body in (("run-a", b'{"m":1}'), ("run-b", b'{"m":2}')):
        rec = tmp_path / rid
        rec.mkdir()
        (rec / "manifest.json").write_bytes(body)
        snaps[rid] = stage_ancestry.snapshot(rec)
        stage_ancestry.retain(rec, snaps[rid])

    got = stage_ancestry.find(tmp_path / "run-a", snaps["run-a"].manifest_sha256[:6])

    assert got is not None and got.manifest == b'{"m":1}'
    assert _inside(listed, tmp_path / "run-a" / stage_ancestry.ANCESTRY_DIR)
    assert stage_ancestry.find(tmp_path / "run-a", snaps["run-b"].manifest_sha256[:6]) is None


def test_find_at_twelve_characters_lists_nothing(tmp_path, listed):
    rec = tmp_path / "run-a"
    rec.mkdir()
    (rec / "manifest.json").write_bytes(b'{"m":1}')
    snap = stage_ancestry.snapshot(rec)
    stage_ancestry.retain(rec, snap)

    assert stage_ancestry.find(rec, snap.manifest_sha256[:12]) is not None
    assert listed == []
