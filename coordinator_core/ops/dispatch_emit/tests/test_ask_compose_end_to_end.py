"""compose_ask_script end to end: per-stage model/effort, in-run docs and commit, ceo XL exit, roadmap arm."""

from __future__ import annotations

import json
import re
import shutil
import subprocess

import pytest
import yaml

from coordinator_core.contract.grind_vocab import OP_RUNNER_AGENT_TYPE
from coordinator_core.ops._workflow_contract import Severity, run_checks
from coordinator_core.ops.dispatch_emit import ask_compose
from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT
from coordinator_core.ops.dispatch_emit.requirements_ledger import POST_COMMIT_ACTS
from coordinator_core.ops.dispatch_emit.tests.conftest import unshare_agent_head
from coordinator_core.ops.dispatch_emit.tests.test_ask_compose import _JUDGE_KW, _NO_FOLD
from coordinator_core.ops.dispatch_emit.tests.test_ask_compose import _compose as _composed
from coordinator_core.ops.dispatch_emit.tests.test_ask_compose_stage_handle import stage_root  # noqa: F401  # fold_manifest writes its sidecar under it
from coordinator_core.win_portability import no_console_creationflags
from pathlib import Path

pytestmark = pytest.mark.complete

_SHARED_CONST = re.compile(r"^const (_BB\d+|_RX\d+) = (`(?:[^`\\]|\\.)*`|/.*/[a-z]*);\n", re.M)


def _readable(script: str) -> str:
    """``script`` with each shared `_BBn` body block, `_RXn` regex and `_agentHead` arrow spelled back into its use sites, so a test reads the prompt text a leg carries."""
    unescape = {"n": "\n", "t": "\t", "r": "\r"}
    script = unshare_agent_head(script)
    for m in sorted(_SHARED_CONST.finditer(script), key=lambda m: -len(m.group(1))):
        value = m.group(2)
        if value.startswith("`"):
            value = ask_compose._body_literal(re.sub(r"\\(.)", lambda g: unescape.get(g.group(1), g.group(1)), value[1:-1], flags=re.S))
        script = script.replace(m.group(0), "")
        script = re.sub(rf"\b{m.group(1)}\b", lambda _m, v=value: v, script)
    return script


def _compose(**kw) -> str:
    """The composed script with its shared consts spelled back into their use sites."""
    return _readable(_composed(**kw))


_RB_TEXT = "export const meta = { name: 'rb', description: 'd', phases: [{ title: 'RB' }] };\nreturn {};\n"


def _agent_opts(script: str, label: str) -> str:
    m = re.search(r"\{ label: '" + re.escape(label) + r"', phase: [^}]*?schema:", script)
    assert m, label
    return m.group(0)


def test_s_plan_author_is_sonnet_pinned_type_at_low_effort() -> None:
    opts = _agent_opts(_compose(), "plan")
    assert "agentType: 'coordinator:plan-author'" in opts
    assert "model: 'sonnet'" in opts and "effort: 'low'" in opts


def _existing_sizing_compose(tmp_path, **over) -> str:
    """A compose over an already-written sizing: the only path that still spawns a gate agent."""
    rel = "state/sizings/2026-10-12-existing.yaml"
    (tmp_path / "state/sizings").mkdir(parents=True, exist_ok=True)
    (tmp_path / rel).write_text(
        yaml.safe_dump({"estimate": {"tshirt": "S"}, "route": "plan", "intent": "x"}), encoding="utf-8"
    )
    return _compose(repo_root=str(tmp_path), prompt=None, sizing_rel=rel, **over)


def test_gate_runs_haiku_at_low_effort(tmp_path: Path) -> None:
    opts = _agent_opts(_existing_sizing_compose(tmp_path), "gate-held-wait")
    assert "model: 'haiku'" in opts and "effort: 'low'" in opts


def test_no_standalone_stage_agent_is_composed() -> None:
    script = _compose()
    assert "label: 'stage'" not in script and "phase('stage')" not in script
    assert _NO_FOLD in script


