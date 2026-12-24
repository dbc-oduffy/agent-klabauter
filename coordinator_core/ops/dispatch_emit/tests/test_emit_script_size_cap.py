"""
Tests for the Workflow-runner script-size refusal (compose_script /
`_WORKFLOW_SCRIPT_BYTE_CAP`).

Spec backlink: state/bug-backlog/2026-09-23-dispatch-emit-writes-a-workflow-
script-t-10ad124c7958.yaml.
"""

from __future__ import annotations
from .conftest import REVIEW_KW

import pytest

from coordinator_core.ops.dispatch_emit.emit import (
    NoWavesError,
    _WORKFLOW_SCRIPT_BYTE_CAP,
    compose_script,
)
from coordinator_core.ops.dispatch_emit.wave_map import WaveRow
from pathlib import Path


pytestmark = pytest.mark.complete


def _wave_row(id_, writes) -> WaveRow:
    return WaveRow(
        id=id_,
        title=f"title-{id_}",
        surface="dispatch_emit",
        writes=writes,
        reads=[],
        depends_on=[],
        agent_type=None,
        agent_model=None,
    )


def _n_row_waves(n: int) -> list:
    return [
        [_wave_row(f"C{i}", [f"coordinator_core/ops/dispatch_emit/fixture_{i}.py"])]
        for i in range(n)
    ]


def test_compose_script_refuses_over_the_runner_byte_cap() -> None:
    # DAG emission (§ Design D4) dropped the per-wave commit/preflight
    # prompt text, so a far larger row count is needed to cross the byte
    # cap than the pre-DAG shape required.
    waves = _n_row_waves(1500)

    with pytest.raises(NoWavesError) as excinfo:
        compose_script(waves, name="big", description="oversized inventory", **REVIEW_KW)

    message = str(excinfo.value)
    assert str(_WORKFLOW_SCRIPT_BYTE_CAP) in message
    assert "1500" in message
    assert "split the inventory into parts of fewer rows" in message


def test_an_over_cap_plan_is_sent_to_the_engine_ask_not_to_an_inventory_split(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.ops.dispatch_emit import emit

    monkeypatch.setattr(emit, "_WORKFLOW_SCRIPT_BYTE_CAP", 100)
    with pytest.raises(NoWavesError) as excinfo:
        compose_script(_n_row_waves(2), name="p", description="p", repo_root=tmp_path, plan_path="docs/plans/p.md", **REVIEW_KW)

    message = str(excinfo.value)
    assert "coordinator:engine-ask" in message
    assert "inventory" not in message


def test_compose_script_emits_fine_under_the_runner_byte_cap() -> None:
    waves = _n_row_waves(2)

    script = compose_script(waves, name="small", description="small inventory", **REVIEW_KW)

    assert len(script.encode("utf-8")) <= _WORKFLOW_SCRIPT_BYTE_CAP


def _over_cap_emit(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, script: str):
    from coordinator_core.ops.dispatch_emit import op

    monkeypatch.setattr(op, "check_agent_types_resolve", lambda *a, **k: None)
    monkeypatch.setattr(op, "_run_checks_memoized", lambda s: [])
    monkeypatch.setattr(op, "deliver_script", lambda s: s)
    with pytest.raises(op.ScriptOverCapError) as excinfo:
        op._emit_script_file(
            tmp_path / "s.mjs", script, receipt_plan_path=None, params={}, receipt_extras=None,
            plan_findings=[], session_id="s", agent_type_host=None, before_write=lambda: None,
        )
    return str(excinfo.value)


def test_over_cap_script_without_rows_names_composition_not_lanes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    message = _over_cap_emit(tmp_path, monkeypatch, "x" * (_WORKFLOW_SCRIPT_BYTE_CAP + 1))

    assert "engine defect" in message
    assert "--lanes" not in message
    assert "no inventory rows" in message
    assert "split the inventory into parts" not in message


def test_over_cap_script_with_rows_still_names_lanes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    script = "a[0] = _runRow(x)\n" + "x" * _WORKFLOW_SCRIPT_BYTE_CAP
    message = _over_cap_emit(tmp_path, monkeypatch, script)

    assert "--lanes" in message
    assert "split the inventory into parts" in message


def test_residual_window_never_cuts_a_code_span_or_an_operand_sentence() -> None:
    from coordinator_core.ops.dispatch_emit.ask_compose import _residual_window

    text = "Alpha beta gamma delta.\n" * 30

    assert _residual_window(text, False, False) == (0, len(text))
    lead_a, tail_b = _residual_window(text, True, True)
    assert lead_a > 0 and tail_b < len(text)
    assert text[:lead_a].endswith("\n") and text[:tail_b].endswith("\n")
    assert _residual_window("Alpha beta gamma delta. " * 30, True, False) is None, "no line break: nothing own-line to stage"
    assert _residual_window("`" + text, False, False) is None
    assert _residual_window("short. text.", False, False) is None


def test_inventory_over_max_rows_is_refused_before_compose(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.ops.dispatch_emit import inventory_mint

    monkeypatch.setattr(inventory_mint, "parse_chunk_table", lambda text: [])
    monkeypatch.setattr(inventory_mint, "mint_rows", lambda rows, inventory_path=None, **_kw: [{}] * 3)
    inv = tmp_path / "inv.md"
    inv.write_text("---\nrun_id: r\n---\n", encoding="utf-8")

    with pytest.raises(inventory_mint.InventoryTooLargeError, match="3 live rows, over max_rows 2"):
        inventory_mint.mint_spine(str(inv), max_rows=2)
