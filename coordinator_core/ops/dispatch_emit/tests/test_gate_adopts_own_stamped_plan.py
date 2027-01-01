"""ask_gate: an M+ sizing with no `plan:` edge adopts the plan at its baton's path when that plan carries its own stamp, and refuses a foreign one."""

from __future__ import annotations

import subprocess

import pytest
import yaml

from coordinator_core.ops.dispatch_emit.ask_gate import gate
from coordinator_core.testing import git_setup
from coordinator_core.ops.dispatch_emit.tests.test_ask_gate import ACCEPTED, REL, _put, repo  # noqa: F401
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.cadence, pytest.mark.spawns_process]

BATON_REL = "state/handoffs/baton-own.md"
BATON_ID = "own123"
PLAN_REL = f"docs/plans/2026-10/2026-10-01-{BATON_ID}.md"
DELIVERABLE = "dlv-fixture-abc123"


def _stage(repo, *, baton_key="id", sizing_object=REL, deliverable=DELIVERABLE, status="draft") -> None:
    git_setup.run(["git", "init", "-q", str(repo)], capture_output=True, **no_console_creationflags())
    _put(repo, tshirt="M", route="plan", accepted=ACCEPTED, baton=BATON_REL)
    baton = repo / BATON_REL
    baton.parent.mkdir(parents=True, exist_ok=True)
    baton.write_text(f"---\n{baton_key}: {BATON_ID}\n---\n", encoding="utf-8", newline="\n")
    plan = repo / PLAN_REL
    plan.parent.mkdir(parents=True, exist_ok=True)
    plan.write_text(
        f"---\nstatus: {status}\nsizing_object: {sizing_object}\ndeliverable_id: {deliverable}\n---\n\n"
        "## Tasks\n\n```yaml plan-tasks\n- id: A1\n  title: T\n  disposition: open\n  writes:\n    - some/a.py\n```\n",
        encoding="utf-8",
        newline="\n",
    )


def _edge(repo):
    return yaml.safe_load((repo / REL).read_text(encoding="utf-8")).get("plan")


def test_own_draft_plan_is_adopted_and_bound(repo) -> None:  # noqa: F811
    _stage(repo)
    v = gate(repo, REL)
    assert v.halt is None and v.resume_plan == PLAN_REL
    assert _edge(repo) == PLAN_REL


def test_baton_with_only_handoff_id_is_adopted(repo) -> None:  # noqa: F811
    _stage(repo, baton_key="handoff_id")
    v = gate(repo, REL)
    assert v.halt is None and v.resume_plan == PLAN_REL
    assert _edge(repo) == PLAN_REL


def test_foreign_sizing_object_is_refused_and_not_bound(repo) -> None:  # noqa: F811
    _stage(repo, sizing_object="state/sizings/other.yaml")
    v = gate(repo, REL)
    assert v.halt is not None and v.halt["kind"] == "refusal"
    assert PLAN_REL in v.halt["reason"] and v.resume_plan is None
    assert not _edge(repo)


def test_foreign_deliverable_id_is_refused_and_not_bound(repo) -> None:  # noqa: F811
    _stage(repo, deliverable="dlv-someone-else")
    v = gate(repo, REL)
    assert v.halt is not None and v.halt["kind"] == "refusal"
    assert PLAN_REL in v.halt["reason"] and v.resume_plan is None
    assert not _edge(repo)


def test_ended_status_plan_is_not_adopted(repo) -> None:  # noqa: F811
    _stage(repo, status="completed")
    v = gate(repo, REL)
    assert v.resume_plan is None
    assert v.halt is None or PLAN_REL not in v.halt.get("reason", "")
    assert not _edge(repo)
