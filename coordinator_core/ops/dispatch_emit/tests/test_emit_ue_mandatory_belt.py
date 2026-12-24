"""emit_script: belt legs come from installed declarations; a UE-declared repo with none composes no leg."""

from __future__ import annotations

import pytest

from coordinator_core.ops.dispatch_emit import emit, research_belts, ue_mandatory_belt
from coordinator_core.ops.dispatch_emit.tests.test_emit_research_belts import _PLAN_REL, _plugin, _repo
from coordinator_core.ops.dispatch_emit.tests.conftest import REVIEW_KW


def _emit(monkeypatch: pytest.MonkeyPatch, repo, roots, *, ue: bool) -> str:
    monkeypatch.setattr(research_belts, "installed_plugin_roots", lambda: list(roots))
    monkeypatch.setattr(research_belts, "declared_ue", lambda _root: False)
    monkeypatch.setattr(ue_mandatory_belt, "is_ue_repo", lambda _root: ue)
    return emit.emit_script(
        repo / _PLAN_REL, repo_root=repo, script_path="state/warp/run-9.workflow.mjs", findings_out=[], **REVIEW_KW
    )


def test_ue_repo_at_m_with_no_declaration_leaves_the_verdict_to_the_landing(monkeypatch, tmp_path):
    """`dispatch.emit` refuses such a repo before it composes and `land_run` judges it again; the script carries no leg for it."""
    script = _emit(monkeypatch, _repo(tmp_path, tshirt="M"), [], ue=True)
    assert "_beltLeg" not in script and "research_belt: _beltReport" not in script
    assert "declaration_missing" not in script


@pytest.mark.parametrize("ue", [True, False])
def test_dispatch_emit_refuses_a_ue_repo_with_no_declaration_before_any_work(monkeypatch, tmp_path, ue):
    from coordinator_core.ops.dispatch_emit import op

    monkeypatch.setattr(ue_mandatory_belt, "installed_plugin_roots", lambda: [])
    monkeypatch.setattr(ue_mandatory_belt, "is_ue_repo", lambda _root: ue)
    repo = _repo(tmp_path, tshirt="M")
    out = repo / "x.mjs"
    reply = op._dispatch_emit({"plan_path": str(repo / _PLAN_REL), "output_path": str(out)}, repo_root=repo)
    refused = "until the UE corpus-check belt is in place; missing: pre-planner, aligner" in str(reply.get("error"))
    assert refused is ue, reply
    assert not (ue and out.exists())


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
