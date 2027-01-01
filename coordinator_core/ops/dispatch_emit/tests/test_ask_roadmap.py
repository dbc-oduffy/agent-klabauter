"""warp roadmap arm: a roadmap sizing is accepted and composes the four stages in order."""

from __future__ import annotations

import json
import re
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from coordinator_core.machine_resolver import registry_get
from coordinator_core.ops._workflow_contract import Severity, run_checks
from coordinator_core.testing import git_setup
from coordinator_core.ops.dispatch_emit import ask_compose
from coordinator_core.ops.dispatch_emit.ask_brief import EmBrief
from coordinator_core.ops.dispatch_emit.ask_gate import gate
from coordinator_core.ops.dispatch_emit.ask_roadmap import approver_for
from coordinator_core.ops.dispatch_emit.sizing_fire import (
    ARM_M_PLUS,
    ARM_ROADMAP,
    effective_route,
    resolve_arm,
)
from coordinator_core.ops.dispatch_emit.tests.conftest import REVIEW_KW
from coordinator_core.win_portability import no_console_creationflags

REL = "state/sizings/2026-10-02-rm.yaml"
ACCEPTED = {"pm_quote": "yes", "on": "2026-10-02", "mode": "pm"}
_PB = "  async function planBlitz(args) {\n    return { ready: [] };\n  }"
_RB = "export const meta = { name: 'rb', phases: [{ title: 'Synthesize', detail: 'x' }] };\nreturn { gate_report_path: 'g.json' };"


@pytest.fixture(autouse=True)
def _readable_script_text(monkeypatch):
    monkeypatch.setattr(ask_compose._emit, "_WORKFLOW_SCRIPT_BYTE_CAP", 10**9)
    monkeypatch.setattr(ask_compose, "_OVERFLOW_TEXT_BYTES", 10**9)


@pytest.fixture
def repo(tmp_path, monkeypatch):
    (tmp_path / "state" / "sizings").mkdir(parents=True)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("COORDINATOR_SESSION_ID", "11111111-2222-3333-4444-555555555555")
    monkeypatch.delenv("DELIVERABLE_ID", raising=False)
    return tmp_path


def _put(repo, route="roadmap", xl_exit=None, mode="pm", tshirt="XL"):
    doc = {
        "schema": "sizing-object", "name": "rm", "intent": "an XL job",
        "estimate": {"tshirt": tshirt, "provisional": True}, "route": route,
        "detents": [], "fork": None, "xl_exit": xl_exit, "status": "sized",
        "premise": {"provenance": "not-applicable", "evidence": "fixture"},
        "deliverable_id": "dlv-fixture-abc123", "interaction_mode": mode,
        "exit_criterion": {"statement": "done", "accepted": ACCEPTED},
    }
    (repo / REL).write_text(yaml.safe_dump(doc), encoding="utf-8", newline="\n")
    return doc


def _compose(repo, **over):
    kw = dict(
        repo_root=repo.as_posix(), prompt=None, sizing_rel=REL, run_id="r1", session_id=None,
        wrap_stage=lambda t, **_kw: (_PB, ["Plan"]), plan_blitz_text="stub", roadmap_blitz_text=_RB,
        plan_blitz_args={"x": 1}, **REVIEW_KW,
    )
    kw.update(over)
    return ask_compose.compose_ask_script(**kw)


def test_roadmap_route_is_not_refused_and_mints_no_baton(repo):
    _put(repo)
    verdict = gate(repo, REL)
    assert verdict.halt is None and verdict.arm == ARM_ROADMAP and verdict.baton is None


def test_pm_decision_with_roadmap_exit_resolves_to_roadmap(repo):
    _put(repo, route="pm-decision", xl_exit="roadmap")
    assert gate(repo, REL).arm == ARM_ROADMAP


@pytest.mark.cadence
@pytest.mark.spawns_process
def test_pm_decision_with_accept_multi_session_resolves_to_plan(repo):
    git_setup.run(["git", "init", "-q", str(repo)], capture_output=True, **no_console_creationflags())
    doc = _put(repo, route="pm-decision", xl_exit="accept_multi_session")
    assert effective_route(doc) == "plan" and resolve_arm(doc) == ARM_M_PLUS
    verdict = gate(repo, REL)
    assert verdict.halt is None and verdict.arm == ARM_M_PLUS and verdict.baton


