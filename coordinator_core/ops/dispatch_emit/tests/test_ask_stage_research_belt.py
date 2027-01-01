from __future__ import annotations

import json

import pytest
import yaml

from coordinator_core.ops.dispatch_emit import ask_stage, ask_stage_receipt, requirements_ledger, research_belt_gate_op, research_belts, reply_sidecar
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
from coordinator_core.ops.dispatch_emit.tests._size_l_plan import build_size_l_plan, isolate_launch_dirs
from coordinator_core.ops.dispatch_emit.tests.conftest import write_run_scripts
from coordinator_core.ops.dispatch_emit.tests.test_ask_stage import PLAN, PLAN_REL, SIZING_REL
from coordinator_core.ops.dispatch_emit.tests.test_research_belt_gate_op import _basis, _block, _found


def uncovered_basis() -> str:
    """A basis whose low D1 carries commission G1 and no recommended method: the corpus-basis covers nothing, so the commission stays open."""
    return _basis(
        decisions=(("D1", "low"),), commissions=(("G1", "D1"),), blocks={"D1": _block("low", gaps="thin", method=False)},
    )


_ADDON_DIR = "project-rag-ue-addon"  # the quoted whole token is what the publish transform leaves alone


@pytest.fixture
def landed_stage(tmp_path, monkeypatch):
    isolate_launch_dirs(monkeypatch, tmp_path)
    root = tmp_path / "repo"
    root.mkdir()
    root, plan_rel, run_id = build_size_l_plan(root, rows=3, live_tokens=2)
    params = {"run_id": run_id, "plan_path": plan_rel}
    first = ask_stage._handler(dict(params), repo_root=root)
    assert "manifest_handle" in first and ask_stage_receipt.ALREADY_STAGED_KEY not in first, first
    return root, params, first


def _stage_basis(root, run_id):
    staged = record_dir(root, run_id) / "pre-planning" / _ADDON_DIR
    staged.mkdir(parents=True, exist_ok=True)
    (staged / "corpus-basis.md").write_text(_basis(), encoding="utf-8")
    return record_dir(root, run_id) / "corpus-basis.md"


def test_already_staged_reply_publishes_the_staged_corpus_basis(landed_stage):
    root, params, first = landed_stage
    target = _stage_basis(root, params["run_id"])
    assert not target.exists()
    again = ask_stage._handler(dict(params), repo_root=root)
    assert again == {"manifest_handle": first["manifest_handle"], ask_stage_receipt.ALREADY_STAGED_KEY: True}
    assert target.is_file()
    parsed = research_belt_gate_op._check_basis(target.read_bytes())
    assert list(parsed["sections"]) == [f"{_ADDON_DIR}/D1"]


def test_already_staged_reply_keeps_an_existing_run_level_basis(landed_stage):
    root, params, _ = landed_stage
    target = _stage_basis(root, params["run_id"])
    target.write_text("keep me", encoding="utf-8")
    ask_stage._handler(dict(params), repo_root=root)
    assert target.read_text(encoding="utf-8") == "keep me"


def test_already_staged_reply_stands_when_the_basis_publish_raises(landed_stage, monkeypatch):
    root, params, first = landed_stage

    def boom(*a, **k):
        raise RuntimeError("publish failed")

    monkeypatch.setattr(research_belt_gate_op, "ensure_run_basis", boom)
    again = ask_stage._handler(dict(params), repo_root=root)
    assert again == {"manifest_handle": first["manifest_handle"], ask_stage_receipt.ALREADY_STAGED_KEY: True}


def test_fresh_stage_publishes_the_staged_corpus_basis_a7a59b_layout(tmp_path, monkeypatch):
    isolate_launch_dirs(monkeypatch, tmp_path)
    root = tmp_path / "repo"
    root.mkdir()
    root, plan_rel, run_id = build_size_l_plan(root, rows=3, live_tokens=2)
    target = _stage_basis(root, run_id)
    assert not target.exists()
    first = ask_stage._handler({"run_id": run_id, "plan_path": plan_rel}, repo_root=root)
    assert "manifest_handle" in first and ask_stage_receipt.ALREADY_STAGED_KEY not in first, first
    assert list(research_belt_gate_op._check_basis(target.read_bytes())["sections"]) == [f"{_ADDON_DIR}/D1"]


