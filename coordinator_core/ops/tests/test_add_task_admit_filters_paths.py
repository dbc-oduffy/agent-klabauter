"""add-task with admit_run_id omits nonexistent, ask/EM-note-excluded and live-peer-held writes and requires a body."""

from __future__ import annotations

import asyncio
import json
import subprocess
from pathlib import Path

import coordinator_core.ops.plan_tasks_mutate  # noqa: F401 — fires @register_op
from coordinator_core.testing import git_setup
from coordinator_core.ops.dispatch_emit import in_run_widen
from coordinator_core.ops.plan_tasks_mutate import _handler
from coordinator_core.win_portability import no_console_creationflags

_RUN = "warp-test-run-2"
_PEER = "warp-peer-run-20261219T000000-abcdef"
_STALE = {
    "recorded-landed": "warp-peer-landed-20261219T000001-aaaaaa",
    "recorded-superseded": "warp-peer-superseded-20261219T000002-bbbbbb",
    "not-held": "warp-peer-notheld-20261219T000003-cccccc",
}
_PLAN = """\
---
title: "Test Plan"
status: draft
---

# Test Plan

## Tasks

```yaml plan-tasks
- id: C3
  title: Existing
  change_kind: script-edit
  surface: x/batch.py
  writes: [x/batch.py]
  register_rows: [R5]
  queue_scope: project
  deferred: false
  body: |
    Create batch.py.
```
"""


def _repo(tmp_path: Path, *, intent: str = "widen the batch", sizing: bool = True, files=("ok.py",)) -> tuple[Path, Path, Path]:
    repo = tmp_path / "repo"
    (repo / "docs" / "plans").mkdir(parents=True)
    for args in (["init", "-b", "main"], ["config", "user.email", "t@t.test"], ["config", "user.name", "t"]):
        git_setup.run(["git", *args], cwd=repo, capture_output=True, check=True, **no_console_creationflags())
    plan = repo / "docs" / "plans" / "p.md"
    plan.write_text(_PLAN, encoding="utf-8")
    rec = repo / "state" / "warp" / _RUN
    rec.mkdir(parents=True)
    if sizing:
        (rec / "run.json").write_text(json.dumps({"sizing_rel": "state/sizings/s.yaml"}), encoding="utf-8")
        (repo / "state" / "sizings").mkdir(parents=True)
        (repo / "state" / "sizings" / "s.yaml").write_text(f"intent: {json.dumps(intent)}\n", encoding="utf-8")
    for rel in files:
        (repo / rel).parent.mkdir(parents=True, exist_ok=True)
        (repo / rel).write_text("", encoding="utf-8")
    return repo, plan, rec


def _task(writes: list, **extra) -> dict:
    return {
        "id": "scope-1", "title": "Admit", "change_kind": "script-edit", "body": "Fix the gaps.",
        "surface": writes[0] if writes else "ok.py", "writes": writes, "queue_scope": "project", "deferred": False, **extra,
    }


def _add(repo: Path, plan: Path, task: dict) -> dict:
    params = {"verb": "add-task", "plan_path": str(plan), "task": task, "admit_run_id": _RUN}
    return asyncio.run(_handler(params, repo_root=repo / ".git"))


def test_each_drop_class_is_omitted_and_the_row_keeps_the_rest(tmp_path: Path, monkeypatch) -> None:
    from coordinator_core.ops.dispatch_emit import halted_record_commit as hrc

    repo, plan, rec = _repo(tmp_path, intent="Do not touch excluded/x.py.", files=("ok.py", "held.py", "excluded/x.py"))
    monkeypatch.setattr(hrc, "claimant_runs", lambda *_a, **_k: {"held.py": {_PEER: "executing"}})
    result = _add(repo, plan, _task(["ok.py", "missing.py", "held.py", "excluded/x.py"]))
    assert result["exit_code"] == 0 and result["applied"], result
    assert result["kept"] == ["ok.py"]
    assert result["dropped"] == {
        "nonexistent": ["missing.py"], "held": {"held.py": {_PEER: "executing"}}, "excluded": ["excluded/x.py"],
    }
    assert result["owners"] == {"held.py": {_PEER: "executing"}}
    assert in_run_widen.widened_paths(rec) == ["ok.py"]
    text = plan.read_text(encoding="utf-8")
    assert "writes:\n  - ok.py" in text and "missing.py" not in text.split("id: scope-1", 1)[1]