def test_unresolved_pm_decision_records_the_default_exit_instead_of_halting_as_room(repo):
    git_setup.run(["git", "init", "-q", str(repo)], capture_output=True, **no_console_creationflags())
    _put(repo, route="pm-decision", xl_exit=None)
    verdict = gate(repo, REL)
    assert verdict.halt is None
    assert yaml.safe_load((repo / REL).read_text(encoding="utf-8"))["xl_exit"]


def test_a_room_owned_route_still_refuses_as_room(repo):
    git_setup.run(["git", "init", "-q", str(repo)], capture_output=True, **no_console_creationflags())
    _put(repo, route="shape", xl_exit=None)
    halt = gate(repo, REL).halt
    assert halt["kind"] == "room" and halt["route"] == "shape"


def test_composed_script_chains_gate_roadmap_plan_and_one_commit_in_order(repo):
    _put(repo)
    script = _compose(repo)
    marks = ["roadmapBlitz({", "planBlitz({", "_nextAction = { kind: 'terminal_commit'", "phase('commit')"]
    pos = [script.index(m, script.index("phase('gate')")) for m in marks]
    assert pos == sorted(pos)
    assert "gateReportPath: _rb.gate_report_path" in script and "batons: w.batons" in script
    assert "_rb?.stage?.waves" in script
    for gone in ("label: 'waves'", "label: 'execute'", "label: 'workstream-complete'", "phase('execute')"):
        assert gone not in script
    assert not any(f.severity is Severity.ERROR for f in run_checks(script))


def test_a_stage_reply_that_lost_its_waves_refills_them_from_the_frozen_report_before_the_halt(repo):
    _put(repo)
    script = _compose(repo)
    refill = script.index("label: 'frozen-waves'")
    assert script.index("let _waves = [...(_rb?.stage?.waves") < script.index("if (!_waves.length && _rb?.gate_report_path)") < refill
    assert refill < script.index("'roadmap-blitz stage reply carries no waves'")
    assert "roadmap.blitz_stage" in script and "read_gate_report: _rb.gate_report_path" in script


def test_a_truncated_stage_reply_is_recovered_from_disk_before_the_no_gate_report_halt(repo):
    _put(repo)
    script = _compose(repo)
    recover = script.index("label: 'blitz-stage-read'", script.index("read_staged: { roadmap_id"))
    halt = script.index("'roadmap-blitz returned no gate_report_path'")
    assert script.index("_rb = await roadmapBlitz(") < recover < halt
    assert "read_staged: { roadmap_id: _rb.roadmapId, trail_dir: 'scratch/warp/r1/roadmap-blitz' }" in script
    # the rebuild needs BOTH disk facts; either missing leaves _rb alone and the halt stands
    assert "if (_disk?.gate_report_path && _disk?.approval_record)" in script
    halt_guard = "if (!_rb || (!_rb.gate_report_path && !_rb.sidecar_advisory))"
    assert halt_guard in script
    assert "label: 'frozen-waves'" in script and script.index(halt_guard) < script.index("label: 'frozen-waves'")


_SIDECAR_CLI = "/h/bin/coordinator-doc-new-provision"


def _roadmap_call(script: str) -> str:
    start = script.index("_rb = await roadmapBlitz(")
    return script[start : script.index("});", start)]


def test_the_roadmap_blitz_call_carries_the_provisioned_sidecar_cli(repo):
    _put(repo)
    script = _compose(repo, plan_blitz_args={"provisionSidecarCli": _SIDECAR_CLI, "leanAgentsAvailable": True})
    assert f"provisionSidecarCli: '{_SIDECAR_CLI}'" in _roadmap_call(script)


def test_no_resolved_sidecar_cli_adds_no_key_to_the_roadmap_blitz_call(repo):
    _put(repo)
    assert "provisionSidecarCli" not in _compose(repo, plan_blitz_args={"x": 1})


