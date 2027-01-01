"""research.close halts criterion_not_met while the sizing's register still owes rows."""
from __future__ import annotations

import asyncio
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

import pytest

from coordinator_core.ops import refusal_brief
from coordinator_core.testing import git_setup
from coordinator_core.ops.research_close import _handler
from coordinator_core.subagent_sandbox.plugin_root import resolve_plugin_root

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

_NOWIN = getattr(subprocess, "CREATE_NO_WINDOW", 0)
# Resolve the read-only plugin asset before the per-test home quarantine.
_ROADMAP_PLUGIN_ROOT = resolve_plugin_root()
_REL = "state/sizings/x.yaml"
_HEAD = "size: S\nresearch:\n  class: corpus\nnote: keep\n"
_OPEN = "requirement_register:\n  rows:\n  - id: T18\n    surface: s\n    status: open\n"
_SETTLED = "requirement_register:\n  rows:\n  - id: T18\n    surface: s\n    status: met\n    wired: true\n"


def _git(repo: Path, *args: str) -> str:
    r = git_setup.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", "-c", "commit.gpgsign=false", *args],
        cwd=repo, capture_output=True, text=True, check=True, creationflags=_NOWIN,
    )
    return r.stdout.strip()


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    r = tmp_path / "repo"
    r.mkdir()
    _git(r, "init", "-q")
    (r / ".git" / "info" / "exclude").write_text(".coordinator-local/\n")
    (r / "seed.txt").write_text("seed\n")
    _git(r, "add", "seed.txt")
    _git(r, "commit", "-q", "-m", "seed")
    return r


@pytest.fixture
def scratch(tmp_path: Path) -> Path:
    s = tmp_path / "scratch"
    s.mkdir()
    (s / "synthesis.md").write_text("synthesis body\n")
    return s


def _sizing(repo: Path, register: str) -> Path:
    p = repo / _REL
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(_HEAD + register, encoding="utf-8")
    return p


def _close(repo: Path, scratch: Path) -> dict:
    params = {
        "scratch_dir": str(scratch), "tier": "corpus", "run_id": "r1", "topic_slug": "topic",
        "outputs": ["synthesis.md"], "sizing": _REL,
    }
    return asyncio.run(_handler(params, repo / ".git"))


def _routes_to_research(sizing_text: str) -> bool:
    """The submit router's research-route choice for a sizing's text."""
    import yaml

    from coordinator_core.hooks.submit_engine_ask import _has_research_block

    return _has_research_block(yaml.safe_load(sizing_text))


def test_open_register_rows_halt_the_close_drop_the_block_and_commit_the_outputs(repo, scratch):
    p = _sizing(repo, _OPEN)
    assert _routes_to_research(p.read_text())
    out = _close(repo, scratch)
    assert out["exit_code"] == 1 and out["halted"] == "criterion_not_met", out
    assert out["committed"] is True and out["deliverable"] is False
    assert out["research_block_dropped"] is True
    assert [r["id"] for r in out["open_rows"]] == ["T18"]
    shown = refusal_brief.brief(out)
    assert "T18" in shown["fact"] and "met_by" in shown["next"] and "build" in shown["next"]
    assert shown["committed"] is True and shown["sha"] == out["sha"]
    assert out["next_action"]["op"] == "engine-ask refire" and _REL in out["next_action"]["fire"]
    assert "research:" not in p.read_text() and "note: keep" in p.read_text()
    committed = _git(repo, "show", f"HEAD:{_REL}")
    assert "research:" not in committed and "T18" in committed
    assert not _routes_to_research(committed) and not _routes_to_research(p.read_text())
    assert _git(repo, "status", "--porcelain", "--", _REL) == ""
    assert out["paths"] and _git(repo, "ls-files", out["trail"]) == out["trail"]
    assert _REL in _git(repo, "show", "--name-only", "--format=", "HEAD").splitlines()
    assert f'sizing: "{_REL}"' in (repo / out["trail"]).read_text()
    assert _git(repo, "show", f"HEAD:{out['paths'][0]}") == "synthesis body"


