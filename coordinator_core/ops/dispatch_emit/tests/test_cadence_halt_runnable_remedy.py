"""A cadence halt names only a remedy `_check_rerun_labels` accepts; short single-call stages are not cadence-judged."""
from __future__ import annotations

import pytest

from coordinator_core.ops.dispatch_emit import rag_use
from coordinator_core.testing import git_setup
from coordinator_core.ops.dispatch_emit.pipeline_compose import PipelineEmitRefused, _check_rerun_labels, rerun_label_shape_ok
from coordinator_core.ops.research_close import _halt_next_action

RUN = "pipeline-research-20261208T222738-63b63e"
RERUN = {"pipeline": "research", "brief": "b.md", "scratch_dir": "scratch/run"}
ROLES = {"gated": ["coordinator:*"], "exempt": [], "ue_cadence": {"window_tool_calls": 20, "min_rag_calls": 2}}


def _agent(label: str) -> dict:
    return {"agent_id": f"id-{label}", "agent_type": "coordinator:research-scout", "label": label, "rag_calls": 1}


def _row(label: str, tool_calls: int, positions: list[int]) -> dict:
    return {"agent_id": f"id-{label}", "agent_type": "coordinator:research-scout", "label": label,
            "rag_calls": len(positions), "rag_positions": positions, "tool_calls": tool_calls}


@pytest.mark.parametrize("labels", [["rag-prefetch", "synthesize"], ["rag-prefetch"], ["synthesize"]])
def test_single_call_stage_cadence_halt_names_no_refused_label(labels):
    action = _halt_next_action(RUN, {"halted": rag_use.HALT_PROJECT_RAG_CADENCE, "agents": [_agent(x) for x in labels]}, RERUN)
    assert isinstance(action, str) and "existing synthesis.md" in action and "not rerun" in action
    with pytest.raises(PipelineEmitRefused):
        _check_rerun_labels(tuple(labels), {"": {"scout-sonnet": 3}})


def test_fan_out_labels_survive_beside_single_call_stages():
    agents = [_agent("rag-prefetch"), _agent("scout-sonnet:2"), _agent("synthesize")]
    action = _halt_next_action(RUN, {"halted": rag_use.HALT_PROJECT_RAG_CADENCE, "agents": agents}, RERUN)
    assert action["op"] == "dispatch.emit" and action["params"]["labels"] == ["scout-sonnet:2"]
    _check_rerun_labels(tuple(action["params"]["labels"]), {"": {"scout-sonnet": 3}})


def test_every_emitted_label_passes_the_shape_check():
    action = _halt_next_action(RUN, {"halted": rag_use.HALT_PROJECT_RAG_CADENCE, "agents": [_agent("readers:4")]}, RERUN)
    assert all(rerun_label_shape_ok(x) for x in action["params"]["labels"])
    assert not rerun_label_shape_ok("synthesize") and not rerun_label_shape_ok("rag-prefetch")


@pytest.mark.parametrize("label", ["rag-prefetch", "synthesize"])
def test_short_single_call_stage_does_not_halt_cadence(label):
    assert rag_use.agent_rag_halt([_row(label, 4, [1])], tier="ue", roles=ROLES) is None


def test_a_sparse_fan_out_agent_is_cadence_flagged_not_halted():
    rows = [_row("scout-sonnet:1", 30, [1])]
    assert rag_use.agent_rag_halt(rows, tier="ue", roles=ROLES) is None
    assert [a["label"] for a in rag_use.agent_rag_flags(rows, tier="ue", roles=ROLES)] == ["scout-sonnet:1"]


@pytest.mark.spawns_process
def test_close_after_the_fix_keeps_the_existing_synthesis(tmp_path, monkeypatch):
    import asyncio
    import subprocess

    from coordinator_core.ops import research_close

    repo = tmp_path / "repo"
    repo.mkdir()
    git_setup.run(["git", "init", "-q"], cwd=repo, check=True, capture_output=True,
                   creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    (scratch / "synthesis.md").write_text("# Synthesis\nkept body\n", encoding="utf-8")
    monkeypatch.setattr(research_close, "_rag_gate", lambda *_a, **_k: None)
    monkeypatch.setattr(research_close, "_stamp_rag_use", lambda *_a, **_k: None)
    out = asyncio.run(research_close._handler(
        {"scratch_dir": str(scratch), "tier": "corpus", "run_id": RUN, "topic_slug": "topic", "session_id": "s"},
        repo / ".git"))
    assert out["exit_code"] == 0 and out["committed"] is True and not out.get("halted")
    kept = [p for p in repo.rglob("synthesis.md")]
    assert kept and "kept body" in kept[0].read_text(encoding="utf-8")
    assert (scratch / "synthesis.md").is_file()


def test_a_single_call_stage_with_zero_calls_is_still_flagged_unused():
    rows = [_row("synthesize", 4, [])]
    assert rag_use.agent_rag_halt(rows, tier="ue", roles=ROLES) is None
    assert [a["label"] for a in rag_use.agent_rag_flags(rows, tier="ue", roles=ROLES)] == ["synthesize"]
