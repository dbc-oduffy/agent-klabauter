"""A sizing emitted after a halted run (ledger-check halt plus an EM revise note) yields a runnable script, and an emit that died is named."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

from coordinator_core.ops.dispatch_emit import emit_failure, halted_run, minted_run, op
from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT, RUN_DIR_ROOT
from coordinator_core.ops.dispatch_emit.tests.test_ask_gate import REL, _put, repo  # noqa: F401
from coordinator_core.ops.dispatch_emit.tests.test_ask_gate_resume import PLAN_REL, _plan
from coordinator_core.ops.dispatch_emit.tests.test_ask_script_byte_headroom import _PLUGIN_ROOT

HALTED = "warp-2026-10-01-gate-20261208T115209-0339db"
PREMINT = "warp-2026-10-01-gate-20261208T131836-5161eb"
SESSION = "11111111-2222-3333-4444-555555555555"
NOTE = {"note": "EM ruling for C2: C2 may edit the file after C1 lands.", "at": "2026-12-08T12:04:53Z"}


def _halt_with_note(root: Path) -> None:
    (root / ".git").mkdir(exist_ok=True)  # holds the run token a start needs
    _put(root, tshirt="S", route="spec-dispatch")
    _plan(root, rows=[("C1", "coded"), ("C2", "open")])
    rd = root / RECORD_DIR_ROOT / HALTED
    halted_run.write_halt_marker(rd, halted="ledger-check", sizing_rel=REL, plan_rel=PLAN_REL, blocking=("R1",))
    (rd / "notes.jsonl").write_text(json.dumps(NOTE) + "\n", encoding="utf-8")


def _deferred_params(root: Path, **extra) -> dict:
    return {
        "ask": True, "sizing_path": REL, "target_root": str(root), "session_id": SESSION,
        "launcher_child": True, **extra,
    }


def _dead_pid() -> int:
    proc = subprocess.Popen([sys.executable, "-c", "pass"], creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    proc.wait()
    return proc.pid


def test_deferred_sizing_emit_after_a_halt_with_a_revise_note_starts_with_an_existing_script(repo):  # noqa: F811
    _halt_with_note(repo)
    reply = op._dispatch_emit(_deferred_params(repo), repo)
    assert reply.get("error") is None, reply
    run_id = reply["run_id"]
    started = minted_run.start_args(repo, run_id, wait=False)
    assert started["ok"] is True, started
    assert (repo / started["script_path"]).is_file()


def test_premint_sizing_emit_after_a_halt_with_a_revise_note_starts_with_an_existing_script(repo):  # noqa: F811
    _halt_with_note(repo)
    reply = op._dispatch_emit(_deferred_params(repo, preminted_run_id=PREMINT), repo)
    started = minted_run.start_args(repo, reply["run_id"], wait=False)
    assert started["ok"] is True and (repo / started["script_path"]).is_file(), started


def test_start_after_the_emit_process_died_names_it_and_logs_it(repo):  # noqa: F811
    _halt_with_note(repo)
    (repo / ".git").mkdir(exist_ok=True)
    record = minted_run._emit_record_path(repo, PREMINT)
    record.parent.mkdir(parents=True, exist_ok=True)
    record.write_text(json.dumps({"pid": _dead_pid(), "tid": 1, "run_id": PREMINT, "token": "t"}), encoding="utf-8")
    assert not (repo / RUN_DIR_ROOT / f"{PREMINT}.workflow.mjs").exists()
    out = minted_run.start_args(repo, PREMINT, wait=True, mint=False)
    assert out["ok"] is False
    assert out["refusal"].startswith("emit-failed:") and "ended without writing its script" in out["refusal"], out
    assert "script-missing" not in out["refusal"]
    log = (repo / emit_failure.REFUSAL_LOG_REL).read_text(encoding="utf-8").splitlines()
    assert [json.loads(line)["run_id"] for line in log] == [PREMINT]
    again = minted_run.start_args(repo, PREMINT, wait=False, mint=False)
    assert again["refusal"] == out["refusal"]


def test_a_live_emit_holder_still_answers_pending_not_failed(repo):  # noqa: F811
    _halt_with_note(repo)
    (repo / ".git").mkdir(exist_ok=True)
    record = minted_run._emit_record_path(repo, PREMINT)
    record.parent.mkdir(parents=True, exist_ok=True)
    record.write_text(json.dumps({"pid": os.getpid(), "tid": 1, "run_id": PREMINT, "token": "t"}), encoding="utf-8")
    out = minted_run.start_args(repo, PREMINT, wait=True, mint=False)
    assert out["status"] == minted_run.STATUS_EMIT_PENDING
    assert emit_failure.read(repo, PREMINT) is None


_REPO = Path(__file__).resolve().parents[4]
_REAL_HALTED = "warp-2026-12-08-grind-co-file-rows-one-leg-9929be-20261208T115209-0339db"
_REAL_PREMINT = "warp-2026-12-08-grind-co-file-rows-one-leg-9929be-20261208T131836-5161eb"
_REAL_SIZING = "state/sizings/2026-12/2026-12-08-grind-co-file-rows-one-leg-9929be.yaml"
_REAL_FILES = (
    _REAL_SIZING,
    "docs/plans/2026-12/2026-12-08-hnd-grind-co-file-rows-one-leg-ea1976.md",
    "state/handoffs/2026-12/2026-12-08-grind-co-file-rows-one-leg-9929be.md",
)
_REAL_RECORD_FILES = {
    "halted.json": r'''{
  "status": "resumed",
  "halted": "ledger-check",
  "sizing_rel": "state/sizings/2026-12/2026-12-08-grind-co-file-rows-one-leg-9929be.yaml",
  "plan": "docs/plans/2026-12/2026-12-08-hnd-grind-co-file-rows-one-leg-ea1976.md",
  "blocking": [
    "R1"
  ],
  "blocking_items": [
    {
      "id": "R1",
      "remaining": [
        "re-pin GOLDEN_BYTES/GOLDEN_SHA256 in test_compose_cold_cpu_golden.py to the regenerated composition so tests covering touched files pass",
        "land_run.py was not changed; record write rides existing grind_bookkeep path (proven by new test)"
      ],
      "evidence": "overlap-deferred and RECORD_FROM_TRANSCRIPT_FLAG counts are 0 and 487 scoped tests pass, but test_compose_cold_cpu_golden pins a stale composed size (411486 vs 410989) and fails 3 tests."
    }
  ],
  "reason": "R1 \"fix, don't file.\": evidence checked: evidence overlap-deferred and RECORD_FROM_TRANSCRIPT_FLAG counts are 0 and 487 scoped tests pass, but test_compose_cold_cpu_golden pins a stale composed size (411486 vs 410989) and fails 3 tests.; remaining gap: re-pin GOLDEN_BYTES/GOLDEN_SHA256 in test_compose_cold_cpu_golden.py to the regenerated composition so tests covering touched files pass | land_run.py was not changed; record write rides existing grind_bookkeep path (proven by new test)",
  "next_action": {
    "kind": "refire",
    "op": "engine-ask",
    "call": "Workflow({name: \"coordinator:engine-ask\", args: {\"sizing\": \"state/sizings/2026-12/2026-12-08-grind-co-file-rows-one-leg-9929be.yaml\"}})",
    "resume": {
      "run_id": "warp-2026-12-08-grind-co-file-rows-one-leg-9929be-20261208T115209-0339db",
      "sizing": "state/sizings/2026-12/2026-12-08-grind-co-file-rows-one-leg-9929be.yaml",
      "halted": "ledger-check",
      "stage": {
        "kept": "state/warp/warp-2026-12-08-grind-co-file-rows-one-leg-9929be-20261208T115209-0339db/kept.json",
        "chunks": [
          "C2"
        ],
        "plan_gate": false
      }
    },
    "input": null,
    "detail": "Ledger rows R1 block the commit. Run coordinator-invoke workflow.revise with run_id warp-2026-12-08-grind-co-file-rows-one-leg-9929be-20261208T115209-0339db with out_of_scope: [R1] for the rows ruled out; `verbatim` carries the PM words ruling them out, recorded as the ruling and adding no row. The resume continues at the ledger check. If the halt commit landed every row, close it after the revise: dispatch.record_halted_run_landed {run_id: warp-2026-12-08-grind-co-file-rows-one-leg-9929be-20261208T115209-0339db, sha: <the halt commit>}. Resume the same sizing: it executes the remaining work of the rows it keeps, briefed with the revise notes, and work committed at or before the halt meets a row when the verdict met_by names that commit.",
    "em_rule": "The engine is an affordance, not a mandate: it earns use by being the pleasanter path, and hand work stays legitimate. After a halt, a refire or workflow.revise resumes the run with the work already done kept. Landing this run's withheld paths by hand commit is also fine: a halted run holds nothing. Land a withheld path's `blob` from the run record's withheld-own-delta.json (HEAD plus only this run's LF change); the raw worktree or kept.json blob can carry a peer's hunks and CRLF.",
    "applied": [
      "re-arm ledger-check halt of run warp-2026-12-08-grind-co-file-rows-one-leg-9929be-20261208T115209-0339db as a full pass"
    ],
    "refused": []
  },
  "run_base_sha": "2ee10b971ed4c4f55194e8da22fd8b9e5992f4d2",
  "resume_command": "coordinator-invoke dispatch.resume_paused '{\"run_id\":\"warp-2026-12-08-grind-co-file-rows-one-leg-9929be-20261208T115209-0339db\"}'",
  "engine_sha": "623a947518df97deb62d9b74287d111f48289f6e",
  "test_leg": {
    "measured_at": "2026-12-08T13:02:10.450987+00:00",
    "head_sha": "12f709414457cfc82497cacf3622049733cce927",
    "current_head": "da9d2d0390e7745804b544dcbeed34d9f3d732ec",
    "stale": true
  },
  "run_artifacts": {
    "withheld": {
      "coordinator_core/backlog_grind_assemble/grind_rows.py": "evicted-parked",
      "coordinator_core/ops/dispatch_emit/grind_compose.py": "evicted-parked",
      "coordinator_core/ops/dispatch_emit/grind_stages.py": "evicted-parked",
      "coordinator_core/ops/dispatch_emit/tests/fixtures/grind-fixture.golden.mjs": "evicted-parked",
      "coordinator_core/ops/dispatch_emit/tests/test_grind_co_file_rows_one_commit.py": "evicted-parked",
      "coordinator_core/ops/dispatch_emit/tests/test_grind_compose.py": "evicted-parked",
      "coordinator_core/ops/dispatch_emit/tests/test_grind_drain_record_by_file.py": "evicted-parked",
      "coordinator_core/ops/dispatch_emit/tests/test_grind_stages.py": "evicted-parked"
    }
  },
  "revised_at": "2026-12-08T13:18:34Z",
  "revised_consumed_at": "2026-12-08T13:12:56Z"
}
''',
    "notes.jsonl": r'''{"note": "EM ruling for C2 (option a): C2 may edit coordinator_core/ops/dispatch_emit/grind_compose.py after C1 and C3 land. Add a run_record field to the grind result, and a post-run path that writes the grind run record from the result (no transcript scraping; drop RECORD_FROM_TRANSCRIPT_FLAG). Engine friction to fix in the same run if cheap: a dependent whose job is to clear its parent's gate-blocker must not be held behind that parent's PARTIAL.", "at": "2026-12-08T12:04:53Z"}
{"note": "J1: Not deferred. R1 ('fix, don't file.') is honoured in full: rows C1, C2 and C3 are implemented in the working tree (co-file rows share one fix leg, run_record is written without transcript scraping, and the golden is regenerated), with 506 tests passing. Nothing in the plan files or defers R1. The prep gate's RULINGS hit is a false positive, most likely on the word 'file' in 'declared files' or 'co-file'. Proceed to review and commit.", "at": "2026-12-08T13:18:33Z"}
''',
}


def _seed_real_0339db(root: Path) -> None:
    """The recorded 0339db halt, its EM revise note, and the sizing/plan/baton it bound, copied byte for byte; the run record is inlined because the clean mirror excludes state/warp."""
    (root / ".git").mkdir(exist_ok=True)
    for rel in _REAL_FILES:
        src = _REPO / rel
        assert src.is_file(), f"recorded artifact missing: {rel}"
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_bytes(src.read_bytes())
    rd = root / RECORD_DIR_ROOT / _REAL_HALTED
    rd.mkdir(parents=True, exist_ok=True)
    for name, text in _REAL_RECORD_FILES.items():
        (rd / name).write_bytes(text.encode("utf-8"))


def _real_params(root: Path, **extra) -> dict:
    return {
        "ask": True, "sizing_path": _REAL_SIZING, "target_root": str(root), "session_id": SESSION,
        "launcher_child": True, **extra,
    }


def _production_compose(monkeypatch) -> None:
    from coordinator_core.ops.dispatch_emit import emit
    assert _PLUGIN_ROOT, "plugin root did not resolve; plan-blitz.mjs is unreachable"
    monkeypatch.setenv("CLAUDE_PLUGIN_ROOT", _PLUGIN_ROOT)
    monkeypatch.setattr(emit, "_WORKFLOW_SCRIPT_BYTE_CAP", 10**9)


def test_deferred_emit_over_the_recorded_0339db_halt_writes_a_startable_script(repo, monkeypatch):  # noqa: F811
    _production_compose(monkeypatch)
    _seed_real_0339db(repo)
    for params in (_real_params(repo), _real_params(repo, preminted_run_id=_REAL_PREMINT)):
        reply = op._dispatch_emit(params, repo)
        assert reply.get("error") is None, reply
        started = minted_run.start_args(repo, reply["run_id"], wait=False)
        assert started["ok"] is True and (repo / started["script_path"]).is_file(), started


def test_start_after_the_emit_of_the_recorded_0339db_sizing_died_names_it(repo):  # noqa: F811
    _seed_real_0339db(repo)
    record = minted_run._emit_record_path(repo, _REAL_PREMINT)
    record.parent.mkdir(parents=True, exist_ok=True)
    record.write_text(json.dumps({"pid": _dead_pid(), "tid": 1, "run_id": _REAL_PREMINT, "token": "t"}), encoding="utf-8")
    assert not (repo / RUN_DIR_ROOT / f"{_REAL_PREMINT}.workflow.mjs").exists()
    out = minted_run.start_args(repo, _REAL_PREMINT, wait=True, mint=False)
    assert out["ok"] is False and out["refusal"].startswith("emit-failed:"), out
    assert "script-missing" not in out["refusal"]
    assert _REAL_PREMINT in (repo / emit_failure.REFUSAL_LOG_REL).read_text(encoding="utf-8")