def test_an_inconclusive_spike_with_open_rows_keeps_the_block(repo, scratch):
    p = _sizing(repo, _OPEN)
    params = {
        "scratch_dir": str(scratch), "tier": "spike", "run_id": "r1", "topic_slug": "topic",
        "outputs": ["synthesis.md"], "sizing": _REL, "inconclusive": "evidence is split",
    }
    out = asyncio.run(_handler(params, repo / ".git"))
    assert out.get("research_block_dropped") is False, out
    assert "research:" in p.read_text() and _routes_to_research(_git(repo, "show", f"HEAD:{_REL}"))


def test_a_refused_commit_with_open_rows_leaves_the_sizing_byte_identical(repo, scratch, monkeypatch):
    from coordinator_core.git.commit import CommitRefused
    from coordinator_core.ops import research_close

    p = _sizing(repo, _OPEN)
    p.write_text(
        "schema: sizing-object\nintent: Implement the follow-up\n"
        "estimate:\n  tshirt: S\nroute: research\nstatus: sized\n"
        "research:\n  value_class: corpus\n  sources: [web]\n" + _OPEN,
        encoding="utf-8",
    )
    before = p.read_bytes()

    def refuse(*_a, **_k):
        assert "route: spec-dispatch" in p.read_text(encoding="utf-8")
        assert "research:" not in p.read_text(encoding="utf-8")
        raise CommitRefused("no")

    monkeypatch.setattr(research_close, "commit_paths", refuse)
    out = _close(repo, scratch)
    assert out["exit_code"] == 1 and "commit refused" in out["error"], out
    assert p.read_bytes() == before


def test_settled_register_still_closes_green_and_drops_the_block(repo, scratch):
    p = _sizing(repo, _SETTLED)
    out = _close(repo, scratch)
    assert out["exit_code"] == 0 and out["research_block_dropped"] is True, out
    assert "halted" not in out and "open_rows" not in out
    assert "research:" not in p.read_text()


_ASKED = (
    "schema: sizing-object\nintent: find out\nestimate:\n  tshirt: S\n  provisional: true\nroute: research\n"
    "detents: []\nfork: null\nxl_exit: null\nstatus: sized\n"
    "premise:\n  provenance: not-applicable\n  evidence: fixture\n"
    "research:\n  value_class: corpus\n  appetite: small\n  sources: [web]\n  questions:\n  - why?\n"
)
_ROW = "  - id: {0}\n    source_text: s\n    anchor: a\n    surface: internal\n    status: open\n    claimed_by: []\n"


def _asked_sizing(repo: Path, *rows: str, mapped: str = "", extra: str = "") -> Path:
    p = repo / _REL
    p.parent.mkdir(parents=True, exist_ok=True)
    mapping = f"  question_requirements:\n  - question: 1\n    requirements: [{mapped}]\n" if mapped else ""
    register = "requirement_register:\n  sources:\n  - doc: d\n    ref: r\n  rows:\n" + "".join(map(_ROW.format, rows))
    p.write_text(_ASKED + mapping + extra + register, encoding="utf-8")
    return p


def _committed_rows(repo: Path) -> dict:
    import yaml

    doc = yaml.safe_load(_git(repo, "show", f"HEAD:{_REL}"))
    return {r["id"]: r for r in doc["requirement_register"]["rows"]}


