"""`--rejudge --as-agent-brief` and `reverify-delivery record --judge-json`: the Agent-tool route
to the criterion judge matches the Workflow route's prompt, schema, ident and record."""

from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime, timezone
import subprocess
from pathlib import Path

import pytest
import yaml

from coordinator_core.ops import review_stamp as rs
from coordinator_core.testing import git_setup
from coordinator_core.ops.dispatch_emit import cli as cli_module
from coordinator_core.ops.dispatch_emit import reverify_delivery as rd
from coordinator_core.ops.dispatch_emit.ask_staged_prompts import bind_script_literals
from coordinator_core.ops.plan_tasks_mutate import EM_DISCHARGE_KEY, evidence_sidecar_path
from coordinator_core.ops.dispatch_emit.verdict_supersession import (
    criterion_at_current_bytes,
    latest_criterion_record,
    review_image,
)
from coordinator_core.ops.review_mint.execute_review import _prompt_literal
from coordinator_core.ops.tests.test_rejudge_hand_worked_plan import _FLAGS, _case_one, js_object_after

pytestmark = [pytest.mark.cadence, pytest.mark.spawns_process]

_KEYS = {"agent_type", "model", "prompt", "schema", "ident"}


def _bound_literal(prompt: str) -> str:
    """The prompt's literal as the delivered script writes it, without its closing quote (a suffix may follow)."""
    return bind_script_literals(_prompt_literal(prompt))[:-1]


def _result_var(script: str, phase: str) -> str:
    """The name delivery gave the variable holding the result of ``phase``'s agent call."""
    return re.search(rf"phase\('{phase}'\);\s*const (\w+)\s*=\s*await agent\(", script)[1]


def _brief(repo: Path, plan: Path, capsys) -> dict:
    rc = cli_module.main(["--repo-root", str(repo), "--plan", str(plan), "--rejudge", "--as-agent-brief"])
    captured = capsys.readouterr()
    assert rc == cli_module.EXIT_OK, captured.err
    return json.loads(captured.out)


def test_brief_prints_the_five_keys_and_fires_nothing(tmp_path, capsys):
    repo, plan = _case_one(tmp_path)
    before = sorted(p.relative_to(repo).as_posix() for p in repo.rglob("*") if ".git" not in p.parts)
    brief = _brief(repo, plan, capsys)
    after = sorted(p.relative_to(repo).as_posix() for p in repo.rglob("*") if ".git" not in p.parts)
    assert set(brief) == _KEYS
    assert brief["ident"]["rejudge"] is True
    assert before == after


def test_brief_prompt_schema_and_ident_match_the_workflow_script(tmp_path, capsys):
    repo, plan = _case_one(tmp_path)
    brief = _brief(repo, plan, capsys)
    out = repo / "judge.workflow.mjs"
    rd.emit_rejudge(repo_root=repo, plan_path=str(plan), out_path=str(out))
    script = out.read_text(encoding="utf-8")
    assert _bound_literal(brief["prompt"]) in script
    agent_type = f"agentType: '{brief['agent_type']}'"
    assert agent_type in script
    assert js_object_after(script, "schema:", script.index(agent_type)) == brief["schema"]
    assert js_object_after(script, "reverify_delivery:") == brief["ident"]


def test_as_agent_brief_without_rejudge_is_refused_in_one_line(tmp_path, capsys):
    repo, plan = _case_one(tmp_path)
    rc = cli_module.main(["--repo-root", str(repo), "--plan", str(plan), "--as-agent-brief"])
    captured = capsys.readouterr()
    assert rc == cli_module.EXIT_USAGE
    assert captured.out == ""
    assert "--as-agent-brief needs --rejudge" in captured.err
    assert len(captured.err.strip().splitlines()) == 1


def _record_fm(repo: Path) -> dict:
    records = list((repo / "state" / "delivery-verdicts").glob("*/*.md"))
    assert len(records) == 1
    return yaml.safe_load(records[0].read_text(encoding="utf-8").split("---\n")[1])


