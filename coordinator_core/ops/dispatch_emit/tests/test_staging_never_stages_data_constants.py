"""Staging moves prompt prose only: run ids, paths and object-literal data values stay literal."""

from __future__ import annotations

from coordinator_core.ops.dispatch_emit import ask_compose
from coordinator_core.ops.dispatch_emit.ask_staged_prompts import compact_staging, stage_literal_runs

_RUN_ID = "warp-2026-12-10-" + "lift-dense-target-refusal-continues-" * 5 + "7e8b17-20261210T174241-7573a7"
_SIZING = "state/sizings/2026-12/2026-12-10-" + "lift-dense-target-refusal-continues-" * 3 + "7e8b17.yaml"
_RECORD_ABS = "D:/example-game-workbench-repo/state/warp/" + _RUN_ID
_PROSE = "Review the diff carefully and report every finding with its file and line. " * 4
_REASON = "the agent returned nothing because its structured-output call exhausted every retry it was given"

_SCRIPT = (
    f"const _runId = '{_RUN_ID}';\n"
    f"let _sizingRel = '{_SIZING}';\n"
    f"const _halt = {{halted: 'refusal', reason: '{_REASON}', run_id: _runId, sizing: _sizingRel}};\n"
    f"const _ok = await agent('{_PROSE}' + _runId);\n"
)


def _stage(script: str, *, residual: bool, floor: int = 64) -> tuple[str, dict[str, str]]:
    sink: dict[str, str] = {}
    stager, decl = compact_staging(sink, _RECORD_ABS)
    if residual:
        return ask_compose._stage_residual_runs(f"{decl}\n{script}", stager), sink
    return stage_literal_runs(script, "p", stager, floor=floor), sink


def _assert_data_literal(out: str, sink: dict[str, str]) -> None:
    assert f"const _runId = '{_RUN_ID}';" in out
    assert f"let _sizingRel = '{_SIZING}';" in out
    assert f"reason: '{_REASON}'" in out
    assert _RUN_ID not in sink.values() and _SIZING not in sink.values() and _REASON not in sink.values()


def test_residual_pass_keeps_ids_paths_and_object_values_literal():
    out, sink = _stage(_SCRIPT, residual=True)
    _assert_data_literal(out, sink)
    assert any(_PROSE.startswith(body) for body in sink.values())


def test_literal_run_pass_at_the_degrade_floor_keeps_ids_and_paths_literal():
    out, sink = _stage(_SCRIPT, residual=False)
    _assert_data_literal(out, sink)
    assert any(_PROSE.strip() in body for body in sink.values())


def test_short_id_at_the_degrade_floor_stays_literal():
    run_id = "warp-2026-12-10-lift-dense-target-refusal-continues-7e8b17-20261210T174241-7573a7"
    out, sink = _stage(f"const _runId = '{run_id}';\n", residual=False)
    assert out == f"const _runId = '{run_id}';\n"
    assert sink == {}
