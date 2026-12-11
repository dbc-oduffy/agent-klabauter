"""`_ledger_gate` credits a register row whose serving plan rows the EM discharged in the evidence sidecar."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from coordinator_core.ops.dispatch_emit import measured_rev, own_checkpoint_paths, requirements_ledger
from coordinator_core.ops.dispatch_emit import terminal_commit_ledger as tcl
from coordinator_core.ops.plan_tasks_mutate import _em_discharge

PLAN_REL = "docs/plans/p.md"
VERDICT = {"items": [{"id": "R1", "status": "met"}, {"id": "R2", "status": "met"}]}


def _row(rid: str, regs: str) -> str:
    return (
        f"- id: {rid}\n  title: t{rid}\n  change_kind: doc-edit\n  surface: docs/x/{rid}.md\n"
        f"  performer: em\n  register_rows: {regs}\n  writes:\n    - docs/x/{rid}.md\n  disposition: open\n"
    )


def _plan(root: Path, rows: list[str]) -> None:
    (root / ".git").mkdir(exist_ok=True)
    plan = root / PLAN_REL
    plan.parent.mkdir(parents=True, exist_ok=True)
    plan.write_text(
        f"---\ntitle: p\n---\n\n# p\n\n## Tasks\n\n```yaml plan-tasks\n{''.join(rows)}```\n",
        encoding="utf-8",
        newline="\n",
    )


def _discharge(root: Path, rid: str) -> None:
    out = _em_discharge(PLAN_REL, rid, f"{rid} done by hand", root, root)
    assert out.get("ok") is not False, out


def _gate(root: Path, monkeypatch: pytest.MonkeyPatch, failures: list[dict], plan_rel=PLAN_REL):
    run = root / "state" / "warp" / "warp-x-aaaaaa-20261112T000000-bbbbbb"
    run.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(
        requirements_ledger, "read_ledger", lambda *_a, **_k: SimpleNamespace(items=[], all_of_pm_ask=False)
    )
    monkeypatch.setattr(
        requirements_ledger, "judge",
        lambda *_a, **_k: {"pass": not failures, "failures": list(failures), "open": []},
    )
    monkeypatch.setattr(requirements_ledger, "noted_paths", lambda *_a, **_k: [])
    monkeypatch.setattr(measured_rev, "measured_rev_drift", lambda *_a, **_k: [])
    monkeypatch.setattr(own_checkpoint_paths, "checkpoint_landed_paths", lambda *_a, **_k: frozenset())
    monkeypatch.setattr(tcl, "_pre_existing_dirt_refusal", lambda *_a, **_k: None)
    return tcl._ledger_gate(root, run, VERDICT, plan_rel=plan_rel)[0]


def _fail(rid: str) -> dict:
    return {"id": rid, "reason": "not met"}


def test_the_only_open_row_em_discharged_in_the_evidence_file_lands(tmp_path, monkeypatch) -> None:
    _plan(tmp_path, [_row("C2", "[R1]")])
    _discharge(tmp_path, "C2")
    assert _gate(tmp_path, monkeypatch, [_fail("R1")]) is None


def test_an_undischarged_row_still_halts_naming_it(tmp_path, monkeypatch) -> None:
    _plan(tmp_path, [_row("C2", "[R1]"), _row("C3", "[R2]")])
    _discharge(tmp_path, "C2")
    refusal = _gate(tmp_path, monkeypatch, [_fail("R1"), _fail("R2")])
    assert refusal["refused"] == "ledger-unmet"
    assert [f["id"] for f in refusal["ledger_failures"]] == ["R2"]
    assert "R2" in refusal["error"] and "R1" not in refusal["error"]


def test_a_register_row_also_served_by_an_undischarged_row_stays_owed(tmp_path, monkeypatch) -> None:
    _plan(tmp_path, [_row("C2", "[R1]"), _row("C3", "[R1]")])
    _discharge(tmp_path, "C2")
    refusal = _gate(tmp_path, monkeypatch, [_fail("R1")])
    assert refusal["refused"] == "ledger-unmet"


def test_a_discharge_never_credits_a_row_its_plan_row_does_not_declare(tmp_path, monkeypatch) -> None:
    _plan(tmp_path, [_row("C2", "[R1]")])
    _discharge(tmp_path, "C2")
    refusal = _gate(tmp_path, monkeypatch, [_fail("R9")])
    assert refusal["refused"] == "ledger-unmet"


def test_no_sidecar_or_no_plan_credits_nothing_and_never_raises(tmp_path, monkeypatch) -> None:
    _plan(tmp_path, [_row("C2", "[R1]")])
    assert _gate(tmp_path, monkeypatch, [_fail("R1")])["refused"] == "ledger-unmet"
    assert _gate(tmp_path, monkeypatch, [_fail("R1")], plan_rel="docs/plans/missing.md")["refused"] == "ledger-unmet"
    assert _gate(tmp_path, monkeypatch, [_fail("R1")], plan_rel=None)["refused"] == "ledger-unmet"
