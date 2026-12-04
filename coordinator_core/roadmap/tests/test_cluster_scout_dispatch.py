"""Pins the vendored ``cluster-scout-brief-fragment.json``: byte-identical to its coordinator-content-repo source,
and carrying the ``max_concurrent`` cap and the model pin.

Gravestone: ``coordinator_core/roadmap/cluster_scout.py`` (the cluster dispatch planner) was deleted
2026-12-04. Its only callers were tests: roadmap-planning step 1.5.1 dispatches its scouts in the
skill, and no registered op named ``dispatch-cluster-scout`` ever asked the engine for the decision.
Revive it only with a live caller and a test that fails without that call.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from coordinator_core.testing.content_root import resolve_content_root

AGENT_KLABAUTER_ROOT = Path(__file__).resolve().parents[3]
VENDORED_FRAGMENT = (
    AGENT_KLABAUTER_ROOT / "coordinator_core" / "roadmap" / "fragments" / "cluster-scout-brief-fragment.json"
)
_DOE_FRAGMENT_RELPATH = "coordinator/contract/cluster-scout-brief-fragment.json"


def _fragment() -> dict:
    return json.loads(VENDORED_FRAGMENT.read_text(encoding="utf-8"))


def test_vendored_fragment_exists_and_is_json() -> None:
    assert VENDORED_FRAGMENT.is_file()
    _fragment()


def test_vendored_fragment_is_byte_identical_to_doe_source() -> None:
    content_root = resolve_content_root()
    if not content_root:
        pytest.skip("content root not resolvable on this machine")
    doe_source_fragment = Path(content_root) / _DOE_FRAGMENT_RELPATH
    if not doe_source_fragment.is_file():
        pytest.skip(f"DoE source fragment not found at {doe_source_fragment}")
    assert VENDORED_FRAGMENT.read_bytes() == doe_source_fragment.read_bytes(), (
        "coordinator_core/roadmap/fragments/cluster-scout-brief-fragment.json "
        "has drifted from coordinator-content-repo's "
        "coordinator/contract/cluster-scout-brief-fragment.json -- re-vendor it "
        "verbatim, never hand-edit the local copy."
    )


def test_fragment_schema_key_names_its_contract() -> None:
    assert _fragment()["schema"] == "cluster-scout-brief-fragment"


def test_fragment_carries_the_concurrency_cap_and_model_pin() -> None:
    dispatch = _fragment()["dispatch"]
    assert dispatch["max_concurrent"] == 8
    assert dispatch["model"] == "zai-glm-5-3"
    assert dispatch["agent_type"] == "coordinator:lean-web-researcher"


def test_both_assemblers_still_emit_the_scout_directive_with_no_cli() -> None:
    from coordinator_core.roadmap_planning_assemble import brief as roadmap_brief
    from coordinator_core.sprint_planning_assemble import brief as sprint_brief

    for result in (
        roadmap_brief(run_id="r1", stub_id="stub-x"),
        sprint_brief(run_id="r1", sprint_id="sprint-1"),
    ):
        scout = [d for d in result["directives"] if d["id"] == "d-dispatch-cluster-scout"]
        assert len(scout) == 1
        assert scout[0]["cli"] is None