def _run_roadmap_blitz_reply(reply: dict, records: list[str], disk: dict | None = None) -> dict:
    """Runs the composed roadmap-blitz stage lines in node against a scripted reply; returns the stage
    call count, the halt, the advisory and whether the waves block would run."""
    import shutil

    from coordinator_core.ops.dispatch_emit.ask_roadmap import roadmap_stage_lines

    node = shutil.which("node")
    if not node:
        pytest.skip("node not on PATH")
    lines = roadmap_stage_lines(repo_root="/r", run_id="r1", interaction_mode="pm", plan_blitz_args={"x": 1})
    halt_at = next(i for i, ln in enumerate(lines) if "'roadmap-blitz returned no gate_report_path'" in ln)
    guard = lines[halt_at + 2].strip()
    assert guard.startswith("if (") and guard.endswith(") {")
    body = "\n".join(lines[: halt_at + 2])
    program = (
        "const REPO_ROOT = '/r', _sizingRel = 's', _runId = 'r1'; let _halted = null, _rb = null, _calls = 0;\n"
        "const phase = () => {}; const log = () => {};\n"
        f"const _reply = {json.dumps(reply)}, _records = {json.dumps(records)}, _diskReply = {json.dumps(disk or {})};\n"
        "const roadmapBlitz = async () => { _calls++; return _reply; };\n"
        "const agent = async (p) => (String(p).includes('review-*.md') ? { records: _records } : _diskReply);\n"
        "(async () => {\n" + body + "\n"
        f"process.stdout.write(JSON.stringify({{ calls: _calls, halted: _halted, advisory: _rb?.sidecar_advisory ?? null, "
        f"wavesRun: !!({guard[4:-3]}) }}));\n"
        "})();\n"
    )
    done = subprocess.run(
        [node, "-"], input=program, capture_output=True, text=True, timeout=30, **no_console_creationflags(),
    )
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout)


_BLOCKED = {"gate_report_path": None, "incidents": [{"role": "review:x", "kind": "review-blocked"}]}


@pytest.mark.cadence
@pytest.mark.spawns_process
def test_a_sidecar_only_review_block_with_records_proceeds_with_an_advisory_and_never_reruns():
    got = _run_roadmap_blitz_reply(_BLOCKED, ["scratch/warp/r1/roadmap-blitz/review-a.md"])
    assert got["halted"] is None and got["calls"] == 1
    assert got["advisory"]["records"] == ["scratch/warp/r1/roadmap-blitz/review-a.md"]
    assert got["wavesRun"] is False


@pytest.mark.cadence
@pytest.mark.spawns_process
def test_a_review_block_with_no_review_records_still_halts():
    got = _run_roadmap_blitz_reply(_BLOCKED, [])
    assert got["halted"]["reason"] == "roadmap-blitz returned no gate_report_path"
    assert got["calls"] == 1 and got["advisory"] is None


@pytest.mark.cadence
@pytest.mark.spawns_process
def test_a_reply_without_a_review_blocked_incident_still_halts_even_with_records_on_disk():
    got = _run_roadmap_blitz_reply({"gate_report_path": None, "incidents": []}, ["scratch/x/review-a.md"])
    assert got["halted"] is not None and got["advisory"] is None


@pytest.mark.cadence
@pytest.mark.spawns_process
def test_a_gate_report_recovered_from_disk_runs_the_waves_and_records_no_advisory():
    disk = {"gate_report_path": "g.json", "approval_record": {"path": "a"}, "waves": []}
    got = _run_roadmap_blitz_reply({**_BLOCKED, "roadmapId": "rm"}, ["scratch/x/review-a.md"], disk)
    assert got["halted"] is None and got["advisory"] is None and got["wavesRun"] is True


def test_the_composed_script_has_no_retry_and_the_halt_and_waves_guard_read_the_advisory(repo):
    _put(repo)
    script = _compose(repo, plan_blitz_args={"provisionSidecarCli": _SIDECAR_CLI})
    assert script.count("_rb = await roadmapBlitz(") == 1
    assert "if (!_rb || (!_rb.gate_report_path && !_rb.sidecar_advisory))" in script
    assert "scratch/warp/r1/roadmap-blitz/review-*.md" in script
    listing = script.split("review-*.md", 1)[1].split("Commit nothing", 1)[0]
    assert "names roadmap id " in listing and "_rb.roadmapId" in listing
    assert not any(f.severity is Severity.ERROR for f in run_checks(script))