@pytest.fixture
def stage_belt(tmp_path, monkeypatch):
    (tmp_path / ".git").mkdir()
    plugin = tmp_path / "tools"
    agent = plugin / "agents" / "checker.md"
    agent.parent.mkdir(parents=True)
    agent.write_text("# Checker\n", encoding="utf-8")
    declaration = plugin / "pre-planning-stage.json"
    policy = {
        "schema": "plugin-pre-planning-stage", "schema_version": 1, "selects": "tools:checker",
        "write_triggers": [{"kind": "path-suffix", "value": ".py"}], "min_sizing": "XS",
        "output_contract": "json-only",
    }
    declaration.write_text(json.dumps(policy), encoding="utf-8")
    monkeypatch.setattr(research_belts, "installed_plugin_roots", lambda: [plugin])
    sizing = tmp_path / SIZING_REL
    sizing.parent.mkdir(parents=True)
    sizing.write_text(yaml.safe_dump({
        "intent": "Fix the thing", "exit_criterion": {"statement": "it works"},
        "deliverable_id": "dlv-xs-abc123", "estimate": {"tshirt": "XS"},
    }), encoding="utf-8")
    write_run_scripts(tmp_path, "belt-stage")
    return declaration, policy


def test_ask_stage_checks_provider_artifacts_and_allows_retry(tmp_path, stage_belt):
    run = "belt-stage"
    params = {"run_id": run, "sizing_path": SIZING_REL, "writes": ["pkg/a.py"]}
    record = record_dir(tmp_path, run)
    found = record / "pre-planning" / "tools" / "research-found-material.json"
    found.parent.mkdir(parents=True)
    found.write_text(json.dumps(_found(agent="other:checker", sizing=SIZING_REL)), encoding="utf-8")
    malformed = ask_stage._handler(params, repo_root=tmp_path)
    assert malformed["research_belt"]["cause"] == "output_malformed"
    assert not (record / "manifest.json").exists()

    found.write_text(json.dumps(_found(agent="tools:checker", sizing=SIZING_REL)), encoding="utf-8")
    done = ask_stage._handler(params, repo_root=tmp_path)
    assert done["research_belt"]["verdict"] == "ok", done
    assert (record / "research-found-material.json").is_file()
    assert [r["id"] for r in reply_sidecar.read_reply(tmp_path, done["manifest_handle"])["rows"]] == ["X1"]


def test_ask_stage_stages_a_run_whose_belt_provider_wrote_nothing(tmp_path, stage_belt):
    run = "belt-stage"
    assert not (record_dir(tmp_path, run) / "pre-planning").exists()
    done = ask_stage._handler({"run_id": run, "sizing_path": SIZING_REL, "writes": ["pkg/a.py"]}, repo_root=tmp_path)
    assert "error" not in done and "manifest_handle" in done, done
    belt = done["research_belt"]
    assert belt["verdict"] == "ok"
    assert [(s["plugin"], s["cause"]) for s in belt["skipped"]] == [("tools", "found_missing")]
    assert [r["owner"] for r in belt["thin"]] == ["tools"]
    assert not (record_dir(tmp_path, run) / "pre-planning" / "tools").exists()


@pytest.mark.parametrize(("writes", "floor"), [(["README.md"], "XS"), (["pkg/a.py"], "M")])
def test_ask_stage_skips_a_belt_outside_its_declared_trigger_or_size(tmp_path, stage_belt, writes, floor):
    declaration, policy = stage_belt
    declaration.write_text(json.dumps({**policy, "min_sizing": floor}), encoding="utf-8")
    done = ask_stage._handler({
        "run_id": "belt-stage", "sizing_path": SIZING_REL, "writes": writes,
    }, repo_root=tmp_path)
    assert "manifest_handle" in done, done
    assert "research_belt" not in done


