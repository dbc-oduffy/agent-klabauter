"""A code-edit row still UNDECLARED at the stage is owed to an in-run writes re-plan, never spawned."""

from __future__ import annotations

from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import ask_compose, emit
from coordinator_core.ops.dispatch_emit.ask_compose import WRITES_REPLAN_REASON, compose_ask_script
from coordinator_core.ops.dispatch_emit.ask_stage import WRITES_UNDECLARED_AT_DISPATCH, stage
from coordinator_core.ops.dispatch_emit.spine_read import UNDECLARED
from coordinator_core.ops.dispatch_emit.tests.conftest import REVIEW_KW, write_run_scripts
from coordinator_core.ops.dispatch_emit.wave_map import WaveRow

PLAN_REL = "docs/plans/p.md"
_BLITZ_FN = "  async function planBlitz(args) {\n    return { ready: [] };\n  }"


def _row(rid: str, kind: str = "code-edit", writes: str = "", deps: str = "") -> str:
    body = f"- id: {rid}\n  title: t{rid}\n  change_kind: {kind}\n  surface: src/{rid}.py\n"
    return body + (f"  writes: {writes}\n" if writes else "") + deps + "  disposition: open\n"


def _edge(chunk: str, gate: str) -> str:
    return f"  depends_on:\n    - chunk: {chunk}\n      gate_kind: {gate}\n      note: n\n"


def _plan(tmp_path: Path, rows: list[str]) -> None:
    (tmp_path / ".git").mkdir(exist_ok=True)
    plan = tmp_path / PLAN_REL
    plan.parent.mkdir(parents=True, exist_ok=True)
    plan.write_text(
        f"---\ntitle: p\n---\n\n# p\n\n## Tasks\n\n```yaml plan-tasks\n{''.join(rows)}```\n",
        encoding="utf-8",
        newline="\n",
    )
    write_run_scripts(tmp_path, "r1")


def _stage(tmp_path: Path):
    return stage(tmp_path, run_id="r1", plan_rel=PLAN_REL)


def test_undeclared_code_edit_row_is_owed_and_never_staged(tmp_path: Path) -> None:
    _plan(tmp_path, [_row("C1", writes="[src/a.py]"), _row("C2")])
    manifest = _stage(tmp_path)
    assert [r.id for r in manifest.rows] == ["C1"]
    assert [(o.id, o.reason) for o in manifest.owed] == [("C2", WRITES_UNDECLARED_AT_DISPATCH)]
    remaining = {r["id"]: r["reason"] for r in manifest.remaining_rows}
    assert remaining["C2"] == WRITES_UNDECLARED_AT_DISPATCH


def test_row_behind_the_undeclared_row_is_withheld_with_it(tmp_path: Path) -> None:
    dep = _edge("C1", "output-consumption-runtime")
    _plan(tmp_path, [_row("C1"), _row("C2", writes="[src/b.py]", deps=dep)])
    manifest = _stage(tmp_path)
    assert manifest.rows == ()
    assert {o.id: o.reason for o in manifest.owed} == {
        "C1": WRITES_UNDECLARED_AT_DISPATCH,
        "C2": "withheld_by_owed_dependency",
    }


def test_all_undeclared_stage_returns_a_manifest_not_a_refusal(tmp_path: Path) -> None:
    _plan(tmp_path, [_row("C1")])
    manifest = _stage(tmp_path)
    assert manifest.rows == () and [o.id for o in manifest.owed] == ["C1"]


def test_non_code_edit_undeclared_row_is_not_routed(tmp_path: Path) -> None:
    _plan(tmp_path, [_row("C1", writes="[src/a.py]"), _row("C2", kind="doc-edit")])
    manifest = _stage(tmp_path)
    assert not any(o.reason == WRITES_UNDECLARED_AT_DISPATCH for o in manifest.owed)