@pytest.mark.parametrize(("rows", "mapped"), [(("R1",), ""), (("R1", "R2"), "R1, R2")])
def test_rows_the_research_answers_are_met_by_the_close_and_no_build_is_offered(repo, scratch, rows, mapped):
    p = _asked_sizing(repo, *rows, mapped=mapped, extra="writes:\n- docs/research/x.md\n")
    out = _close(repo, scratch)
    assert out["exit_code"] == 0 and out["research_block_dropped"] is True, out
    assert not {"halted", "next_action", "open_rows"} & set(out)
    for row in _committed_rows(repo).values():
        assert row["status"] == "met" and row["wired"] is True and row["met_by"] == ["r1"]
        ran = row["wired_evidence"]["command"].split()
        assert ran[0] == "git"
        _git(repo, *ran[1:])
    assert "research:" not in p.read_text(encoding="utf-8")
    before = _git(repo, "rev-list", "--count", "HEAD")
    again = _close(repo, scratch)
    assert again["exit_code"] == 0 and again["sha"] == out["sha"] and "next_action" not in again, again
    assert _git(repo, "rev-list", "--count", "HEAD") == before


@pytest.mark.parametrize(("rows", "mapped", "extra", "still_open"), [
    (("R1", "R2"), "R1", "", ["R2"]),
    (("R1", "R2"), "", "", ["R1", "R2"]),
    (("R1",), "", "writes:\n- src/a.py\n", ["R1"]),
    (("R1",), "", "acceptance_rows:\n- statement: s\n  writes: [src/a.py]\n  check: c\n", ["R1"]),
    (("R1",), "", "  then_build: true\n", ["R1"]),
])
def test_a_row_that_still_owes_a_build_keeps_the_halt_and_the_fire(repo, scratch, rows, mapped, extra, still_open):
    _asked_sizing(repo, *rows, mapped=mapped, extra=extra)
    out = _close(repo, scratch)
    assert out["exit_code"] == 1 and out["halted"] == "criterion_not_met", out
    assert [r["id"] for r in out["open_rows"]] == still_open
    assert _REL in out["next_action"]["fire"]
    assert [i for i, r in _committed_rows(repo).items() if r["status"] == "open"] == still_open


@pytest.mark.parametrize(("rows", "mapped", "extra", "exit_code", "still_open"), [
    (("R1", "R2"), "R1", "", 0, []),
    (("R1", "R2"), "", "", 0, []),
    (("R1", "R2"), "R1", "writes:\n- src/a.py\n", 1, ["R1", "R2"]),
    (("R1", "R3", "R2"), "R1", "", 1, ["R3"]),
])
def test_an_unmapped_em_context_row_never_owes_a_build(repo, scratch, rows, mapped, extra, exit_code, still_open):
    from coordinator_core.ops.sizing_intake_contract import EM_CONTEXT_MARKER

    p = _asked_sizing(repo, *rows, mapped=mapped, extra=extra)
    text = p.read_text(encoding="utf-8").replace(
        "- id: R2\n    source_text: s\n", f'- id: R2\n    source_text: "{EM_CONTEXT_MARKER}\\ngloss"\n'
    )
    p.write_text(text, encoding="utf-8")
    out = _close(repo, scratch)
    assert out["exit_code"] == exit_code, out
    assert ("next_action" in out) is bool(still_open)
    assert [i for i, r in _committed_rows(repo).items() if r["status"] == "open"] == still_open


def test_a_design_conformance_row_under_the_em_marker_stays_open(repo, scratch):
    from coordinator_core.ops.dispatch_emit.design_conformance import ANCHOR_PREFIX
    from coordinator_core.ops.sizing_intake_contract import EM_CONTEXT_MARKER

    p = _asked_sizing(repo, "R1", "R2", mapped="R1")
    text = p.read_text(encoding="utf-8").replace(
        "- id: R2\n    source_text: s\n    anchor: a\n",
        f'- id: R2\n    source_text: "{EM_CONTEXT_MARKER}\\ngloss"\n    anchor: "{ANCHOR_PREFIX}x"\n',
    )
    p.write_text(text, encoding="utf-8")
    out = _close(repo, scratch)
    assert out["halted"] == "criterion_not_met", out
    assert [r["id"] for r in out["open_rows"]] == ["R2"]


