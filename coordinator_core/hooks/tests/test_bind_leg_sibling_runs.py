"""_bind_leg_to_run binds a spawn only to a prompt that names exactly one live run."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from coordinator_core.hooks import cater_subagent_start
from coordinator_core.ops.dispatch_emit import run_token, terminal_commit_params_channel as chan
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

A, B = "ask-20261219T040240-e4617b", "ask-20261219T040240-9f9ce5"


def _bind(monkeypatch: pytest.MonkeyPatch, root: Path, prompt: str, live: tuple) -> None:
    monkeypatch.setattr(run_token, "live_records", lambda r: iter([{"run_id": x, "session_id": "S1"} for x in live]))
    monkeypatch.setattr(chan, "spawn_transcript_path", lambda payload: "spawn")
    monkeypatch.setattr(chan, "read_spawn_prompt", lambda path: prompt)
    monkeypatch.setattr(cater_subagent_start, "_show_toplevel_no_spawn", lambda cwd: str(root))
    cater_subagent_start._bind_leg_to_run({"agent_id": "agentX", "cwd": str(root)}, str(root))


def _bound(root: Path, run_id: str) -> list:
    path = record_dir(root, run_id) / "agent_runs.json"
    return list(json.loads(path.read_text(encoding="utf-8"))) if path.exists() else []


def test_a_prompt_naming_one_live_run_binds_it(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _bind(monkeypatch, tmp_path, f"read state/warp/{B}/ask.md", (A, B))

    assert _bound(tmp_path, B) == ["agentX"]
    assert _bound(tmp_path, A) == []


def test_a_prompt_naming_both_sibling_runs_binds_neither(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _bind(monkeypatch, tmp_path, f"see state/warp/{A}/plan.md and scratch/warp/{B}/brief.md", (A, B))

    assert _bound(tmp_path, A) == []
    assert _bound(tmp_path, B) == []


def test_a_prompt_repeating_one_live_run_binds_it(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _bind(monkeypatch, tmp_path, f"state/warp/{A}/ask.md then scratch/warp/{A}/brief.md", (A, B))

    assert _bound(tmp_path, A) == ["agentX"]
    assert _bound(tmp_path, B) == []


def test_a_dead_run_named_first_does_not_block_the_one_live_run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _bind(monkeypatch, tmp_path, f"state/warp/{A}/plan.md and state/warp/{B}/ask.md", (B,))

    assert _bound(tmp_path, B) == ["agentX"]
    assert _bound(tmp_path, A) == []
