"""dispatch.ask_gate halts a ledger refire that can only re-halt identically, before any agent runs;
a refire whose lineage halted twice on the same reason arms a fixer leg or an owner route instead."""

from __future__ import annotations

import json

import pytest

from coordinator_core.ops.dispatch_emit import ask_gate
from coordinator_core.ops.dispatch_emit import requirements_ledger as rl
from coordinator_core.ops.dispatch_emit.ask_contract import (
    HALT_REFUSAL,
    RECORD_DIR_ROOT,
    RESUME_LEDGER_LEG_FIELD,
    halted_record_message,
)
from coordinator_core.ops.dispatch_emit.halted_run import write_halt_marker
from coordinator_core.ops.dispatch_emit.tests.test_ask_gate_resume import PLAN_REL
from coordinator_core.ops.dispatch_emit.tests.test_refire_after_ledger_halt_executes_unmet_rows_incident import (
    HALTED_RUN,
)
from coordinator_core.ops.dispatch_emit.tests.test_refire_after_ledger_halt_resumes_incident import _git
from coordinator_core.ops.dispatch_emit.tests.test_ask_gate import REL, repo  # noqa: F401
from coordinator_core.ops.dispatch_emit.tests.test_ask_gate_resume_ledger_remaining_leg import _halted
from coordinator_core.ops.dispatch_emit.tests.test_refire_after_ledger_halt_executes_unmet_rows_incident import (
    REFIRE_RUN,
)

pytestmark = [pytest.mark.cadence, pytest.mark.spawns_process]


def test_unchanged_refire_halts_at_the_gate_with_no_manifest_handle(repo):  # noqa: F811
    _halted(repo, [])

    out = ask_gate._handler({"sizing_path": REL, "run_id": REFIRE_RUN}, repo)

    assert out["halt"]["kind"] == HALT_REFUSAL, out
    assert "re-halt identically" in out["halt"]["reason"] and "R1" in out["halt"]["reason"]
    assert "manifest_handle" not in out
    assert not out["resume_ledger"][RESUME_LEDGER_LEG_FIELD]["writes"]


OLDER_RUN = "ask-20261016T014048-0c9cac"
SIBLING = "sibling-repo"


def _same_reason_lineage(repo, rows, older_remaining="do the thing"):  # noqa: F811
    """HALTED_RUN halted on R1, resumed from OLDER_RUN which halted on R1 with `older_remaining`."""
    _halted(repo, ["do the thing"])
    older = repo / RECORD_DIR_ROOT / OLDER_RUN
    write_halt_marker(
        older, halted="ledger-check", sizing_rel=REL, plan_rel=PLAN_REL, blocking=("R1",),
        blocking_items=[{"id": "R1", "remaining": [older_remaining], "evidence": "e"}],
    )
    marker = older / "halted.json"
    marker.write_text(
        json.dumps({**json.loads(marker.read_text(encoding="utf-8")), "status": "resumed"}), encoding="utf-8"
    )
    (older / "manifest.json").write_text(json.dumps({"rows": []}), encoding="utf-8")
    run_json = repo / RECORD_DIR_ROOT / HALTED_RUN / "run.json"
    current = json.loads(run_json.read_text(encoding="utf-8")) if run_json.exists() else {}
    run_json.write_text(json.dumps({**current, "resumed_from": OLDER_RUN}), encoding="utf-8")
    body = "".join(
        f"- id: {i}\n  title: T{i}\n  disposition: open\n  register_rows: [R1]\n  writes:\n    - {w}\n"
        for i, w in rows
    )
    (repo / PLAN_REL).write_text(
        f"---\nrun_id: fixture\n---\n\n## Tasks\n\n```yaml plan-tasks\n{body}```\n", encoding="utf-8", newline="\n"
    )
    _git(repo, "add", "-A")
    msg = halted_record_message(HALTED_RUN, {"halted": "ledger-check", "plan": PLAN_REL})
    ids = ", ".join(i for i, _ in rows)
    _git(repo, "commit", "-q", "-m", msg + f"\nLands-Chunks: {ids}\n")


def test_same_reason_refire_arms_a_fixer_leg_and_an_owner_route_not_a_refire(repo):  # noqa: F811
    (repo.parent / SIBLING / ".git").mkdir(parents=True, exist_ok=True)
    _same_reason_lineage(repo, [("C1", "some/C1.py"), ("F1", f"../{SIBLING}/x.py")])

    out = ask_gate._handler({"sizing_path": REL, "run_id": REFIRE_RUN, "cross_repo_approved": True}, repo)

    leg = out["resume_ledger"][RESUME_LEDGER_LEG_FIELD]
    assert out.get("halt") is None, out
    assert leg["action"] == "fixer" and leg["remaining"] == {"R1": ["do the thing"]}, leg
    assert "some/C1.py" in leg["writes"] and f"../{SIBLING}/x.py" not in leg["writes"], leg
    assert out["resume_ledger"]["owner_route"] == [
        {"row": "F1", "owner": SIBLING, "writes": [f"../{SIBLING}/x.py"]}
    ]
    halted = json.loads((repo / RECORD_DIR_ROOT / HALTED_RUN / "halted.json").read_text(encoding="utf-8"))
    assert halted["same_reason_of"] == OLDER_RUN and halted["status"] == "halted"


@pytest.mark.parametrize("approved", [False, True])
def test_same_reason_refire_with_only_foreign_rows_routes_to_the_owner(repo, approved):  # noqa: F811
    (repo.parent / SIBLING / ".git").mkdir(parents=True, exist_ok=True)
    _same_reason_lineage(repo, [("F1", f"../{SIBLING}/x.py")])

    out = ask_gate._handler(
        {"sizing_path": REL, "run_id": REFIRE_RUN, "cross_repo_approved": approved}, repo
    )

    assert out["halt"]["kind"] == HALT_REFUSAL and SIBLING in out["halt"]["reason"], out
    assert "re-halt identically" not in out["halt"]["reason"]
    assert out["resume_ledger"]["owner_route"][0]["owner"] == SIBLING


def test_a_changed_remaining_does_not_arm_the_fixer(repo):  # noqa: F811
    _same_reason_lineage(repo, [("C1", "some/C1.py")], older_remaining="something else")

    out = ask_gate._handler({"sizing_path": REL, "run_id": REFIRE_RUN}, repo)

    assert out["resume_ledger"][RESUME_LEDGER_LEG_FIELD].get("action") != "fixer", out
    assert "same_reason_of" not in json.loads(
        (repo / RECORD_DIR_ROOT / HALTED_RUN / "halted.json").read_text(encoding="utf-8")
    )


def test_a_live_note_naming_work_does_not_halt(repo):  # noqa: F811
    _halted(repo, [])
    rl.start(repo, REFIRE_RUN)
    rl.revise(repo, REFIRE_RUN, note=f"update {REL} as ruled")

    out = ask_gate._handler({"sizing_path": REL, "run_id": REFIRE_RUN}, repo)

    assert out.get("halt") is None, out
    assert "manifest_handle" in out
