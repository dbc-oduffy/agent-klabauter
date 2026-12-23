"""An outage-basis pre-planning cache is re-run once the example-retrieval-repo lane is healthy."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import emit, rag_health

from .test_emit_research_belts import _repo

_UNHEALTHY = {"code": "stale", "detail": "lane stale"}


def _run_dir(repo: Path, found: dict | None = None) -> Path:
    run_dir = repo / "state" / "warp" / "run-9"
    run_dir.mkdir(parents=True)
    (run_dir / "research-found-material.json").write_text(
        json.dumps(found or {"findings": [{"cite": "x"}]}), encoding="utf-8"
    )
    return run_dir


@pytest.mark.parametrize("where", ["basis", "pre_planning", "found"])
def test_outage_basis_cache_is_not_reused_when_lane_is_healthy(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, where: str
) -> None:
    repo = _repo(tmp_path)
    found = {"findings": [], "thin_corpus": [{"why_insufficient": "example-retrieval-repo unreachable; no band searched"}]}
    run_dir = _run_dir(repo, found if where == "found" else None)
    if where != "found":
        basis = run_dir if where == "basis" else run_dir / "pre-planning" / "p1"
        basis.mkdir(parents=True, exist_ok=True)
        (basis / "corpus-basis.md").write_text("---\nbasis: No band searched\n---\n", encoding="utf-8")
    monkeypatch.setattr(rag_health, "repo_verdict", lambda *_a, **_k: None)
    assert emit._found_material_present(repo, "run-9") is False


def test_outage_basis_cache_is_reused_while_lane_still_unhealthy(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    run_dir = _run_dir(repo)
    (run_dir / "corpus-basis.md").write_text("example-retrieval-repo unreachable", encoding="utf-8")
    monkeypatch.setattr(rag_health, "repo_verdict", lambda *_a, **_k: _UNHEALTHY)
    assert emit._found_material_present(repo, "run-9") is True


def test_healthy_cache_without_outage_marker_is_reused_without_probe(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    repo = _repo(tmp_path)
    _run_dir(repo)

    def _boom(*_a: object, **_k: object) -> None:
        raise AssertionError("health probe must not run for a clean basis")

    monkeypatch.setattr(rag_health, "repo_verdict", _boom)
    assert emit._found_material_present(repo, "run-9") is True