def test_a_spike_verdict_close_settles_no_row(repo, scratch):
    _asked_sizing(repo, "R1")
    (scratch / "verdict.md").write_text(
        "---\ntitle: T\ncreated: 2026-12-04\nauthor: a\nmechanism: m\nverdict: viable\ngated_route: null\n---\n",
        encoding="utf-8",
    )
    params = {"scratch_dir": str(scratch), "tier": "spike", "run_id": "r1", "topic_slug": "topic", "sizing": _REL}
    out = asyncio.run(_handler(params, repo / ".git"))
    assert out["halted"] == "criterion_not_met", out
    assert _committed_rows(repo)["R1"]["status"] == "open"


def test_a_refused_commit_leaves_the_answered_rows_byte_identical(repo, scratch, monkeypatch):
    from coordinator_core.git.commit import CommitRefused
    from coordinator_core.ops import research_close

    p = _asked_sizing(repo, "R1")
    before = p.read_bytes()

    def refuse(*_a, **_k):
        raise CommitRefused("no")

    monkeypatch.setattr(research_close, "commit_paths", refuse)
    out = _close(repo, scratch)
    assert out["exit_code"] == 1 and "commit refused" in out["error"], out
    assert p.read_bytes() == before


def _cli(repo: Path, params: dict, cwd: Path) -> dict:
    """The close through ``python -m coordinator_core.invoke`` from outside the repo; the stdout JSON."""
    engine_root = Path(__file__).resolve().parents[3]
    env = {**os.environ, "PYTHONPATH": str(engine_root)}
    r = subprocess.run(
        [sys.executable, "-m", "coordinator_core.invoke", "research.close", json.dumps(params),
         "--repo", str(repo), "--allow-unstamped-dispatch"],
        cwd=cwd, env=env, capture_output=True, text=True, creationflags=_NOWIN, timeout=300,
    )
    return json.loads(r.stdout)


def test_the_cli_names_the_landed_commit_and_the_open_row_not_a_missing_record(repo, scratch, tmp_path):
    _sizing(repo, _OPEN)
    params = {
        "scratch_dir": str(scratch), "tier": "corpus", "run_id": "r1", "topic_slug": "topic",
        "outputs": ["synthesis.md"], "sizing": _REL,
    }
    shown = _cli(repo, params, tmp_path)
    assert shown["refused"] == "criterion_not_met" and shown["committed"] is True, shown
    assert shown["sha"] == _git(repo, "rev-parse", "HEAD") and len(shown["sha"]) == 40
    assert "T18" in shown["fact"]
    assert "not written" not in json.dumps(shown) and "refusal-fact-missing" not in json.dumps(shown)


def test_a_reclose_after_the_halt_stays_halted_and_adds_no_commit(repo, scratch):
    _sizing(repo, _OPEN)
    first = _close(repo, scratch)
    before = int(_git(repo, "rev-list", "--count", "HEAD"))
    again = _close(repo, scratch)
    assert again["halted"] == "criterion_not_met" and again["exit_code"] == 1, again
    assert again["sha"] == first["sha"] and int(_git(repo, "rev-list", "--count", "HEAD")) == before
    assert again["next_action"] == first["next_action"] and again["open_rows"] == first["open_rows"]


