"""One engine-ask submit runs one emit, one currency verdict and one parse of each review input and sizing.

Counts, never wall time: each test counts the calls the submit path makes and pins both sides of the reuse
(a repeat inside one submit is served; a changed file or a new submit reads again).
"""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from coordinator_core.hooks import submit_engine_ask as hook
from coordinator_core.ops.dispatch_emit import ask_compose, emission_receipt, op, plan_currency, prompt_fragments, sizing_fire
from coordinator_core.ops.review_mint import op as review_mint_op

PLAN_REL = "docs/plans/p.md"


def _plan(tmp_path: Path, text: str = "# plan\n") -> None:
    path = tmp_path / PLAN_REL
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _count_prep_gate(monkeypatch, verdict: str = "PREPPED") -> list:
    import coordinator_core.ops.plan_prep_gate as ppg

    calls: list = []

    def fake(plan_rel, root):
        calls.append(plan_rel)
        return {"verdict": verdict, "classes": {}}, ""

    monkeypatch.setattr(ppg, "prep_gate_with_text", fake)
    return calls


def test_every_stage_tier_of_one_emit_shares_one_currency_verdict(tmp_path, monkeypatch):
    _plan(tmp_path)
    calls = _count_prep_gate(monkeypatch)
    with plan_currency.currency_memo():
        for _ in range(4):  # the stage tiers' composes
            assert plan_currency.assess(tmp_path, PLAN_REL) == {"decent": True, "findings": []}
    assert len(calls) == 1


def test_outside_a_submit_scope_each_assess_runs_the_gate(tmp_path, monkeypatch):
    _plan(tmp_path)
    calls = _count_prep_gate(monkeypatch)
    plan_currency.assess(tmp_path, PLAN_REL)
    plan_currency.assess(tmp_path, PLAN_REL)
    with plan_currency.currency_memo():
        plan_currency.assess(tmp_path, PLAN_REL)
    with plan_currency.currency_memo():
        plan_currency.assess(tmp_path, PLAN_REL)
    assert len(calls) == 4  # nothing outlives its submit: the next submit judges again


def test_a_plan_that_changes_inside_the_scope_is_judged_again_and_the_verdict_is_a_copy(tmp_path, monkeypatch):
    _plan(tmp_path, "# plan\n")
    calls = _count_prep_gate(monkeypatch, verdict="STALE")
    with plan_currency.currency_memo():
        first = plan_currency.assess(tmp_path, PLAN_REL)
        first["findings"].append("mutated")
        assert "mutated" not in plan_currency.assess(tmp_path, PLAN_REL)["findings"]
        assert len(calls) == 1
        _plan(tmp_path, "# plan, revised and longer\n")
        plan_currency.assess(tmp_path, PLAN_REL)
    assert len(calls) == 2


def test_one_emit_enters_the_currency_scope_so_its_composes_share_the_verdict(tmp_path, monkeypatch):
    _plan(tmp_path)
    calls = _count_prep_gate(monkeypatch)

    def body(params, repo_root, **kwargs):
        for _ in range(3):
            plan_currency.assess(tmp_path, PLAN_REL)
        return {"run_id": "r", "path": "p"}

    monkeypatch.setattr(op, "_dispatch_emit_body", body)
    reply = op._dispatch_emit({"plan_path": PLAN_REL}, tmp_path)
    assert reply == {"run_id": "r", "path": "p"}
    assert len(calls) == 1


def test_review_inputs_parse_once_per_file_state_and_each_call_gets_copies(monkeypatch):
    parses = {"fragment": 0, "schemas": 0}
    real_fragment, real_schemas = review_mint_op.load_fragment, review_mint_op.load_stage_schemas

    def fragment():
        parses["fragment"] += 1
        return real_fragment()

    def schemas():
        parses["schemas"] += 1
        return real_schemas()

    monkeypatch.setattr(review_mint_op, "load_fragment", fragment)
    monkeypatch.setattr(review_mint_op, "load_stage_schemas", schemas)
    emission_receipt._REVIEW_INPUTS_MEMO.clear()
    first = emission_receipt._load_review_inputs("plan")
    first[1]["__mutated__"] = True
    for _ in range(3):  # the tiers, the op and the receipt of one submit
        again = emission_receipt._load_review_inputs("plan")
    assert parses == {"fragment": 1, "schemas": 1}
    assert "__mutated__" not in again[1]
    assert again[0] is not first[0]


