"""dispatch.emit refuses runs in a UE repo, by declaration or root .uproject, until the corpus-check belt is in place."""

from __future__ import annotations

from pathlib import Path

import pytest

from coordinator_core.ipc import _REGISTRY
from coordinator_core.ops.dispatch_emit import op, ue_mandatory_belt  # noqa: F401
from coordinator_core.ops.dispatch_emit.tests.test_op import _write_fixture_plan

dispatch_emit = _REGISTRY["dispatch.emit"]


def _params(target: Path, tmp_path: Path) -> dict:
    return {"plan_path": str(tmp_path / "missing-plan.md"), "output_path": str(target / "run.mjs"), "target_root": str(target)}


def _repo(tmp_path: Path, name: str, *, ue: bool = False) -> Path:
    repo = tmp_path / name
    repo.mkdir()
    if ue:
        (repo / "Game.uproject").write_text("{}")
    return repo


@pytest.mark.parametrize("name", ["ue-sample-a", "some-arbitrary-folder"])
def test_a_ue_repo_is_refused_naming_the_missing_parts_while_readiness_is_false(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    monkeypatch.setattr(ue_mandatory_belt, "readiness", lambda *_a, **_k: ["pre-planner", "SubagentStop guard"])
    out = dispatch_emit(_params(_repo(tmp_path, name, ue=True), tmp_path))
    assert "blocked for " + name in out["error"] and "pre-planner" in out["error"] and "SubagentStop guard" in out["error"]


def test_a_ue_repo_is_not_refused_once_readiness_holds(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ue_mandatory_belt, "readiness", lambda *_a, **_k: [])
    target = _repo(tmp_path, "ue-sample-a", ue=True)
    params = {**_params(target, tmp_path), "plan_path": str(_write_fixture_plan(target))}
    out = dispatch_emit(params)
    assert out["ok"], out
    assert Path(out["path"]).read_text(encoding="utf-8")


def test_a_call_from_a_non_ue_checkout_targeting_a_ue_repo_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(ue_mandatory_belt, "readiness", lambda *_a, **_k: ["aligner"])
    engine = _repo(tmp_path, "engine-repo")
    target = _repo(tmp_path, "ue-sample-b", ue=True)
    out = dispatch_emit(_params(target, tmp_path), engine)
    assert "blocked for ue-sample-b" in out["error"]


@pytest.mark.parametrize("route", ["ask", "plan"])
def test_an_explicit_ue_declaration_blocks_the_context_repo(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, route: str
) -> None:
    monkeypatch.setattr(ue_mandatory_belt, "readiness", lambda *_a, **_k: ["aligner"])
    target = _repo(tmp_path, "ue-sample-c")
    (target / "coordinator.local.md").write_text("---\nproject_type: unreal-engine\n---\n", encoding="utf-8")
    if route == "ask":
        out = dispatch_emit({"ask": "Do the work"}, target)
    else:
        (target / ".git").mkdir()
        out = dispatch_emit({"plan_path": str(target / "plan.md"), "output_path": str(target / "run.mjs")})
    assert "blocked for ue-sample-c" in out["error"]
    assert not (target / "run.mjs").exists()


@pytest.mark.parametrize("route", ["ask", "plan"])
def test_engine_corpus_only_does_not_lift_the_block_off_other_routes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, route: str
) -> None:
    monkeypatch.setattr(ue_mandatory_belt, "readiness", lambda *_a, **_k: ["aligner"])
    target = _repo(tmp_path, "ue-sample-c")
    (target / "coordinator.local.md").write_text(
        "---\nproject_type: unreal-engine\ncode_lookup: engine_corpus_only\n---\n", encoding="utf-8")
    params = {"ask": "Do the work"} if route == "ask" else _params(target, tmp_path)
    out = dispatch_emit(params, target)
    assert "blocked for ue-sample-c" in out["error"]


@pytest.mark.parametrize("name", ["ue-sample-a", "ue-sample-b", "ue-sample-c"])
def test_a_non_ue_repo_under_a_formerly_listed_name_is_unaffected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    def boom(*_a, **_k):
        raise AssertionError("readiness read for an unblocked repo")

    monkeypatch.setattr(ue_mandatory_belt, "readiness", boom)
    target = _repo(tmp_path, name)
    params = {**_params(target, tmp_path), "plan_path": str(_write_fixture_plan(target))}
    out = dispatch_emit(params)
    assert out["ok"], out
    assert Path(out["path"]).read_text(encoding="utf-8")