def test_review_prep_is_the_first_act_of_each_wave_agent_and_no_prep_agent_spawns(monkeypatch) -> None:
    # A script over the size limit is minified; these assertions read its readable form.
    monkeypatch.setattr(ask_compose, "_OVERFLOW_TEXT_BYTES", 10**9)
    monkeypatch.setattr(ask_compose, "_STAGE_MEMO", {})
    script = _compose()
    assert "label: 'review:coordinator:review-prep'" not in script and "phase('Review prep')" not in script
    assert "'Review prep'" not in script.split("phases: [", 1)[1].split("]", 1)[0]
    wave = script.split("phase('Review wave')", 1)[1]
    assert wave.index("review.prep") < wave.index("label: 'review:coordinator:code-reviewer'")
    assert script.count('coordinator-invoke" review.prep') == 1


def test_no_record_agent_is_composed() -> None:
    script = _compose(roadmap_blitz_text=_RB_TEXT)
    for text in ("accept-record", "xl-exit-record", "sizing.accept_exit_criterion", "sizing.record_xl_exit"):
        assert text not in script
    labels = re.findall(r"label: '([^']+)'", script)
    assert "accept-record" not in labels and "xl-exit-record" not in labels


def test_size_stays_on_the_cheap_executor() -> None:
    assert "model: 'sonnet'" in _agent_opts(_compose(), "size")


@pytest.mark.parametrize("em_brief", [False, True])
def test_every_composed_agent_call_is_modeled(em_brief, monkeypatch) -> None:
    from coordinator_core.hooks.block_workflow_unmodeled_agent import _count_agent_modeled_with_types
    from coordinator_core.ops.dispatch_emit.ask_brief import EmBrief

    over = {}
    if em_brief:
        over = {
            "em_brief": EmBrief(text="brief", source="inline", context=()),
            "wrap_stage": lambda text, agent_prefix_var=None: ("  async function planBlitz(args) { return { ask: _askAgent }; }", ["Size"]),
        }
    monkeypatch.setattr(ask_compose, "_known_arm", lambda *_: ask_compose.ARM_M_PLUS)
    monkeypatch.setattr(ask_compose, "_intake_sizing", lambda *_: None)
    script = _compose(in_run_commit=True, prompt=None, sizing_rel="state/sizings/s.yaml", **over)
    assert ("const _askAgent = agent;" in script) == em_brief
    agent_n, modeled_n, _ = _count_agent_modeled_with_types(script)
    assert agent_n > 0 and modeled_n == agent_n


def test_every_objective_leg_agent_call_is_modeled() -> None:
    from coordinator_core.hooks.block_workflow_unmodeled_agent import _count_agent_modeled_with_types

    js = ask_compose._objective_js(
        head="HEAD", anchor="ANCHOR", session_tail="", run_id="run-1",
        objective_rel="state/warp/run-1/objective.json",
        settings={**ask_compose.objective_defaults(), "kind": "behaviour"}, credited_js="[]",
    )
    agent_n, modeled_n, _ = _count_agent_modeled_with_types(js)
    assert agent_n > 0 and modeled_n == agent_n


def test_retest_invariant_call_carries_the_test_runner_pin() -> None:
    from coordinator_core.ops.dispatch_emit import emit as _emit

    call = ask_compose._invariant_retest_call(head="H", anchor="A", repo_root="REPO", run_id="run-1")
    assert _emit._model_opt(_emit._TEST_AGENT_TYPE) in call


def test_no_in_run_commit_leaves_the_commit_to_the_em() -> None:
    script = _compose()
    assert "phase('commit')" not in script and "label: 'docs'" not in script
    assert "_docsWanted" not in script and "Write no docs on this run" in script