def test_review_inputs_are_parsed_again_when_a_file_changes(monkeypatch, tmp_path):
    root = tmp_path / "content"
    for rel, doc in (
        (review_mint_op._REVIEW_ROSTER_FRAGMENT_RELPATH, '{"execute_review": {"required_for_emit": ["plan"]}}'),
        (review_mint_op._REVIEW_STAGE_SCHEMA_RELPATH, '{"$defs": {"a": {}}}'),
    ):
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(doc, encoding="utf-8")
    monkeypatch.setattr(review_mint_op, "_doe_content_root", lambda: root)
    parses: list = []
    real = review_mint_op.load_stage_schemas

    def schemas():
        parses.append(1)
        return real()

    monkeypatch.setattr(review_mint_op, "load_stage_schemas", schemas)
    emission_receipt._REVIEW_INPUTS_MEMO.clear()
    emission_receipt._load_review_inputs("plan")
    emission_receipt._load_review_inputs("plan")
    assert len(parses) == 1
    (root / review_mint_op._REVIEW_STAGE_SCHEMA_RELPATH).write_text('{"$defs": {"a": {}, "b": {}}}', encoding="utf-8")
    assert set(emission_receipt._load_review_inputs("plan")[1]) == {"a", "b"}
    assert len(parses) == 2


def _sizing(tmp_path: Path, route: str) -> str:
    rel = f"state/sizings/2026-12/one-emit-{route}.yaml"
    path = tmp_path / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump({"estimate": {"tshirt": "M"}, "route": route, "status": "routed", "intent": "one emit"}), encoding="utf-8")
    return rel


def test_one_submit_runs_one_emit_and_parses_its_sizing_once(tmp_path, monkeypatch):
    emits: list = []
    parses: list = []
    real_yaml = sizing_fire._yaml_safe_load

    def counted_yaml(text):
        parses.append(1)
        return real_yaml(text)

    def fake_emit(params, repo_root, **kwargs):
        emits.append(prompt_fragments.HOIST_ENABLED)
        for _ in range(3):  # the route read, the compose and the gate each read the sizing
            sizing_fire.load_sizing(Path(repo_root), params["sizing_path"])
        return {"run_id": "r", "path": "p"}

    monkeypatch.setattr(sizing_fire, "_yaml_safe_load", counted_yaml)
    monkeypatch.setattr(op, "_dispatch_emit", fake_emit)
    rel = _sizing(tmp_path, "dispatch")
    assert hook._emit_once({"sizing_path": rel}, tmp_path)["path"] == "p"
    assert emits == [False]
    assert len(parses) == 1
    hook._emit_once({"sizing_path": rel}, tmp_path)
    assert len(parses) == 2  # the memo ends with its submit


@pytest.mark.parametrize("route, hoisted", [("plan", True), ("dispatch", False)])
def test_an_over_cap_reply_is_returned_not_emitted_again(tmp_path, monkeypatch, route, hoisted):
    emits: list = []

    def fake_emit(params, repo_root, **kwargs):
        emits.append(prompt_fragments.HOIST_ENABLED)
        return {"error": "composed ask script is over the Workflow runner's 524288-byte cap"}

    monkeypatch.setattr(op, "_dispatch_emit", fake_emit)
    reply = hook._emit_once({"sizing_path": _sizing(tmp_path, route)}, tmp_path)
    assert "-byte cap" in reply["error"]
    assert emits == [hoisted]
