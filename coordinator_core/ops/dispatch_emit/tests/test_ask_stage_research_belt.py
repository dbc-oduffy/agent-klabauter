from __future__ import annotations

import json

import pytest
import yaml

from coordinator_core.ops.dispatch_emit import ask_stage, research_belt_gate_op, research_belts, reply_sidecar
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
from coordinator_core.ops.dispatch_emit.tests.conftest import write_run_scripts
from coordinator_core.ops.dispatch_emit.tests.test_ask_stage import PLAN, PLAN_REL, SIZING_REL
from coordinator_core.ops.dispatch_emit.tests.test_research_belt_gate_op import _basis, _found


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
        _basis(decisions=(("D1", "low"),), commissions=(("G1", "D1"),)), encoding="utf-8",
    )
    params = {"run_id": "belt-stage", "plan_path": PLAN_REL, "commit_sizing_path": SIZING_REL}
    pending = ask_stage._handler(params, repo_root=tmp_path)
    assert pending["research_belt"]["verdict"] == "research_leg", pending
    assert pending["research_belt"]["gap_ids"] == ["tools/G1"]
    assert not (record / "manifest.json").exists()
    unanswered = ask_stage._handler({**params, "research_belt_answers": True}, repo_root=tmp_path)
    assert unanswered["research_belt"]["cause"] == "knowledge_gap", unanswered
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
