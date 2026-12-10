"""xs_run_agent_census: legs by type/label, deduped tokens, typed refusals."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from coordinator_core.benchmarks import xs_run_agent_census as mod

RUN = "warp-test-run-1"
SESSION = "sess-1"


def _assistant(mid: str, inp: int, out: int) -> dict:
    return {"type": "assistant", "message": {"id": mid, "usage": {"input_tokens": inp, "output_tokens": out}}}


def _agent(wf: Path, aid: str, agent_type: str, label: str, rows: list, run_text: str = RUN) -> None:
    (wf / f"agent-{aid}.meta.json").write_text(json.dumps({"agentType": agent_type, "description": label}))
    lines = [{"type": "user", "message": {"content": f"state/warp/{run_text}/x"}}, *rows]
    (wf / f"agent-{aid}.jsonl").write_text("".join(json.dumps(r) + "\n" for r in lines))


@pytest.fixture
def tree(tmp_path: Path):
    repo = tmp_path / "repo"
    stage = repo / "state" / "warp" / RUN
    stage.mkdir(parents=True)
    (stage / "run-stage.json").write_text(json.dumps({"submitter_session_id": SESSION}))
    projects = tmp_path / "projects"
    workflows = projects / "slug" / SESSION / "subagents" / "workflows"
    mine = workflows / "wf_mine"
    mine.mkdir(parents=True)
    other = workflows / "wf_other"
    other.mkdir()
    _agent(mine, "a1", "coordinator:executor", "work:C0", [_assistant("m1", 10, 5), _assistant("m1", 10, 5)])
    _agent(mine, "a2", "coordinator:test-runner", "test", [_assistant("m2", 1, 2)])
    _agent(other, "b1", "coordinator:executor", "work:Z", [_assistant("m3", 999, 999)], run_text="warp-other")
    return repo, projects


def test_counts_only_this_runs_legs_and_dedupes_tokens(tree):
    repo, projects = tree
    result = mod.census(RUN, repo, projects)
    assert result["agent_legs"] == 2
    assert result["by_agent_type"] == {"coordinator:executor": 1, "coordinator:test-runner": 1}
    assert result["by_label"] == {"test": 1, "work:C0": 1}
    assert result["total_tokens"] == 18  # m1 once (15) + m2 (3); other run's agent excluded


def test_missing_run_record_is_a_refusal_not_zeros(tree, capsys):
    repo, projects = tree
    assert mod.main(["--run-id", "nope", "--repo-root", str(repo), "--projects-root", str(projects)]) == 2
    out = json.loads(capsys.readouterr().out)
    assert out["refused"] == "run-record-missing"
    assert "agent_legs" not in out


def test_run_naming_no_workflow_dir_is_refused(tree):
    repo, projects = tree
    stage = repo / "state" / "warp" / "warp-ghost"
    stage.mkdir()
    (stage / "run-stage.json").write_text(json.dumps({"session_id": SESSION}))
    with pytest.raises(mod.RunUnresolvable) as exc:
        mod.census("warp-ghost", repo, projects)
    assert exc.value.reason == "no-workflow-dir-names-run"


def test_missing_session_dir_is_refused(tree, tmp_path):
    repo, _ = tree
    with pytest.raises(mod.RunUnresolvable) as exc:
        mod.census(RUN, repo, tmp_path / "empty-projects")
    assert exc.value.reason == "session-dir-missing"


def test_cli_prints_census_json(tree, capsys):
    repo, projects = tree
    assert mod.main(["--run-id", RUN, "--repo-root", str(repo), "--projects-root", str(projects)]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["run_id"] == RUN and out["agent_legs"] == 2 and out["total_tokens"] == 18


def test_run_id_beyond_the_sniff_window_is_not_matched(tree):
    repo, projects = tree
    late = projects / "slug" / SESSION / "subagents" / "workflows" / "wf_late"
    late.mkdir()
    pad = "x" * (mod._SNIFF_BYTES + 1)
    (late / "journal.jsonl").write_text(pad + RUN)
    assert not mod._names_run(late, RUN)
    assert mod.census(RUN, repo, projects)["agent_legs"] == 2
