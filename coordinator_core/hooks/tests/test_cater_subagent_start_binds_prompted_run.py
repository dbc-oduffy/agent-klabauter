"""SubagentStart binds a child to the one live run its spawn prompt names, and to no other."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from coordinator_core.hooks import cater_subagent_start
from coordinator_core.ops.dispatch_emit import run_token, run_write_prints
from coordinator_core.ops.dispatch_emit import terminal_commit_params_channel as chan


@pytest.mark.parametrize(
    "prompt, bound",
    [
        ("Read state/warp/run-a/ask.md", ["run-a"]),
        ("Read state\\warp\\run-a\\ask.md", ["run-a"]),
        ("Read state/warp/run-a/ask.md and state/warp/run-b/ask.md", []),
        ("Read state/warp/run-gone/ask.md", []),
        ("no run named here", []),
        (None, []),
    ],
)
def test_only_a_single_named_live_run_is_bound(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, prompt: str | None, bound: list
) -> None:
    seen: list = []
    monkeypatch.setattr(cater_subagent_start, "_show_toplevel_no_spawn", lambda cwd: str(tmp_path))
    monkeypatch.setattr(chan, "spawn_transcript_path", lambda payload: None)
    monkeypatch.setattr(chan, "read_spawn_prompt", lambda path: prompt)
    monkeypatch.setattr(run_token, "live_records", lambda root: iter([{"run_id": "run-a"}, {"run_id": "run-b"}]))
    monkeypatch.setattr(run_write_prints, "bind_leg", lambda root, run_id, agent_id: seen.append(run_id))

    cater_subagent_start._bind_leg_to_run({"agent_id": "a1"}, str(tmp_path))

    assert seen == bound


@pytest.mark.parametrize(
    "prompt, bound",
    [
        ("Read state/warp/run-a/ask.md", [("run-a", "ambiguous")]),
        ("Read state/warp/run-a/ask.md and state/warp/run-b/ask.md", []),
        ("Read state/warp/run-gone/ask.md", []),
        ("no run named here", []),
    ],
)
def test_subagent_start_catering_binds_the_child_to_the_prompted_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, prompt: str, bound: list
) -> None:
    (tmp_path / ".git").mkdir()
    monkeypatch.setattr(cater_subagent_start, "_show_toplevel_no_spawn", lambda cwd: str(tmp_path))
    monkeypatch.setattr(
        run_token, "live_records", lambda root: iter([{"run_id": r, "session_id": "S1"} for r in ("run-a", "run-b")])
    )
    session = tmp_path / "session.jsonl"
    transcript = tmp_path / "session" / "subagents" / "workflows" / "wf_1" / "agent-child1.jsonl"
    transcript.parent.mkdir(parents=True)
    record = {"type": "user", "message": {"content": prompt}}
    transcript.write_text(json.dumps(record) + "\n", encoding="utf-8")
    payload = {"agent_id": "child1", "session_id": "S1", "transcript_path": str(session), "cwd": str(tmp_path)}

    cater_subagent_start.compose_catering(payload, cwd=str(tmp_path))

    # Queried as a session that owns no run, so only the child's binding can name one.
    assert run_write_prints.candidate_runs(tmp_path, "other-session", "child1") == bound