def _engine_roadmap_blitz_text(load, refused) -> str:
    """roadmap-blitz.mjs text from the first resolving plugin root; none resolving skips the test naming every candidate."""
    content_root = registry_get("engine.working_repos.content_root")
    config = Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude")
    candidates: list[str | None] = [
        None,
        str(Path(content_root) / "coordinator") if content_root else None,
    ]
    for entry in dict.fromkeys([*os.environ.get("PYTHONPATH", "").split(os.pathsep), *sys.path]):
        if entry:
            base = Path(entry).resolve()
            candidates.append(str(base / "coordinator"))
    try:
        registry = json.loads((config / "plugins" / "installed_plugins.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        registry = {}
    for key, installs in (registry.get("plugins", {}) if isinstance(registry, dict) else {}).items():
        if key.startswith("coordinator@") and isinstance(installs, list):
            for install in installs:
                path = install.get("installPath") if isinstance(install, dict) else None
                if path:
                    candidates += [str(Path(path) / "coordinator"), path]
    tried = []
    for root in candidates:
        try:
            return load(root)
        except refused as exc:
            tried.append(f"{root or 'ambient plugin root'}: {exc}")
    pytest.skip("roadmap-blitz.mjs not resolvable on this machine; tried: " + "; ".join(tried))


def test_the_retry_guard_matches_the_engine_workflow_incident_kind_and_sidecar_arg():
    from coordinator_core.ops.dispatch_emit.ask_roadmap import (
        ROADMAP_STAGE_FN,
        AskPlanBlitzRefused,
        load_roadmap_blitz_text,
        wrap_roadmap_stage,
    )

    text = _engine_roadmap_blitz_text(load_roadmap_blitz_text, AskPlanBlitzRefused)
    assert "const incident = (role, kind, detail) => agentIncidents.push({ role, kind, detail })" in text
    assert re.search(r"incident\(`review:[^`]*`, 'review-blocked',", text)
    assert "incidents: agentIncidents" in text
    assert "str(parsedArgs.provisionSidecarCli)" in text
    assert "${PROVISION_SIDECAR_CLI} --type review-findings" in text
    marker = "coordinator-doc-new --type review-findings"
    assert marker in text, marker
    fallback = text.split(marker, 1)[1].split("never invent a path", 1)[0]
    assert "--slice" in fallback and "--scope" in fallback
    fn, _ = wrap_roadmap_stage(text)
    assert fn.startswith(f"async function {ROADMAP_STAGE_FN}(args)")


def test_roadmap_gate_verdict_is_an_engine_literal_with_no_gate_agent(repo):
    (repo / ".git").mkdir(exist_ok=True)
    _put(repo)
    script = _compose(repo)
    gate_line = script[script.index("  const _gate = "):].split("\n", 1)[0]
    assert "agent(" not in gate_line and "await" not in gate_line
    assert json.loads(gate_line.split("= ", 1)[1].rstrip(";"))["arm"] == ARM_ROADMAP
    assert "label: 'gate'" not in script and "dispatch.ask_gate" not in script


def test_roadmap_gate_refusal_halts_in_the_literal_and_a_handler_failure_is_a_refusal(repo, monkeypatch):
    _put(repo)
    refused = {"arm": None, "halt": {"kind": "refusal", "reason": "x"}}
    script = _compose(repo, gate_reply=refused)
    assert json.loads(script[script.index("  const _gate = "):].split("\n", 1)[0].split("= ", 1)[1].rstrip(";")) == refused
    from coordinator_core.ops.dispatch_emit import ask_gate

    def boom(params, repo_root=None):
        raise RuntimeError("boom")

    monkeypatch.setattr(ask_gate, "_handler", boom)
    reply = ask_compose.compose_time_gate_reply(repo.as_posix(), {"sizing_path": REL, "writes": []}, sizing_rel=REL)
    assert reply["arm"] is None and reply["halt"]["kind"] == "refusal" and "boom" in reply["halt"]["reason"]
    monkeypatch.setattr(ask_gate, "_handler", lambda p, repo_root=None: {"held": "peer-merge-open", "held_by": "r9"})
    held = ask_compose.compose_time_gate_reply(repo.as_posix(), {"sizing_path": REL, "writes": []}, sizing_rel=REL)
    assert held["halt"]["kind"] == "refusal" and "peer-merge-open" in held["halt"]["reason"] and "r9" in held["halt"]["reason"]


_BRIEF = EmBrief(text="the EM's framing", source="inline", context=())


def _briefed(repo, **over):
    return _compose(repo, wrap_stage=lambda t, **kw: (_PB, ["Plan"]), **over)


def test_a_roadmap_sizing_with_a_brief_composes_and_runs_both_stages_under_it(repo):
    _put(repo)
    script = _briefed(repo, em_brief=_BRIEF, in_run_commit=True)
    assert "which this script does not embed" not in script
    assert "chained run did not start" not in script[script.index("_gate.arm === 'roadmap'") : script.index("  if (!_viaRoadmap) {")]
    marks = ["roadmapBlitz({", "planBlitz({", "_nextAction = { kind: 'terminal_commit'", "phase('commit')"]
    pos = [script.index(m, script.index("_viaRoadmap = true;")) for m in marks]
    assert pos == sorted(pos)
    stage = script[script.index("async function roadmapBlitz(") :]
    assert stage.split("\n", 2)[1] == "const agent = (p, o) => _askAgent(_EM_BRIEF + p, o);"
    assert not any(f.severity is Severity.ERROR for f in run_checks(script))


def test_a_roadmap_sizing_with_an_em_size_composes_in_the_body_that_carries_it(repo):
    _put(repo)
    script = _briefed(repo, em_size="M")
    assert 'em_size: "M"' in script and "roadmapBlitz({" in script
    assert "_EM_BRIEF" not in script


def test_a_roadmap_sizing_with_neither_brief_nor_size_stays_the_standalone_script(repo):
    _put(repo)
    script = _compose(repo)
    assert "em_size" not in script and "_EM_BRIEF" not in script and "_askAgent" not in script


def test_a_briefed_roadmap_sizing_refuses_when_the_roadmap_stage_cannot_load(repo):
    _put(repo)
    with pytest.raises(ask_compose.AskComposeRefused, match="roadmap stage cannot be embedded"):
        _briefed(repo, em_brief=_BRIEF, roadmap_blitz_text="no meta block here")


@pytest.mark.parametrize(
    "mode,approver", [("hands-on", "pm"), ("pm", "apm"), ("ceo", "apm")]
)
def test_approver_follows_interaction_mode(repo, mode, approver):
    _put(repo, mode=mode)
    assert approver_for(mode) == approver
    assert f"approver: '{approver}'" in _compose(repo)


def test_non_roadmap_script_is_unchanged_by_the_roadmap_arm(repo, monkeypatch):
    _put(repo, route="plan")
    with_arm = _compose(repo)
    monkeypatch.setattr(ask_compose, "ARM_ROADMAP", "never")
    assert with_arm == _compose(repo)
    assert "roadmapBlitz" not in with_arm


# roadmap-blitz.mjs meta as landed at coordinator-content-repo bd56e7cb55: Fill stubs became Stage.
_RB_LANDED = (
    "export const meta = { name: 'rb', phases: ["
    + ", ".join(f"{{ title: '{t}', detail: 'x' }}" for t in ("Synthesize", "Substantiate", "Review", "Approve", "Stage"))
    + "] };\nreturn { gate_report_path: 'g.json' };"
)


def test_phase_titles_follow_the_landed_roadmap_blitz_meta(repo):
    _put(repo)
    script = _compose(repo, roadmap_blitz_text=_RB_LANDED)
    phases = script.split("phases: [", 1)[1].split("]", 1)[0]
    for title in ("Synthesize", "Substantiate", "Review", "Approve", "Stage"):
        assert f"'{title}'" in phases
    assert "Fill stubs" not in script and "Size review" not in script


def test_unfired_is_declared_and_collects_every_plan_blitz_bucket(repo):
    from coordinator_core.ops.dispatch_emit.ask_fanout_contract import PLAN_BLITZ_UNFIRED_BUCKETS

    _put(repo)
    script = _compose(repo)
    assert "const _unfired = [];" in script
    for key, reason in PLAN_BLITZ_UNFIRED_BUCKETS:
        assert f'["{key}", "{reason}"]' in script, key
    assert "'absent-from-wave-reply'" in script and "'wave-not-run'" in script
    assert script.index("_unfired.push") < script.index("plan-blitz surfaced items to the PM")


def test_unfired_rides_the_next_action_and_both_returns(repo):
    _put(repo)
    script = _compose(repo)
    assert "parent_sizing: _sizingRel, not_fired: _unfired" in script
    assert "not_fired: _commit?.fanout?.not_fired ?? _unfired" in script
    assert len(script.encode("utf-8")) < ask_compose._emit._WORKFLOW_SCRIPT_BYTE_CAP


def test_over_cap_refusal_names_largest_component_and_bytes(repo, monkeypatch):
    _put(repo)
    big = "  // " + "x" * 3000
    monkeypatch.setattr(ask_compose._emit, "_WORKFLOW_SCRIPT_BYTE_CAP", 100)
    with pytest.raises(ask_compose.AskComposeRefused) as ei:
        _compose(repo, roadmap_blitz_text=_RB + "\n" + big)
    msg = str(ei.value)
    assert "100-byte cap" in msg and "largest inlined component" in msg
    assert "(" in msg.split("component ", 1)[1] and "bytes)" in msg


def test_unfired_is_in_the_run_embedded_roadmap_return(repo, monkeypatch):
    from coordinator_core.ops.dispatch_emit import emit

    monkeypatch.setattr(emit, "_WORKFLOW_SCRIPT_BYTE_CAP", 10**9)
    _put(repo, route="pm-decision", mode="ceo")
    script = _compose(repo, in_run_commit=True)
    assert "const _unfired = [];" in script
    assert "ready: _ready, fanout: _commit?.fanout ?? null, not_fired: _commit?.fanout?.not_fired ?? _unfired }" in script


def test_waves_pass_plan_blitz_batons_only_with_no_size_review_switch(repo):
    """DoE bd56e7cb55 folded Size review into Size; a sized baton (`sized: true`) already skips the
    scout, so the wave call carries no extra switch."""
    _put(repo)
    call = _compose(repo).split("planBlitz({", 1)[1].split("})", 1)[0]
    assert "batons: w.batons" in call
    assert "sizeReview" not in call and "skipSizeReview" not in call


def test_roadmap_no_ready_halt_appends_pulled_reasons(repo):
    _put(repo)
    script = _compose(repo)
    assert "const _pulled = [];" in script
    assert "for (const p of (_pb?.pulled ?? [])) _pulled.push(p);" in script
    assert script.index("_pulled.push") < script.index("plan-blitz reported no ready plan")
    assert "'plan-blitz reported no ready plan' + (_pulled ?? [])" in script
    assert "const _errored = [];" in script
    assert "for (const e of (_pb?.errored ?? [])) _errored.push(e);" in script
    assert script.index("_errored.push") < script.index("plan-blitz reported no ready plan")
    assert "(_errored ?? []).filter((e) => e)" in script


def _eval_no_ready(pulled_json: str, errored_json: str = "[]") -> str:
    import shutil

    from coordinator_core.ops.dispatch_emit.ask_roadmap import roadmap_stage_lines

    node = shutil.which("node")
    if not node:
        pytest.skip("node not on PATH")
    lines = roadmap_stage_lines(
        repo_root="/r", run_id="r1", interaction_mode="pm", plan_blitz_args={"x": 1}
    )
    line = next(ln for ln in lines if "!_ready.length" in ln)
    expr = line.split("reason: ", 1)[1].split(", sizing: _sizingRel", 1)[0]
    done = subprocess.run(
        [node, "-"],
        input=f"const _pulled = {pulled_json}; const _errored = {errored_json}; process.stdout.write({expr});",
        capture_output=True, text=True, check=True, timeout=30, **no_console_creationflags(),
    )
    return done.stdout


@pytest.mark.cadence
@pytest.mark.spawns_process
def test_roadmap_no_ready_halt_names_an_errored_readiness_op():
    errored = json.dumps(
        [{"opError": "Not run. The guard refused...\nmore", "opErrorStage": "review-host", "readinessAttempts": 2}]
    )
    assert _eval_no_ready("[]", errored) == (
        "plan-blitz reported no ready plan: plan.readiness_verdict errored after 2 attempt(s) (review-host):"
        " Not run. The guard refused...; dispatch.ask_stage did not run"
    )


@pytest.mark.cadence
@pytest.mark.spawns_process
def test_no_ready_halt_names_a_hijacked_stage_and_leaves_ordinary_reasons_unchanged():
    hijack = "I wrote no plan; the relayed user request takes precedence."
    got = _eval_no_ready(json.dumps([{"reason": "1 blocking: a"}, {"reason": hijack}]))
    assert got == f"stage-task-hijacked: plan-blitz agent declined its task for a relayed/user line: {hijack}"
    assert _eval_no_ready('[{"reason":"1 blocking: a"},{"reason":"b"}]') == (
        "plan-blitz reported no ready plan: 1 blocking: a; b"
    )
    assert _eval_no_ready("[]") == "plan-blitz reported no ready plan"


def test_roadmap_halt_reaches_the_halt_record_commit_after_the_terminal_commit(repo):
    _put(repo)
    script = _compose(repo)
    assert "async function _commitHaltRecord()" in script
    leg = "if (_halted && _RUN_TOKEN && !(_commit && _commit.committed === true))"
    assert script.count(leg) == 1
    assert script.index("phase('commit');") < script.index(leg) < script.index("return { arm: 'roadmap'")
    assert "_haltCommit = await _commitHaltRecord()" in script
    for decl in ("let _haltCommit = null;", "let _planRel = null;", "let _consumedReturns = {};"):
        assert script.index(decl) < script.index("async function _commitHaltRecord()")
    assert not any(f.severity is Severity.ERROR for f in run_checks(script))


def test_plan_blitz_halts_name_plan_and_stage_but_gate_halts_stay_bare(repo):
    _put(repo)
    script = _compose(repo)
    tail = "plan: (_pulled.map(_pth).find(Boolean) ?? null), stage: 'plan-blitz' }"
    assert script.count(tail) == 2
    assert script.index(tail) > script.index("for (const w of _waves)")
    assert "no waves'" in script and "stage: 'plan-blitz' }; }" not in script.split("no waves'")[1].split("\n")[0]


def test_seam_fix_runs_once_over_the_ready_set_between_the_wave_loop_and_the_fanout(repo):
    _put(repo)
    script = _compose(repo)
    assert script.count("const _sf = await") == 1 and script.count("label: 'seam-fix'") == 1
    assert "plan.seam_fix" in script.split("const _sf = await", 1)[1].split("label: 'seam-fix'", 1)[0]
    fill = script.index("_ready.push(")
    fix = script.index("const _sf = await")
    nxt = script.index("_nextAction = { kind: 'terminal_commit'")
    assert fill < fix < nxt
    assert "plans: _sfPlans, order: _sfPlans, dry_run: false" in script
    assert "phase('seam-fix')" in script and "'seam-fix'" in script.split("phases: [", 1)[1].split("]", 1)[0]
    assert not any(f.severity is Severity.ERROR for f in run_checks(script))


def test_seam_fix_refusal_cycle_or_non_convergence_halts_before_the_fanout(repo):
    _put(repo)
    script = _compose(repo)
    leg = script[script.index("const _sf = await"):script.index("_nextAction = { kind: 'terminal_commit'")]
    for cond in ("_sf.error", "_sf.skipped_cycles", "_sf.skipped_plans", "_sf.converged !== true"):
        assert cond in leg
    assert "_halted = {" in leg and "_sfPlans.length > 1" in script


def test_next_action_carries_the_run_mode_in_the_fanout_spec():
    from coordinator_core.ops.dispatch_emit.ask_roadmap import roadmap_next_action_js

    assert "interaction_mode: 'ceo'" in roadmap_next_action_js(None, "ceo") or 'interaction_mode: "ceo"' in roadmap_next_action_js(None, "ceo")
    assert "interaction_mode" not in roadmap_next_action_js(None, None)