def test_declared_code_edit_row_is_staged(tmp_path: Path) -> None:
    _plan(tmp_path, [_row("C1", writes="[src/a.py]")])
    manifest = _stage(tmp_path)
    assert [r.id for r in manifest.rows] == ["C1"] and manifest.owed == ()


def test_row_held_by_an_open_premise_is_left_to_the_holdout(tmp_path: Path) -> None:
    premise = _row("C1", writes="[src/a.py]")
    held = _row("C2", deps=_edge("C1", "epistemic-premise"))
    _plan(tmp_path, [premise, held])
    manifest = _stage(tmp_path)
    assert not any(o.reason == WRITES_UNDECLARED_AT_DISPATCH for o in manifest.owed)


def test_reason_literals_agree() -> None:
    assert WRITES_REPLAN_REASON == WRITES_UNDECLARED_AT_DISPATCH


def _wave_row(kind: str | None, writes) -> WaveRow:
    return WaveRow(
        id="C1", title="t", surface="s", writes=writes, reads=[], depends_on=[], change_kind=kind,
    )


def test_executor_brief_refuses_an_undeclared_code_edit_row() -> None:
    with pytest.raises(emit.UndeclaredCodeEditRowError):
        emit._declared_scope_block(_wave_row("code-edit", UNDECLARED))


def test_executor_brief_still_renders_blocked_for_other_kinds_and_declared_code_edit() -> None:
    assert "stop and report BLOCKED" in emit._declared_scope_block(_wave_row("doc-edit", UNDECLARED)).lower() or (
        "Stop and report BLOCKED" in emit._declared_scope_block(_wave_row("doc-edit", UNDECLARED))
    )
    assert "`a.py`" in emit._declared_scope_block(_wave_row("code-edit", ["a.py"]))


def _script(monkeypatch: pytest.MonkeyPatch) -> str:
    monkeypatch.setattr(ask_compose, "_known_arm", lambda *_: "m_plus")
    return compose_ask_script(
        repo_root="REPO", prompt=None, sizing_rel="state/sizings/x.yaml", run_id="run-1", session_id=None,
        wrap_stage=lambda _t: (_BLITZ_FN, ["Size", "Plan"]), plan_blitz_text="stub",
        script_path="x.mjs", in_run_commit=True, **REVIEW_KW,
    )


def test_script_runs_a_progress_bounded_writes_replan_plan_stage_call(monkeypatch: pytest.MonkeyPatch) -> None:
    script = _script(monkeypatch)
    assert script.count("label: 'writes-replan'") == 1
    assert "phase: 'plan'" in script[script.index("label: 'writes-replan'") :][:200]
    assert "while (_wrOwed.length)" in script
    assert "if (_wrOwed.length >= _wrBefore)" in script
    assert f"o.reason === '{WRITES_REPLAN_REASON}'" in script


def test_replan_never_halts_and_precedes_the_owed_bookkeeping(monkeypatch: pytest.MonkeyPatch) -> None:
    script = _script(monkeypatch)
    start = script.index("let _wrTry = 0;")
    end = script.index("_wrOwed.join(', ')", start)
    block = script[start:end]
    assert "_halted =" not in block
    assert start < script.index("for (const o of (_manifest.owed ?? [])) { _incompleteChunks.push(o.id); }")


def test_code_edit_row_declaring_writes_under_is_not_routed(tmp_path: Path) -> None:
    row = _row("C1", writes="[src/a.py]") + _row("C2", deps="  writes_under: [src/]\n")
    _plan(tmp_path, [row])
    manifest = _stage(tmp_path)
    assert not any(o.reason == WRITES_UNDECLARED_AT_DISPATCH for o in manifest.owed)


def test_executor_brief_renders_for_an_undeclared_code_edit_row_held_by_a_premise_edge() -> None:
    held = _wave_row("code-edit", UNDECLARED)._replace(depends_on=[{"chunk": "C0", "gate_kind": "epistemic-premise"}])
    assert "UNDECLARED" in emit._declared_scope_block(held)