def _judged() -> dict:
    return {"status": "met", "observation": "the criterion holds at HEAD"}


def test_judge_json_record_matches_the_workflow_routes_record(tmp_path, capsys):
    (tmp_path / "agent").mkdir()
    (tmp_path / "workflow").mkdir()
    repo, plan = _case_one(tmp_path / "agent")
    brief = _brief(repo, plan, capsys)
    judge_f = tmp_path / "judge.json"
    ident_f = tmp_path / "ident.json"
    judge_f.write_text(json.dumps(_judged()), encoding="utf-8")
    ident_f.write_text(json.dumps(brief["ident"]), encoding="utf-8")
    assert rd.main(
        ["record", "--judge-json", str(judge_f), "--ident", str(ident_f), "--repo-root", str(repo)]
    ) == 0
    agent_fm = _record_fm(repo)
    capsys.readouterr()

    wrepo, wplan = _case_one(tmp_path / "workflow")
    out = wrepo / "judge.workflow.mjs"
    rd.emit_rejudge(repo_root=wrepo, plan_path=str(wplan), out_path=str(out))
    ident = _brief(wrepo, wplan, capsys)["ident"]
    payload = json.dumps({"result": json.dumps({"reverify_delivery": ident, "criterion": _judged()})})
    assert rd.main(["record", "--result-json", payload, "--repo-root", str(wrepo)]) == 0
    workflow_fm = _record_fm(wrepo)

    volatile = {"recorded_at", "head_sha", "emitted_head_sha", "run_base_sha"}
    assert list(agent_fm) == list(workflow_fm)
    assert {k: v for k, v in agent_fm.items() if k not in volatile} == {
        k: v for k, v in workflow_fm.items() if k not in volatile
    }
    assert agent_fm["kind"] == rd.REJUDGE_KIND
    assert agent_fm["plan_id"] == brief["ident"]["plan_id"]


def test_judge_json_accepts_the_whole_brief_as_ident_and_needs_no_run_record(tmp_path, capsys):
    repo, plan = _case_one(tmp_path)
    brief = _brief(repo, plan, capsys)
    assert rd.main([
        "record", "--judge-json", json.dumps(_judged()), "--ident", json.dumps(brief),
        "--repo-root", str(repo),
    ]) == 0
    assert _record_fm(repo)["criterion"]["status"] == "met"


def test_judge_file_records_open_evidence_and_supersedes_older_met(tmp_path, capsys, monkeypatch):
    repo, plan = _case_one(tmp_path)
    ident = _brief(repo, plan, capsys)["ident"]
    review_rel = "review.md"
    (repo / review_rel).write_text(
        f"---\nplan_id: {ident['plan_id']}\nrecorded_at: 2000-01-01T00:00:00Z\n---\n",
        encoding="utf-8",
    )
    ident["review_image"] = review_image(repo, review_rel)
    files = [{
        "path": plan.relative_to(repo).as_posix(),
        "sha256": hashlib.sha256(plan.read_bytes()).hexdigest(),
    }]
    rd.record_criterion_rejudge(
        repo_root=repo, plan_id=ident["plan_id"], head_sha=ident["head_sha"],
        criterion={**_judged(), "judged_files": files}, judged_review=ident["review_image"],
    )
    assert criterion_at_current_bytes(repo, review_rel, ident["plan_id"])["status"] == "met"
    judged = {
        "status": "indeterminate", "observation": "Linux checks passed",
        "reason": "multi-os-first-class awaits macOS", "baseline_output": "no exporter",
        "clauses": [{"clause": "exports", "status": "met", "observed_ref": "XS/S/M"}],
        "falsifier": {"verdict": "pass", "output_anchor": "three records"},
        "judged_files": files,
        "register_rows": [{"id": "R1", "status": "not_met", "evidence": "Linux output captured"}],
        "differs_from_baseline": True,
    }
    scratch = tmp_path / "foreign"
    scratch.mkdir()
    monkeypatch.chdir(scratch)
    raw = {**judged, "judge_status": "met", "sidecar": "untrusted"}
    Path("judge.json").write_text(json.dumps(raw), encoding="utf-8")
    Path("ident.json").write_text(json.dumps(ident), encoding="utf-8")

    assert rd.main([
        "record", "--judge-json", "judge.json", "--ident", "ident.json", "--repo-root", str(repo),
    ]) == 0
    rel = capsys.readouterr().out.strip()
    recorded = yaml.safe_load((repo / rel).read_text(encoding="utf-8").split("---\n")[1])
    assert recorded["kind"] == rd.REJUDGE_KIND
    assert recorded["criterion"] == {
        **judged, "judge_status": "indeterminate", "sidecar": None,
    }
    newest = latest_criterion_record(repo, ident["plan_id"], datetime.min.replace(tzinfo=timezone.utc))
    assert newest["record_path"] == rel
    assert newest["criterion"] == recorded["criterion"]
    assert criterion_at_current_bytes(repo, review_rel, ident["plan_id"]) is None


