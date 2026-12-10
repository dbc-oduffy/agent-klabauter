"""sizing-assemble keeps the size room and records `research_ineligible` when the emitter cannot compose the research block."""
from __future__ import annotations

from pathlib import Path

import pytest
import yaml

import coordinator_core.sizing_assemble as sa
from coordinator_core.ops.dispatch_emit import research_eligibility as elig
from coordinator_core.session import record_homes

_NAME = "2026-12-08-rre.yaml"
_DRAFT = """schema: sizing-object
intent: "Research Niagara emitter budgets in UE5"
estimate:
  tshirt: M
  provisional: true
route: dispatch
detents: []
fork: null
xl_exit: null
status: draft
premise:
  provenance: unrecorded
  evidence: PLACEHOLDER - cite the evidence
deliverable_id: null
"""
_UE_ROUTE = {"agent_type": "example-retrieval-repo-ue-addon:ue-research-belt", "source": "unreal"}


@pytest.fixture()
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    (tmp_path / ".git").mkdir()
    Path(record_homes.record_path(str(tmp_path), "sizings", _NAME)).parent.mkdir(parents=True)
    monkeypatch.chdir(tmp_path)
    return tmp_path


def _set_ue(monkeypatch: pytest.MonkeyPatch, route: object) -> None:
    monkeypatch.setattr(elig._ue_route, "route_for", lambda root, **k: route)


def _write(repo: Path, *extra: str) -> tuple[int, dict]:
    path = Path(record_homes.record_path(str(repo), "sizings", _NAME))
    path.write_text(_DRAFT, encoding="utf-8")
    rel = path.relative_to(repo).as_posix()
    code = sa.main(["--tshirt", "M", "--route", "plan", "--interaction-mode", "pm", "--write", rel, *extra])
    return code, yaml.safe_load(path.read_text(encoding="utf-8"))


def test_ue_web_source_keeps_size_room_and_records_reason(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _set_ue(monkeypatch, dict(_UE_ROUTE))
    code, doc = _write(repo, "--research-class", "corpus", "--research-source", "web")
    assert code == sa.EXIT_OK
    assert doc["route"] == "plan"
    assert "research" not in doc
    assert doc["research_ineligible"] == {
        "reason": elig.NO_PIPELINE_REASON,
        "fallback_route": "plan",
        "dropped_pipelines": ["web"],
    }


@pytest.mark.parametrize("sources", [("web",), ("web", "repo")])
def test_ue_repo_non_ue_topic_routes_to_research_with_web(repo: Path, monkeypatch: pytest.MonkeyPatch, sources: tuple) -> None:
    _set_ue(monkeypatch, dict(_UE_ROUTE))
    path = Path(record_homes.record_path(str(repo), "sizings", _NAME))
    path.write_text(_DRAFT.replace("Research Niagara emitter budgets in UE5", "Research hair sub-type labelling from photos (ue-addon band)"), encoding="utf-8")
    rel = path.relative_to(repo).as_posix()
    flags = [f for s in sources for f in ("--research-source", s)]
    code = sa.main(["--tshirt", "M", "--route", "plan", "--interaction-mode", "pm", "--write", rel, "--research-class", "corpus", *flags])
    doc = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert code == sa.EXIT_OK
    assert doc["route"] == "research" and "research_ineligible" not in doc
    assert "web" in doc["research"]["sources"]


def test_ue_repo_source_still_routes_to_research(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _set_ue(monkeypatch, dict(_UE_ROUTE))
    code, doc = _write(repo, "--research-class", "scouts", "--research-source", "repo")
    assert code == sa.EXIT_OK
    assert doc["route"] == "research"
    assert doc["research"]["sources"] == ["repo"]
    assert "research_ineligible" not in doc


def test_plain_repo_web_source_still_routes_to_research(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _set_ue(monkeypatch, None)
    code, doc = _write(repo, "--research-class", "corpus", "--research-source", "web")
    assert code == sa.EXIT_OK
    assert doc["route"] == "research"
    assert "research_ineligible" not in doc


def test_ineligible_reason_is_appended_to_next_move(monkeypatch: pytest.MonkeyPatch) -> None:
    _set_ue(monkeypatch, dict(_UE_ROUTE))
    decision = {"route": "plan", "next_move": "Route to plan."}
    block = {"value_class": "corpus", "sources": ["web"]}
    assert sa._research_block_if_eligible(Path("."), decision, block) is None
    assert elig.NO_PIPELINE_REASON in decision["next_move"]
    assert decision["next_move"].startswith("Route to plan.")
