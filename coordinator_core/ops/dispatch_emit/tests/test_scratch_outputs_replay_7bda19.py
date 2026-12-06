"""Replay of the 7bda19 C0 shape: a `writes: []` row with scratch outputs renders them writable, never as tracked writes."""

from __future__ import annotations

from pathlib import Path

import pytest

from coordinator_core import machine_resolver
from coordinator_core.ops.dispatch_emit import emit
from coordinator_core.ops.dispatch_emit import scratch_outputs as so
from coordinator_core.ops.dispatch_emit.footprint_breach import serving_writes
from coordinator_core.ops.dispatch_emit.spine_read import read_spine
from coordinator_core.ops.dispatch_emit.wave_map import build_waves

FIXTURE = Path(__file__).parent / "fixtures" / "scratch_outputs_7bda19_replay.md"
PLAN_REL = "docs/plans/2026-12/scratch-replay.md"
TRACKED = "coordinator_core/ops/dispatch_emit/emit.py"


@pytest.fixture
def scratch_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path / "scratch-root"
    root.mkdir()
    monkeypatch.setattr(
        machine_resolver, "registry_get", lambda key: str(root) if key == "paths.scratch_root" else None
    )
    return root


def _c0():
    rows = read_spine(FIXTURE)
    return next(r for w in build_waves(rows) for r in w if r.id == "C0")


def _prompt(row) -> str:
    return emit._row_return_contract(row, PLAN_REL)


def test_c0_lists_both_resolved_scratch_paths_and_no_blanket_no_files_claim(scratch_root: Path) -> None:
    row = _c0()
    block = emit._declared_scope_block(row, plan_path=PLAN_REL).split("## Files you may write")[1]
    run_dir = Path(emit._sidecar_dir_memo(emit._SIDECAR_WORKFLOW, emit._sidecar_run_key(PLAN_REL), "C0"))
    assert f"`{run_dir.resolve() / 'replay' / 'inputs.json'}`" in block
    assert f"`{scratch_root.resolve() / '7bda19' / 'metrics.json'}`" in block
    assert "creates or modifies NO files" not in block
    assert "writes NO tracked file" in block
    assert f"{emit._ROW_LOCAL_BLOCK_TOKEN}" in block
    assert f"`{TRACKED}`" not in block


def test_prompt_carries_the_scratch_paths(scratch_root: Path) -> None:
    assert str(scratch_root.resolve() / "7bda19" / "metrics.json") in _prompt(_c0())


def test_scratch_paths_never_enter_writes_or_the_footprint(scratch_root: Path) -> None:
    row = _c0()
    assert list(row.writes) == []
    assert tuple(row.writes_under) == ()
    prompt = _prompt(row)
    footprint_sentence = prompt.split("## Files you may write")[0]
    assert str(scratch_root.resolve()) not in footprint_sentence
    assert emit._declared_paths(row) == []
    assert serving_writes(FIXTURE, ["C0"]) == []


def test_tracked_path_stays_outside_c0_footprint() -> None:
    c0 = _c0()
    assert TRACKED not in c0.writes
    assert TRACKED not in serving_writes(FIXTURE, ["C0"])
    c1 = next(r for w in build_waves(read_spine(FIXTURE)) for r in w if r.id == "C1")
    assert TRACKED in c1.writes


def test_declared_writes_row_appends_the_evidence_list_beneath(scratch_root: Path) -> None:
    row = _c0()._replace(writes=["a/one.py"])
    block = emit._declared_scope_block(row, plan_path=PLAN_REL)
    assert "`a/one.py`" in block
    assert str(scratch_root.resolve() / "7bda19" / "metrics.json") in block
    assert block.index("a/one.py") < block.index("metrics.json")
    assert list(row.writes) == ["a/one.py"]


def test_unset_scratch_root_is_a_typed_refusal_naming_the_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(machine_resolver, "registry_get", lambda key: None)
    with pytest.raises(so.ScratchOutputError, match="settings-key-missing: paths.scratch_root"):
        emit._declared_scope_block(_c0(), plan_path=PLAN_REL)


def test_row_without_scratch_outputs_keeps_the_positive_no_files_claim() -> None:
    row = _c0()._replace(scratch_outputs=())
    block = emit._declared_scope_block(row, plan_path=PLAN_REL)
    assert "creates or modifies NO files" in block
