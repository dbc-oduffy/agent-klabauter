"""leanAgentsAvailable rides beside pluginAgentsAvailable, true only on a transcript that proves it."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from coordinator_core import agent_types
from coordinator_core.group_em import human_entry
from coordinator_core.ops.dispatch_emit import ask_roadmap, plan_blitz_args as pba

SID = "11111111-2222-3333-4444-555555555555"
LEAN = ("lean-read", "lean-shell")


def _plugin(tmp_path: Path) -> Path:
    root = tmp_path / "plugin"
    (root / "agents").mkdir(parents=True)
    for name in ("plan-author.md", "blitz-em.md", *(f"{s}.md" for s in LEAN)):
        (root / "agents" / name).write_text("x", encoding="utf-8")
    return root


def _transcript(projects: Path, added: list[str]) -> None:
    (projects / "proj").mkdir(parents=True)
    line = json.dumps(
        {"attachment": {"type": "agent_listing_delta", "addedTypes": added, "removedTypes": [], "isInitial": True}},
        separators=(",", ":"),
    )
    (projects / "proj" / f"{SID}.jsonl").write_text(line + "\n", encoding="utf-8")


@pytest.fixture
def env(monkeypatch, tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    projects = tmp_path / "projects"
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(home))
    monkeypatch.setenv("COORDINATOR_SESSION_ID", SID)
    monkeypatch.setattr(pba.shutil, "which", lambda name: None)
    monkeypatch.setattr(human_entry, "_projects_root", lambda: projects)
    agent_types._transcript_memo.clear()
    return projects


def test_true_when_transcript_lists_every_lean_type(env, tmp_path):
    _transcript(env, [f"coordinator:{s}" for s in LEAN])
    out = pba.resolve(plugin_root=_plugin(tmp_path), engine_root=None, sizing_abs="s")
    assert out["leanAgentsAvailable"] is True


def test_false_with_no_transcript(env, tmp_path):
    out = pba.resolve(plugin_root=_plugin(tmp_path), engine_root=None, sizing_abs="s")
    assert out["leanAgentsAvailable"] is False
    assert out["pluginAgentsAvailable"] is True


def test_false_when_a_lean_type_is_missing_from_the_listing(env, tmp_path):
    _transcript(env, ["coordinator:lean-read"])
    out = pba.resolve(plugin_root=_plugin(tmp_path), engine_root=None, sizing_abs="s")
    assert out["leanAgentsAvailable"] is False


def test_false_with_no_session_id_even_when_files_exist(env, monkeypatch, tmp_path):
    _transcript(env, [f"coordinator:{s}" for s in LEAN])
    for var in ("COORDINATOR_SESSION_ID", "CLAUDE_SESSION_ID", "CLAUDE_CODE_SESSION_ID"):
        monkeypatch.delenv(var, raising=False)
    assert pba.lean_agents_arg(_plugin(tmp_path), None) is False


def test_roadmap_call_carries_the_flag_from_plan_blitz_args():
    lines = ask_roadmap.roadmap_stage_lines(
        repo_root="/r", run_id="r1", interaction_mode="pm", plan_blitz_args={"leanAgentsAvailable": True}
    )
    assert any("leanAgentsAvailable: true," in ln for ln in lines)
    bare = ask_roadmap.roadmap_stage_lines(repo_root="/r", run_id="r1", interaction_mode="pm", plan_blitz_args=None)
    assert not any("leanAgentsAvailable" in ln for ln in bare)