def test_plan_stage_requires_a_pre_planning_provider_for_a_ue_m_run(tmp_path, stage_belt, monkeypatch):
    monkeypatch.setattr(research_belts, "installed_plugin_roots", lambda: [])
    (tmp_path / "Game.uproject").write_text("{}", encoding="utf-8")
    plan = tmp_path / PLAN_REL
    plan.parent.mkdir(parents=True)
    plan.write_text(PLAN, encoding="utf-8")
    sizing = tmp_path / SIZING_REL
    sizing.write_text("estimate: {tshirt: M}\n", encoding="utf-8")
    reply = ask_stage._handler({
        "run_id": "belt-stage", "plan_path": PLAN_REL, "commit_sizing_path": SIZING_REL,
    }, repo_root=tmp_path)
    assert reply["research_belt"]["cause"] == "declaration_missing", reply
    assert not (record_dir(tmp_path, "belt-stage") / "manifest.json").exists()


@pytest.mark.parametrize("headless_already_judged", [False, True])
def test_plan_stage_uses_declared_writes_and_carries_pending_commissions(tmp_path, stage_belt, headless_already_judged):
    declaration, policy = stage_belt
    declaration.write_text(json.dumps({**policy, "output_contract": "json-and-basis"}), encoding="utf-8")
    plan = tmp_path / PLAN_REL
    plan.parent.mkdir(parents=True)
    plan.write_text(PLAN, encoding="utf-8")
    record = record_dir(tmp_path, "belt-stage")
    output = record / "pre-planning" / "tools"
    output.mkdir(parents=True)
    (output / "research-found-material.json").write_text(
        json.dumps(_found(agent="tools:checker", sizing=SIZING_REL)), encoding="utf-8",
    )
    (output / "corpus-basis.md").write_text(
        uncovered_basis(), encoding="utf-8",
    )
    params = {"run_id": "belt-stage", "plan_path": PLAN_REL, "commit_sizing_path": SIZING_REL}
    pending = ask_stage._handler(params, repo_root=tmp_path)
    assert pending["research_belt"]["verdict"] == "research_leg", pending
    assert pending["research_belt"]["gap_ids"] == ["tools/G1"]
    assert not (record / "manifest.json").exists()

    answer = record / "pre-planning" / "research-leg" / "tools__G1.json"
    answer.parent.mkdir(exist_ok=True)
    answer.write_text(json.dumps({
        "schema": "research-answer", "commission_id": "tools/G1", "answer": "Use the current API",
        "cites": ["https://example.com/current"],
    }), encoding="utf-8")
    if headless_already_judged:
        standalone = research_belt_gate_op._handler({
            "run_id": "belt-stage", "slot": "pre-planning", "sizing": SIZING_REL, "answers": True,
            "providers": [{"plugin": "tools", "agent_type": "tools:checker"}],
        }, repo_root=tmp_path)
        assert standalone["verdict"] == "ok", standalone
    else:
        params["research_belt_answers"] = True
    done = ask_stage._handler(params, repo_root=tmp_path)
    assert done["research_belt"]["answered_ids"] == ["tools/G1"], done
    assert "manifest_handle" in done, done


