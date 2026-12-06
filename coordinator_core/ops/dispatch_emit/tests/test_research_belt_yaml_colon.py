"""FIFA flow-mapping and indented YAML unquoted colon repair in research_belt_gate_op."""
from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml

from coordinator_core.ops.dispatch_emit import ask_contract as ac
from coordinator_core.ops.dispatch_emit import research_belt_gate_op as gate

RUN = "warp-2026-12-06-belt-fifa01"
SIZING = "state/sizings/2026-12/s.yaml"
HOLO = "game-dev:ue-corpus-checker"


def _found() -> dict:
    return {
        "schema": "research-found-material",
        "schema_version": 1,
        "producer": HOLO,
        "sizing": SIZING,
        "findings": [{"topic": "xpbd", "tool": "rag", "query": "xpbd", "cite": "foo/bar.md", "summary": "s"}],
        "thin_corpus": [],
    }


def _put(root: Path, basis: str) -> None:
    d = root / "state" / "warp" / RUN / "pre-planning" / "game-dev"
    d.mkdir(parents=True, exist_ok=True)
    (d / "research-found-material.json").write_text(json.dumps(_found()), encoding="utf-8")
    (d / "corpus-basis.md").write_text(basis, encoding="utf-8")


def _run(root: Path) -> dict:
    return gate._handler(
        {
            "run_id": RUN,
            "slot": "pre-planning",
            "sizing": SIZING,
            "providers": [{"plugin": "game-dev", "agent_type": HOLO, "missing": False}],
        },
        repo_root=root,
    )


def test_fifa_flow_mapping_unquoted_colon_in_section_passes_gate(tmp_path: Path) -> None:
    basis = (
        "---\n"
        "verdict: SUFFICIENT\n"
        "decisions:\n"
        "  - {id: D5, decision: XPBD solver choice, confidence: high}\n"
        "overall_confidence: high\n"
        "research_commissions: []\n"
        "---\n\n"
        "## D5 - XPBD\n\n"
        "```yaml\n"
        "decision: XPBD solver choice\n"
        "recommended_method: Use XPBD\n"
        "sources:\n"
        "  - {corpus_path: foo/bar.md, title: XPBD: stiffness independent of iterations, whitepaper: true}\n"
        "confidence: high\n"
        'gaps: ""\n'
        "```\n"
    )
    _put(tmp_path, basis)
    out = _run(tmp_path)
    assert out["verdict"] == "ok", out
    assert out["cause"] is None
    assert out["decision_ids"] == ["game-dev/D5"]


def test_indented_and_list_item_mapping_colons_and_escapes_repair_cleanly() -> None:
    snippet = (
        "sources:\n"
        "  - {corpus_path: foo/bar.md, title: XPBD: \"fast\" \\ solver, whitepaper: true}\n"
        "  - title: XPBD: stiffness independent of iterations\n"
        "    summary: Foo: \"quoted\" \\ bar\n"
        "    already: \"keep: me\"\n"
    )
    repaired = gate._quote_free_text_scalars(snippet)
    parsed = yaml.safe_load(repaired)
    assert parsed["sources"][0] == {
        "corpus_path": "foo/bar.md",
        "title": 'XPBD: "fast" \\ solver',
        "whitepaper": True,
    }
    assert parsed["sources"][1] == {
        "title": "XPBD: stiffness independent of iterations",
        "summary": 'Foo: "quoted" \\ bar',
        "already": "keep: me",
    }


def test_indented_section_mapping_scalars_with_colons_pass_gate(tmp_path: Path) -> None:
    basis = (
        "---\n"
        "verdict: SUFFICIENT\n"
        "decisions:\n"
        "  - {id: D1, decision: XPBD: stiffness independent of iterations, confidence: high}\n"
        "overall_confidence: high\n"
        "research_commissions: []\n"
        "---\n\n"
        "## D1 - XPBD\n\n"
        "```yaml\n"
        "decision: XPBD: stiffness independent of iterations\n"
        "recommended_method: Apply constraint: XPBD\n"
        "sources:\n"
        "  - corpus_path: foo/bar.md\n"
        "    title: XPBD: stiffness independent of iterations\n"
        "    summary: Note: solver details\n"
        "confidence: high\n"
        'gaps: ""\n'
        "```\n"
    )
    _put(tmp_path, basis)
    out = _run(tmp_path)
    assert out["verdict"] == "ok", out
    assert out["cause"] is None


def test_gaps_text_uses_yaml_repair_fallback() -> None:
    section = (
        "```yaml\n"
        "sources:\n"
        "  - {corpus_path: foo/bar.md, title: XPBD: stiffness, whitepaper: true}\n"
        "confidence: low\n"
        "gaps: Missing data: solver damping details\n"
        "```\n"
    )
    assert gate._gaps_text(section) == "Missing data: solver damping details"


@pytest.mark.parametrize(
    "bad_basis",
    [
        "---\nverdict: [unclosed\n---\n\n## D1\n",
        (
            "---\nverdict: SUFFICIENT\ndecisions:\n  - {id: D1, decision: d, confidence: high}\n"
            "overall_confidence: high\nresearch_commissions: []\n---\n\n"
            "## D1\n\n```yaml\ndecision: d\nsources: [unclosed\nconfidence: high\n```\n"
        ),
    ],
)
def test_unrepairable_yaml_remediation_says_reask_fixes_it(tmp_path: Path, bad_basis: str) -> None:
    _put(tmp_path, bad_basis)
    out = _run(tmp_path)
    assert out["verdict"] == ac.HALT_RESEARCH_BELT
    assert out["cause"] == ac.BELT_CAUSE_OUTPUT_MALFORMED
    assert "does not parse" in out["message"]
    assert "re-asking the stage fixes this" in out["message"]
    assert "fix the agent" not in out["message"].lower()
