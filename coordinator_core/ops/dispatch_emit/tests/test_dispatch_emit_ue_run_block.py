"""dispatch.emit refuses runs in the three named repos until the corpus-check belt is in place."""

from __future__ import annotations

from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import op, ue_mandatory_belt


def _params(target: Path, tmp_path: Path) -> dict:
    return {"plan_path": str(tmp_path / "missing-plan.md"), "output_path": str(target / "run.mjs"), "target_root": str(target)}


def _repo(tmp_path: Path, name: str) -> Path:
    repo = tmp_path / name
    repo.mkdir()
    return repo


@pytest.mark.parametrize("name", ["player-preview", "fifa-code-git", "example-game-workbench-repo"])
def test_a_named_repo_is_refused_naming_the_missing_parts_while_readiness_is_false(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    monkeypatch.setattr(ue_mandatory_belt, "readiness", lambda *_a, **_k: ["pre-planner", "SubagentStop guard"])
    out = op._dispatch_emit(_params(_repo(tmp_path, name), tmp_path), None)
    assert "blocked for " + name in out["error"] and "pre-planner" in out["error"] and "SubagentStop guard" in out["error"]


def test_a_named_repo_is_not_refused_once_readiness_holds(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ue_mandatory_belt, "readiness", lambda *_a, **_k: [])
    try:
        out = op._dispatch_emit(_params(_repo(tmp_path, "player-preview"), tmp_path), None)
    except Exception as exc:
        out = {"error": str(exc)}
    assert "blocked for" not in str(out.get("error", ""))


def test_a_call_from_a_non_blocked_checkout_targeting_a_named_repo_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(ue_mandatory_belt, "readiness", lambda *_a, **_k: ["aligner"])
    engine = _repo(tmp_path, "agent-klabauter")
    target = _repo(tmp_path, "fifa-code-git")
    out = op._dispatch_emit(_params(target, tmp_path), engine)
    assert "blocked for fifa-code-git" in out["error"]


def test_any_other_repo_is_unaffected(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(*_a, **_k):
        raise AssertionError("readiness read for an unblocked repo")

    monkeypatch.setattr(ue_mandatory_belt, "readiness", boom)
    try:
        out = op._dispatch_emit(_params(_repo(tmp_path, "some-game"), tmp_path), None)
    except Exception as exc:
        out = {"error": str(exc)}
    assert "blocked for" not in str(out.get("error", ""))