def test_in_run_commit_composes_docs_in_the_verify_agent_then_commit_before_the_one_return() -> None:
    script = _compose(in_run_commit=True, script_path="scratch/warp/a.workflow.mjs")
    docs, commit, ret = (
        script.index("label: 'verify'"),
        script.index("phase('commit')"),
        script.rindex("  return { arm:"),
    )
    assert "label: 'docs'" not in script and "const _docsWanted" in script
    assert docs < script.index("  _nextAction = ") < commit < ret
    opts = _agent_opts(script, "commit")
    assert "agentType: 'coordinator:git-commit-agent'" in opts and "model: 'haiku'" in opts
    assert "a.runToken" in script and "_RUN_TOKEN = \"" not in script and "_RUN_TOKEN = '" not in script
    assert not re.search(r"\b[0-9a-f]{32}\b", script)
    assert "run_token: _RUN_TOKEN" in script and "doc_paths" in script.split("phase('commit')")[1]
    # The docs stage edits only the stage's declared doc writes.
    assert "JSON.stringify(_manifest.doc_writes ?? [])" in script
    assert "_nextAction = { kind: 'close_job', op: null," in script
    assert f"{ask_compose.DELIVERY_NOTE_DIR}/run-1.md" in script
    assert "_nextAction.kind === 'terminal_commit' && _RUN_TOKEN" in script


def _tail(script: str) -> tuple[str, str]:
    """(the verify leg's text, the script text after it)."""
    start = script.rindex("\n    phase('Verify');") + 1
    end = script.index("\n  }\n", start) + len("\n  }\n")
    return script[start:end], script[end:]


def _verdict_def(script: str) -> str:
    """The hoisted `_verdictText` definition line: the verdict prose the verify and remnant legs share."""
    start = script.index("  const _verdictText = () =>")
    return script[start : script.index("\n", start)]


def test_the_tail_is_one_verify_agent_of_tests_docs_and_the_judged_ledger() -> None:
    script = _compose(in_run_commit=True, **_JUDGE_KW)
    call, after = _tail(script)
    call += _verdict_def(script)
    assert script.index("phase('Review wave')") < script.rindex("phase('Verify')")
    assert script.count("await agent(") >= 1 and call.count("label: 'verify'") == 1
    assert "await parallel([" not in call and "await parallel([" not in after
    for marker in ("_testWanted ?", "_docsWanted ?", "Ledger check, folded", "TIER 1, the human"):
        assert marker in call, marker
    for gone in ("label: 'docs'", "label: 'ledger-check'", "coordinator:criterion-judge", "label: 'test:terminal'"):
        assert gone not in script, gone
    assert "phase('ledger-check')" not in script and "phase('docs')" not in script
    assert re.findall(r"label: '([^']+)'", after) == [
        "ledger-fix:", "ledger-reverify", "remnant-complete", "remnant-reverify", "remnant-rejudge", "owed-run", "live-measure",
        "blitz-stage-read", "halt-fix", "commit", "retest-await", "stale-rerun-wait", "retest-invariant", "already-delivered-close",
    ]
    assert "_ledgerBlocking" in after and "halted: 'ledger-check'" in after


def test_the_verdict_is_ruled_after_the_tests_inside_the_one_prompt() -> None:
    call, _ = _tail(_compose(in_run_commit=True, **_JUDGE_KW))
    assert call.index("(1) TESTS.") < call.index("(2) DOCS.") < call.index("(3) VERDICT.")
    assert "The scoped tests already ran in a separate test-runner leg; run nothing" in call
    assert "Once the test result is in, read it before you rule" in call


def test_a_judged_run_projects_the_ledger_from_the_verify_reply_and_fails_closed() -> None:
    script = _compose(in_run_commit=True, **_JUDGE_KW)
    call, after = _tail(script)
    proj = call[call.index("    _ledger = ") :].split("\n", 1)[0]
    assert "_verify && Array.isArray(_verify.items)" in proj
    assert proj.rstrip().endswith(": null;")
    assert script.index("    _ledger = ") < script.index("for (const i of (_ledger?.items ?? []))")
    assert "_ledger = await" not in script


def test_an_unjudged_run_folds_the_ledger_check_into_the_verify_agent() -> None:
    script = _compose(in_run_commit=True)
    assert script.count("label: 'verify'") == 1 and "label: 'ledger-check'" not in script
    assert "_ledger = (_verify && Array.isArray(_verify.items))" in script
    assert "Ledger check, folded" not in script and "_falsifierResult" not in script