def test_new_build_requirement_after_successful_research_close_has_explicit_recovery(repo, scratch):
    import yaml
    from coordinator_core.ops.dispatch_emit.ask_gate import gate
    from coordinator_core.sizing_assemble import amend_route

    doc = {
        "schema": "sizing-object", "intent": "Research the topic",
        "estimate": {"tshirt": "S", "provisional": True},
        "route": "research", "detents": [], "fork": None, "xl_exit": None,
        "status": "sized", "premise": {"provenance": "read", "evidence": "fixture"},
        "research": {"value_class": "corpus", "sources": ["web"]},
        "exit_criterion": {"statement": "research complete", "accepted": None},
        "interaction_mode": "ceo",
        "requirement_register": {"sources": [{"doc": _REL, "ref": "ask"}], "rows": [
            {"id": "T18", "source_text": "Research the topic", "surface": "internal",
             "status": "met", "wired": True}]},
    }
    p = _sizing(repo, _SETTLED)
    p.write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")
    closed = _close(repo, scratch)
    assert closed["exit_code"] == 0 and closed["research_block_dropped"], closed
    doc = yaml.safe_load(p.read_text())
    assert doc["route"] == "research" and "research" not in doc

    # Model the explicit new requirement appended by a later revision.
    doc["requirement_register"]["rows"].append({
        "id": "T19", "source_text": "Implement the follow-up", "surface": "internal", "status": "open",
    })
    p.write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")
    refused = gate(repo, _REL)
    assert refused.halt and "sizing-assemble --amend-route" in refused.halt["reason"], refused
    amended = amend_route(repo, _REL, "spec-dispatch")
    assert amended["route"] == "spec-dispatch"
    verdict = gate(repo, _REL)
    assert verdict.halt is None and verdict.arm == "s", verdict


