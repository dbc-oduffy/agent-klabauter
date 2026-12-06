"""compose_ask_script in a UE-declared repo composes the belt gate legs even with no installed declaration."""

from __future__ import annotations

from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import ask_compose, research_belt_gate_op as gate, research_belts, ue_mandatory_belt
from coordinator_core.ops.dispatch_emit.tests.test_ask_compose_research_belts import _STUB_KW, _plugin


def _compose(monkeypatch: pytest.MonkeyPatch, roots: list[Path], *, ue: bool) -> str:
    monkeypatch.setattr(research_belts, "installed_plugin_roots", lambda: list(roots))
    monkeypatch.setattr(research_belts, "declared_ue", lambda _root: False)
    monkeypatch.setattr(ue_mandatory_belt, "is_ue_repo", lambda _root: ue)
    monkeypatch.setattr(ask_compose, "_known_arm", lambda *_: "m_plus")
    kw = dict(
        repo_root="REPO", prompt="wire the grapple hook", sizing_rel=None, run_id="run-1", session_id=None,
        script_path="x.mjs", writes=["Source/Hook.cpp"], launcher_child=False,
    )
    try:
        return ask_compose.compose_ask_script(**kw)
    except (ask_compose.AskComposeRefused, Exception):
        return ask_compose.compose_ask_script(**kw, **_STUB_KW)


def test_ue_repo_with_no_declaration_composes_both_gate_legs_carrying_tshirt(monkeypatch: pytest.MonkeyPatch) -> None:
    script = _compose(monkeypatch, [], ue=True)
    pre = script.index("_beltLeg('pre-planning', []")
    assert pre < script.index("label: 'plan'")
    end = script.index("_beltLeg('end-of-run', []")
    assert end > script.index("phase('gate')") and end < script.index("dispatch.run_rag_use")
    assert script.count("tshirt: _gate?.tshirt ?? null") == 2
    assert "research_belt: _beltReport" in script


def test_non_ue_repo_with_no_declaration_composes_no_belt(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    script = _compose(monkeypatch, [_plugin(tmp_path, "inert-plug", pre=False, end=False)], ue=False)
    assert "_belt" not in script and "research_belt" not in script


def test_non_ue_repo_with_providers_carries_no_mandatory_bytes(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    script = _compose(monkeypatch, [_plugin(tmp_path, "alpha-plug")], ue=False)
    assert "_beltLeg('pre-planning'" in script
    for token in ("opts.mandatory", "mandatory: true", "declaration_missing", "opts.tshirt"):
        assert token not in script


@pytest.mark.parametrize("tshirt,halts", [("M", True), (None, True), ("S", False)])
def test_the_composed_gate_call_halts_declaration_missing_at_m_and_unknown_not_at_s(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, tshirt: str | None, halts: bool
) -> None:
    monkeypatch.setattr(research_belts, "installed_plugin_roots", lambda: [])
    monkeypatch.setattr(ue_mandatory_belt, "is_ue_repo", lambda _root: True)
    for slot in ("pre-planning", "end-of-run"):
        out = gate._handler(
            {"run_id": "run-1", "slot": slot, "providers": [], "sizing": "s.yaml", "tshirt": tshirt}, repo_root=tmp_path
        )
        if halts:
            assert out["verdict"] == "research_belt" and out["cause"] == "declaration_missing"
        else:
            assert out["verdict"] == "ok"
