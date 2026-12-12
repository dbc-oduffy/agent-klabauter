"""A refire of a dependents_unstarted halt whose holders are unchanged is refused at the gate, before any agent runs."""

from __future__ import annotations

import json
import time

import pytest
import yaml

from coordinator_core.ops.dispatch_emit import ask_gate, refire_noop
from coordinator_core.ops.dispatch_emit.ask_contract import (
    HALT_DEPENDENTS_UNSTARTED,
    HALT_REFUSAL,
    HOLDER_FINGERPRINT_FIELD,
    RECORD_DIR_ROOT,
    holder_fingerprint,
)
from coordinator_core.ops.dispatch_emit.halted_run import write_halt_marker
from coordinator_core.ops.dispatch_emit.tests.test_ask_gate import ACCEPTED, REL, _put, repo  # noqa: F401
from coordinator_core.ops.dispatch_emit.tests.test_ask_gate_resume import PLAN_REL
from coordinator_core.ops.dispatch_emit.tests.test_refire_after_ledger_halt_resumes_incident import _git
from coordinator_core.ops.plan_tasks_mutate import EM_DISCHARGE_KEY, evidence_sidecar_path

_ROWS = """- id: C4
  title: hair match
  change_kind: code-edit
  surface: pkg/a.py
  writes: [pkg/a.py]
  agent_type: coordinator:executor
  acceptance: "code lands. EM slot run: `pwsh scripts/run-slot.ps1 -Case hairmatch` reports PASS."
  body: |
    Build it.
- id: C3
  title: consumer
  change_kind: code-edit
  surface: pkg/b.py
  writes: [pkg/b.py]
  agent_type: coordinator:executor
  acceptance: "tests pass."
  body: |
    Consume it.
"""
_PLAN = f"---\ntitle: p\n---\n\n# p\n\n## Tasks\n\n```yaml plan-tasks\n{_ROWS}```\n"
_C4 = yaml.safe_load(_ROWS)[0]


def _run_id(age_seconds: int = 0) -> str:
    stamp = time.strftime("%Y%m%dT%H%M%S", time.gmtime(time.time() - age_seconds))
    return f"ask-{stamp}-abc123"


def _halt(repo, run_id, fingerprints=None, kind=HALT_DEPENDENTS_UNSTARTED):  # noqa: F811
    (repo / PLAN_REL).parent.mkdir(parents=True, exist_ok=True)
    (repo / PLAN_REL).write_text(_PLAN, encoding="utf-8", newline="\n")
    record = repo / RECORD_DIR_ROOT / run_id
    write_halt_marker(record, halted=kind, sizing_rel=REL, plan_rel=PLAN_REL)
    marker = record / "halted.json"
    body = json.loads(marker.read_text(encoding="utf-8"))
    fps = {"C4": holder_fingerprint(_C4, None, None)} if fingerprints is None else fingerprints
    if fps:
        body[HOLDER_FINGERPRINT_FIELD] = fps
    marker.write_text(json.dumps(body), encoding="utf-8")


def _discharge(repo):  # noqa: F811
    evidence_sidecar_path(repo / PLAN_REL).write_text(
        yaml.safe_dump({EM_DISCHARGE_KEY: {"C4": {"recorded_at": "2026-12-02T00:00:00Z", "text": "slot run PASS", "commit": "a" * 40}}}),
        encoding="utf-8",
    )


def test_unchanged_holder_is_refused_naming_the_owed_act(repo):  # noqa: F811
    run_id = _run_id()
    _halt(repo, run_id)

    reason = refire_noop.unchanged_holder_reason(repo, run_id)

    assert reason is not None and "\n" not in reason
    assert "pwsh scripts/run-slot.ps1 -Case hairmatch" in reason and "em-discharge C4" in reason


def test_em_discharge_of_the_holder_admits(repo):  # noqa: F811
    run_id = _run_id()
    _halt(repo, run_id)
    _discharge(repo)

    assert refire_noop.unchanged_holder_reason(repo, run_id) is None