def test_judge_json_without_ident_is_refused(tmp_path, capsys):
    repo, _plan = _case_one(tmp_path)
    rc = rd.main(["record", "--judge-json", json.dumps(_judged()), "--repo-root", str(repo)])
    assert rc != 0
    assert not (repo / "state" / "delivery-verdicts").exists()


_PYTEST_CMD = "python -m pytest pkg/tests/test_one.py pkg/tests/test_two.py"


def _with_prime(repo: Path, plan: Path, statement: str) -> None:
    text = plan.read_text(encoding="utf-8")
    block = "prime_exit_criterion:\n  statement: >-\n    " + statement + "\n"
    plan.write_text(text.replace("---\n\n# Hand-worked", block + "---\n\n# Hand-worked", 1), encoding="utf-8")
    git_setup.run(["git", "add", "-A"], cwd=repo, check=True, **_FLAGS)
    git_setup.run(["git", "commit", "-q", "-m", "prime"], cwd=repo, check=True, **_FLAGS)


def _emit(repo: Path, plan: Path) -> str:
    out = repo / "judge.workflow.mjs"
    rd.emit_rejudge(repo_root=repo, plan_path=str(plan), out_path=str(out))
    return out.read_text(encoding="utf-8")


def test_pytest_prime_runs_test_runner_phase_before_the_judge_phase(tmp_path):
    repo, plan = _case_one(tmp_path)
    _with_prime(repo, plan, f"`{_PYTEST_CMD}` passes.")
    script = _emit(repo, plan)
    runner = script.index("phase('Prime pytest run')")
    judge = script.index("agentType: 'coordinator:exit-criterion-judge'")
    assert runner < script.index("agentType: 'coordinator:test-runner'") < judge
    assert script.count("agent(") == 2
    assert _PYTEST_CMD in script
    assert f"JSON.stringify({_result_var(script, 'Prime pytest run')})" in script
    assert "never run pytest yourself" in script


def test_pytest_prime_judge_prompt_receives_the_runner_output(tmp_path):
    repo, plan = _case_one(tmp_path)
    _with_prime(repo, plan, f"`{_PYTEST_CMD}` passes.")
    script = _emit(repo, plan)
    prime, judge = _result_var(script, "Prime pytest run"), _result_var(script, "Criterion judge")
    suffix = f'prime pytest run: " + JSON.stringify({prime})'
    assert suffix in script
    judge_call = script.index(f"const {judge} = await agent(")
    assert script.index(f"const {prime} = await agent(") < judge_call < script.index(suffix)
    assert script.index(suffix) < script.index("agentType: 'coordinator:exit-criterion-judge'")


def test_non_pytest_prime_keeps_the_judge_only_script(tmp_path):
    repo, plan = _case_one(tmp_path)
    _with_prime(repo, plan, "`coordinator/bin/some-cli --check` exits 0.")
    script = _emit(repo, plan)
    assert script.count("agent(") == 1
    assert "coordinator:test-runner" not in script
    assert "Prime pytest run" not in script


