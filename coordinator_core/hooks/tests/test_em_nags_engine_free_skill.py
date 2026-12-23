"""The EM nudges and engine-ask reminders stand down for `engine-role: none` skills."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from coordinator_core import warp_fire
from coordinator_core.hooks import _engine_first_once as once
from coordinator_core.hooks import guard_agent_route_admission as route
from coordinator_core.hooks import guard_em_prefire_survey as guard
from coordinator_core.hooks import nudge_em_agent_dispatch as dispatch_nag
from coordinator_core.hooks import nudge_em_research_scoping as scoping
from coordinator_core.hooks import plan_persistence_check as persistence
from coordinator_core.hooks import stop_dispatch
from coordinator_core.ipc import get_op_handler
from coordinator_core.session import em_prefire_window as epw
from coordinator_core.session import em_turn_count as etc
from coordinator_core.session import engine_route_state as ers
from coordinator_core.session import general_work_scope as gws

SID = "sess-nags-1"
NUDGE = "em-turn-budget"
SURVEY = "em-prefire-survey"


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

    def past_budgets(self) -> None:
        for i in range(12):
            self.tool_use("Read", {"file_path": f"src/f{i}.py"})

    def call(self, op: str, **extra) -> str:
        payload = {
            "session_id": SID, "transcript_path": str(self.transcript), "cwd": str(self.root),
            "hook_event_name": "PreToolUse", "tool_name": "Read", "tool_input": {"file_path": "src/z.py"},
            "tool_use_id": "current",
        }
        payload.update(extra)
        return json.dumps(asyncio.run(get_op_handler(op)(payload)))

    def nags(self) -> tuple[bool, bool]:
        found = []
        for op, mark in (("hooks.nudge_em_turn_budget", NUDGE), ("hooks.guard_em_prefire_survey", SURVEY)):
            # The first-nag record is shared per session, so each op gets its own temp dir.
            scratch = self.hub.parent / f"tmp-{mark}"
            warp_fire._counter_dir = lambda scratch=scratch: scratch
            found.append(mark in self.call(op))
        return found[0], found[1]


@pytest.fixture
def env(tmp_path, monkeypatch):
    e = Env(tmp_path)
    plugin = tmp_path / "plugin"
    (plugin / "snippets").mkdir(parents=True)
    for name, role in (("tidy-up", "none"), ("review-thing", "engine-ask")):
        (plugin / "skills" / name).mkdir(parents=True)
        (plugin / "skills" / name / "SKILL.md").write_text(f"---\nengine-role: {role}\n---\n", encoding="utf-8")
    monkeypatch.setenv("CLAUDE_PLUGIN_ROOT", str(plugin))
    monkeypatch.setattr(warp_fire, "_counter_dir", lambda: tmp_path / "nag")
    monkeypatch.setattr(etc, "state_path", lambda root, sid: e.hub / "em-turns.json")
    monkeypatch.setattr(epw, "state_path", lambda root, sid: e.hub / "em-prefire.json")
    monkeypatch.setattr(ers, "session_route_phase", lambda *a, **k: ers.RoutePhase(ers.PHASE_UNFIRED))
    monkeypatch.setattr(gws, "general_work_root", lambda: None)
    monkeypatch.setattr(guard, "_armed", lambda *a: True)
    monkeypatch.setattr(guard, "_is_group_em_holder", lambda *a: False)
    for key in ("COORDINATOR_HOOK_NUDGE_EM_TURN_BUDGET_DISABLED", "COORDINATOR_HOOK_EM_PREFIRE_SURVEY_DISABLED",
                "CLAUDE_CODE_ENTRYPOINT"):
        monkeypatch.delenv(key, raising=False)
    return e


@pytest.mark.parametrize("skill", ["tidy-up", "coordinator:tidy-up"])
def test_loaded_none_skill_draws_neither_nag(env, skill):
    env.record("user", "do the thing")
    env.tool_use("Skill", {"skill": skill})
    env.past_budgets()
    assert env.nags() == (False, False)


@pytest.mark.parametrize(
    "opening",
    [
        "please run /tidy-up on this tree",
        "<command-message>tidy-up</command-message>\n<command-name>/tidy-up</command-name>",
    ],
)
def test_named_none_skill_draws_neither_nag(env, opening):
    env.record("user", opening)
    env.past_budgets()
    assert env.nags() == (False, False)


@pytest.mark.parametrize("skill", ["review-thing", "no-such-skill"])
@pytest.mark.parametrize("via", ["load", "prompt"])
def test_other_skills_draw_both_nags(env, skill, via):
    env.record("user", f"please run /{skill} now" if via == "prompt" else "do the thing")
    if via == "load":
        env.tool_use("Skill", {"skill": skill})
    env.past_budgets()
    assert env.nags() == (True, True)


def _asks_engine(text: str) -> bool:
    return "engine-ask" in text or "engine_ask" in text


@pytest.mark.parametrize("skill, stands_down", [("tidy-up", True), ("review-thing", False)])
@pytest.mark.parametrize("via", ["load", "prompt"])
def test_agent_dispatch_engine_ask_reminders(env, monkeypatch, tmp_path, skill, stands_down, via):
    monkeypatch.setattr(route, "_PREFIRE_SPAWNS", {})
    monkeypatch.setattr(once, "_sentinel_root", lambda: str(tmp_path / "once"))
    monkeypatch.setattr(dispatch_nag, "_pm_requested_direct_agents", lambda *a: False)
    env.record("user", f"please run /{skill} now" if via == "prompt" else "do the thing")
    if via == "load":
        env.tool_use("Skill", {"skill": skill})
    payload = {
        "session_id": SID, "transcript_path": str(env.transcript), "cwd": str(env.root), "tool_name": "Agent",
        "tool_input": {"subagent_type": "executor", "prompt": "implement the fix: edit src/a.py"},
    }
    for module in (route, dispatch_nag):
        assert _asks_engine(json.dumps(module.evaluate(payload))) is not stands_down


@pytest.mark.parametrize("skill, stands_down", [("tidy-up", True), ("review-thing", False)])
def test_stop_drafting_advisory(env, monkeypatch, tmp_path, skill, stands_down):
    monkeypatch.setattr(scoping, "_sentinel_path", lambda sid: tmp_path / "drafting-sentinel")
    env.record("user", f"please run /{skill} now")
    env.record("assistant", [{"type": "text", "text": "Research plan:\n1. read\n2. compare\n3. report\n"}])
    payload = {"session_id": SID, "transcript_path": str(env.transcript), "cwd": str(env.root)}
    out = stop_dispatch._research_drafting_stop_handler({"payload": payload})
    assert bool(out) is not stands_down


@pytest.mark.parametrize("skill, stands_down", [("tidy-up", True), ("review-thing", False)])
def test_plan_persisted_advisory(env, monkeypatch, skill, stands_down):
    (env.root / "docs" / "plans").mkdir(parents=True)
    monkeypatch.setattr(persistence, "persist_captured_plan",
                        lambda *a, **k: {"status": "idempotent", "path": "docs/plans/p.md"})
    env.record("user", f"please run /{skill} now")
    payload = {
        "session_id": SID, "transcript_path": str(env.transcript), "cwd": str(env.root),
        "tool_name": "ExitPlanMode", "tool_response": {"plan": "# P\n"}, "env": {"HOME": str(env.root.parent)},
    }
    out = json.dumps(persistence._handler({"payload": payload}))
    assert "docs/plans/p.md" in out
    assert _asks_engine(out) is not stands_down
