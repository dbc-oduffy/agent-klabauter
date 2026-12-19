"""Process-time run budget for hooks.guard_brief_prescribed_method on Agent, Workflow and Bash payloads.

The host guard answers its neutral verdict when the whole shim run exceeds 0.5s of wall; this guard
must leave most of that to the other legs. Each payload runs in a fresh interpreter (a warm roster
memo would hide the cold cost) and is timed in CPU seconds, never wall.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
RUN_BUDGET_CPU_S = 0.1

_CHILD = """
import json, sys, time
from coordinator_core.hooks import guard_brief_prescribed_method as g
payload = json.loads(sys.argv[1])
start = time.process_time()
out = g.evaluate(payload)
print(json.dumps({"cpu": time.process_time() - start, "out": out}))
"""

_PAYLOADS = {
    "Agent": {"prompt": "fix the bug in foo", "description": "x"},
    "Workflow": {"script": "await agent('do thing')\nawait agent('x', {agentType: 'Explore'})"},
    "Bash": {"command": "ls"},
}


def _run(tool: str, cwd: Path) -> dict:
    payload = {"tool_name": tool, "tool_input": _PAYLOADS[tool], "cwd": str(cwd)}
    proc = subprocess.run(
        [sys.executable, "-c", _CHILD, json.dumps(payload)],
        cwd=REPO_ROOT,
        env={**os.environ, "PYTHONPATH": str(REPO_ROOT)},
        capture_output=True,
        text=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        timeout=60,
    )
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout.strip().splitlines()[-1])


@pytest.mark.parametrize("tool", sorted(_PAYLOADS))
def test_run_phase_process_time_under_budget(tool, tmp_path):
    best = min(_run(tool, tmp_path)["cpu"] for _ in range(3))
    assert best < RUN_BUDGET_CPU_S, f"{tool}: {best * 1000:.0f}ms CPU >= {RUN_BUDGET_CPU_S * 1000:.0f}ms"


def test_agent_payload_still_draws_the_type_advisory(tmp_path):
    out = _run("Agent", tmp_path)["out"]
    assert "all-tools dispatch" in out["hookSpecificOutput"]["additionalContext"]


def test_bash_payload_stays_silent(tmp_path):
    assert _run("Bash", tmp_path)["out"] == {}


@pytest.mark.skipif(not hasattr(yaml, "CSafeLoader"), reason="PyYAML built without libyaml")
def test_roster_resolve_never_builds_the_pure_python_loader(monkeypatch, tmp_path):
    from coordinator_core.hooks import block_unenumerated_agent_type as roster_mod

    root = tmp_path / "content"
    (root / "coordinator" / "agents").mkdir(parents=True)
    (root / "coordinator" / "agents" / "executor.md").write_text("---\nname: executor\n---\nbody\n", encoding="utf-8")
    (root / "coordinator" / "subagent-sandbox-policy.yaml").write_text(
        "report_sidecar:\n  - coordinator:executor\nreport_type_map: {}\ncontract_blocks: {}\ndispatch_tier: {}\n",
        encoding="utf-8",
    )

    def refuse(*_a, **_k):
        raise AssertionError("pure-Python yaml.SafeLoader built on the roster path")

    monkeypatch.setattr(yaml.SafeLoader, "__init__", refuse)
    roster_mod._FRONTMATTER_CACHE.clear()
    roster_mod._POLICY_ROSTER_CACHE.clear()
    roster, reason = roster_mod.resolve_roster(content_root=str(root), home=None)
    assert roster and "coordinator:executor" in roster, reason