def test_the_tail_without_a_judge_or_commit_carries_neither_judge_nor_docs_instructions() -> None:
    call, _ = _tail(_compose())
    assert "label: 'verify'" in call and "const _docsWanted" not in call
    assert "coordinator:criterion-judge" not in call and "TIER 1" not in call


def test_the_verify_prompt_binds_its_write_set_to_the_declared_docs_and_the_note() -> None:
    script = _compose(in_run_commit=True, **_JUDGE_KW)
    docs_prompt = next(ln for ln in script.splitlines() if ln.lstrip().startswith("const _docsPrompt = "))
    call = (_tail(script)[0] + _verdict_def(script) + docs_prompt).replace("\\'", "'")
    assert "JSON.stringify(_manifest.doc_writes ?? [])" in call
    assert "Your write set is exactly step 2's declared doc writes and its delivery note" in call
    assert "name that path exactly as its own entry in remaining" in call
    assert "doc_writes" not in _tail(_compose(**_JUDGE_KW))[0]


def test_docs_instructions_sit_under_the_pre_tail_guard_and_carry_no_tail_result() -> None:
    call, _ = _tail(_compose(in_run_commit=True, **_JUDGE_KW))
    assert f"const _docsWanted = !!({ask_compose._DOCS_PRE_TAIL_GUARD});" in call
    docs = call[call.index("_docsWanted ? (") : call.index("(3) VERDICT.")]
    assert "_ledger" not in docs and "_testResult" not in docs and "_falsifier" not in docs.lower()


def _open_xl_sizing(tmp_path: Path, **fields) -> str:
    rel = "state/sizings/2026-12-08-open-xl.yaml"
    (tmp_path / "state/sizings").mkdir(parents=True, exist_ok=True)
    doc = {"schema": "sizing-object", "status": "sized", "intent": "x", "route": "pm-decision",
           "estimate": {"tshirt": "XL"}, "xl_exit": None, **fields}
    (tmp_path / rel).write_text(yaml.safe_dump(doc), encoding="utf-8")
    return rel


def test_open_xl_sizing_runs_the_em_xl_exit_leg_before_the_gate(tmp_path: Path) -> None:
    rel = _open_xl_sizing(tmp_path)
    script = _compose(repo_root=str(tmp_path), prompt=None, sizing_rel=rel, roadmap_blitz_text=_RB_TEXT)
    loop = script[script.index("for (let _round = 0;"):]
    assert "_gate.halt.xl_exit_open === true" in loop
    assert "apm_xl_exit" not in script and "surface the XL exits to the PM" not in script
    opts = _agent_opts(script, "xl-exit")
    assert "model: 'opus'" in opts and "effort: 'low'" in opts
    xl = loop[loop.index("phase('xl-exit')") :]
    assert "record: { kind: 'xl_exit', ruling_ref: _runId }" in xl
    assert "`xl_exit` (your pick) and `em_rationale` (your ruling, verbatim)" in xl
    guard = xl[xl.index("if (_xl && _xl.verdict === 'ruled'") :]
    guard = guard[: guard.index("{\n")]
    assert "_xl.recorded.ok === true" in guard
    assert "pmOnly" not in guard and "_xlGated" not in xl
    assert "if (!_progressed) {\n      _gate = _gateUnwrap(await" in xl
    assert "if (!_progressed) break;" in loop


def test_xl_exit_leg_carries_no_pm_escape(tmp_path: Path) -> None:
    script = _compose(repo_root=str(tmp_path), prompt=None, sizing_rel=_open_xl_sizing(tmp_path), roadmap_blitz_text=_RB_TEXT)
    prompt = script[script.index("phase: xl-exit") :]
    prompt = prompt[: prompt.index("recorded")]
    assert "PM's delegate" not in prompt and "pm-only" not in prompt and "pmOnly" not in prompt
    assert "You are the EM deciding one XL exit" in prompt
    assert ask_compose._XL_SCHEMA["properties"]["verdict"]["enum"] == ["ruled"]
    assert "pmOnly" not in ask_compose._XL_SCHEMA["properties"]


