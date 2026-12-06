"""Live-path proof: a Grok stage at HTTP 402 completes on claude, marks Grok unavailable, and later stages route away.

Drives the real `python -m coordinator_core.ops.dispatch_emit.family_invoke` entry with a stub `grok` binary
that prints a 402 and exits 1, under a tmp COORDINATOR_SETTINGS_HOME; then stages and composes the next ask and
executes the emitted `_familyRun` in node on the real invoker result."""
from __future__ import annotations

import json
import os
import shutil
import stat
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from coordinator_core.ops.dispatch_emit import ask_compose, family_availability, family_invoke_record
from coordinator_core.ops.dispatch_emit.ask_stage import stage
from coordinator_core.ops.dispatch_emit.tests.conftest import REVIEW_KW, write_run_scripts

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

_NODE = shutil.which("node")
_RUN = "r1"
_PLAN_REL = "docs/plans/2026-11-01-grok-402.md"
_SIZING_REL = "state/sizings/2026-11-01-xs-grok-402.yaml"
_RUNNER = "coordinator:family-stage-runner"
_EXECUTOR = "coordinator:executor"
_PLAN = """---
deliverable_id: dlv-grok-402-abc123
---
# Grok 402 fixture

## Problem

One write row routed to grok.

## Tasks

```yaml plan-tasks
- id: C1
  title: first
  change_kind: code-edit
  surface: pkg/a.py
  writes:
    - pkg/a.py
```
"""

_posix_only = pytest.mark.skipif(sys.platform == "win32", reason="the stub grok is a POSIX script; a native grok.exe is needed on win32")


@pytest.fixture
def world(tmp_path: Path, monkeypatch) -> dict:
    repo = tmp_path / "repo"
    (repo / "docs" / "plans").mkdir(parents=True)
    (repo / "state" / "sizings").mkdir(parents=True)
    (repo / "pkg").mkdir()
    (repo / "pkg" / "a.py").write_text("old\n", encoding="utf-8")
    (repo / "brief.md").write_text("do it", encoding="utf-8")
    write_run_scripts(repo, _RUN, "x1run")
    home = tmp_path / "settings-home"
    home.mkdir()
    stub = tmp_path / "bin" / "grok"
    stub.parent.mkdir()
    stub.write_text(
        f"#!{sys.executable}\nimport sys\nsys.stderr.write('Error: HTTP 402 payment required\\n')\nsys.exit(1)\n",
        encoding="utf-8",
    )
    stub.chmod(stub.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(home))
    monkeypatch.setenv("COORDINATOR_SESSION_ID", "env-sid")
    return {"repo": repo, "home": home, "stub": stub}


