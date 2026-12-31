"""workflow.revise bind_plan takes a minted-only run: a halted one binds through its plan's `sizing_object` on the refire."""

from __future__ import annotations

import subprocess

import pytest

from coordinator_core.ops.dispatch_emit import halted_run
from coordinator_core.testing import git_setup
from coordinator_core.ops.dispatch_emit import requirements_ledger as rl
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
from coordinator_core.ops.dispatch_emit.failed_fire_halt import HALT_RUN_FAILED
from coordinator_core.ops.dispatch_emit.tests.test_ask_gate import ACCEPTED, REL, _put, repo  # noqa: F401
from coordinator_core.win_portability import no_console_creationflags

pytestmark = pytest.mark.complete

RUN = "ask-20261208T000000-abc123"
PLAN = "docs/plans/2026-12/2026-12-08-hnd-other-slug-abc123.md"


def _plan(repo, rel: str, sizing_object: str, status: str = "executing") -> bytes:
    path = repo / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        f"---\nstatus: {status}\nsizing_object: '{sizing_object}'\n---\n\n## Tasks\n\n"
        "```yaml plan-tasks\n- id: A1\n  title: TA1\n  disposition: open\n  writes:\n    - some/A1.py\n```\n",
        encoding="utf-8",
        newline="\n",
    )
    return path.read_bytes()


def _halted_run(repo) -> None:
    git_setup.run(["git", "init", "-q", str(repo)], capture_output=True, **no_console_creationflags())
    _put(repo, tshirt="M", route="plan", accepted=ACCEPTED)
    rl.start(repo, RUN)
    rl.bind(repo, RUN, REL, ask_text="a raw ask")
    halted_run.write_halt_marker(record_dir(repo, RUN), halted=HALT_RUN_FAILED, sizing_rel=REL)


def _sizing_bytes(repo) -> bytes:
    return (repo / REL).read_bytes()


def _bind(repo, plan: str = PLAN) -> dict:
    return rl._handler({"run_id": RUN, "bind_plan": plan}, repo_root=repo)


@pytest.mark.cadence
@pytest.mark.spawns_process
@pytest.mark.parametrize("resumed", [False, True])
def test_a_halted_or_resumed_run_is_refused_and_nothing_is_written(repo, resumed) -> None:  # noqa: F811
    _halted_run(repo)
    _plan(repo, PLAN, REL)
    if resumed:
        assert halted_run.mark_resumed(record_dir(repo, RUN))
    sizing = _sizing_bytes(repo)
    out = _bind(repo)
    assert "error" in out and "minted-only" in out["error"], out
    assert _sizing_bytes(repo) == sizing