def test_a_decided_xl_sizing_composes_no_xl_exit_leg(tmp_path: Path) -> None:
    rel = _open_xl_sizing(tmp_path, xl_exit="accept_multi_session")
    script = _compose(repo_root=str(tmp_path), prompt=None, sizing_rel=rel)
    assert "phase('xl-exit')" not in script and "xl_exit_open" not in script


def test_raw_ask_roadmap_pick_chains_into_the_sizing_script_and_skips_the_row_phases() -> None:
    script = _compose(roadmap_blitz_text=_RB_TEXT)
    assert "phase('roadmap-blitz')" not in script
    assert "which this script does not embed" not in script
    branch = script.index("_gate.arm === 'roadmap'")
    refusal = script.index("and the chained run did not start (' + _why + '): resubmit Workflow(", branch)
    assert branch < script.index("_viaRoadmap = true;") < refusal < script.index("  if (!_viaRoadmap) {") < script.index(_NO_FOLD)
    assert "args: {sizing: " in script[refusal : refusal + 200]
    gated = script[branch : script.index("  if (!_viaRoadmap) {")]
    assert "phase('workstream-complete')" not in gated and "phase('execute')" not in gated


def test_raw_ask_roadmap_chain_failure_halts_with_the_filled_refire_not_the_not_embedded_text() -> None:
    script = _compose(roadmap_blitz_text=_RB_TEXT)
    gated = script[script.index("_gate.arm === 'roadmap'") : script.index("  if (!_viaRoadmap) {")]
    assert "(_viaRoadmap ? 'the roadmap arm' : 'M+') + ' and the chained run did not start ('" in gated
    assert "resubmit Workflow({name:" in gated


def test_raw_ask_roadmap_chain_is_taken_without_a_loadable_roadmap_stage() -> None:
    script = _compose()
    assert "async function roadmapBlitz(" not in script
    assert "await _chain_start(_chainPath, " in script[script.index("_gate.arm === 'roadmap'") :]
    assert "which this script does not embed" not in script


def test_launcher_child_roadmap_pick_returns_the_chain_hand_off() -> None:
    from coordinator_core.ops.dispatch_emit.nested_run_contract import CHAIN_HANDOFF_KEY

    script = _compose(roadmap_blitz_text=_RB_TEXT, launcher_child=True)
    gated = script[script.index("_gate.arm === 'roadmap'") : script.index("  if (!_viaRoadmap) {")]
    assert f"return {{ {CHAIN_HANDOFF_KEY}: {{ ask: true, sizing_path: _sizingRel" in gated
    assert "workflow(" not in gated


def test_existing_s_sizing_composes_no_xl_or_roadmap(tmp_path: Path) -> None:
    sizings = tmp_path / "state" / "sizings"
    sizings.mkdir(parents=True)
    (sizings / "s.yaml").write_text(
        "schema: sizing-object\nstatus: sized\nroute: spec-dispatch\nestimate:\n  tshirt: S\n", encoding="utf-8"
    )
    script = _compose(repo_root=str(tmp_path), prompt=None, sizing_rel="state/sizings/s.yaml")
    assert "phase('xl-exit')" not in script and "_gate.arm === 'roadmap'" not in script


def test_the_run_token_is_read_from_args_never_written_into_the_script() -> None:
    script = _compose(in_run_commit=True, script_path="scratch/warp/a.workflow.mjs")
    assert "a.runToken" in script and "typeof args === 'string'" in script
    assert not re.search(r"_RUN_TOKEN = '[0-9a-f]{32}'", script)
    assert not re.search(r"\b[0-9a-f]{32}\b", script)


