"""A run reaching Stage with open research commissions (fresh or refired) names one same-run answer route, never a bare refusal."""

from __future__ import annotations

import json

import pytest
import yaml

from coordinator_core.ops.dispatch_emit import ask_stage
from coordinator_core.ops.dispatch_emit.ask_contract import BELT_COMMISSIONS_OPEN, record_dir
from coordinator_core.ops.dispatch_emit.tests.test_ask_stage import PLAN, PLAN_REL, SIZING_REL
from coordinator_core.ops.dispatch_emit.tests.test_ask_stage_research_belt import stage_belt, uncovered_basis  # noqa: F401
from coordinator_core.ops.dispatch_emit.tests.test_research_belt_gate_op import _found

RUN = "warp-belt-stage-20260101T000000-aaaaaa"
COMMISSION = "tools/G1"


@pytest.fixture
def commissioned(tmp_path, stage_belt):  # noqa: F811
    declaration, policy = stage_belt
    declaration.write_text(json.dumps({**policy, "output_contract": "json-and-basis"}), encoding="utf-8")
    plan = tmp_path / PLAN_REL
    plan.parent.mkdir(parents=True)
    plan.write_text(PLAN, encoding="utf-8")
    sizing = tmp_path / SIZING_REL
    doc = yaml.safe_load(sizing.read_text(encoding="utf-8"))
    sizing.write_text(yaml.safe_dump({**doc, "plan": PLAN_REL}), encoding="utf-8")
    record = record_dir(tmp_path, RUN)
    output = record / "pre-planning" / "tools"
    output.mkdir(parents=True)
    (output / "research-found-material.json").write_text(
        json.dumps(_found(agent="tools:checker", sizing=SIZING_REL)), encoding="utf-8",
    )
    (output / "corpus-basis.md").write_text(
        uncovered_basis(), encoding="utf-8",
    )
    return tmp_path, record, {"run_id": RUN, "sizing_path": SIZING_REL}


def _assert_names_the_route(reply: dict) -> None:
    route = reply["next_action"]
    assert route["kind"] == "answer-route", reply
    assert [f["commission_id"] for f in route["files"]] == [COMMISSION]
    assert route["files"][0]["path"].endswith("pre-planning/research-leg/tools__G1.json")
    assert route["resume"]["op"] == "dispatch.ask_stage"
    assert route["resume"]["params"]["run_id"] == RUN
    assert route["resume"]["params"]["research_belt_answers"] is True
    assert route["mark"]["op"] == "dispatch.research_belt_commission_mark"
    assert "dispatch.research_belt_commission_mark" in route["detail"]
    assert reply["belt_commissions_open"] is True and reply["open_commission_ids"] == [COMMISSION]
    assert route["detail"] in reply["error"], reply
    assert reply["error"] != BELT_COMMISSIONS_OPEN


def test_a_fresh_run_with_open_commissions_names_the_answer_route(commissioned) -> None:
    root, record, params = commissioned
    reply = ask_stage._handler(params, repo_root=root)
    assert reply["research_belt"]["verdict"] == "research_leg", reply
    _assert_names_the_route(reply)
    assert not (record / "manifest.json").exists()


def test_a_refired_run_with_open_commissions_names_the_answer_route_again(commissioned) -> None:
    root, record, params = commissioned
    first = ask_stage._handler(params, repo_root=root)
    again = ask_stage._handler(params, repo_root=root)
    _assert_names_the_route(again)
    assert again["next_action"]["files"] == first["next_action"]["files"]


def test_a_belt_reply_with_no_open_commission_carries_no_route(commissioned, monkeypatch) -> None:
    root, record, params = commissioned
    monkeypatch.setattr(ask_stage, "_pre_stage_research_belt", lambda *_a, **_k: {"verdict": "research_belt", "message": "x"})
    reply = ask_stage._handler(params, repo_root=root)
    assert reply["error"] == "x" and "next_action" not in reply
