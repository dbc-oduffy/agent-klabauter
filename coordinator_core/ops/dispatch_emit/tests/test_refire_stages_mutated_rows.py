"""A refire of a halted run stages rows added to the spine after the halt, and still honours the halt's records."""

from __future__ import annotations

import asyncio
import json
import subprocess
from pathlib import Path

import pytest

from coordinator_core.ops import plan_tasks_mutate
from coordinator_core.testing import git_setup
from coordinator_core.ops.dispatch_emit import ask_gate, halted_run, kept_work, reply_sidecar, resume_snapshot, run_accept_partial, run_credit
from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT
from coordinator_core.ops.dispatch_emit.requirements_ledger import ENGINE_WIDEN_MARKER
from coordinator_core.ops.dispatch_emit.tests.test_ask_gate import REL, _put
from coordinator_core.ops.dispatch_emit.tests.test_ask_gate import repo as _bare_repo
from coordinator_core.win_portability import no_console_creationflags

pytestmark = pytest.mark.complete

PLAN_REL = "docs/plans/2026-10-01-refire-mutated.md"
RUN = "ask-20261001T000000-aaaaaa"
ORIGINAL = ("C1", "C2", "C3", "C4", "C5", "E1")


@pytest.fixture
def repo(_bare_repo, monkeypatch):
    for args in (["init", "-q", "-b", "main"], ["config", "user.email", "t@t.test"], ["config", "user.name", "t"]):
        git_setup.run(["git", *args], cwd=_bare_repo, capture_output=True, check=True, **no_console_creationflags())
    monkeypatch.setattr(ask_gate, "_bind_run", lambda *a, **k: None)
    return _bare_repo


def _row(rid: str, disposition: str = "open", extra: str = "", kind: str = "code-edit", where: str = "pkg") -> str:
    ext = "md" if kind == "doc-edit" else "py"
    return (
        f"- id: {rid}\n  title: T{rid}\n  disposition: {disposition}\n  change_kind: {kind}\n"
        f"  surface: {where}/{rid}.{ext}\n  writes:\n    - {where}/{rid}.{ext}\n{extra}"
    )


def _plan(repo: Path) -> None:
    rows = (
        _row("C1", "coded")
        + _row("C2")
        + _row("C3")
        + _row("C4")
        + _row("C5")
        + _row("E1", extra="  performer: em\n", kind="doc-edit", where="docs/x")
    )
    plan = repo / PLAN_REL
    plan.parent.mkdir(parents=True, exist_ok=True)
    plan.write_text(
        f"---\ntitle: Refire fixture\nstatus: executing\nsizing_object: {REL}\n---\n\n# Refire fixture\n\n"
        f"## Tasks\n\n```yaml plan-tasks\n{rows}```\n",
        encoding="utf-8",
        newline="\n",
    )


def _halted_run(repo: Path) -> Path:
    """The incident's halted run: manifest staging the original rows, kept C2, credited C3, accepted-partial C4."""
    _put(repo, tshirt="S", route="spec-dispatch", name="refire-mutated", plan=PLAN_REL)
    _plan(repo)
    record = repo / RECORD_DIR_ROOT / RUN
    halted_run.write_halt_marker(record, halted="commit", sizing_rel=REL, plan_rel=PLAN_REL)
    manifest = {"rows": [{"id": rid} for rid in ("C2", "C3", "C4", "C5")]}
    (record / "run.json").write_text(json.dumps({"sizing_rel": REL}), encoding="utf-8", newline="\n")
    (record / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8", newline="\n")
    kept = repo / "pkg" / "C2.py"
    kept.parent.mkdir(parents=True, exist_ok=True)
    kept.write_bytes(b"print('c2')\n")
    kept_work.write(record, kept_work.kept_chunks(repo, {"pkg/C2.py": "C2"}, {"pkg/C2.py": "halt-record-only"}), None)
    resume_snapshot.write(
        repo, RUN, PLAN_REL, ["C1"], ["C2", "C3", "C4", "C5", "E1"], kept=["C2"], kept_run=RUN, reasons={"C1": "disposition coded"}
    )
    run_credit.record(record, [{"chunk": "C3", "evidence": "landed elsewhere"}], "2026-10-01T00:00:00Z")
    run_accept_partial.record(record, [{"chunk": "C4", "reason": "good enough"}], "2026-10-01T00:00:00Z")
    return record


def _add_row(repo: Path, row_id: str, **extra) -> None:
    task = {
        "id": row_id, "title": f"Added {row_id}", "change_kind": "code-edit", "surface": f"pkg/{row_id}.py",
        "writes": [f"pkg/{row_id}.py"], "queue_scope": "project", "deferred": False, **extra,
    }
    out = asyncio.run(
        plan_tasks_mutate._handler(
            {"verb": "add-task", "plan_path": str(repo / PLAN_REL), "task": task}, repo_root=repo / ".git"
        )
    )
    assert out["exit_code"] == 0, out


def _refire(repo: Path) -> tuple[dict, list[str], list[str]]:
    reply = ask_gate._handler({"sizing_path": REL, "run_id": RUN}, repo_root=repo / ".git")
    assert reply["halt"] is None, reply
    manifest = reply_sidecar.read_reply(repo, reply["manifest_handle"])
    return reply, sorted(r["id"] for r in manifest["rows"]), sorted(o["id"] for o in manifest.get("owed", []))


def test_a_row_added_after_the_halt_is_staged(repo):
    _halted_run(repo)
    _add_row(repo, "C6")
    reply, staged, _ = _refire(repo)
    assert "C6" in reply["resume_rows"], reply
    assert "C6" in staged, staged


def test_an_engine_written_w_row_added_after_the_halt_is_staged(repo):
    _halted_run(repo)
    _add_row(repo, "W1", body=f"{ENGINE_WIDEN_MARKER}{RUN} to widen its footprint.\nRevise: x\n")
    reply, staged, _ = _refire(repo)
    assert "W1" in reply["resume_rows"], reply
    assert "W1" in staged, staged


def test_the_halts_credited_and_landed_rows_are_not_restaged(repo):
    _halted_run(repo)
    _add_row(repo, "C6")
    _, staged, _ = _refire(repo)
    assert "C3" not in staged and "C1" not in staged, staged
    assert "C5" in staged, staged


def test_the_halts_accepted_partial_row_is_not_restaged(repo):
    _halted_run(repo)
    _add_row(repo, "C6")
    _, staged, _ = _refire(repo)
    assert "C4" not in staged, staged


def test_the_kept_row_stays_listed_kept_after_the_add(repo):
    record = _halted_run(repo)
    _add_row(repo, "C6")
    sink: list = []
    ask_gate.gate(repo, REL, run_id=RUN, kept_sink=sink)
    assert sink == [(["C2"], RUN)], (sink, record)


def test_an_em_owed_row_is_still_reported_owed(repo):
    _halted_run(repo)
    _add_row(repo, "C6")
    _, staged, owed = _refire(repo)
    assert owed == ["E1"], (owed, staged)
    assert "E1" not in staged