@pytest.mark.spawns_process
@pytest.mark.cadence
@pytest.mark.parametrize("over", [{}, {"in_run_commit": True, "roadmap_blitz_text": _RB_TEXT}])
def test_script_is_valid_and_parses(over, tmp_path: Path) -> None:
    script = _compose(**over)
    assert not [f for f in run_checks(script) if f.severity == Severity.ERROR]
    node = shutil.which("node")
    if node is None:
        pytest.skip("node not on PATH")
    # Trap: `node --check` on this wrapper exits 0 even with unbalanced parens, so it can never
    # go red. The AsyncFunction constructor parses the body the way the Workflow runner does.
    path = tmp_path / "s.js"
    path.write_text(script, encoding="utf-8")
    program = (
        "const src = require('fs').readFileSync(process.argv[2], 'utf8')"
        ".replace(/^export const meta/m, 'const meta');"
        "new (Object.getPrototypeOf(async function () {}).constructor)("
        "'args', 'agent', 'parallel', 'pipeline', 'phase', src);"
    )
    out = subprocess.run([node, "-", str(path)], input=program, capture_output=True, text=True, **no_console_creationflags())
    assert out.returncode == 0, out.stderr


def test_the_verify_leg_rules_the_ledger_at_every_size_and_gates_the_commit() -> None:
    script = _compose(in_run_commit=True)
    check = script.index("label: 'verify'")
    assert script.index("phase('Review wave')") < check < script.index("phase('commit')")
    assert "ask-fidelity" not in script
    opts = _agent_opts(script, "verify")
    assert "agentType: 'coordinator:executor'" in opts and "model: 'sonnet'" in opts
    assert "_ledgerBlocking(_ledger).length)) { _halted = { halted: 'ledger-check'" in script
    assert "_ledger.verdict" not in script
    assert '"verdict":' not in opts
    assert "_gate.arm !== 'xs'" not in script[check - 200 : check]
    assert check < script.index("_nextAction.params.ledger_verdict = ")
    assert "ledger: _ledger, docs: _docs" in script


def test_ledger_check_admits_post_commit_items(monkeypatch) -> None:
    # A script over the size limit is minified; these assertions read its readable form.
    monkeypatch.setattr(ask_compose, "_OVERFLOW_TEXT_BYTES", 10**9)
    monkeypatch.setattr(ask_compose, "_STAGE_MEMO", {})
    script = _compose(in_run_commit=True)
    opts = script[script.index("label: 'verify'"):]
    opts = opts[: opts.index("\n")]
    assert "post_commit' when everything the item asks" in script.replace("\\'", "'")
    assert "post_commit_acts from (" + ", ".join(POST_COMMIT_ACTS) + ")" in script
    assert '"post_commit"' in opts and '"post_commit_acts"' in opts
    assert '"enum": ' + json.dumps(list(POST_COMMIT_ACTS)) in opts
    assert "const _ledgerBlocking = (l) =>" in script
    assert '"remaining"' in opts
    assert "remaining: i.remaining" in script
    assert 'Object.fromEntries(["superseded_by","withheld_by","post_commit_acts","met_by",' in script


def test_ledger_verdict_carries_root_read_per_item() -> None:
    script = _compose(in_run_commit=True)
    start = script.index("_nextAction.params.ledger_verdict = ")
    mapped = script[start : script.index("\n", start)]
    assert "root_read: i.root_read" in mapped
    assert "i.root_read != null" in mapped


def test_ledger_verdict_carries_original_read_fields_per_item() -> None:
    script = _compose(in_run_commit=True)
    start = script.index("_nextAction.params.ledger_verdict = ")
    mapped = script[start : script.index("\n", start)]
    for field in ("originals_read", "capture_harvested_at", "original_last_edited_at"):
        assert f"{field}: i.{field}" in mapped
        assert f'"{field}"' in script


def test_every_judgment_stage_reads_the_ledger_at_its_start(m_plus_known_arm) -> None:
    script = _compose()
    view = f"{RECORD_DIR_ROOT}/run-1/requirements.md"
    for label in ("size", "accept", "xl-exit", "plan", "verify"):
        call = script[: script.index(f"label: '{label}'")]
        if label == "verify":
            call += _verdict_def(script)
        assert view in call[call.rindex("agent(") :], label
    rows = script[script.index("phase('Execute');", script.index(_NO_FOLD)) :]
    assert view in rows[: rows.index("stallMs")]
    # plan-blitz is shadowed: every prompt it composes opens with the design brief, then the ledger clause.
    assert (
        f"const agent = (p, o) => _outerAgent({ask_compose._DESIGN_PREFIX_JS} + _LEDGER_PREFIX + _agentDefsClause() + p, o);"
        in script
    )
    assert script.index("const _LEDGER_PREFIX = ") < script.index("const planBlitz = (() => {")


