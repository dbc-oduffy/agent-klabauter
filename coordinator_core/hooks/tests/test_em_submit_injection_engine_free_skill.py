"""hooks.em_submit_injection stands down for a skill declaring `engine-role: none`."""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from coordinator_core.hooks import em_submit_injection as inj
from coordinator_core.ipc import get_op_handler
from coordinator_core.session import em_turn_count as etc
from coordinator_core.session import engine_route_state as ers

SID = "sess-skill-role-1"
NONE_PROMPT = "please run /consolidate-git now"
ORDINARY = "Add subtract(a, b) to calc.py"
PROBES = [("Read", {"file_path": "calc.py"}), ("Grep", {"pattern": "x"}), ("Bash", {"command": "ls"})]
_REPO = Path(__file__).resolve().parents[3]


def _plugin_root(tmp_path: Path) -> Path:
    root = tmp_path / "plugin"
    (root / "snippets").mkdir(parents=True)
    for name, role in (("consolidate-git", "none"), ("review-thing", "engine-ask")):
        skill = root / "skills" / name
        skill.mkdir(parents=True)
        (skill / "SKILL.md").write_text(f"---\nname: {name}\nengine-role: {role}\n---\nbody\n", encoding="utf-8")
    return root


class Env:
    def __init__(self, tmp_path: Path):
        self.root = tmp_path / "repo"
        (self.root / ".git").mkdir(parents=True)
        self.transcript = tmp_path / "t.jsonl"
        self.transcript.write_bytes(b"")
        self.state = tmp_path / "hub" / SID / "em-turns.json"

    @property
    def marker(self) -> Path:
        return self.state.parent / inj.MARKER_NAME

    def record(self, role: str, content) -> None:
        rec = {"type": role, "message": {"role": role, "content": content}}
        with open(self.transcript, "ab") as fh:
            fh.write(json.dumps(rec, separators=(",", ":")).encode() + b"\n")

    def payload(self, event: str, **extra) -> dict:
        p = {
            "session_id": SID, "cwd": str(self.root), "hook_event_name": event,
            "transcript_path": str(self.transcript),
        }
        p.update(extra)
        return p

    def prompt(self, text: str) -> dict:
        self.record("user", text)
        return run(self.payload("UserPromptSubmit", prompt=text))

    def tool(self, name: str, tool_input: dict) -> dict:
        return run(self.payload("PreToolUse", tool_name=name, tool_input=tool_input))

    def load_skill(self, name: str, *, deliver: bool) -> None:
        if deliver:
            assert self.tool("Skill", {"skill": name}) == {}
        self.record("assistant", [{"type": "tool_use", "id": "s1", "name": "Skill", "input": {"skill": name}}])


def run(params: dict) -> dict:
    return asyncio.run(get_op_handler("hooks.em_submit_injection")(params))


def advised(result: dict) -> bool:
    return "Pre-submit probe" in json.dumps(result)


@pytest.fixture
def env(tmp_path, monkeypatch):
    e = Env(tmp_path)
    monkeypatch.setenv("CLAUDE_PLUGIN_ROOT", str(_plugin_root(tmp_path)))
    monkeypatch.setattr(etc, "state_path", lambda root, sid: e.state)
    monkeypatch.setattr(ers, "session_route_phase", lambda *a, **k: ers.RoutePhase(ers.PHASE_UNFIRED))
    for key in ("COORDINATOR_AGENT_ROLE", "COORDINATOR_HOOK_EM_SUBMIT_INJECTION_DISABLED"):
        monkeypatch.delenv(key, raising=False)
    return e


@pytest.mark.parametrize(
    "prompt",
    [
        NONE_PROMPT,
        "/consolidate-git",
        "use coordinator:consolidate-git here",
        "<command-message>x</command-message>\n<command-name>/consolidate-git</command-name>",
    ],
)
@pytest.mark.parametrize("earlier_marker", [False, True])
def test_none_skill_prompt_silences_injection_and_probes(env, prompt, earlier_marker):
    if earlier_marker:
        assert env.prompt(ORDINARY) != {}
    assert env.prompt(prompt) == {}
    assert not env.marker.exists()
    for tool, tool_input in PROBES:
        assert env.tool(tool, tool_input) == {}


@pytest.mark.parametrize("deliver", [True, False])
@pytest.mark.parametrize("skill", ["consolidate-git", "coordinator:consolidate-git"])
def test_none_skill_load_silences_the_next_probe(env, deliver, skill):
    env.prompt(ORDINARY)
    env.load_skill(skill, deliver=deliver)
    for tool, tool_input in PROBES:
        assert env.tool(tool, tool_input) == {}


@pytest.mark.parametrize(
    "prompt",
    ["please run /review-thing now", "please run /no-such-skill now", "read docs/consolidate-git/notes.md"],
)
def test_other_prompts_are_injected_and_advised(env, prompt):
    assert "coordinator:engine-ask" in json.dumps(env.prompt(prompt))
    for tool, tool_input in PROBES:
        assert advised(env.tool(tool, tool_input))


@pytest.mark.parametrize("deliver", [True, False])
@pytest.mark.parametrize("skill", ["review-thing", "no-such-skill", "docs/consolidate-git"])
def test_other_skill_loads_are_still_advised(env, deliver, skill):
    env.prompt(ORDINARY)
    env.load_skill(skill, deliver=deliver)
    for tool, tool_input in PROBES:
        assert advised(env.tool(tool, tool_input))


def test_next_ordinary_prompt_is_injected_again(env):
    env.prompt(NONE_PROMPT)
    env.tool("Read", {})
    env.load_skill("consolidate-git", deliver=True)
    assert "coordinator:engine-ask" in json.dumps(env.prompt(ORDINARY))
    assert advised(env.tool("Read", {}))


def test_harness_block_naming_a_skill_keeps_the_marker(env):
    env.prompt(ORDINARY)
    run(env.payload("UserPromptSubmit", prompt="<task-notification>ran /consolidate-git</task-notification>"))
    assert env.marker.exists()


def test_subprocess_invoke_stands_down(tmp_path):
    e = Env(tmp_path)
    child = dict(os.environ, CLAUDE_PLUGIN_ROOT=str(_plugin_root(tmp_path)), PYTHONPATH=str(_REPO))
    for key in ("COORDINATOR_AGENT_ROLE", "COORDINATOR_HOOK_EM_SUBMIT_INJECTION_DISABLED"):
        child.pop(key, None)

    def invoke(prompt: str) -> str:
        payload = e.payload("UserPromptSubmit", prompt=prompt)
        done = subprocess.run(
            [sys.executable, "-m", "coordinator_core.invoke", "hooks.em_submit_injection", json.dumps(payload),
             "--repo", str(e.root)],
            cwd=_REPO, env=child, capture_output=True, text=True, timeout=60,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        assert done.returncode == 0, done.stderr
        return done.stdout

    assert "coordinator:engine-ask" in invoke(ORDINARY)
    assert "coordinator:engine-ask" not in invoke(NONE_PROMPT)
