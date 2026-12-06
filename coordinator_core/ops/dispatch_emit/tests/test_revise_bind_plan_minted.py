"""workflow.revise bind_plan binds a minted-only run's token to an approved plan's sizing and re-emits its script."""

from __future__ import annotations

import json

import pytest
import yaml

from coordinator_core.ops.dispatch_emit import emit, minted_run, requirements_ledger, run_token
from coordinator_core.ops.dispatch_emit.tests.test_deferred_em_context_arrival import (  # noqa: F401 -- fixtures
    _minted_doc,
    repo,
)
from coordinator_core.ops.dispatch_emit.tests.test_em_context_survives_deferred_fire import (
    ARGS,
    _inline_params,
    _mint,
)

pytestmark = pytest.mark.complete

SIZING_REL = "state/sizings/2026-12-04-bound-plan.yaml"
PLAN_REL = "docs/plans/2026-12/2026-12-04-bound-plan.md"


def _write_plan(repo, status: str = "approved", sizing: str | None = SIZING_REL) -> None:
    path = repo / PLAN_REL
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = ["---", "title: bound plan", f"status: {status}"]
    if sizing:
        lines.append(f"sizing_object: {sizing}")
    body = ["---", "", "# bound plan", "", "## Exit criteria", "", "1. `coordinator-invoke workflow.revise` binds the run; `python -m pytest coordinator_core/x_test.py` passes.", ""]
    path.write_text("\n".join(lines + body), encoding="utf-8")


def _write_sizing(repo) -> None:
    doc = {**_minted_doc(None), "plan": PLAN_REL}
    (repo / SIZING_REL).write_text(yaml.safe_dump(doc), encoding="utf-8")


def _bind(repo, run_id: str, plan: str = PLAN_REL) -> dict:
    return requirements_ledger._handler({"run_id": run_id, "bind_plan": plan}, repo)


def _snapshot(repo, run_id: str) -> dict:
    script = repo / "scratch" / "warp" / f"{run_id}.workflow.mjs"
    return {
        "token": run_token._read_rec(repo, run_id),
        "script": script.read_text(encoding="utf-8") if script.is_file() else None,
    }


@pytest.fixture
def minted(repo, monkeypatch):
    monkeypatch.setattr(emit, "_WORKFLOW_SCRIPT_BYTE_CAP", 8 * 1024 * 1024)
    run_id = _mint(repo, _inline_params(repo, ARGS, monkeypatch))
    assert minted_run.is_minted_only(repo / "state" / "warp" / run_id)
    return run_id


def test_bind_plan_records_the_plans_sizing_on_the_token_and_reemits_the_script(repo, minted):
    _write_plan(repo)
    _write_sizing(repo)
    before = _snapshot(repo, minted)
    assert before["token"]["sizing_rel"] is None
    assert minted_run._run_sizing(repo, minted) is None
    out = _bind(repo, minted)
    assert out.get("ok") is True and out["plan_bound"] == {"plan": PLAN_REL, "sizing": SIZING_REL}, out
    assert minted_run._run_sizing(repo, minted) == SIZING_REL
    bound = out["bound_run_id"]
    assert bound != minted and bound.startswith("warp-2026-12-04-bound-plan-"), out
    script = (repo / "scratch" / "warp" / f"{bound}.workflow.mjs").read_text(encoding="utf-8")
    assert SIZING_REL in script
    assert PLAN_REL in script, "the sizing-bound script names the approved plan"
    assert out["next"]["params"] == {"run_id": bound, "action": "start"}
    assert minted_run.start_args(repo, bound, wait=False)["ok"] is True


@pytest.mark.parametrize(
    "status, sizing, cause",
    [("draft", SIZING_REL, "status"), ("reviewed", SIZING_REL, "status"), ("approved", None, "sizing_object")],
)
def test_bind_plan_refuses_an_unapproved_plan_or_one_without_sizing_and_writes_nothing(repo, minted, status, sizing, cause):
    _write_plan(repo, status=status, sizing=sizing)
    _write_sizing(repo)
    before = _snapshot(repo, minted)
    out = _bind(repo, minted)
    assert "error" in out and cause in out["error"], out
    assert _snapshot(repo, minted) == before


def test_bind_plan_refuses_a_run_that_is_not_minted_only_and_writes_nothing(repo, minted):
    _write_plan(repo)
    _write_sizing(repo)
    (repo / "state" / "warp" / minted / "run-stage.json").write_text(json.dumps({"stage": "staged"}), encoding="utf-8")
    before = _snapshot(repo, minted)
    out = _bind(repo, minted)
    assert "error" in out and "minted-only" in out["error"], out
    assert _snapshot(repo, minted) == before


def test_bind_plan_refuses_a_plan_outside_docs_plans(repo, minted):
    _write_sizing(repo)
    (repo / "elsewhere.md").write_text(f"---\nstatus: approved\nsizing_object: {SIZING_REL}\n---\n", encoding="utf-8")
    before = _snapshot(repo, minted)
    out = _bind(repo, minted, plan="elsewhere.md")
    assert "error" in out and "docs/plans" in out["error"], out
    assert _snapshot(repo, minted) == before


def test_bind_plan_takes_no_other_revision_key(repo, minted):
    _write_plan(repo)
    _write_sizing(repo)
    out = requirements_ledger._handler({"run_id": minted, "bind_plan": PLAN_REL, "note": "x"}, repo)
    assert "error" in out and "note" in out["error"], out


def test_bind_plan_removes_the_emitted_script_when_the_token_cannot_be_bound(repo, minted, monkeypatch):
    _write_plan(repo)
    _write_sizing(repo)
    monkeypatch.setattr(run_token, "bind_sizing", lambda *a, **k: False)
    before = sorted(p.name for p in (repo / "scratch" / "warp").glob("*.workflow.mjs"))
    out = _bind(repo, minted)
    assert "error" in out and "could not record" in out["error"], out
    assert sorted(p.name for p in (repo / "scratch" / "warp").glob("*.workflow.mjs")) == before
    assert run_token._read_rec(repo, minted)["sizing_rel"] is None


def test_bind_plan_refuses_a_token_already_bound_to_a_different_sizing_and_writes_nothing(repo, minted, monkeypatch):
    _write_plan(repo)
    _write_sizing(repo)
    other = "state/sizings/2026-12-04-other.yaml"
    (repo / other).write_text(yaml.safe_dump({**_minted_doc(None), "plan": PLAN_REL}), encoding="utf-8")
    real = run_token._read_rec
    monkeypatch.setattr(run_token, "_read_rec", lambda root, rid: {**(real(root, rid) or {}), "sizing_rel": other})
    before = sorted(p.name for p in (repo / "scratch" / "warp").glob("*.workflow.mjs"))
    out = _bind(repo, minted)
    assert "error" in out and "already bound" in out["error"] and other in out["error"], out
    assert sorted(p.name for p in (repo / "scratch" / "warp").glob("*.workflow.mjs")) == before
