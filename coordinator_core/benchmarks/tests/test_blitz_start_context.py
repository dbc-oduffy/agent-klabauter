"""blitz_start_context: exit codes and census over fixture transcript directories."""

from __future__ import annotations

import json
from pathlib import Path

from coordinator_core.benchmarks import blitz_start_context as bsc


def _agent(d: Path, aid: str, stage: str, firsts: list[int], agent_type: str = "general-purpose") -> None:
    d.joinpath(f"agent-{aid}.meta.json").write_text(
        json.dumps({"agentType": agent_type, "description": stage, "model": "sonnet"}), encoding="utf-8"
    )
    lines = [json.dumps({"type": "user", "message": {"role": "user", "content": "x"}})]
    for i, ctx in enumerate(firsts):
        usage = {"input_tokens": 2, "cache_read_input_tokens": ctx - 12, "cache_creation_input_tokens": 10}
        msg = {"id": f"m{i}", "usage": usage, "model": "claude-x"}
        lines.append(json.dumps({"type": "assistant", "message": msg}))
        lines.append(json.dumps({"type": "assistant", "message": msg}))
    d.joinpath(f"agent-{aid}.jsonl").write_text("\n".join(lines), encoding="utf-8")


def test_52k_fix_agent_exits_1(tmp_path, capsys):
    _agent(tmp_path, "a1", "fix", [52000, 60000])
    assert bsc.main([str(tmp_path), "--stage", "fix", "--max-start", "50000"]) == 1


def test_26k_fix_agent_exits_0(tmp_path, capsys):
    _agent(tmp_path, "a1", "fix", [26000, 90000], "coordinator:executor")
    assert bsc.main([str(tmp_path), "--stage", "fix", "--max-start", "50000"]) == 0


def test_no_agent_of_stage_exits_2(tmp_path, capsys):
    _agent(tmp_path, "a1", "size", [20000])
    assert bsc.main([str(tmp_path), "--stage", "fix", "--max-start", "50000"]) == 2


def test_one_over_among_many_exits_1(tmp_path, capsys):
    _agent(tmp_path, "a1", "fix", [26000])
    _agent(tmp_path, "a2", "fix", [50000])
    assert bsc.main([str(tmp_path), "--stage", "fix", "--max-start", "50000"]) == 1


def test_census_counts_distinct_ids_and_stage_median(tmp_path, capsys):
    _agent(tmp_path, "a1", "fix", [30000, 40000])
    _agent(tmp_path, "a2", "fix", [50000])
    assert bsc.main([str(tmp_path)]) == 0
    out = [json.loads(x) for x in capsys.readouterr().out.splitlines()]
    a1 = next(r for r in out if r.get("agent") == "a1")
    assert (a1["calls"], a1["first_call_context"], a1["sum_context"]) == (2, 30000, 70000)
    assert a1["agentType"] == "general-purpose" and a1["stage"] == "fix"
    stage = next(r for r in out if "median_first_call" in r)
    assert (stage["agents"], stage["median_first_call"], stage["max_first_call"]) == (2, 40000, 50000)
