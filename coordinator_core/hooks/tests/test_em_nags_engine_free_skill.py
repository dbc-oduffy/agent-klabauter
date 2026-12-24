"""The agent-dispatch engine-ask reminder stands down for `engine-role: none` skills."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from coordinator_core.hooks import _engine_first_once as once
from coordinator_core.hooks import nudge_em_agent_dispatch as dispatch_nag
from coordinator_core.session import em_turn_count as etc
from coordinator_core.session import engine_route_state as ers
from coordinator_core.session import general_work_scope as gws

SID = "sess-nags-1"


class Env:
    def __init__(self, tmp_path: Path):
        self.root = tmp_path / "repo"
        (self.root / ".git").mkdir(parents=True)
        self.transcript = tmp_path / "t.jsonl"
        self.transcript.write_bytes(b"")
        self.hub = tmp_path / "hub" / SID
        self.n = 0

    def record(self, role: str, content) -> None:
        self.n += 1
        msg = {"role": role, "content": content}
        if role == "assistant":
            msg.update(id=f"m{self.n}", model="x")
        with open(self.transcript, "ab") as fh:
            fh.write(json.dumps({"type": role, "message": msg}, separators=(",", ":")).encode() + b"\n")

    def tool_use(self, name: str, tool_input: dict) -> None:
        self.record("assistant", [{"type": "tool_use", "id": f"t{self.n}", "name": name, "input": tool_input}])


@pytest.fixture
def env(tmp_path, monkeypatch):
    e = Env(tmp_path)
    plugin = tmp_path / "plugin"
    (plugin / "snippets").mkdir(parents=True)
    for name, role in (("tidy-up", "none"), ("review-thing", "engine-ask")):
        (plugin / "skills" / name).mkdir(parents=True)
        (plugin / "skills" / name / "SKILL.md").write_text(f"---\nengine-role: {role}\n---\n", encoding="utf-8")
    monkeypatch.setenv("CLAUDE_PLUGIN_ROOT", str(plugin))
    monkeypatch.setattr(etc, "state_path", lambda root, sid: e.hub / "em-turns.json")
    monkeypatch.setattr(ers, "session_route_phase", lambda *a, **k: ers.RoutePhase(ers.PHASE_UNFIRED))
    monkeypatch.setattr(gws, "general_work_root", lambda: None)
    monkeypatch.delenv("CLAUDE_CODE_ENTRYPOINT", raising=False)
    return e


def _asks_engine(text: str) -> bool:
    return "engine-ask" in text or "engine_ask" in text


@pytest.mark.parametrize("skill, stands_down", [("tidy-up", True), ("review-thing", False)])
@pytest.mark.parametrize("via", ["load", "prompt"])
def test_agent_dispatch_engine_ask_reminders(env, monkeypatch, tmp_path, skill, stands_down, via):
    monkeypatch.setattr(once, "_sentinel_root", lambda: str(tmp_path / "once"))
    monkeypatch.setattr(dispatch_nag, "_pm_requested_direct_agents", lambda *a: False)
    env.record("user", f"please run /{skill} now" if via == "prompt" else "do the thing")
    if via == "load":
        env.tool_use("Skill", {"skill": skill})
    payload = {
        "session_id": SID, "transcript_path": str(env.transcript), "cwd": str(env.root), "tool_name": "Agent",
        "tool_input": {"subagent_type": "executor", "prompt": "implement the fix: edit src/a.py"},
    }
    assert _asks_engine(json.dumps(dispatch_nag.evaluate(payload))) is not stands_down