def test_brief_for_a_pytest_prime_carries_the_same_runner_step(tmp_path, capsys):
    repo, plan = _case_one(tmp_path)
    _with_prime(repo, plan, f"`{_PYTEST_CMD}` passes.")
    brief = _brief(repo, plan, capsys)
    assert set(brief) == _KEYS | {"prime_run"}
    run = brief["prime_run"]
    assert run["agent_type"] == "coordinator:test-runner"
    assert _PYTEST_CMD in run["prompt"]
    assert "prime pytest run:" in run["judge_prompt_suffix"]
    assert "never run pytest yourself" in brief["prompt"]
    script = _emit(repo, plan)
    assert _bound_literal(run["prompt"]) in script
    assert _bound_literal(brief["prompt"]) in script


def test_brief_for_a_pytest_prime_still_records_through_ident(tmp_path, capsys):
    repo, plan = _case_one(tmp_path)
    _with_prime(repo, plan, f"`{_PYTEST_CMD}` passes.")
    brief = _brief(repo, plan, capsys)
    assert rd.main([
        "record", "--judge-json", json.dumps(_judged()), "--ident", json.dumps(brief),
        "--repo-root", str(repo),
    ]) == 0


def test_falsifier_how_naming_pytest_is_the_prime_command(tmp_path):
    repo, plan = _case_one(tmp_path)
    text = plan.read_text(encoding="utf-8")
    block = (
        "prime_exit_criterion:\n  statement: the suite is green\n  falsifier:\n"
        f"    how: {_PYTEST_CMD}\n    expected_when_true: all pass\n"
    )
    plan.write_text(text.replace("---\n\n# Hand-worked", block + "---\n\n# Hand-worked", 1), encoding="utf-8")
    git_setup.run(["git", "add", "-A"], cwd=repo, check=True, **_FLAGS)
    git_setup.run(["git", "commit", "-q", "-m", "prime"], cwd=repo, check=True, **_FLAGS)
    assert rd._prime_pytest_commands(str(plan), repo) == [_PYTEST_CMD]


def _with_open_em_row(plan: Path, *, discharged: bool) -> None:
    row = (
        "- id: C3\n  title: Row C3\n  change_kind: code-edit\n  surface: C3.py\n"
        "  em_run: true\n  deferred: false\n  disposition: open\n  body: |\n    Row C3.\n"
    )
    text = plan.read_text(encoding="utf-8")
    head, fence, tail = text.rpartition("```")
    plan.write_text(head + row + fence + tail, encoding="utf-8")
    if discharged:
        entry = {"recorded_at": "2026-10-13T00:00:00Z", "evidence": "ran it", "commit": "a" * 40}
        evidence_sidecar_path(plan).write_text(yaml.safe_dump({EM_DISCHARGE_KEY: {"C3": entry}}), encoding="utf-8")


def test_an_em_discharged_open_row_is_briefed_recorded_and_stamped(tmp_path, capsys):
    repo, plan = _case_one(tmp_path)
    _with_open_em_row(plan, discharged=True)
    brief = _brief(repo, plan, capsys)
    assert rd.main([
        "record", "--judge-json", json.dumps(_judged()), "--ident", json.dumps(brief),
        "--repo-root", str(repo),
    ]) == 0
    sidecar = evidence_sidecar_path(plan)
    discharge = sidecar.read_bytes()
    sidecar.unlink()
    with pytest.raises(rs.MintRefusal, match="spine rows not coded: C3"):
        rs.mint(plan, repo, build_test_path=None)
    sidecar.write_bytes(discharge)
    assert rs.mint(plan, repo, build_test_path=None)["criterion"]["status"] == "met"


def test_an_open_row_without_a_discharge_still_refuses(tmp_path, capsys):
    repo, plan = _case_one(tmp_path)
    _with_open_em_row(plan, discharged=False)
    rc = cli_module.main(["--repo-root", str(repo), "--plan", str(plan), "--rejudge", "--as-agent-brief"])
    captured = capsys.readouterr()
    assert rc != cli_module.EXIT_OK
    assert "has rows not coded: C3" in captured.err