@pytest.mark.parametrize("plan_cites", [False, True])
def test_plan_stage_honours_a_not_needed_mark_only_when_the_plan_does_not_name_the_commission(
    tmp_path, stage_belt, plan_cites,
):
    declaration, policy = stage_belt
    declaration.write_text(json.dumps({**policy, "output_contract": "json-and-basis"}), encoding="utf-8")
    plan = tmp_path / PLAN_REL
    plan.parent.mkdir(parents=True)
    plan.write_text(PLAN + ("\nThe approach depends on tools/G1.\n" if plan_cites else ""), encoding="utf-8")
    record = record_dir(tmp_path, "belt-stage")
    output = record / "pre-planning" / "tools"
    output.mkdir(parents=True)
    (output / "research-found-material.json").write_text(
        json.dumps(_found(agent="tools:checker", sizing=SIZING_REL)), encoding="utf-8",
    )
    (output / "corpus-basis.md").write_text(
        uncovered_basis(), encoding="utf-8",
    )
    key = research_belt_gate_op._question_key({"plugin": "tools", "question": "q"})
    marks = record / "pre-planning" / "research-leg" / "dispositions.json"
    marks.parent.mkdir(parents=True)
    marks.write_text(json.dumps({key: {"commission_id": "tools/G1", "disposition": "not_needed", "reason": "r"}}), encoding="utf-8")
    reply = ask_stage._handler({"run_id": "belt-stage", "plan_path": PLAN_REL, "commit_sizing_path": SIZING_REL}, repo_root=tmp_path)
    if plan_cites:
        assert reply["research_belt"]["verdict"] == "research_leg", reply
        assert not (record / "manifest.json").exists()
    else:
        assert reply["research_belt"]["verdict"] == "ok", reply
        assert [n["id"] for n in reply["research_belt"]["not_needed"]] == ["tools/G1"]
        assert "manifest_handle" in reply, reply


@pytest.mark.parametrize("field,value", [
    ("resumed_from", "belt-parent"), ("adopted_from", ["belt-parent"]), ("supersedes", "belt-parent"),
])
def test_plan_stage_reissues_a_commission_its_lineage_parent_issued_and_never_answered_then_stages_it_flagged(
    tmp_path, stage_belt, field, value,
):
    declaration, policy = stage_belt
    declaration.write_text(json.dumps({**policy, "output_contract": "json-and-basis"}), encoding="utf-8")
    plan = tmp_path / PLAN_REL
    plan.parent.mkdir(parents=True)
    plan.write_text(PLAN, encoding="utf-8")
    record = record_dir(tmp_path, "belt-stage")
    output = record / "pre-planning" / "tools"
    output.mkdir(parents=True)
    (output / "research-found-material.json").write_text(
        json.dumps(_found(agent="tools:checker", sizing=SIZING_REL)), encoding="utf-8",
    )
    (output / "corpus-basis.md").write_text(
        uncovered_basis(), encoding="utf-8",
    )
    answers = record / "pre-planning" / "research-leg"
    answers.mkdir()
    (tmp_path / SIZING_REL).write_text(yaml.safe_dump({
        "schema": "sizing-object", "intent": "Fix the thing", "estimate": {"tshirt": "XS", "provisional": True},
        "route": "dispatch", "detents": [], "fork": None, "xl_exit": None, "status": "sized",
        "premise": {"provenance": "not-applicable", "evidence": "fixture"},
        "exit_criterion": {"statement": "it works", "accepted": None}, "deliverable_id": "dlv-xs-abc123",
    }), encoding="utf-8")
    requirements_ledger.start(tmp_path, "belt-stage")
    run_file = record / "run.json"
    run_file.write_text(json.dumps({**json.loads(run_file.read_text(encoding="utf-8")), field: value}), encoding="utf-8")
    parent_answers = record_dir(tmp_path, "belt-parent") / "pre-planning" / "research-leg"
    parent_answers.mkdir(parents=True)
    key = research_belt_gate_op._question_key({"plugin": "tools", "question": "q"})
    (parent_answers / "issued.json").write_text(json.dumps({"tools/G1": key}), encoding="utf-8")
    assert not (answers / "issued.json").exists()

    params = {"run_id": "belt-stage", "plan_path": PLAN_REL, "commit_sizing_path": SIZING_REL}
    reissued = ask_stage._handler(params, repo_root=tmp_path)
    assert reissued["research_belt"]["verdict"] == "research_leg", reissued
    assert reissued["research_belt"]["gap_ids"] == ["tools/G1"]
    assert list(json.loads((answers / "issued.json").read_text(encoding="utf-8"))) == ["tools/G1"]
    assert not (record / "manifest.json").exists()

    flagged = ask_stage._handler({**params, "research_belt_answers": True}, repo_root=tmp_path)
    assert "error" not in flagged and "manifest_handle" in flagged, flagged
    belt = flagged["research_belt"]
    assert belt["verdict"] == "ok" and [u["id"] for u in belt["unanswered"]] == ["tools/G1"], flagged
    assert "research_belt_answers=true" in belt["next_action"]
    assert (record / "manifest.json").exists()