def test_the_ledger_never_stands_in_for_the_verifier_judge_or_falsifier() -> None:
    script = _compose(in_run_commit=True)
    assert "_ledgerCloses" not in script
    wave_start = script.index("phase('Review wave')")
    wave = script[wave_start:script.index("phase('Verify')", wave_start)].replace(_verdict_def(script), "")
    # Nothing in the review stage (delivery verifier, terminal judge, falsifier) reads the ledger:
    # the verify leg's ledger verdict runs after it as one more gate, at every size.
    # The one carve-out is `resume_ledger.since_sha`, the review floor's no-delta base (12705bd76d), never a verdict.
    assert not re.search(r"(?<!resume)_ledger\w*", wave)
    assert "delivery: _deliveryVerdict" in script


def test_every_prompt_reads_an_agent_definition_the_run_edited_from_disk(tmp_path: Path) -> None:
    script = _compose(in_run_commit=True)
    assert "function _agentDefsClause()" in script
    assert "agents\\/[^/]+\\.md$" in script
    # Every agent prompt after the helper opens through it: review, verify, rows.
    for label in ("verify", "commit"):
        call = script[: script.index(f"label: '{label}'")]
        opening = call[call.rindex("agent(") :]
        assert "_agentDefsClause()" in opening or "_agentHead" in opening, label
    gated = _existing_sizing_compose(tmp_path, in_run_commit=True)
    assert "label: 'gate'" not in gated
    rows = script[script.index("phase('Execute');", script.index(_NO_FOLD)) :]
    assert any(h in rows[: rows.index("stallMs")] for h in ("_agentDefsClause()", "_agentHead", "_agentRead"))


def test_the_gate_binds_the_run_to_its_sizing() -> None:
    assert "JSON.stringify({ sizing_path: _sizingRel, run_id: _runId, writes: _writes" in _compose()


def test_a_spine_with_no_test_target_reads_degraded_never_passed() -> None:
    script = _compose()
    assert "(_manifest.test_targets ?? []).length" in script
    assert "(_manifest.test_targets ?? []).join(', ')" in script
    assert "_manifest.no_test_target) {" in script and "status: 'degraded'" in script


def test_reviewers_and_judge_read_the_pm_intent_and_apm_keeps_the_ask() -> None:
    script = _compose()
    assert script.count(f"{RECORD_DIR_ROOT}/run-1/pm-intent.md") >= 3
    assert "scratch/warp/run-1/pm-intent.md" not in script
    assert "scratch/warp/run-1/briefs" in script
    for label in ("accept", "xl-exit"):
        end = script.index(f"label: '{label}'")
        call = script[script.rindex(f"phase('{label}')", 0, end) : end]
        assert "Where they conflict, keep the ask and name the conflict in your ruling." in call


def test_plan_rows_are_outcomes_not_code() -> None:
    script = _compose()
    plan = script[script.index("Author the plan for the sizing at") :]
    assert "Each row states an outcome" in plan and "never write the code, a diff" in plan


def _tiered_roster() -> dict:
    import copy

    from coordinator_core.ops.dispatch_emit.tests.conftest import REVIEW_KW

    roster = copy.deepcopy(REVIEW_KW["review_roster_fragment"])
    roster["execute_review"]["stages"][1]["agents"].append(
        {
            "agentType": "coordinator:delivery-verifier", "model": "opus", "effort": "low",
            "per": "whole-diff", "schema": "wave", "tiers": ["standard", "full"],
        }
    )
    return roster


