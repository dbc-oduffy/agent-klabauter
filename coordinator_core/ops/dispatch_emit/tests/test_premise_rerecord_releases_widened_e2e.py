"""engine_ask.submit refires a halted run: a widened premise holds the dependent row, and amending the plan
then re-recording the premise `yes` releases it within the same engine process."""

from __future__ import annotations

import asyncio
import json
import subprocess
from pathlib import Path

import pytest
import yaml

from coordinator_core import warp_live
from coordinator_core.testing import git_setup
from coordinator_core.hooks import submit_engine_ask as hook
from coordinator_core.ops import engine_ask_submit as op
from coordinator_core.ops.dispatch_emit import requirements_ledger as rl
from coordinator_core.ops.dispatch_emit import run_token
from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT, halted_record_message
from coordinator_core.ops.dispatch_emit.halt_resume_build import build
from coordinator_core.ops.dispatch_emit.halted_run import write_halt_marker
from coordinator_core.ops.plan_tasks_mutate import _handler as mutate_handler
from coordinator_core.ops.workflow_fire import authority
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.cadence, pytest.mark.spawns_process]

SESSION = "11111111-2222-3333-4444-555555555555"
TAG = "alpha"
SIZING_REL = f"state/sizings/2026-12-03-{TAG}.yaml"
PLAN_REL = f"docs/plans/2026-12-03-{TAG}.md"
HALTED_RUN = f"warp-2026-12-03-{TAG}-20261203T003011-aaaaaa"
ASK_ROOT = "ask-20261203T000100-bbbbbb"
ADDED = "the fix also needs the second leg the plan lacks"
_REGISTER = {
    "sources": [{"doc": "ask", "ref": "ask"}],
    "rows": [{"id": "R1", "source_text": "release a widened hold", "surface": "internal", "status": "open"}],
}
_PLAN = """---
title: alpha
created: 2026-12-03
---

# alpha

## Tasks

```yaml plan-tasks
- id: C1
  title: premise
  change_kind: doc-edit
  surface: some/C1.md
  writes: [some/C1.md]
  disposition: coded
  disposition_ref: abc1234
- id: C2
  title: fix %s
  change_kind: doc-edit
  surface: some/C2.md
  writes: [some/C2.md]
  depends_on:
    - chunk: C1
      gate_kind: epistemic-premise
```
"""


def _git(repo: Path, *argv: str) -> None:
    git_setup.run(["git", *argv], cwd=str(repo), check=True, capture_output=True, **no_console_creationflags())


def _repo(root: Path) -> Path:
    repo = root / "foreign"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "t@t.example")
    _git(repo, "config", "user.name", "t")
    (repo / PLAN_REL).parent.mkdir(parents=True)
    (repo / PLAN_REL).write_text(_PLAN % "once", encoding="utf-8", newline="\n")
    (repo / "some").mkdir()
    (repo / "some" / "C1.md").write_text("premise evidence\n", encoding="utf-8")
    doc = {
        "schema": "sizing-object", "name": "refire", "intent": "release a widened hold",
        "estimate": {"tshirt": "S", "provisional": True}, "route": "spec-dispatch", "detents": [],
        "fork": None, "xl_exit": None, "status": "sized", "plan": PLAN_REL,
        "premise": {"provenance": "not-applicable", "evidence": "fixture"},
        "deliverable_id": f"dlv-{TAG}-abc123", "interaction_mode": "pm",
        "exit_criterion": {"statement": "done", "accepted": {"pm_quote": "yes", "on": "2026-12-03", "mode": "pm"}},
        "requirement_register": _REGISTER,
    }
    (repo / SIZING_REL).parent.mkdir(parents=True, exist_ok=True)
    (repo / SIZING_REL).write_text(yaml.safe_dump(doc), encoding="utf-8", newline="\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "base")
    base = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=str(repo), check=True, capture_output=True, text=True, **no_console_creationflags()
    ).stdout.strip()
    rl.start(repo, HALTED_RUN)
    record = repo / RECORD_DIR_ROOT / HALTED_RUN
    write_halt_marker(
        record, halted="ledger-check", sizing_rel=SIZING_REL, plan_rel=PLAN_REL, blocking=("R1",), run_base_sha=base,
        blocking_items=[{"id": "R1", "remaining": [], "evidence": "e"}],
    )
    (record / "manifest.json").write_text(json.dumps({"rows": [{"id": "C2", "writes": ["some/C2.md"]}]}), encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", halted_record_message(HALTED_RUN, {"halted": "ledger-check", "plan": PLAN_REL}))
    rl.bind(repo, HALTED_RUN, SIZING_REL)
    run_token.mint(repo, ASK_ROOT, f"scratch/warp/{ASK_ROOT}.workflow.mjs", session_id=SESSION, sizing_rel=SIZING_REL)
    ask_record = repo / RECORD_DIR_ROOT / ASK_ROOT
    ask_record.mkdir(parents=True)
    (ask_record / "run-stage.json").write_text(json.dumps({"stage": "minted", "session_id": SESSION}), encoding="utf-8")
    (ask_record / "run.json").write_text(json.dumps({"sizing_rel": SIZING_REL, "continued_by": HALTED_RUN}), encoding="utf-8")
    return repo


@pytest.fixture
def repo(tmp_path, monkeypatch) -> Path:
    monkeypatch.setenv("COORDINATOR_SESSION_ID", SESSION)
    monkeypatch.setattr(authority, "caller_principal", lambda *a: authority.Principal(SESSION, "em", {}))
    monkeypatch.setattr(op, "_with_bound_identity", lambda params, root: {
        **params, "session_id": SESSION, "caller": "claude-em", "cwd": str(root)})
    monkeypatch.setattr(authority, "require_submission_em", lambda *a, **k: None)
    monkeypatch.setattr(hook, "_spawn_recompose", lambda root, run_id: False)
    monkeypatch.setattr(warp_live, "MINTED_RUNNER_GRACE_SECONDS", -1)
    return _repo(tmp_path)


def _record(repo: Path, verdict: str, **extra) -> None:
    params = {
        "verb": "premise-record", "plan_path": str(repo / PLAN_REL), "id": "C1", "verdict": verdict,
        "ref": "some/C1.md", **extra,
    }
    result = asyncio.run(mutate_handler(params, repo_root=repo / ".git"))
    assert result["exit_code"] == 0, result


def _submit(repo: Path) -> dict:
    return op._engine_ask_submit(
        {"sizing": SIZING_REL, "session_id": SESSION, "caller": "claude-em", "cwd": str(repo), "fire": False}, repo
    )


def _amend(repo: Path) -> None:
    (repo / PLAN_REL).write_text(_PLAN % "twice, covering the second leg", encoding="utf-8", newline="\n")


def test_amend_then_rerecord_yes_releases_the_widened_hold_in_the_same_process(repo) -> None:
    _record(repo, "widened", added_scope=ADDED)
    _amend(repo)
    record = build(repo, HALTED_RUN)
    assert "premise-widened" in json.dumps(record["gate_verdict"]), record

    held = _submit(repo)
    assert "premise-widened" in json.dumps(held), held

    _record(repo, "yes")

    released = _submit(repo)
    assert "premise-widened" not in json.dumps(released), released
    assert "refused" not in released, released
    assert released["run_id"] == HALTED_RUN


def test_a_widened_verdict_still_holds_on_a_second_refire(repo) -> None:
    _record(repo, "widened", added_scope=ADDED)
    _amend(repo)
    build(repo, HALTED_RUN)
    assert "premise-widened" in json.dumps(_submit(repo))
    assert "premise-widened" in json.dumps(_submit(repo))