@pytest.mark.parametrize("size, xl_exit, expected_route, arm, uncertain_programme", [
    pytest.param("S", None, "spec-dispatch", "s", False, id="small"),
    pytest.param("XXL", "roadmap", "roadmap", "roadmap", False, id="recorded-roadmap"),
    pytest.param("XXL", None, "roadmap", "roadmap", False, id="programme-after-explicit-amend"),
    pytest.param("XXL", None, "roadmap", "roadmap", True, id="programme-without-build-signal"),
    pytest.param("S", None, "spec-dispatch", "s", False, id="small-warm"),
])
def test_research_close_refire_starts_build_from_foreign_cwd(
    repo, scratch, tmp_path, monkeypatch, size, xl_exit, expected_route, arm, uncertain_programme,
):
    import yaml
    from coordinator_core.hooks import submit_engine_ask
    from coordinator_core.ops.dispatch_emit import ask_compose, ask_gate
    from coordinator_core.ops.dispatch_emit.sizing_fire import effective_route
    from coordinator_core.ops.workflow_fire import fire
    from coordinator_core.session.caller_env import bind_caller_env
    from coordinator_core.sizing_assemble import amend_route

    p = _sizing(repo, _OPEN)
    doc = {
        "schema": "sizing-object", "intent": "implement the follow-up",
        "estimate": {"tshirt": size, "provisional": True},
        "route": "research", "detents": [], "fork": None, "xl_exit": xl_exit,
        "status": "sized", "premise": {"provenance": "read", "evidence": "fixture"},
        "deliverable_id": "dlv-refire-test-abc123", "interaction_mode": "ceo",
        "exit_criterion": {"statement": "implement the follow-up", "accepted": {
            "pm_quote": "approved", "on": "2026-12-23", "mode": "ceo"}},
        "research": {"value_class": "corpus", "sources": ["web"]},
        "requirement_register": {"sources": [{"doc": _REL, "ref": "relayed ask"}],
            "rows": [{"id": "T18", "surface": "internal",
            "source_text": "implement the follow-up", "status": "open", "claimed_by": []}]},
    }
    if size == "XXL":
        doc["intent"] = ("With the workers of the other hosts, run an ongoing programme that identifies why the "
                         "sample tool is slower than its baseline on each host and attacks each reason, with "
                         "aligned changes made by the workers of both repositories.")
        doc["requirement_register"]["rows"] = [{
            "id": "R1", "source_text": "work with the lead of each other host -- your goal is the same as theirs.  "
            "your ongoing task, with their help, will be to identify the reasons why the sample tool is slower than "
            "its baseline on each host, and to attack those reasons.  use subagents to help you.  "
            "the workers of both repositories are the ones who will make the changes that you agree on.",
            "anchor": "relayed", "surface": "internal", "status": "open", "claimed_by": [],
        }]
        doc["detents"] = ["exit_criterion_pending", "goal_setting_pm_gated", "xxl_unprobed",
                          "xxl_infra_check_owed", "premise_unproven"]
        doc["exit_criterion"] = {"statement": "Comparing, for each host, the re-measured cells of the sample tool "
                                 "against their same-model baselines shows engine_used true, the objective check "
                                 "passing, lower cost and a blind verdict no worse than the baseline, and comparing "
                                 "the loss register against those cells shows every recorded loss reason with cell "
                                 "evidence, an owning repo and either a landed fix or a recorded ruling.",
                                 "accepted": None}
        if uncertain_programme:
            doc["exit_criterion"] = {
                "statement": "Every recorded loss reason has cell evidence, an owner and a recorded ruling.",
                "accepted": None,
            }
        from coordinator_core.ops.dispatch_emit.read_only_ask import sizing_requests_build, sizing_rules_out_builds

        assert not sizing_requests_build(doc) and not sizing_rules_out_builds(doc)
        plugin_root = _ROADMAP_PLUGIN_ROOT
        assert plugin_root and (Path(plugin_root) / "workflows" / "roadmap-blitz.mjs").is_file()
        monkeypatch.setenv("CLAUDE_PLUGIN_ROOT", plugin_root)
    p.write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(ask_compose, "_read_plan_blitz",
                        lambda: "export const meta = { phases: [{ title: 'Plan' }] };\nreturn {};\n")
    monkeypatch.setattr(submit_engine_ask, "_is_first_turn", lambda _: True)
    sid = "11111111-2222-3333-4444-555555555555"
    monkeypatch.setenv("COORDINATOR_SESSION_ID", sid)

    popen = subprocess.Popen
    spawned = []

    def count_spawn(command, *args, **kwargs):
        spawned.append(command)
        return popen(command, *args, **kwargs)

    monkeypatch.setattr(subprocess, "Popen", count_spawn)
    close_t0 = time.process_time()
    closed = _close(repo, scratch)
    close_ms = (time.process_time() - close_t0) * 1000
    close_spawns = len(spawned)
    assert closed["committed"] and closed["halted"] == "criterion_not_met", closed
    assert closed["sha"] == _git(repo, "rev-parse", "HEAD")
    committed_doc = yaml.safe_load(_git(repo, "show", f"HEAD:{_REL}"))
    assert committed_doc["exit_criterion"] == doc["exit_criterion"]
    if size == "XXL":
        assert committed_doc["requirement_register"] == doc["requirement_register"]
        assert "research" not in committed_doc
    if size == "XXL" and xl_exit is None:
        assert committed_doc["route"] == ("research" if uncertain_programme else "goal-setting")
        assert committed_doc["xl_exit"] is None
        hold = ask_gate.gate(repo, _REL)
        assert hold.halt, hold
        if uncertain_programme:
            assert "no research block" in hold.halt["reason"]
        else:
            assert hold.halt["route"] == "goal-setting", hold
        # The owner can select the roadmap explicitly; close supplies the exact recovery.
        recovery = closed["next_action"]
        assert recovery["op"] == "sizing-assemble amend-route"
        assert recovery["requires"] == "explicit roadmap route decision"
        assert recovery["argv"] == ["--amend-route", _REL, "--route", "roadmap"]
        _, sizing, _, successor = recovery["argv"]
        assert amend_route(repo, sizing, successor)["route"] == "roadmap"
        action = recovery["then"]["fire"]
    else:
        action = closed["next_action"]["fire"]
    match = re.fullmatch(r'Workflow\(\{name: ("[^"]+"), args: (\{.*\})\}\)', action)
    assert match, action
    payload = {"tool_name": "Workflow", "tool_input": {
        "name": json.loads(match[1]), "args": json.loads(match[2])},
        "session_id": sid, "cwd": str(repo), "transcript_path": str(repo / "session.jsonl")}
    spawned.clear()
    admissions = []
    gate = ask_gate.gate

    def observe_gate(*args, **kwargs):
        t0 = time.process_time()
        verdict = gate(*args, **kwargs)
        admissions.append((verdict, (time.process_time() - t0) * 1000))
        return verdict

    monkeypatch.setattr(ask_gate, "gate", observe_gate)
    emit_t0 = time.process_time()
    with bind_caller_env({"COORDINATOR_SESSION_ID": sid, "COORDINATOR_AGENT_ROLE": "em"}):
        envelope = submit_engine_ask.evaluate(payload)
    emit_ms = (time.process_time() - emit_t0) * 1000
    emit_spawns = len(spawned)
    hook = envelope["hookSpecificOutput"]
    assert hook["permissionDecision"] == "allow", hook.get("permissionDecisionReason")
    script = Path(hook["updatedInput"]["scriptPath"])
    assert script.is_file(), envelope
    route = effective_route(yaml.safe_load(p.read_text()))
    assert route == expected_route
    assert admissions and admissions[0][0].arm == arm and admissions[0][0].halt is None, admissions

    # Isolate only the paid worker spawn. The normal launcher still reserves and records the start.
    from types import SimpleNamespace
    starts = []

    def local_start(command, **kwargs):
        if command[0] == "fixture-claude":
            starts.append((command, kwargs["cwd"]))
            return SimpleNamespace(pid=os.getpid(), poll=lambda: None)
        return popen(command, **kwargs)

    monkeypatch.setattr(fire, "resolve_plugin_dir", lambda: str(repo))
    monkeypatch.setattr(fire.subprocess, "Popen", local_start)
    receipt = fire.fire_workflow(str(script), cwd=str(repo), run_id=script.name.removesuffix(".workflow.mjs"),
                                 claude_bin="fixture-claude", caller_session_id=sid)
    assert len(starts) == 1 and Path(starts[0][1]) == repo
    assert receipt["state"] == "running" and receipt["execution_started"] and receipt["fire_id"], receipt
    print(f"close={closed['sha']} action={action} route={route} fire_id={receipt['fire_id']} "
          f"state={receipt['state']} close_ms={close_ms:.1f} close_spawns={close_spawns} "
          f"refire_ms={emit_ms:.1f} refire_spawns={emit_spawns} "
          f"admission_arm={admissions[0][0].arm} gate_ms={admissions[0][1]:.1f}")