def test_the_execute_wave_is_tier_filtered_by_the_fire_time_size_from_the_one_map() -> None:
    import json

    from coordinator_core.ops.dispatch_emit import emit

    script = _compose(review_roster_fragment=_tiered_roster())
    expr = ask_compose._fire_tier_js()
    assert json.dumps(emit._TSHIRT_TO_REVIEW_TIER, sort_keys=True) in expr and "_gate?.tshirt" in expr
    assert f'["standard", "full"].includes({expr})' in script
    # code-reviewer has no tiers field and so runs at every size
    assert script.count(".includes(") >= 1 and "_deliveryVerdict = _reviewWave[" in script


def test_the_ask_script_predeclares_and_assigns_the_delivery_not_run_reason() -> None:
    script = _compose(review_roster_fragment=_tiered_roster())
    assert script.count("let _deliveryNotRun = null;") == 1
    assert "const _deliveryNotRun" not in script
    assert "  _deliveryNotRun = _deliveryVerdict ? null : (_deliveryNotRunReason ?? 'returned no result');" in script
    assert "excludes coordinator:delivery-verifier" in script


def test_a_roster_without_tiers_composes_an_ungated_wave() -> None:
    assert '.includes((' not in _compose().split("phase('Review wave')")[1].split("phase('Review integration')")[0]


@pytest.mark.spawns_process
@pytest.mark.cadence
@pytest.mark.parametrize(
    ("tshirt", "tier"),
    [("XS", "lightweight"), ("S", "lightweight"), ("M", "standard"), ("L", "standard"), ("XL", "full"),
     (None, "full"), ("bogus", "full")],
)
def test_the_fire_time_tier_expression_maps_every_size_and_defaults_to_full(tshirt, tier) -> None:
    import json

    node = shutil.which("node")
    if node is None:
        pytest.skip("node not on PATH")
    program = f"const _gate = {{ tshirt: {json.dumps(tshirt)} }}; console.log({ask_compose._fire_tier_js()});"
    out = subprocess.run([node, "-"], input=program, capture_output=True, text=True, timeout=30, **no_console_creationflags())
    assert out.stdout.strip() == tier, out.stderr


def test_m_plus_adopts_the_ready_op_reply_as_the_staged_manifest_behind_a_rows_guard(m_plus_known_arm) -> None:
    script = _compose()
    assert "readyOp:" in script
    for entry in ("_ready", "_reready"):
        assert f"await _adoptStageReply({entry}.readyOpReply, true)" in script
    assert _NO_FOLD in script and "label: 'stage'" not in script


def _fold_guard(script: str) -> str:
    return next(ln for ln in script.splitlines() if ln.strip().startswith("if (_stagedManifest) { _manifest = _stagedManifest; }"))


_WHOLE_ROW = {
    "id": "C1", "brief_path": "b/C1.md", "agent_type": "executor", "model": "opus",
    "wave": 0, "writes": ["a.py"], "deps": [],
}


@pytest.mark.usefixtures("stage_root")
@pytest.mark.parametrize(
    "rows, error",
    [
        ([_WHOLE_ROW], None),
        # A relay that returned rows as {id, wave, deps}: every executor got "undefined".
        ([{"id": "C1", "wave": 0}], "stage manifest relay is not whole: rows[0].brief_path"),
    ],
)
def test_a_relayed_manifest_whose_rows_lack_brief_path_halts_instead_of_briefing_undefined(rows, error) -> None:
    from coordinator_core.ops.dispatch_emit.tests.test_ask_fold_reads_disk_manifest_e2e import fold_manifest

    relay = {"rows": rows, "review_declared_paths": [], "test_targets": [], "head_sha": "a" * 40}
    out = fold_manifest(relay)
    if error is None:
        assert out["manifest"] == relay
    else:
        assert error in out["manifest"]["error"]


def test_the_ready_op_carries_the_stage_reply_schema_so_the_relay_is_typed(m_plus_known_arm) -> None:
    script = _compose()
    ready = script.split("readyOp: {", 1)[1].split("} } : {})", 1)[0]
    schema = json.loads(ready.split("schema:", 1)[1])
    assert schema == ask_compose.STAGE_REPLY_SCHEMA and "manifest_handle" in schema["properties"]
    assert '"brief_path"' not in ready
