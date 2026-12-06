"""`dispatch.ask_stage` refuses PREMISE-WIDENED only when no persisted revision promises a replan."""

from __future__ import annotations

import yaml

from coordinator_core.ops import requirement_register as rr
from coordinator_core.ops.dispatch_emit import requirements_ledger as rl
from coordinator_core.ops.dispatch_emit import revise_absorb as ra
from coordinator_core.ops.dispatch_emit.ask_stage import _handler as stage_handler
from coordinator_core.ops.dispatch_emit.tests.conftest import write_run_scripts
from coordinator_core.ops.dispatch_emit.tests import _widened_halt_fixture as fx
from coordinator_core.ops.dispatch_emit.tests._git_fixture import _git

RUN = "r1"


def _bind_register(repo, claimed: bool) -> None:
    """Bind RUN to a sizing whose register holds R1 (claimed by the plan) and, unless `claimed`, R2."""
    sizing = {
        "schema": "sizing-object", "intent": "x", "estimate": {"tshirt": "S", "provisional": True},
        "route": "plan", "detents": [], "fork": None, "xl_exit": None, "status": "sized",
        "premise": {"provenance": "not-applicable", "evidence": "fixture"},
        "pm_verbatims": [{"turn": 1, "text": "build the op"}], "plan": fx.PLAN_REL,
    }
    (repo / fx.SIZING_REL).write_text(yaml.safe_dump(sizing, sort_keys=False), encoding="utf-8")
    plan = repo / fx.PLAN_REL
    body = plan.read_text(encoding="utf-8").split("---\n", 2)[2]
    claims = (
        f"register_claims:\n  sizing: {fx.SIZING_REL}\n  rows: [R1]\n"
        f"  pins: {{\"R1\": \"{rr.row_pin('build the op')}\"}}\n"
    )
    plan.write_text("---\ntitle: bfdd34 shape\ncreated: 2026-11-26\n" + claims + "---\n" + body, encoding="utf-8")
    rl.start(repo, RUN)
    rl.bind(repo, RUN, fx.SIZING_REL)
    if not claimed:
        out = rl._handler({"run_id": RUN, "verbatim": "also cover Windows"}, repo_root=repo)
        assert out["ok"] is True
    _git(["add", "."], repo)
    _git(["commit", "-q", "-m", "bind"], repo)


def _widened_repo(tmp_path, *, revised: bool):
    repo = fx.build_repo(tmp_path)
    fx.record_widened(repo)
    _bind_register(repo.repo, claimed=not revised)
    return repo


def test_a_pending_register_row_is_a_promised_replan(tmp_path) -> None:
    repo = _widened_repo(tmp_path, revised=True)
    assert ra.promises_replan(repo.repo, RUN, fx.PLAN_REL)


def test_widened_premise_with_a_pending_revision_is_not_refused(tmp_path) -> None:
    repo = _widened_repo(tmp_path, revised=True)
    reply = fx.stage(repo)
    error = str(reply.get("error", ""))
    assert "PREMISE-WIDENED" not in error, reply
    assert "the spine derives zero dispatchable rows" in error, reply


def test_widened_premise_without_a_revision_still_refuses(tmp_path) -> None:
    repo = _widened_repo(tmp_path, revised=False)
    assert not ra.promises_replan(repo.repo, RUN, fx.PLAN_REL)
    reply = fx.stage(repo)
    assert "PREMISE-WIDENED" in str(reply.get("error", "")), reply


REFIRE = "r2"


def _refire_stage(repo) -> dict:
    """The stage call of a refire that minted `REFIRE`, resumed from `RUN`, at default arguments."""
    write_run_scripts(repo.repo, REFIRE)
    reply = stage_handler({"run_id": REFIRE, "plan_path": fx.PLAN_REL}, repo_root=repo.repo)
    return reply


def test_refire_minting_a_new_run_defers_to_the_prior_runs_pending_revision(tmp_path) -> None:
    repo = _widened_repo(tmp_path, revised=True)
    rl.start(repo.repo, REFIRE, resumed_from=RUN)
    assert ra.promises_replan(repo.repo, REFIRE, fx.PLAN_REL, (RUN,))
    error = str(_refire_stage(repo).get("error", ""))
    assert "PREMISE-WIDENED" not in error, error


def test_refire_resume_link_alone_reaches_the_prior_runs_pending_revision(tmp_path) -> None:
    repo = _widened_repo(tmp_path, revised=True)
    rl.start(repo.repo, REFIRE, resumed_from=RUN)
    assert ra.promises_replan(repo.repo, REFIRE, fx.PLAN_REL)


def test_refire_whose_prior_run_holds_no_pending_revision_still_refuses(tmp_path) -> None:
    repo = _widened_repo(tmp_path, revised=False)
    rl.start(repo.repo, REFIRE, resumed_from=RUN)
    assert not ra.promises_replan(repo.repo, REFIRE, fx.PLAN_REL, (RUN,))
    assert "PREMISE-WIDENED" in str(_refire_stage(repo).get("error", ""))


def test_refire_with_no_prior_link_and_no_ledger_still_refuses(tmp_path) -> None:
    repo = _widened_repo(tmp_path, revised=True)
    assert not ra.promises_replan(repo.repo, REFIRE, fx.PLAN_REL)
    assert "PREMISE-WIDENED" in str(_refire_stage(repo).get("error", ""))


def test_widened_premise_with_no_ledger_still_refuses(tmp_path) -> None:
    repo = fx.build_repo(tmp_path)
    fx.record_widened(repo)
    assert "PREMISE-WIDENED" in str(fx.stage(repo).get("error", ""))
