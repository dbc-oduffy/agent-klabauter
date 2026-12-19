"""The default `dispatch.ask_stage` call (`{run_id, sizing_path}` only) answers a corpus-covered belt commission, or refuses with an agreeing halt."""

from __future__ import annotations

import json

import pytest
import yaml

from coordinator_core.ops.dispatch_emit import ask_stage, halt_refire, halted_run
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
from coordinator_core.ops.dispatch_emit.tests.test_ask_stage import PLAN, PLAN_REL, SIZING_REL
from coordinator_core.ops.dispatch_emit.tests.test_ask_stage_research_belt import stage_belt, uncovered_basis  # noqa: F401
from coordinator_core.ops.dispatch_emit.tests.test_research_belt_gate_op import _basis, _block, _found

RUN = "warp-belt-auto-20260101T000000-bbbbbb"
COMMISSION = "tools/G1"
MARK_OP = "dispatch.research_belt_commission_mark"


def _commissioned(tmp_path, stage_belt, basis, plan_text=PLAN):  # noqa: F811
    declaration, policy = stage_belt
    declaration.write_text(json.dumps({**policy, "output_contract": "json-and-basis"}), encoding="utf-8")
    plan = tmp_path / PLAN_REL
    plan.parent.mkdir(parents=True)
    plan.write_text(plan_text, encoding="utf-8")
    sizing = tmp_path / SIZING_REL
    doc = yaml.safe_load(sizing.read_text(encoding="utf-8"))
    sizing.write_text(yaml.safe_dump({**doc, "plan": PLAN_REL}), encoding="utf-8")
    record = record_dir(tmp_path, RUN)
    output = record / "pre-planning" / "tools"
    output.mkdir(parents=True)
    (output / "research-found-material.json").write_text(
        json.dumps(_found(agent="tools:checker", sizing=SIZING_REL)), encoding="utf-8",
    )
    (output / "corpus-basis.md").write_text(basis, encoding="utf-8")
    return record, {"run_id": RUN, "sizing_path": SIZING_REL}


def _answers(record):
    return record / "pre-planning" / "research-leg"


def _covered():
    return _basis(decisions=(("D1", "low"),), commissions=(("G1", "D1"),))


def _sourceless():
    return _basis(
        decisions=(("D1", "low"),), commissions=(("G1", "D1"),), blocks={"D1": _block("low", gaps="thin", sources=False)},
    )


def test_a_commission_the_basis_covers_is_answered_on_the_default_call(tmp_path, stage_belt):  # noqa: F811
    record, params = _commissioned(tmp_path, stage_belt, _covered())
    assert set(params) == {"run_id", "sizing_path"}
    reply = ask_stage._handler(params, repo_root=tmp_path)
    assert "error" not in reply and reply["research_belt"]["verdict"] == "ok", reply
    assert [m["commission_id"] for m in reply["research_belt"]["auto_answered"]] == [COMMISSION]
    written = list((_answers(record) / "by-question").glob("*.json"))
    assert written, "the mark op wrote no by-question file"
    assert "corpus/knowledge/a.md" in written[0].read_text(encoding="utf-8")


def test_a_commission_the_basis_leaves_open_refuses_with_an_agreeing_halt(tmp_path, stage_belt):  # noqa: F811
    record, params = _commissioned(tmp_path, stage_belt, uncovered_basis())
    reply = ask_stage._handler(params, repo_root=tmp_path)
    assert reply["research_belt"]["verdict"] == "research_leg" and "error" in reply, reply
    marker = halted_run.read_strict(record)
    assert marker["belt_commissions_open"] is True and reply["belt_commissions_open"] is True
    assert marker["open_commission_ids"] == reply["open_commission_ids"] == [COMMISSION]
    assert halt_refire.is_exit_next_action(marker["next_action"]), marker
    assert MARK_OP in marker["next_action"]["call"]
    assert not list((_answers(record) / "by-question").glob("*.json"))


def test_an_unchanged_refire_carries_refire_futile_and_a_new_mark_clears_it(tmp_path, stage_belt):  # noqa: F811
    record, params = _commissioned(tmp_path, stage_belt, uncovered_basis())
    first = ask_stage._handler(params, repo_root=tmp_path)
    assert "refire_futile" not in first
    again = ask_stage._handler(params, repo_root=tmp_path)
    marker = halted_run.read_strict(record)
    assert COMMISSION in marker["refire_futile"] and MARK_OP in marker["refire_futile"]
    assert again["refire_futile"] == marker["refire_futile"]
    by_question = _answers(record) / "by-question"
    by_question.mkdir(parents=True, exist_ok=True)
    (by_question / "marked.json").write_text("{}", encoding="utf-8")
    third = ask_stage._handler(params, repo_root=tmp_path)
    assert "refire_futile" not in third and "refire_futile" not in halted_run.read_strict(record)


def test_a_sourceless_commission_is_marked_not_needed_when_the_plan_does_not_name_it(tmp_path, stage_belt):  # noqa: F811
    record, params = _commissioned(tmp_path, stage_belt, _sourceless())
    reply = ask_stage._handler(params, repo_root=tmp_path)
    assert "error" not in reply, reply
    dispositions = json.loads((_answers(record) / "dispositions.json").read_text(encoding="utf-8"))
    assert COMMISSION in json.dumps(dispositions) and "not_needed" in json.dumps(dispositions)


def test_a_commission_the_plan_names_is_never_marked_not_needed(tmp_path, stage_belt):  # noqa: F811
    record, params = _commissioned(
        tmp_path, stage_belt, _sourceless(), plan_text=PLAN + "\nThis plan depends on D1 and tools/G1.\n",
    )
    reply = ask_stage._handler(params, repo_root=tmp_path)
    assert reply["research_belt"]["verdict"] == "research_leg" and "error" in reply, reply
    assert reply["belt_commissions_open"] is True and reply["open_commission_ids"] == [COMMISSION]
    assert not (_answers(record) / "dispositions.json").exists()
    marker = halted_run.read_strict(record)
    assert marker["belt_commissions_open"] is True and MARK_OP in marker["next_action"]["call"]