_DEP_ROWS = """- id: G
  title: slot run
  change_kind: verification
  surface: pkg/g.py
  em_run: true
  body: |
    EM runs it.
- id: C17
  title: holder
  change_kind: code-edit
  surface: pkg/a.py
  writes: [pkg/a.py]
  agent_type: coordinator:executor
  depends_on:
    - chunk: G
      gate_kind: output-consumption-runtime
  acceptance: "tests pass."
  body: |
    Build it.
"""
_DEP_PLAN = f"---\ntitle: p\n---\n\n# p\n\n## Tasks\n\n```yaml plan-tasks\n{_DEP_ROWS}```\n"
_C17 = yaml.safe_load(_DEP_ROWS)[1]


def _halt_on_dependency(repo, run_id):  # noqa: F811
    _halt(repo, run_id, fingerprints={"C17": holder_fingerprint(_C17, None, None)})
    (repo / PLAN_REL).write_text(_DEP_PLAN, encoding="utf-8", newline="\n")


def _append_evidence(repo, row_id):  # noqa: F811
    evidence_sidecar_path(repo / PLAN_REL).write_text(
        yaml.safe_dump({"rows": {row_id: [{"recorded_at": "2026-12-11T10:00:00Z", "text": "22/22 pass"}]}}),
        encoding="utf-8",
    )


def test_evidence_on_the_holders_own_em_leg_admits(repo):  # noqa: F811
    run_id = _run_id()
    _halt(repo, run_id)
    _append_evidence(repo, "C4")

    assert refire_noop.unchanged_holder_reason(repo, run_id) is None


def test_holder_whose_em_leg_dependency_has_evidence_is_admitted(repo):  # noqa: F811
    run_id = _run_id()
    _halt_on_dependency(repo, run_id)
    _append_evidence(repo, "G")

    assert refire_noop.unchanged_holder_reason(repo, run_id) is None


def test_holder_whose_em_leg_dependency_has_no_evidence_is_still_refused(repo):  # noqa: F811
    run_id = _run_id()
    _halt_on_dependency(repo, run_id)

    assert refire_noop.unchanged_holder_reason(repo, run_id) is not None


def test_evidence_on_a_non_em_row_does_not_admit(repo):  # noqa: F811
    run_id = _run_id()
    _halt_on_dependency(repo, run_id)
    _append_evidence(repo, "C17")

    assert refire_noop.unchanged_holder_reason(repo, run_id) is not None


def test_changed_writes_admit(repo):  # noqa: F811
    run_id = _run_id()
    _halt(repo, run_id)
    (repo / PLAN_REL).write_text(_PLAN.replace("writes: [pkg/a.py]", "writes: [pkg/a.py, pkg/c.py]"), encoding="utf-8")

    assert refire_noop.unchanged_holder_reason(repo, run_id) is None


@pytest.mark.parametrize("fps", [{}, {"C9": "0" * 64}])
def test_no_fingerprint_or_a_vanished_holder_admits(repo, fps):  # noqa: F811
    run_id = _run_id()
    _halt(repo, run_id, fingerprints=fps)

    assert refire_noop.unchanged_holder_reason(repo, run_id) is None


def test_other_halt_kind_admits(repo):  # noqa: F811
    run_id = _run_id()
    _halt(repo, run_id, kind="refusal")

    assert refire_noop.unchanged_holder_reason(repo, run_id) is None


def test_stale_hold_is_never_refused(repo):  # noqa: F811
    run_id = _run_id(age_seconds=3 * 3600)
    _halt(repo, run_id)

    assert refire_noop.unchanged_holder_reason(repo, run_id) is None


def test_gate_refuses_unchanged_holder_refire_before_the_pass_then_admits_after_discharge(repo):  # noqa: F811
    _put(repo, tshirt="S", route="spec-dispatch", accepted=ACCEPTED, plan=PLAN_REL)
    run_id = _run_id()
    _halt(repo, run_id)
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "t@t.example")
    _git(repo, "config", "user.name", "t")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "base")
    refire = _run_id(age_seconds=-5).replace("abc123", "def456")

    out = ask_gate._handler({"sizing_path": REL, "run_id": refire}, repo)

    assert out["halt"]["kind"] == HALT_REFUSAL, out
    assert "em-discharge C4" in out["halt"]["reason"]
    assert "manifest_handle" not in out

    _discharge(repo)
    again = ask_gate._handler({"sizing_path": REL, "run_id": refire}, repo)

    assert "em-discharge C4" not in (again.get("halt") or {}).get("reason", ""), again
