"""emit_script: a UE-declared repo at M or above composes the research-belt gate legs with no installed declaration."""

from __future__ import annotations

import pytest

from coordinator_core.ops.dispatch_emit import emit, research_belts, ue_mandatory_belt
from coordinator_core.ops.dispatch_emit.commit_request import MARKER_PREFIX
from coordinator_core.ops.dispatch_emit.tests.test_emit_research_belts import _PLAN_REL, _plugin, _repo
from coordinator_core.ops.dispatch_emit.tests.conftest import REVIEW_KW


def _emit(monkeypatch: pytest.MonkeyPatch, repo, roots, *, ue: bool) -> str:
    monkeypatch.setattr(research_belts, "installed_plugin_roots", lambda: list(roots))
    monkeypatch.setattr(research_belts, "declared_ue", lambda _root: False)
    monkeypatch.setattr(ue_mandatory_belt, "is_ue_repo", lambda _root: ue)
    return emit.emit_script(
        repo / _PLAN_REL, repo_root=repo, script_path="state/warp/run-9.workflow.mjs", findings_out=[], **REVIEW_KW
    )


def test_ue_repo_at_m_with_no_declaration_composes_both_gate_legs_carrying_the_sizing_tshirt(monkeypatch, tmp_path):
    script = _emit(monkeypatch, _repo(tmp_path, tshirt="M"), [], ue=True)
    pre, end = script.index("_beltLeg('pre-planning', []"), script.index("_beltLeg('end-of-run', []")
    assert pre < script.index("const _rows = {};") < end < script.index(MARKER_PREFIX)
    assert script.count("tshirt: 'M'") == 2
    assert "const _runId = 'run-9';" in script


def test_ue_repo_below_m_composes_no_belt(monkeypatch, tmp_path):
    script = _emit(monkeypatch, _repo(tmp_path, tshirt="S"), [], ue=True)
    assert "_beltLeg" not in script


def test_non_ue_repo_with_no_declaration_composes_no_belt(monkeypatch, tmp_path):
    assert "_beltLeg" not in _emit(monkeypatch, _repo(tmp_path, tshirt="L"), [], ue=False)


def test_non_ue_repo_with_a_provider_carries_no_mandatory_bytes(monkeypatch, tmp_path):
    script = _emit(monkeypatch, _repo(tmp_path), [_plugin(tmp_path, "alpha-plug")], ue=False)
    assert "_beltLeg('pre-planning'" in script
    for token in ("opts.mandatory", "mandatory: true", "declaration_missing", "opts.tshirt"):
        assert token not in script
