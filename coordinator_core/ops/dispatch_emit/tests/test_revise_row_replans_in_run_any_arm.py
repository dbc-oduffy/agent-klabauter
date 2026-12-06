"""A register row a revise minted after the plan was written is claimed and re-planned in-run on every arm."""

from __future__ import annotations


import pytest
import yaml

from coordinator_core.frontmatter.primitives import split_frontmatter
from coordinator_core.ops import requirement_register as rr
from coordinator_core.ops.dispatch_emit import ask_compose, ask_stage, requirements_ledger as rl
from coordinator_core.ops.dispatch_emit.ask_compose import compose_ask_script
from coordinator_core.ops.dispatch_emit.ask_contract import REGISTER_ROWS_UNCLAIMED_REFUSAL
from coordinator_core.ops.dispatch_emit.ask_stage_blocks import AskStageError
from coordinator_core.ops.dispatch_emit.tests.conftest import REVIEW_KW
from coordinator_core.ops.dispatch_emit.tests.test_ask_gate import REL
from coordinator_core.ops.dispatch_emit.tests.test_ask_gate_resume import PLAN_REL
from coordinator_core.ops.dispatch_emit.tests.test_ask_stage import SIZING_REL, repo  # noqa: F401
from coordinator_core.ops.dispatch_emit.tests.test_refire_replans_register_and_token import _ROWS, _stage_repo
from pathlib import Path


_BLITZ_FN = "  async function planBlitz(args) {\n    return { ready: [] };\n  }"


def _compose(monkeypatch, arm) -> str:
    monkeypatch.setattr(ask_compose, "_known_arm", lambda *_: arm)
    return compose_ask_script(
        repo_root="REPO", prompt=None, sizing_rel=REL, run_id="run-1", session_id=None,
        wrap_stage=lambda _t: (_BLITZ_FN, ["Size", "Plan"]), plan_blitz_text="stub",
        script_path="x.mjs", in_run_commit=True, **REVIEW_KW,
    )


@pytest.mark.parametrize("arm", ["s", "xs", "m_plus"])
def test_the_replan_leg_runs_on_unclaimed_rows_on_every_arm_and_is_bounded(monkeypatch: pytest.MonkeyPatch, arm) -> None:
    script = _compose(monkeypatch, arm)
    owes = script.index("const _ledgerOwes")
    owes_expr = script[owes:script.index(";", owes)]
    unclaimed = "unclaimed_rows ?? []).length > 0"
    assert unclaimed in owes_expr
    # The unclaimed clause sits outside the M+-only conjunction.
    assert owes_expr.index(unclaimed) > owes_expr.index("'m_plus'") and "'m_plus'" in owes_expr
    assert "claim_register_rows: true" in script
    assert "_try <" not in script
    assert REGISTER_ROWS_UNCLAIMED_REFUSAL in script


def _fm_with_sizing_object(root) -> str:
    path = root / PLAN_REL
    path.write_text(path.read_text(encoding="utf-8").replace("---\n", f"---\nsizing_object: {REL}\n", 1), encoding="utf-8", newline="\n")
    return split_frontmatter(path.read_text(encoding="utf-8")).fm_text


def _run_sizing() -> dict[str, dict[str, list[dict[str, str]]]]:
    return {"requirement_register": {"sources": [{"kind": "pm"}], "rows": _ROWS}}


def test_stage_claims_the_omitted_rows_in_run_instead_of_refusing(tmp_path: Path) -> None:
    root = _stage_repo(tmp_path)
    plan = root / PLAN_REL
    fm = _fm_with_sizing_object(root)
    assert ask_stage._missing_register_rows(fm, REL, _run_sizing())[1] == ["R2", "R3"]
    ask_stage._settle_unclaimed_register_rows(root, plan, fm, PLAN_REL, REL, _run_sizing())
    assert rr.plan_claims(split_frontmatter(plan.read_text(encoding="utf-8")).fm_text)[1] == {"R1", "R2", "R3"}