def test_live_em_note_exclusion_drops_and_a_retracted_note_does_not(tmp_path: Path) -> None:
    repo, plan, rec = _repo(tmp_path, files=("ok.py", "noted/z.py", "gone/q.py"))
    lines = [
        {"note": "Please exclude noted/z.py from this run.", "at": "2026-12-16T00:00:00Z"},
        {"note": "Do not touch gone/q.py.", "at": "2026-12-16T00:01:00Z"},
        {"retracts": "N2", "reason": "changed my mind", "at": "2026-12-16T00:02:00Z"},
    ]
    (rec / "notes.jsonl").write_text("\n".join(json.dumps(x) for x in lines) + "\n", encoding="utf-8")
    result = _add(repo, plan, _task(["ok.py", "noted/z.py", "gone/q.py"]))
    assert result["exit_code"] == 0, result
    assert result["kept"] == ["ok.py", "gone/q.py"]
    assert result["dropped"]["excluded"] == ["noted/z.py"]


def test_surface_becomes_the_first_kept_write(tmp_path: Path) -> None:
    repo, plan, _rec = _repo(tmp_path, files=("ok.py", "second.py"))
    result = _add(repo, plan, _task(["missing.py", "second.py", "ok.py"]))
    assert result["kept"] == ["second.py", "ok.py"]
    assert "surface: second.py" in plan.read_text(encoding="utf-8").split("id: scope-1", 1)[1]


def test_every_path_dropped_refuses_naming_each_reason_and_records_nothing(tmp_path: Path, monkeypatch) -> None:
    from coordinator_core.ops.dispatch_emit import halted_record_commit as hrc

    repo, plan, rec = _repo(tmp_path, intent="Do not touch excluded/x.py.", files=("held.py", "excluded/x.py"))
    monkeypatch.setattr(hrc, "claimant_runs", lambda *_a, **_k: {"held.py": {_PEER: "executing"}})
    before = plan.read_text(encoding="utf-8")
    result = _add(repo, plan, _task(["missing.py", "held.py", "excluded/x.py"]))
    assert result["exit_code"] != 0 and not result["applied"], result
    for needle in ("missing.py: nonexistent", "excluded/x.py: excluded", "held.py: claimed by a live run", _PEER):
        assert needle in result["error"], result["error"]
    assert result["owners"] == {"held.py": {_PEER: "executing"}}
    assert plan.read_text(encoding="utf-8") == before
    assert in_run_widen.widened_paths(rec) == []


def test_owners_name_only_runs_the_holder_truth_calls_held(tmp_path: Path, monkeypatch) -> None:
    from coordinator_core.ops.dispatch_emit import halted_record_commit as hrc
    from coordinator_core.ops.dispatch_emit import release_halted_path as rhp

    repo, plan, _rec = _repo(tmp_path, files=("ok.py", "held.py", "stale.py"))
    claim = {"held.py": {_PEER: "executing"}, "stale.py": {r: "executing" for r in _STALE.values()}}
    monkeypatch.setattr(hrc, "claimant_runs", lambda *_a, **_k: claim)
    reasons = {run: reason for reason, run in _STALE.items()}
    monkeypatch.setattr(rhp, "hold_reason", lambda _root, run, _path: reasons.get(run))
    result = _add(repo, plan, _task(["ok.py", "held.py", "stale.py"]))
    assert result["exit_code"] == 0 and result["applied"], result
    assert result["kept"] == ["ok.py", "stale.py"]
    assert result["owners"] == {"held.py": {_PEER: "executing"}}
    assert result["dropped"]["held"] == {"held.py": {_PEER: "executing"}}
    for run in _STALE.values():
        assert run not in json.dumps(result["owners"])


def test_body_is_required_for_an_admitted_row(tmp_path: Path) -> None:
    repo, plan, _rec = _repo(tmp_path)
    for body in (None, "", "   "):
        task = _task(["ok.py"])
        task.pop("body")
        if body is not None:
            task["body"] = body
        result = _add(repo, plan, task)
        assert result["exit_code"] != 0 and "an admitted row needs a body" in result["error"], result


def test_unreadable_or_missing_sizing_refuses_fail_closed(tmp_path: Path) -> None:
    repo, plan, _rec = _repo(tmp_path, sizing=False)
    result = _add(repo, plan, _task(["ok.py"]))
    assert result["exit_code"] != 0 and "records no sizing" in result["error"], result

    repo2, plan2, rec2 = _repo(tmp_path / "b")
    (repo2 / "state" / "sizings" / "s.yaml").unlink()
    result = _add(repo2, plan2, _task(["ok.py"]))
    assert result["exit_code"] != 0 and "unreadable" in result["error"], result


def test_a_non_admit_add_task_keeps_every_write_and_needs_no_body(tmp_path: Path) -> None:
    repo, plan, _rec = _repo(tmp_path)
    task = _task(["missing.py"])
    task.pop("body")
    params = {"verb": "add-task", "plan_path": str(plan), "task": task}
    result = asyncio.run(_handler(params, repo_root=repo / ".git"))
    assert result["exit_code"] == 0 and "kept" not in result, result