def _commission_stage(tmp_path, stage_belt):
    declaration, policy = stage_belt
    declaration.write_text(json.dumps({**policy, "output_contract": "json-and-basis"}), encoding="utf-8")
    plan = tmp_path / PLAN_REL
    plan.parent.mkdir(parents=True)
    plan.write_text(PLAN, encoding="utf-8")
    record = record_dir(tmp_path, "belt-stage")
    output = record / "pre-planning" / "tools"
    output.mkdir(parents=True)
    (output / "research-found-material.json").write_text(
        json.dumps(_found(agent="tools:checker", sizing=SIZING_REL)), encoding="utf-8",
    )
    (output / "corpus-basis.md").write_text(
        uncovered_basis(), encoding="utf-8",
    )
    return record, {"run_id": "belt-stage", "plan_path": PLAN_REL, "commit_sizing_path": SIZING_REL}


def test_plan_stage_stages_a_commission_left_unanswered_and_records_the_flag(tmp_path, stage_belt):
    record, params = _commission_stage(tmp_path, stage_belt)
    pending = ask_stage._handler(params, repo_root=tmp_path)
    assert pending["research_belt"]["verdict"] == "research_leg", pending
    assert not (record / "manifest.json").exists()
    flagged = ask_stage._handler({**params, "research_belt_answers": True}, repo_root=tmp_path)
    assert "error" not in flagged and "manifest_handle" in flagged, flagged
    belt = flagged["research_belt"]
    assert belt["verdict"] == "ok" and belt["cause"] is None, flagged
    assert [u["id"] for u in belt["unanswered"]] == ["tools/G1"] and "tools/G1" in belt["flag"]
    assert (record / "manifest.json").exists()
    assert "## Unanswered commissions" in (record / "corpus-basis.md").read_text(encoding="utf-8")


@pytest.mark.parametrize("answers", [False, True])
def test_plan_stage_carries_a_precursor_answer_filed_only_under_its_id_instead_of_reissuing(tmp_path, stage_belt, answers):
    record, params = _commission_stage(tmp_path, stage_belt)
    key = research_belt_gate_op._question_key({"plugin": "tools", "question": "q"})
    prior = record_dir(tmp_path, "warp-2026-10-01-xs-fixture-20261001T000000-aaaaaa")  # a same-sizing candidate id
    prior_answers = prior / "pre-planning" / "research-leg"
    prior_answers.mkdir(parents=True)
    (prior_answers / "issued.json").write_text(json.dumps({"tools/G1": key}), encoding="utf-8")
    (prior_answers / "tools__G1.json").write_text(json.dumps({
        "schema": "research-answer", "commission_id": "tools/G1", "answer": "Use the current API",
        "cites": ["https://example.com/current"],
    }), encoding="utf-8")
    (tmp_path / SIZING_REL).write_text(yaml.safe_dump({
        "schema": "sizing-object", "intent": "Fix the thing", "estimate": {"tshirt": "XS", "provisional": True},
        "route": "dispatch", "detents": [], "fork": None, "xl_exit": None, "status": "sized",
        "premise": {"provenance": "not-applicable", "evidence": "fixture"},
        "exit_criterion": {"statement": "it works", "accepted": None}, "deliverable_id": "dlv-xs-abc123",
    }), encoding="utf-8")
    requirements_ledger.start(tmp_path, "belt-stage")
    sizing_rel = {"sizing_rel": SIZING_REL}
    (prior / "run.json").write_text(json.dumps(sizing_rel), encoding="utf-8")
    run_file = record / "run.json"
    run_file.write_text(json.dumps({**json.loads(run_file.read_text(encoding="utf-8")), **sizing_rel}), encoding="utf-8")
    reply = ask_stage._handler({**params, "research_belt_answers": answers}, repo_root=tmp_path)
    assert "error" not in reply and "manifest_handle" in reply, reply
    belt = reply["research_belt"]
    assert belt["verdict"] == "ok" and belt["answered_ids"] == ["tools/G1"] and "unanswered" not in belt, reply
    assert answers or belt["gap_ids"] == []
    assert not (record / "pre-planning" / "research-leg" / "issued.json").exists()


