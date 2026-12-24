"""The witness shapes (an M plan, a 24-row plan) compose staged under the runner cap, and an over-cap composition degrades to file references before it refuses."""

from __future__ import annotations

from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import ask_compose, ask_phase_children, ask_plan_blitz, ask_roadmap, ask_staged_prompts, emit, prompt_fragments
from coordinator_core.ops.dispatch_emit.tests._size_l_plan import SIZING_REL, build_size_l_plan
from coordinator_core.warm.caller_context import resolve_caller_context

_PLUGIN_ROOT = resolve_caller_context().plugin_root
_CAP = 524288
_M_PLAN_PIN = int(0.90 * _CAP)

pytestmark = pytest.mark.skipif(not _PLUGIN_ROOT, reason="plugin root does not resolve; plan-blitz is unreachable")


@pytest.fixture(autouse=True)
def _production_inputs(monkeypatch):
    monkeypatch.setattr(prompt_fragments, "HOIST_ENABLED", True)
    monkeypatch.setenv("CLAUDE_PLUGIN_ROOT", _PLUGIN_ROOT)
    monkeypatch.setenv("COORDINATOR_SESSION_ID", "00000000-0000-4000-8000-0000000000a1")


def _build(tmp_path: Path, rows: int, plan_bytes: int) -> tuple[Path, str, str]:
    tmp_path.mkdir(parents=True, exist_ok=True)
    return build_size_l_plan(tmp_path, rows=rows, plan_bytes=plan_bytes, live_tokens=0)


def _compose(tmp_path: Path, rows: int, plan_bytes: int) -> tuple[str, dict, str]:
    root, plan_rel, run_id = _build(tmp_path, rows, plan_bytes)
    sink: dict = {}
    script = ask_compose.compose_ask_script(
        repo_root=str(root), prompt=None, sizing_rel=SIZING_REL, run_id=run_id, session_id=None,
        script_path="scratch/warp/x.mjs", staged_out=sink, in_run_commit=True,
        plan_blitz_text=ask_plan_blitz.load_plan_blitz_text(_PLUGIN_ROOT),
        roadmap_blitz_text=ask_roadmap.load_roadmap_blitz_text(_PLUGIN_ROOT),
    )
    return script, sink, (root / plan_rel).read_text(encoding="utf-8")


def _bytes(script: str) -> int:
    return len(script.encode("utf-8"))


def _delivered_bytes(script: str) -> int:
    """The size the runner cap is held against: the script as written to disk, compacted."""
    return _bytes(ask_staged_prompts.deliver_script(script))


def _assert_every_row_reaches_the_legs(rows: int, plan_text: str) -> None:
    """Rows are read from the plan by the legs at run time, never inlined or selected by the composer: each id is still in the plan."""
    for i in range(1, rows + 1):
        assert f"id: C{i}\n" in plan_text


def test_an_m_plan_composes_staged_under_its_pin(tmp_path):
    script, sink, plan_text = _compose(tmp_path, rows=14, plan_bytes=20_000)
    assert sink
    assert _delivered_bytes(script) <= _M_PLAN_PIN
    _assert_every_row_reaches_the_legs(14, plan_text)


def test_a_24_row_plan_composes_under_the_cap_with_the_same_script(tmp_path):
    m_script, _, _ = _compose(tmp_path / "m", rows=14, plan_bytes=20_000)
    script, sink, plan_text = _compose(tmp_path / "w", rows=24, plan_bytes=40_000)
    assert sink
    assert _bytes(script) < _CAP
    assert _bytes(script) == _bytes(m_script)
    _assert_every_row_reaches_the_legs(24, plan_text)


def test_an_over_cap_composition_degrades_to_file_references_and_returns(tmp_path, monkeypatch):
    first, first_sink, _ = _compose(tmp_path / "a", rows=14, plan_bytes=20_000)
    cap = _delivered_bytes(first) - 2_000
    monkeypatch.setattr(emit, "_WORKFLOW_SCRIPT_BYTE_CAP", cap)

    script, sink, plan_text = _compose(tmp_path / "b", rows=14, plan_bytes=20_000)

    assert _delivered_bytes(script) <= cap
    assert sink != first_sink
    _assert_every_row_reaches_the_legs(14, plan_text)


def _compose_into(tmp_path: Path, sink: dict) -> str:
    root, _, run_id = _build(tmp_path, 14, 20_000)
    return ask_compose.compose_ask_script(
        repo_root=str(root), prompt=None, sizing_rel=SIZING_REL, run_id=run_id, session_id=None,
        script_path="scratch/warp/x.mjs", staged_out=sink, in_run_commit=True,
        plan_blitz_text=ask_plan_blitz.load_plan_blitz_text(_PLUGIN_ROOT),
        roadmap_blitz_text=ask_roadmap.load_roadmap_blitz_text(_PLUGIN_ROOT),
    )


def test_a_composition_the_degrade_cannot_fit_splits_into_a_parent_driver_and_phase_children(tmp_path, monkeypatch):
    monkeypatch.setattr(ask_compose, "SPLIT_PROVEN", True)
    first, first_sink, _ = _compose(tmp_path / "a", rows=14, plan_bytes=20_000)
    monkeypatch.setattr(emit, "_WORKFLOW_SCRIPT_BYTE_CAP", _bytes(first) - 120_000)
    sink: dict = {}

    script = _compose_into(tmp_path / "b", sink)

    children = {k: v for k, v in sink.items() if "/phases/" in k}
    assert children and "_runPhaseChildren(_PHASE_MANIFEST" in script
    assert _bytes(script) <= emit._WORKFLOW_SCRIPT_BYTE_CAP
    assert all(len(t.encode("utf-8")) <= ask_phase_children.ASK_CHILD_CEILING_BYTES for t in children.values())
    assert ask_compose._DEGRADED.get() is False and ask_compose._SPILL.get() is False


def test_a_composition_no_split_can_fit_still_refuses_with_an_untouched_sink(tmp_path, monkeypatch):
    monkeypatch.setattr(emit, "_WORKFLOW_SCRIPT_BYTE_CAP", 2_000)
    sink: dict = {}
    with pytest.raises(ask_compose._OverCap) as exc:
        _compose_into(tmp_path, sink)
    assert str(exc.value).endswith(ask_compose.SPILL_TIER_SUFFIX)
    assert sink == {}
    assert ask_compose._DEGRADED.get() is False and ask_compose._SPILL.get() is False


def test_a_single_phase_group_over_the_child_ceiling_still_raises_over_cap(tmp_path, monkeypatch):
    monkeypatch.setattr(ask_compose, "SPLIT_PROVEN", True)
    first, _, _ = _compose(tmp_path / "a", rows=14, plan_bytes=20_000)
    monkeypatch.setattr(emit, "_WORKFLOW_SCRIPT_BYTE_CAP", _bytes(first) - 120_000)
    monkeypatch.setattr(ask_phase_children, "ASK_CHILD_CEILING_BYTES", 9_000)
    sink: dict = {}
    with pytest.raises(ask_compose._OverCap) as exc:
        _compose_into(tmp_path / "b", sink)
    assert "child ceiling" in str(exc.value) and str(exc.value).endswith(ask_compose.SPILL_TIER_SUFFIX)
    assert sink == {}