@pytest.mark.parametrize("intent, size, detents, source_text", [
    ("Research the topic", "S", [], "Research the topic"),
    ("Research only, no builds", "XXL", ["goal_setting_pm_gated"], "Research the topic"),
    ("Research only", "XXL", ["goal_setting_pm_gated"], "Research the topic"),
    ("Coordinate the programme", "XXL", ["goal_setting_pm_gated"], "Research only"),
])
def test_open_research_only_rows_do_not_offer_an_impossible_build_refire(repo, scratch, intent, size, detents, source_text):
    import yaml

    p = _sizing(repo, _OPEN)
    doc = {
        "schema": "sizing-object", "intent": intent,
        "estimate": {"tshirt": size}, "route": "research", "status": "sized", "detents": detents,
        "research": {"value_class": "corpus", "sources": ["web"]},
        "requirement_register": {"sources": [{"doc": _REL, "ref": "ask"}], "rows": [
            {"id": "T18", "source_text": source_text, "status": "open", "surface": "internal"},
        ]},
    }
    p.write_text(yaml.safe_dump(doc), encoding="utf-8")
    closed = _close(repo, scratch)
    assert closed["committed"] and closed["research_block_dropped"]
    assert yaml.safe_load(p.read_text())["route"] == "research"
    assert "fire" not in closed["next_action"] and "then" not in closed["next_action"]
    assert "reconcile" in closed["next"]