def _invoke_cli(world: dict) -> dict:
    env = {**os.environ, "COORDINATOR_GROK_CLI": str(world["stub"])}
    proc = subprocess.run(
        [sys.executable, "-m", family_invoke_record.INVOKE_MODULE, "--root", str(world["repo"]), "--run-id", _RUN,
         "--row", "C1", "--family", "grok", "--stage", "write", "--prompt", "brief.md", "--writes", "pkg/a.py"],
        capture_output=True, text=True, timeout=120, env=env, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    assert proc.returncode == 1, proc.stderr
    return json.loads(proc.stdout.strip().splitlines()[-1])


def _stage(repo: Path):
    (repo / _PLAN_REL).write_text(_PLAN, encoding="utf-8", newline="\n")
    sizing = {"intent": "Fix", "exit_criterion": {"statement": "ok"}, "deliverable_id": "dlv-xs-abc123", "family": "grok"}
    (repo / _SIZING_REL).write_text(yaml.safe_dump(sizing), encoding="utf-8", newline="\n")
    m = stage(repo, run_id=_RUN, plan_rel=_PLAN_REL, commit_sizing_rel=_SIZING_REL, family_report={})
    return {r.id: r for r in m.rows}


def _family_script(monkeypatch) -> str:
    monkeypatch.setattr(ask_compose, "load_sizing", lambda root, rel: {"stage_families": {"review": "codex"}})
    return ask_compose.compose_ask_script(
        repo_root="REPO", prompt=None, sizing_rel="sizing.yaml", run_id=_RUN, session_id=None,
        wrap_stage=lambda text: ("  async function planBlitz(args) {\n    return { ready: [] };\n  }", ["Size", "Plan"]),
        plan_blitz_text="stub", **REVIEW_KW,
    )


def _run_family_in_node(script: str, tmp_path: Path, row: dict, family_reply: dict, fallback_reply: str) -> tuple[str, dict, dict]:
    body = script[script.index("  const _FAMILY_RESULT_SCHEMA = ") : script.index("\n  }\n", script.index("  async function _familyRun(r) {")) + 4]
    prog = (
        "const _rowPrompt = () => 'P'; const log = () => {}; const _famOk = {}; let _halted = null; const _runId = 'r';\n"
        f"const _replies = [{json.dumps(family_reply)}, {json.dumps(fallback_reply)}]; let _n = 0;\n"
        "async function agent() { return _replies[_n++]; }\n"
        f"{body}\n_familyRun({json.dumps(row)}).then((r) => console.log(JSON.stringify({{ head: r, calls: _n, halted: _halted }})));\n"
    )
    path = tmp_path / "family.js"
    path.write_text(prog, encoding="utf-8")
    out = json.loads(subprocess.run(
        [_NODE, str(path)], capture_output=True, text=True, timeout=30, check=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    ).stdout.strip())
    head = out["head"]
    rec = json.loads(head[head.index(" {") + 1 :])
    return head, rec, out


@_posix_only
@pytest.mark.skipif(_NODE is None, reason="node not installed")
def test_a_grok_402_through_the_real_invoker_completes_on_claude_and_routes_later_stages_away(world, monkeypatch, tmp_path):
    assert not family_availability.is_unavailable("grok")
    assert _stage(world["repo"])["C1"].agent_type == _RUNNER

    result = _invoke_cli(world)
    assert result["family"] == "grok" and result["family_authored"] is False and result["verdict"] == "FAILED"
    assert result["cli_failure"]["kind"] == "payment" and "402" in result["cli_failure"]["stderr_line"]

    marker = json.loads((world["home"] / family_availability.MARKER_NAME).read_text(encoding="utf-8"))
    assert set(marker) == {"grok"} and "402" in marker["grok"]["reason"]
    assert family_availability.is_unavailable("grok")

    row = _stage(world["repo"])["C1"]
    assert row.agent_type == _EXECUTOR and row.family == "" and row.fallback_brief_path == ""

    fam_row = {"id": "C1", "family": "grok", "stage_role": "write", "writes": ["pkg/a.py"], "fallback_brief_path": "b.md",
               "agent_type": _RUNNER, "fallback_agent_type": _EXECUTOR, "model": "m"}
    head, rec, out = _run_family_in_node(_family_script(monkeypatch), tmp_path, fam_row, result, "DONE: C1\nStatus: DONE")
    assert head.startswith("DONE: C1 via claude fallback after grok FAILED")
    assert out["calls"] == 2 and out["halted"] is None
    assert [a["family"] for a in rec["attempts"]] == ["grok", "claude"] and rec["attempts"][1]["verdict"] == "OK"
    assert rec["attempts"][0]["cli_failure"]["kind"] == "payment"


@_posix_only
@pytest.mark.skipif(_NODE is None, reason="node not installed")
def test_a_non_payment_grok_failure_marks_nothing_and_still_halts_a_write_row(world, monkeypatch, tmp_path):
    world["stub"].write_text(
        f"#!{sys.executable}\nimport sys\nsys.stderr.write('boom\\n')\nsys.exit(1)\n", encoding="utf-8"
    )
    result = _invoke_cli(world)
    assert result["cli_failure"]["kind"] == "exit"
    assert not (world["home"] / family_availability.MARKER_NAME).exists()
    assert _stage(world["repo"])["C1"].agent_type == _RUNNER

    fam_row = {"id": "C1", "family": "grok", "stage_role": "write", "writes": ["pkg/a.py"], "fallback_brief_path": "b.md",
               "agent_type": _RUNNER, "fallback_agent_type": _EXECUTOR, "model": "m"}
    head, _, out = _run_family_in_node(_family_script(monkeypatch), tmp_path, fam_row, result, "DONE: C1")
    assert head.startswith("BLOCKED: C1 via grok") and out["calls"] == 1 and out["halted"] is not None