def test_stage_halts_register_rows_unclaimed_when_the_claim_leaves_a_row_omitted(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = _stage_repo(tmp_path)
    calls = []
    monkeypatch.setattr(ask_stage, "_claim_register_rows", lambda *_a: calls.append(1))
    with pytest.raises(AskStageError, match=REGISTER_ROWS_UNCLAIMED_REFUSAL):
        ask_stage._settle_unclaimed_register_rows(
            root, root / PLAN_REL, _fm_with_sizing_object(root), PLAN_REL, REL, _run_sizing()
        )
    assert len(calls) == 1


def _gate(register_class):
    return {"plan": "p.md", "verdict": "NOT-PREPPED", "withheld_rows": [], "message": "",
            "classes": {"REGISTER": register_class}}


def test_readiness_routes_unclaimed_register_rows_to_the_in_run_replan_not_a_judgment_pull() -> None:
    from coordinator_core.ops.plan_readiness_verdict import readiness_verdict

    out = readiness_verdict(_gate({
        "status": "FAIL", "kind": "register-rows-unclaimed", "mechanical": False, "repair": None,
        "detail": "register_claims.rows omit 2 row(s) of s: R2, R3",
    }), None, [])
    assert out["pull_class"] == "mechanical" and "needs judgment" not in out["reason"]
    assert out["mechanical_repairs"][0]["kind"] == "register-rows-unclaimed"
    assert "R2, R3" in out["mechanical_repairs"][0]["instruction"]


def test_readiness_still_pulls_other_register_defects_for_judgment() -> None:
    from coordinator_core.ops.plan_readiness_verdict import readiness_verdict

    out = readiness_verdict(_gate({"status": "FAIL", "kind": "register-pin-drift", "mechanical": False, "repair": None}), None, [])
    assert out["pull_class"] == "substantive" and "needs judgment" in out["reason"]


def test_readiness_repairs_a_missing_register_pin_mechanically() -> None:
    from coordinator_core.ops.plan_readiness_verdict import readiness_verdict

    out = readiness_verdict(_gate({"status": "FAIL", "kind": "register-pin-missing", "mechanical": False, "repair": None}), None, [])
    assert out["pull_class"] == "mechanical" and out["mechanical_repairs"][0]["kind"] == "register-pin-missing"


_STAGE_RUN = "ask-20261115T000000-abc125"
_STAGE_PLAN_REL = "docs/plans/2026-11-15-unserved.md"
_STAGE_SIZING_REL = "state/sizings/2026-11-15-unserved.yaml"


def _stage_default(tmp_path, spine_registers, claimed):
    """Stage a plan through `dispatch.ask_stage` over a register of R1-R3, its one row serving `spine_registers`."""
    from coordinator_core.ops.dispatch_emit.tests.test_ask_stage import read_stage_reply

    (tmp_path / ".git").mkdir()
    (tmp_path / "docs" / "plans").mkdir(parents=True)
    (tmp_path / "state" / "sizings").mkdir(parents=True)
    served = f"  register_rows: {spine_registers}\n" if spine_registers else ""
    plan = (
        f"---\ntitle: fixture\nsizing_object: {_STAGE_SIZING_REL}\nregister_claims:\n  sizing: {_STAGE_SIZING_REL}\n"
        f"  rows: {claimed}\n---\n# Fixture\n\n## Tasks\n\n```yaml plan-tasks\n- id: U1\n  title: ungated\n"
        f"  change_kind: code-edit\n  surface: pkg/a.py\n  writes:\n    - pkg/a.py\n{served}```\n"
    )
    (tmp_path / _STAGE_PLAN_REL).write_text(plan, encoding="utf-8", newline="\n")
    sizing = {
        "schema": "sizing-object", "intent": "x", "estimate": {"tshirt": "S", "provisional": True},
        "route": "dispatch", "detents": [], "fork": None, "xl_exit": None, "status": "sized",
        "premise": {"provenance": "not-applicable", "evidence": "fixture"}, "requirement_register": {"rows": _ROWS},
    }
    (tmp_path / _STAGE_SIZING_REL).write_text(yaml.safe_dump(sizing, sort_keys=False), encoding="utf-8")
    rl.start(tmp_path, _STAGE_RUN, all_of_pm_ask=False)
    reply = read_stage_reply(tmp_path, ask_stage._handler(
        {"run_id": _STAGE_RUN, "plan_path": _STAGE_PLAN_REL, "commit_sizing_path": _STAGE_SIZING_REL}, repo_root=tmp_path
    ))
    assert "error" not in reply, reply
    return reply


def test_stage_leaves_rows_it_claimed_without_a_serving_row_to_the_in_run_late_leg(tmp_path: Path) -> None:
    reply = _stage_default(tmp_path, "[R1]", "[R1]")
    assert reply["ledger_item_ids"] == ["R1"] and set(reply["rulable_ids"]) == {"R1", "R2", "R3"}
    assert rr.plan_claims(split_frontmatter((tmp_path / _STAGE_PLAN_REL).read_text(encoding="utf-8")).fm_text)[1] == {"R1", "R2", "R3"}
    assert rl.late_rows(tmp_path, _STAGE_RUN) == ["R2", "R3"]


def test_stage_keeps_an_omitted_row_a_plan_row_serves_through_register_rows(tmp_path: Path) -> None:
    reply = _stage_default(tmp_path, "[R1, R2, R3]", "[R1]")
    assert reply["ledger_item_ids"] == ["R1", "R2", "R3"]
    assert rl.late_rows(tmp_path, _STAGE_RUN) == []


def test_stage_keeps_every_row_of_a_plan_whose_claims_omitted_nothing(tmp_path: Path) -> None:
    reply = _stage_default(tmp_path, "", "[R1, R2, R3]")
    assert reply["ledger_item_ids"] == ["R1", "R2", "R3"]
    assert rl.late_rows(tmp_path, _STAGE_RUN) == []