def _commissioned_belt(tmp_path, stage_belt, basis):
    declaration, policy = stage_belt
    declaration.write_text(json.dumps({**policy, "output_contract": "json-and-basis"}), encoding="utf-8")
    plan = tmp_path / PLAN_REL
    plan.parent.mkdir(parents=True)
    plan.write_text(PLAN, encoding="utf-8")
    record = record_dir(tmp_path, "belt-stage")
    output = record / "pre-planning" / "tools"
    output.mkdir(parents=True)
    (output / "research-found-material.json").write_text(
        json.dumps(_found(agent="tools:checker", sizing=SIZING_REL)), encoding="utf-8",
    )
    (output / "corpus-basis.md").write_text(basis, encoding="utf-8")
    return record, {"run_id": "belt-stage", "plan_path": PLAN_REL, "commit_sizing_path": SIZING_REL}


def test_a_belt_refused_stage_writes_a_halt_marker_agreeing_with_the_refusal(tmp_path, stage_belt):
    from coordinator_core.ops.dispatch_emit import halt_refire, halted_run

    record, params = _commissioned_belt(tmp_path, stage_belt, uncovered_basis())
    reply = ask_stage._handler(params, repo_root=tmp_path)
    assert reply["research_belt"]["verdict"] == "research_leg", reply
    marker = halted_run.read_strict(record)
    assert marker["status"] == halted_run.STATUS_HALTED and marker["halted"] == "refusal", marker
    assert marker["sizing_rel"] == SIZING_REL, marker
    assert "research belt" in marker["reason"] or "commission" in marker["reason"]
    assert marker["belt_commissions_open"] is True and reply["belt_commissions_open"] is True
    assert marker["open_commission_ids"] == reply["open_commission_ids"] == ["tools/G1"]
    assert halt_refire.is_exit_next_action(marker["next_action"]), marker
    assert "dispatch.research_belt_commission_mark" in marker["next_action"]["call"]
    assert "refire_futile" not in marker and "refire_futile" not in reply


def test_a_commission_the_corpus_basis_covers_is_marked_and_the_stage_proceeds(tmp_path, stage_belt):
    covered = _basis(decisions=(("D1", "low"),), commissions=(("G1", "D1"),))
    record, params = _commissioned_belt(tmp_path, stage_belt, covered)
    reply = ask_stage._handler(params, repo_root=tmp_path)
    assert "error" not in reply and reply["research_belt"]["verdict"] == "ok", reply
    assert [m["commission_id"] for m in reply["research_belt"]["auto_answered"]] == ["tools/G1"]
    assert list((record / "pre-planning" / "research-leg" / "by-question").glob("*.json"))


def test_a_commission_the_plan_names_is_never_marked_not_needed(tmp_path, stage_belt):
    sourceless = _basis(
        decisions=(("D1", "low"),), commissions=(("G1", "D1"),),
        blocks={"D1": _block("low", gaps="thin", sources=False)},
    )
    record, params = _commissioned_belt(tmp_path, stage_belt, sourceless)
    plan = tmp_path / PLAN_REL
    plan.write_text(plan.read_text(encoding="utf-8") + "\nThis plan depends on D1 and tools/G1.\n", encoding="utf-8")
    reply = ask_stage._handler(params, repo_root=tmp_path)
    assert reply["research_belt"]["verdict"] == "research_leg", reply
    assert reply["belt_commissions_open"] is True and reply["open_commission_ids"] == ["tools/G1"]
    assert not (record / "pre-planning" / "research-leg" / "dispositions.json").exists()
