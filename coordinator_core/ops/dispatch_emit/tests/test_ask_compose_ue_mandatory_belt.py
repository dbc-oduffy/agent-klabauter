"""compose_ask_script in a UE-declared repo with no installed declaration composes no in-script belt leg: the
mandatory declaration is judged by the gate op inside dispatch.ask_stage and dispatch.land_run."""

from __future__ import annotations

from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import ask_compose, emit, research_belt_gate_op as gate, research_belts
from coordinator_core.ops.dispatch_emit.tests.test_ask_compose_research_belts import _PLUGIN_ROOT, _plugin


def _repo(root: Path, project_type: str) -> Path:
    (root / "coordinator.local.md").write_text(f"---\nproject_type: {project_type}\n---\n", encoding="utf-8")
    return root


def _compose(monkeypatch: pytest.MonkeyPatch, root: Path, roots: list[Path]) -> str:
    monkeypatch.setattr(research_belts, "installed_plugin_roots", lambda: list(roots))
    monkeypatch.setattr(ask_compose, "_known_arm", lambda *_: "m_plus")
    assert _PLUGIN_ROOT, "the installed plugin root is needed for default ask composition"
    monkeypatch.setenv("CLAUDE_PLUGIN_ROOT", _PLUGIN_ROOT)
    monkeypatch.setattr(emit, "_WORKFLOW_SCRIPT_BYTE_CAP", 10**9)
    return ask_compose.compose_ask_script(
        repo_root=root.as_posix(), prompt="wire the grapple hook", sizing_rel=None, run_id="run-1", session_id=None,
        script_path="x.mjs", writes=["Source/Hook.cpp"], launcher_child=False,
    )


def test_ue_repo_with_no_declaration_composes_no_in_script_gate_leg(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setitem(emit._AGENT_MODELS, "game-dev:staff-game-dev", "sonnet")
    script = _compose(monkeypatch, _repo(tmp_path, "unreal-engine"), [])
    assert "async function _beltLeg" not in script and "_beltLeg('pre-planning'" not in script
    assert "_beltLeg('end-of-run'" not in script and "declaration_missing" not in script
    assert "research_belt: _beltReport" not in script


def test_non_ue_repo_with_no_declaration_composes_no_belt(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    script = _compose(monkeypatch, _repo(tmp_path, "general"), [_plugin(tmp_path, "inert-plug", pre=False, end=False)])
    assert "_beltLeg" not in script and "research_belt: _beltReport" not in script


def test_non_ue_repo_with_providers_carries_no_mandatory_bytes(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    script = _compose(monkeypatch, _repo(tmp_path, "general"), [_plugin(tmp_path, "alpha-plug")])
    assert "_beltLeg('pre-planning'" in script
    for token in ("opts.mandatory", "mandatory: true", "declaration_missing", "opts.tshirt", "if (m.owed &&"):
        assert token not in script


@pytest.mark.parametrize("tshirt,halts", [("M", True), (None, True), ("S", False)])
def test_the_gate_op_halts_declaration_missing_at_m_and_unknown_not_at_s(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, tshirt: str | None, halts: bool
) -> None:
    monkeypatch.setattr(research_belts, "installed_plugin_roots", lambda: [])
    _repo(tmp_path, "unreal-engine")
    for slot in ("pre-planning", "end-of-run"):
        out = gate._handler(
            {"run_id": "run-1", "slot": slot, "providers": [], "sizing": "s.yaml", "tshirt": tshirt}, repo_root=tmp_path
        )
        if halts:
            assert out["verdict"] == "research_belt" and out["cause"] == "declaration_missing"
        else:
            assert out["verdict"] == "ok"
